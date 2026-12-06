"""Solana JSON-RPC 只读客户端（HTTP）。

只实现只读方法（需求 §安全约束）：getSignaturesForAddress、getTransaction、
getMultipleAccounts、getAccountInfo、getTokenLargestAccounts。没有、也不会有任何发送交易的方法。
文件末尾的 `SolanaRpcProvider` 用这个客户端读联合曲线账户，作为高精度行情来源。

每次请求：
1. 先查每日额度预算（DailyBudget）：非必要请求在"降级线"以下才发，必要请求可用到上限
2. 经过限流器（令牌桶 + 并发上限 + 429 退避 + 共享冷却）
3. 每次真正发出的尝试都记一笔额度（被 429 的请求也可能计费，按保守口径算）
4. 把错误翻译成限流器认识的类型：
   429 → RateLimited；5xx/网络错误 → TransientError；超时 → TimeoutError

端点地址可能含密钥：本模块从不在日志/异常里输出地址（统一经 safe_str 脱敏）。
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import Field

from memebot.chain.curve import (
    DEFAULT_PUBKEY,
    SOL_DECIMALS,
    CurveState,
    FeeSchedule,
    market_cap_lamports,
)
from memebot.chain.idl import Idl, IdlError
from memebot.chain.pump import PumpConfig
from memebot.core.budget import DailyBudget
from memebot.core.clock import Clock
from memebot.core.logging import get_logger, safe_str
from memebot.core.ratelimit import RateLimited, RateLimiter, TransientError
from memebot.core.registry import PluginParams, register
from memebot.core.types import PriceQuality, Snapshot

log = get_logger(__name__)

MAX_MULTIPLE_ACCOUNTS = 100  # getMultipleAccounts 一次最多 100 个地址（官方文档）
MAX_SIGNATURES_LIMIT = 1000  # getSignaturesForAddress 的 limit 范围 1~1000（官方文档）

# 节点暂时不可用一类的 JSON-RPC 错误码，可以重试（Solana RPC 服务端错误码）
# -32004 区块不可用 / -32005 节点落后 / -32014 区块状态尚不可用 / -32016 最小上下文槽位未到
_RETRYABLE_RPC_CODES = {-32004, -32005, -32014, -32016}


class RpcError(Exception):
    """JSON-RPC 返回了错误（不重试）。"""

    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(f"RPC 错误 {code}: {message}")
        self.code = code


class RpcHttpError(Exception):
    """HTTP 层的非重试错误（例如 401/403/404）。"""


class BudgetExceeded(Exception):
    """今日额度预算不允许再发这个请求。"""


@dataclass(frozen=True)
class AccountData:
    """一个账户的原始数据。"""

    address: str
    owner: str
    lamports: int
    data: bytes
    executable: bool = False


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After 头：只处理"秒数"格式；HTTP 日期格式忽略（交给指数退避）。"""
    if not value:
        return None
    try:
        secs = float(value)
    except ValueError:
        return None
    return secs if secs >= 0 else None


class SolanaRpcClient:
    def __init__(
        self,
        url: str,
        limiter: RateLimiter,
        *,
        budget: DailyBudget | None = None,
        budget_category: str = "http",
        credits_per_call: float = 30.0,
        method_credits: Mapping[str, float] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent: str = "memebot-readonly",
    ) -> None:
        if not url.startswith(("https://", "http://")):
            raise ValueError("RPC 地址必须以 http:// 或 https:// 开头")
        self._url = url
        self._limiter = limiter
        self._budget = budget
        self._category = budget_category
        self._credits = credits_per_call
        self._method_credits = dict(method_credits or {})
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=None,  # 超时统一由限流器的 timeout_s 控制
            headers={"Content-Type": "application/json", "User-Agent": user_agent},
        )
        self._next_id = 0
        self.bytes_received = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> SolanaRpcClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def credits_for(self, method: str) -> float:
        return self._method_credits.get(method, self._credits)

    # ---- 通用调用 ----

    async def call(
        self, method: str, params: Sequence[Any] = (), *, essential: bool = False
    ) -> Any:
        """发一个 JSON-RPC 请求，返回 result 字段。"""
        credits = self.credits_for(method)
        if self._budget is not None and not self._budget.can_spend(
            self._category, credits, essential=essential
        ):
            raise BudgetExceeded(f"今日 {self._category} 额度不足，跳过 {method}")

        async def attempt() -> Any:
            self._next_id += 1
            body = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": list(params)}
            try:
                resp = await self._client.post(self._url, content=json.dumps(body))
            except httpx.TimeoutException as e:
                raise TimeoutError(f"{method} 超时") from e
            except httpx.TransportError as e:
                raise TransientError(f"{method} 网络错误：{type(e).__name__}") from e
            finally:
                # 请求已发出（或尝试发出），按保守口径计费
                if self._budget is not None:
                    self._budget.spend(self._category, credits, nbytes=0, calls=1)
            nbytes = len(resp.content)
            self.bytes_received += nbytes
            if self._budget is not None and nbytes:
                self._budget.spend(self._category, 0.0, nbytes=nbytes, calls=0)
            return _interpret(method, resp)

        return await self._limiter.call(attempt, what=method)

    # ---- 具体方法（只读） ----

    async def get_signatures_for_address(
        self,
        address: str,
        *,
        limit: int = MAX_SIGNATURES_LIMIT,
        before: str | None = None,
        until: str | None = None,
        commitment: str = "confirmed",
        essential: bool = False,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= MAX_SIGNATURES_LIMIT:
            raise ValueError("limit 必须在 1~1000 之间")
        cfg: dict[str, Any] = {"limit": limit, "commitment": commitment}
        if before:
            cfg["before"] = before
        if until:
            cfg["until"] = until
        result = await self.call("getSignaturesForAddress", [address, cfg], essential=essential)
        return list(result or [])

    async def get_transaction(
        self,
        signature: str,
        *,
        commitment: str = "confirmed",
        max_supported_version: int = 1,
        essential: bool = False,
    ) -> dict[str, Any] | None:
        """encoding=json。

        maxSupportedTransactionVersion 官方允许 0 或 1：设为 0 时遇到 v1 交易会报错 -32015
        （录制真实数据时实际遇到过），所以默认 1，可同时取回 legacy / v0 / v1 交易。
        """
        cfg = {
            "encoding": "json",
            "maxSupportedTransactionVersion": max_supported_version,
            "commitment": commitment,
        }
        result = await self.call("getTransaction", [signature, cfg], essential=essential)
        return result if isinstance(result, dict) else None

    async def get_multiple_accounts(
        self, addresses: Sequence[str], *, commitment: str = "confirmed", essential: bool = False
    ) -> tuple[int | None, list[AccountData | None]]:
        """返回 (查询时的槽位, 账户列表)；不存在的账户为 None。"""
        if not 1 <= len(addresses) <= MAX_MULTIPLE_ACCOUNTS:
            raise ValueError("一次查询 1~100 个账户")
        cfg = {"encoding": "base64", "commitment": commitment}
        result = await self.call("getMultipleAccounts", [list(addresses), cfg], essential=essential)
        slot = (result or {}).get("context", {}).get("slot")
        values = (result or {}).get("value") or []
        return slot, [_account(a, v) for a, v in zip(addresses, values, strict=True)]

    async def get_token_largest_accounts(
        self, mint: str, *, commitment: str = "confirmed", essential: bool = False
    ) -> tuple[int | None, list[tuple[str, int]]]:
        """某个代币余额最多的（最多 20 个）代币账户：返回 (槽位, [(代币账户地址, 数量), ...])。

        注意返回的是"代币账户"，不是持有人钱包；持有人要再读代币账户的 owner 字段。
        """
        result = await self.call(
            "getTokenLargestAccounts", [mint, {"commitment": commitment}], essential=essential
        )
        slot = (result or {}).get("context", {}).get("slot")
        out = []
        for item in (result or {}).get("value") or []:
            out.append((str(item["address"]), int(item["amount"])))
        return slot, out

    async def get_account_info(
        self, address: str, *, commitment: str = "confirmed", essential: bool = False
    ) -> tuple[int | None, AccountData | None]:
        cfg = {"encoding": "base64", "commitment": commitment}
        result = await self.call("getAccountInfo", [address, cfg], essential=essential)
        slot = (result or {}).get("context", {}).get("slot")
        return slot, _account(address, (result or {}).get("value"))


def _account(address: str, v: Mapping[str, Any] | None) -> AccountData | None:
    if not v:
        return None
    data_field = v.get("data")
    if not (isinstance(data_field, list) and len(data_field) == 2 and data_field[1] == "base64"):
        raise RpcError(None, "账户数据不是 base64 编码")
    return AccountData(
        address=address,
        owner=str(v.get("owner", "")),
        lamports=int(v.get("lamports", 0)),
        data=base64.b64decode(data_field[0]),
        executable=bool(v.get("executable", False)),
    )


def _interpret(method: str, resp: httpx.Response) -> Any:
    """把 HTTP 响应翻译成结果或限流器认识的异常。"""
    status = resp.status_code
    if status == 429:
        raise RateLimited(parse_retry_after(resp.headers.get("Retry-After")), f"{method} HTTP 429")
    if status >= 500:
        raise TransientError(f"{method} HTTP {status}")
    if status >= 400:
        raise RpcHttpError(f"{method} HTTP {status}")
    try:
        payload = resp.json()
    except ValueError as e:
        raise TransientError(f"{method} 返回的不是 JSON") from e
    err = payload.get("error") if isinstance(payload, dict) else None
    if err:
        code = err.get("code") if isinstance(err, dict) else None
        message = safe_str(err.get("message", "") if isinstance(err, dict) else err)
        if code == 429 or "rate limit" in message.lower() or "too many" in message.lower():
            raise RateLimited(None, f"{method} JSON-RPC 限流：{message}")
        if code in _RETRYABLE_RPC_CODES:
            raise TransientError(f"{method} RPC {code}: {message}")
        raise RpcError(code, message)
    if not isinstance(payload, dict) or "result" not in payload:
        raise TransientError(f"{method} 响应缺少 result")
    return payload["result"]


# ---------------------------------------------------------------------------
# 数据提供者：直接读 pump.fun 联合曲线账户（高精度行情）
# ---------------------------------------------------------------------------

SOURCE_BONDING_CURVE = "bonding_curve"


@dataclass(frozen=True)
class FeeInfo:
    """当前生效的手续费规则（来自 Global + FeeConfig 账户）。"""

    schedule: FeeSchedule
    block0_tax_bps: int
    slot: int | None
    ts: float


def curve_snapshot(
    mint: str, curve: CurveState, ts: float, *, slot: int | None, curve_address: str
) -> Snapshot:
    """把联合曲线状态转成快照。储备量原样放进 extra，模拟成交时据此精确重算。"""
    extra: dict[str, Any] = {
        "slot": slot,
        "curve_address": curve_address,
        "virtual_token_reserves": curve.virtual_token_reserves,
        "virtual_quote_reserves": curve.virtual_quote_reserves,
        "real_token_reserves": curve.real_token_reserves,
        "real_quote_reserves": curve.real_quote_reserves,
        "token_total_supply": curve.token_total_supply,
        "complete": curve.complete,
        "creator": curve.creator,
        "is_mayhem_mode": curve.is_mayhem_mode,
        "quote_mint": curve.quote_mint,
        "creator_fee_bps": curve.creator_fee_bps,
    }
    price_sol: float | None = None
    if curve.quote_mint != DEFAULT_PUBKEY:
        extra["non_sol_quote"] = True  # 报价币不是 SOL：价格单位不同，不给 SOL 价
    elif not curve.migrated:
        price_sol = curve.spot_price_sol()
        extra["market_cap_sol"] = market_cap_lamports(curve) / 10**SOL_DECIMALS
    return Snapshot(
        mint=mint,
        ts=ts,
        source=SOURCE_BONDING_CURVE,
        price_sol=price_sol,
        quality=PriceQuality.HIGH,
        extra=extra,
    )


def curve_state_from_snapshot(snap: Snapshot) -> CurveState:
    """从联合曲线快照还原曲线状态（模拟成交用；重放时同样可用）。"""
    if snap.source != SOURCE_BONDING_CURVE:
        raise ValueError(f"不是联合曲线快照：{snap.source}")
    e = snap.extra
    return CurveState(
        virtual_token_reserves=int(e["virtual_token_reserves"]),
        virtual_quote_reserves=int(e["virtual_quote_reserves"]),
        real_token_reserves=int(e["real_token_reserves"]),
        real_quote_reserves=int(e["real_quote_reserves"]),
        token_total_supply=int(e["token_total_supply"]),
        complete=bool(e["complete"]),
        creator=str(e["creator"]),
        is_mayhem_mode=bool(e["is_mayhem_mode"]),
        quote_mint=str(e["quote_mint"]),
        creator_fee_bps=int(e["creator_fee_bps"]),
    )


@register("provider", "solana_rpc")
class SolanaRpcProvider:
    """通过 Solana RPC 读取 pump.fun 联合曲线账户，得到高精度价格和储备量。

    getMultipleAccounts 一次最多 100 个账户，按 1 次 HTTP 请求计费（QuickNode 30 额度/次），
    所以要尽量批量查询（见 docs/VERIFICATION.md 的额度估算）。
    """

    class Params(PluginParams):
        commitment: Literal["processed", "confirmed"] = "confirmed"
        fee_info_ttl_s: float = Field(3600.0, gt=0, description="手续费规则缓存秒数（很少变动）")
        # QuickNode 文档：Solana 的 HTTP 方法每次 30 额度（核实记录见 docs/VERIFICATION.md）
        credits_per_call: float = Field(30.0, ge=0, description="每次 HTTP 请求按多少额度记账")
        # 个别方法单独记账。getTokenLargestAccounts 的额度官方没有明确列出，按 4 倍保守记账
        method_credits: dict[str, float] = Field(
            default_factory=lambda: {"getTokenLargestAccounts": 120.0},
            description="按方法名覆盖每次请求的额度",
        )

    name = "solana_rpc"

    def __init__(
        self,
        params: SolanaRpcProvider.Params,
        *,
        rpc: SolanaRpcClient,
        pump: PumpConfig,
        clock: Clock,
        idl: Idl | None = None,
        fees_idl: Idl | None = None,
    ) -> None:
        self.params = params
        self._rpc = rpc
        self._pump = pump
        self._clock = clock
        self._idl = idl or Idl.from_package(pump.idl_file)
        self._fees_idl = fees_idl or Idl.from_package(pump.fee_idl_file)
        self._curve_addr: dict[str, str] = {}
        self._fee_info: tuple[FeeInfo, float] | None = None  # (结果, 取得时的单调时间)
        self.decode_errors = 0

    async def aclose(self) -> None:
        """RPC 客户端可能被多个模块共用，由创建它的一方负责关闭。"""

    def curve_address(self, mint: str) -> str:
        addr = self._curve_addr.get(mint)
        if addr is None:
            if len(self._curve_addr) > 100_000:
                self._curve_addr.clear()
            addr = self._curve_addr[mint] = self._pump.bonding_curve_address(mint)
        return addr

    async def get_snapshots(
        self, mints: Sequence[str], *, essential: bool = False
    ) -> dict[str, Snapshot | None]:
        """批量读联合曲线（每 100 个一次请求）。账户不存在或不属于 pump 程序 → None。"""
        out: dict[str, Snapshot | None] = {}
        valid: list[str] = []
        for m in dict.fromkeys(mints):
            try:
                self.curve_address(m)
            except ValueError:
                log.warning("不是合法的代币地址，跳过：%s", safe_str(m))
                out[m] = None
            else:
                valid.append(m)
        for i in range(0, len(valid), MAX_MULTIPLE_ACCOUNTS):
            batch = valid[i : i + MAX_MULTIPLE_ACCOUNTS]
            addrs = [self.curve_address(m) for m in batch]
            slot, accounts = await self._rpc.get_multiple_accounts(
                addrs, commitment=self.params.commitment, essential=essential
            )
            ts = self._clock.now()
            for mint, addr, acc in zip(batch, addrs, accounts, strict=True):
                out[mint] = self._to_snapshot(mint, addr, acc, ts, slot)
        return out

    async def get_snapshot(self, mint: str, *, essential: bool = False) -> Snapshot | None:
        return (await self.get_snapshots([mint], essential=essential))[mint]

    def _to_snapshot(
        self, mint: str, addr: str, acc: AccountData | None, ts: float, slot: int | None
    ) -> Snapshot | None:
        if acc is None or acc.owner != self._pump.program_id:
            return None
        try:
            fields = self._idl.decode_account(acc.data, "BondingCurve").fields
        except IdlError as e:
            self.decode_errors += 1
            log.warning("联合曲线账户解码失败（%s）：%s", mint, safe_str(e))
            return None
        return curve_snapshot(
            mint, CurveState.from_account(fields), ts, slot=slot, curve_address=addr
        )

    async def fee_info(self, *, essential: bool = False) -> FeeInfo:
        """读 Global + FeeConfig（一次请求），得到手续费档位和建币槽位附加费；带缓存。"""
        now = self._clock.monotonic()
        if self._fee_info is not None and now - self._fee_info[1] < self.params.fee_info_ttl_s:
            return self._fee_info[0]
        slot, (global_acc, fee_acc) = await self._rpc.get_multiple_accounts(
            [self._pump.global_account, self._pump.fee_config],
            commitment=self.params.commitment,
            essential=essential,
        )
        if global_acc is None:
            raise RpcError(None, "读不到 pump Global 账户")
        g = self._idl.decode_account(global_acc.data, "Global").fields
        fc = None
        if fee_acc is not None:
            fc = self._fees_idl.decode_account(fee_acc.data, "FeeConfig").fields
        info = FeeInfo(
            schedule=FeeSchedule.from_accounts(fc, g),
            block0_tax_bps=int(g.get("block0_tax_bps", 0)),
            slot=slot,
            ts=self._clock.now(),
        )
        self._fee_info = (info, now)
        return info
