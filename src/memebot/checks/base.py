"""筛选检查的公共部分：检查接口、每个币的检查上下文、共享的数据获取（带批量合并）。

检查接口（需求 §5.2）：`async run(token, ctx) -> CheckResult`，并声明
- `stage`：A（零 RPC）/ B（行情接口）/ C（链上 RPC）；
- `cost`：预计的外部请求次数（同阶段内按它从小到大排序，便宜的先跑）。

**时间**：每个币有自己的"逻辑时间" `ctx.now()`，从发现它的时刻开始；每取到一份外部数据，
就前进到"取到数据的时刻"；主动等待（例如等 DexScreener 收录）就前进到等待结束的时刻。
检查只能用 `ctx` 拿数据，拿到的数据都不晚于 `ctx.now()`（防未来数据），
而且这套时间在实时和重放里完全一致（见 checks/calls.py）。

**数据只取一次**：同一个币的多个检查共用一份数据（例如 4 个阶段 B 检查共用一次 DexScreener 查询，
链上检查共用一次账户查询），由 `ctx` 缓存；不同币的查询会被合并成批量请求（`Batcher`）。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol, runtime_checkable

from memebot.chain.pda import associated_token_address
from memebot.chain.pump import PumpConfig
from memebot.chain.spl_token import SplTokenError, parse_token_account
from memebot.checks.calls import Batcher, CallLog
from memebot.checks.settings import FilterSettings
from memebot.core.budget import BudgetLevel, DailyBudget
from memebot.core.clock import Clock
from memebot.core.registry import PluginParams
from memebot.core.types import CheckResult, CheckStatus, Snapshot, Stage, TokenEvent
from memebot.providers.dexscreener import MAX_ADDRESSES_PER_CALL, DexScreenerProvider
from memebot.providers.solana_rpc import MAX_MULTIPLE_ACCOUNTS, AccountData, SolanaRpcClient
from memebot.storage.snapshots import snapshot_from_record, snapshot_to_record
from memebot.storage.sqlite import SqliteRepository

# ---------------------------------------------------------------------------
# 检查接口
# ---------------------------------------------------------------------------


EXTERNAL_KINDS = frozenset({"dex", "rpc", "jupiter"})  # 计入"成本"的外部请求种类


@runtime_checkable
class Check(Protocol):
    name: str
    stage: Stage
    cost: int

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult: ...


class BaseCheck:
    """检查插件的基类：保存参数，提供生成结果的小工具。子类声明 stage / cost 并实现 run。"""

    stage: ClassVar[Stage] = Stage.A
    cost: ClassVar[int] = 0
    # 用到哪些外部数据：dex（DexScreener）/ rpc（链上）/ jupiter / db（本地数据库）。
    # 运行器据此只创建需要的数据提供者，并在缺少密钥时提前报错
    uses: ClassVar[frozenset[str]] = frozenset()
    plugin_name: ClassVar[str]

    class Params(PluginParams):
        pass

    def __init__(self, params: PluginParams, **deps: Any) -> None:
        self.params = params
        self.deps = deps

    @property
    def name(self) -> str:
        return self.plugin_name

    def tags_for(self, token: TokenEvent) -> set[str]:
        """零成本的标记（只看事件本身）。流水线对每个币、每个检查都会先调用一次，
        所以即使这个币被排在前面的检查拒绝了，标记也不会漏（例如 mayhem 单独统计）。"""
        return set()

    def result(self, status: CheckStatus, reason: str, /, **data: Any) -> CheckResult:
        return CheckResult(
            name=self.name, status=status, reason=reason, data=data, stage=self.stage
        )

    def ok(self, reason: str, /, **data: Any) -> CheckResult:
        return self.result(CheckStatus.PASS, reason, **data)

    def fail(self, reason: str, /, **data: Any) -> CheckResult:
        return self.result(CheckStatus.FAIL, reason, **data)

    def no_data(self, reason: str, /, **data: Any) -> CheckResult:
        return self.result(CheckStatus.NO_DATA, reason, **data)

    def error(self, reason: str, /, **data: Any) -> CheckResult:
        return self.result(CheckStatus.ERROR, reason, **data)


# ---------------------------------------------------------------------------
# 共享的数据获取（只在实时运行时真正访问网络）
# ---------------------------------------------------------------------------


def _account_record(acc: AccountData | None) -> dict[str, Any] | None:
    if acc is None:
        return None
    return {"owner": acc.owner, "lamports": acc.lamports, "data_hex": acc.data.hex()}


class MarketFetcher:
    """DexScreener 快照，多个币合并成一次请求（每次最多 30 个地址）。"""

    def __init__(
        self, provider: DexScreenerProvider | None, clock: Clock, *, window_s: float
    ) -> None:
        self._provider = provider
        self._batcher: Batcher[str, dict[str, Any]] = Batcher(
            self._fetch_many,
            max_size=MAX_ADDRESSES_PER_CALL,
            window_s=window_s,
            clock=clock,
            max_inflight=1,  # 一批在途时，后来的先攒着（见 Batcher 说明）
        )

    async def _fetch_many(self, mints: list[str]) -> dict[str, dict[str, Any] | None]:
        if self._provider is None:
            raise RuntimeError("没有配置 DexScreener 数据提供者")
        snaps = await self._provider.get_snapshots(mints)
        return {m: (snapshot_to_record(s) if s is not None else None) for m, s in snaps.items()}

    async def fetch(self, mint: str) -> dict[str, Any] | None:
        return await self._batcher.get(mint)

    async def aclose(self) -> None:
        await self._batcher.aclose()

    @property
    def batches(self) -> int:
        return self._batcher.batches


class ChainFetcher:
    """链上账户（getMultipleAccounts，多个币合并，每次最多 100 个地址）与最大持币账户。"""

    def __init__(self, rpc: SolanaRpcClient | None, clock: Clock, *, window_s: float) -> None:
        self._rpc = rpc
        self._batcher: Batcher[str, tuple[int | None, dict[str, Any] | None]] = Batcher(
            self._fetch_many,
            max_size=MAX_MULTIPLE_ACCOUNTS,
            window_s=window_s,
            clock=clock,
            max_inflight=1,  # getMultipleAccounts 按次计费：在途时攒着，下一批更大、更省
        )

    def _require(self) -> SolanaRpcClient:
        if self._rpc is None:
            raise RuntimeError("没有配置 Solana RPC（链上检查需要 QN_HTTP_URL）")
        return self._rpc

    async def _fetch_many(
        self, addresses: list[str]
    ) -> dict[str, tuple[int | None, dict[str, Any] | None]]:
        slot, accounts = await self._require().get_multiple_accounts(addresses)
        return {a: (slot, _account_record(acc)) for a, acc in zip(addresses, accounts, strict=True)}

    async def accounts(self, addresses: list[str]) -> dict[str, Any]:
        """返回 {"slot": 最大槽位, "accounts": {地址: 账户记录或 None}}。"""
        slot: int | None = None
        out: dict[str, Any] = {}
        # 同时排队，保证同一个币的地址进同一批
        results = await asyncio.gather(*(self._batcher.get(a) for a in addresses))
        for addr, got in zip(addresses, results, strict=True):
            s, rec = got if got is not None else (None, None)
            if s is not None:
                slot = s if slot is None else max(slot, s)
            out[addr] = rec
        return {"slot": slot, "accounts": out}

    async def largest(self, mint: str) -> dict[str, Any]:
        slot, items = await self._require().get_token_largest_accounts(mint)
        return {"slot": slot, "items": [[a, amount] for a, amount in items]}

    async def holders(self, addresses: list[str]) -> dict[str, Any]:
        """代币账户 → 持有人钱包与数量（只记录解析后的关键字段，原始数据较大）。"""
        raw = await self.accounts(addresses)
        out: dict[str, Any] = {}
        for addr, rec in raw["accounts"].items():
            if rec is None:
                out[addr] = None
                continue
            try:
                info = parse_token_account(addr, bytes.fromhex(rec["data_hex"]))
            except SplTokenError as exc:
                out[addr] = {"error": str(exc)}
                continue
            out[addr] = {
                "program": rec["owner"],
                "mint": info.mint,
                "owner": info.owner,
                "amount": info.amount,
                "state": int(info.state),
            }
        return {"slot": raw["slot"], "holders": out}

    async def aclose(self) -> None:
        await self._batcher.aclose()

    @property
    def batches(self) -> int:
        return self._batcher.batches


@dataclass
class CheckServices:
    """检查可以用到的外部服务。重放时 market / chain 里没有真实的数据提供者（也用不到）。"""

    calls: CallLog
    clock: Clock
    settings: FilterSettings
    pump: PumpConfig | None = None
    market: MarketFetcher | None = None
    chain: ChainFetcher | None = None
    repo: SqliteRepository | None = None
    budget: DailyBudget | None = None
    on_snapshot: Callable[[Snapshot], None] | None = None
    providers: dict[str, Any] = field(default_factory=dict)  # 其他数据提供者（例如 jupiter）


# ---------------------------------------------------------------------------
# 链上账户（解析后的视图）
# ---------------------------------------------------------------------------


def chain_addresses(token: TokenEvent, pump: PumpConfig) -> dict[str, str]:
    """一个币需要查的账户：mint、联合曲线、联合曲线的代币账户、创建者的代币账户。

    代币程序未知时（例如来自 DexScreener 的币），两个代币程序的 ATA 都查
    （多 2 个地址，仍是同一次请求）。
    """
    mint = token.mint
    curve = pump.bonding_curve_address(mint)
    program = token.raw.get("token_program") if isinstance(token.raw, Mapping) else None
    programs = [str(program)] if program else [pump.token_program, pump.token_2022_program]
    roles = {"mint": mint, "curve": curve}
    for prog in programs:
        roles[f"curve_ata:{prog}"] = associated_token_address(
            curve, mint, prog, pump.associated_token_program
        )
        if token.creator:
            roles[f"creator_ata:{prog}"] = associated_token_address(
                token.creator, mint, prog, pump.associated_token_program
            )
    return roles


def _account(rec: Mapping[str, Any] | None, address: str) -> AccountData | None:
    if rec is None:
        return None
    return AccountData(
        address=address,
        owner=str(rec["owner"]),
        lamports=int(rec["lamports"]),
        data=bytes.fromhex(str(rec["data_hex"])),
    )


@dataclass(frozen=True)
class ChainAccounts:
    slot: int | None
    mint: AccountData | None
    curve_address: str
    curve: AccountData | None
    token_program: str | None  # = mint 账户的所有者程序
    curve_ata: str | None
    curve_ata_account: AccountData | None
    creator_ata: str | None
    creator_ata_account: AccountData | None

    @classmethod
    def from_value(cls, roles: Mapping[str, str], value: Mapping[str, Any]) -> ChainAccounts:
        accs: Mapping[str, Any] = value.get("accounts") or {}
        mint = _account(accs.get(roles["mint"]), roles["mint"])
        program = mint.owner if mint is not None else None
        curve_ata = roles.get(f"curve_ata:{program}")
        creator_ata = roles.get(f"creator_ata:{program}")
        return cls(
            slot=value.get("slot"),
            mint=mint,
            curve_address=roles["curve"],
            curve=_account(accs.get(roles["curve"]), roles["curve"]),
            token_program=program,
            curve_ata=curve_ata,
            curve_ata_account=_account(accs.get(curve_ata), curve_ata) if curve_ata else None,
            creator_ata=creator_ata,
            creator_ata_account=(
                _account(accs.get(creator_ata), creator_ata) if creator_ata else None
            ),
        )


# ---------------------------------------------------------------------------
# 每个币的检查上下文
# ---------------------------------------------------------------------------


@dataclass
class MarketInfo:
    snapshot: Snapshot | None
    attempts: int
    waited_s: float


@dataclass
class CheckContext:
    """一个币在筛选过程中的上下文。检查只能通过它取数据。"""

    token: TokenEvent
    services: CheckServices
    t: float = 0.0
    tags: set[str] = field(default_factory=set)
    calls_by_kind: Counter[str] = field(default_factory=Counter)
    _memo: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.t:
            self.t = self.token.detected_ts

    # ---- 时间 ----

    def now(self) -> float:
        """这个币的逻辑时间（见模块说明）。"""
        return self.t

    def _advance(self, ts: float) -> None:
        self.t = max(self.t, ts)

    async def wait_until(self, t: float) -> None:
        """等到时刻 t（实时按真实时间等，重放按虚拟时间等），逻辑时间随之前进。"""
        if t > self.services.clock.now():
            await self.services.clock.sleep_until(t)
        self._advance(t)

    # ---- 取数据 ----

    @property
    def settings(self) -> FilterSettings:
        return self.services.settings

    async def _call(self, key: str, kind: str, fetch: Callable[[], Any]) -> Any:
        value, ts = await self.services.calls.call(key, fetch)
        self._advance(ts)
        self.calls_by_kind[kind] += 1
        return value

    async def _memo_call(self, key: str, kind: str, fetch: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = await self._call(key, kind, fetch)
        return self._memo[key]

    async def external(self, key: str, kind: str, fetch: Callable[[], Any]) -> Any:
        """通用的外部数据（同一个币同一个 key 只取一次）。key 里应包含 mint。"""
        return await self._memo_call(key, kind, fetch)

    async def creator_token_count(self) -> int | None:
        """本地数据库里，这个创建者在本币之前发过多少个币。没有创建者信息时为 None。"""
        creator = self.token.creator
        if not creator:
            return None
        repo = self.services.repo

        async def fetch() -> int:
            if repo is None:
                raise RuntimeError("没有数据库")
            return repo.count_tokens_by_creator(
                creator, before_ts=self.token.detected_ts, exclude_mint=self.token.mint
            )

        return int(await self._memo_call(f"db.creator_tokens:{self.token.mint}", "db", fetch))

    async def market(self) -> MarketInfo:
        """DexScreener 快照；查不到就每隔 market_retry_s 秒再查，最多等 market_max_wait_s 秒。"""
        if "market" in self._memo:
            info: MarketInfo = self._memo["market"]
            return info
        market = self.services.market
        mint = self.token.mint

        async def fetch() -> Any:
            if market is None:
                raise RuntimeError("没有配置 DexScreener 数据提供者")
            return await market.fetch(mint)

        start = self.now()
        attempts = 0
        snap: Snapshot | None = None
        while True:
            attempts += 1
            value = await self._call(f"dex:{mint}", "dex", fetch)
            snap = snapshot_from_record(value) if value else None
            if snap is not None:
                break
            next_t = self.now() + self.settings.market_retry_s
            if next_t - start > self.settings.market_max_wait_s:
                break
            await self.wait_until(next_t)
        if snap is not None and self.services.on_snapshot is not None:
            self.services.on_snapshot(snap)
        info = MarketInfo(snapshot=snap, attempts=attempts, waited_s=self.now() - start)
        self._memo["market"] = info
        return info

    async def budget_level(self) -> BudgetLevel:
        """当时的额度状态（进入链上检查前看一眼）。重放时取回当时记录的状态。"""
        budget = self.services.budget
        category = self.settings.budget_category

        async def fetch() -> str:
            if budget is None:
                raise RuntimeError("没有额度预算对象")
            return budget.level(category).name

        value = await self._memo_call(f"budget:{self.token.mint}", "budget", fetch)
        return BudgetLevel[str(value)]

    def _pump(self) -> PumpConfig:
        if self.services.pump is None:
            raise RuntimeError("缺少 chain.pump 配置")
        return self.services.pump

    async def chain_accounts(self) -> ChainAccounts:
        """mint、联合曲线、两个关键代币账户（一次批量查询）。"""
        roles = chain_addresses(self.token, self._pump())
        chain = self.services.chain

        async def fetch() -> Any:
            if chain is None:
                raise RuntimeError("没有配置 Solana RPC")
            return await chain.accounts(list(dict.fromkeys(roles.values())))

        value = await self._memo_call(f"chain.accounts:{self.token.mint}", "rpc", fetch)
        return ChainAccounts.from_value(roles, value)

    async def largest_accounts(self) -> tuple[int | None, list[tuple[str, int]]]:
        """余额最多的（最多 20 个）代币账户：(槽位, [(代币账户, 数量)])。"""
        chain = self.services.chain
        mint = self.token.mint

        async def fetch() -> Any:
            if chain is None:
                raise RuntimeError("没有配置 Solana RPC")
            return await chain.largest(mint)

        value = await self._memo_call(f"chain.largest:{mint}", "rpc", fetch)
        return value.get("slot"), [(str(a), int(n)) for a, n in value.get("items") or []]

    async def holders(self, addresses: list[str]) -> dict[str, Mapping[str, Any] | None]:
        """代币账户 → {owner, amount, ...}（一次批量查询）。"""
        chain = self.services.chain
        wanted = list(dict.fromkeys(addresses))

        async def fetch() -> Any:
            if chain is None:
                raise RuntimeError("没有配置 Solana RPC")
            return await chain.holders(wanted)

        value = await self._memo_call(f"chain.holders:{self.token.mint}", "rpc", fetch)
        return dict(value.get("holders") or {})
