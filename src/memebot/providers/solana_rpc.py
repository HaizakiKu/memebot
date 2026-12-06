"""Solana JSON-RPC 只读客户端（HTTP）。

只实现只读方法（需求 §安全约束）：getSignaturesForAddress、getTransaction、
getMultipleAccounts、getAccountInfo。没有、也不会有任何发送交易的方法。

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
from typing import Any

import httpx

from memebot.core.budget import DailyBudget
from memebot.core.logging import get_logger, safe_str
from memebot.core.ratelimit import RateLimited, RateLimiter, TransientError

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
