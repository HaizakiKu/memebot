"""价格读取服务（阶段 3）：模拟成交、持仓监控、结果跟踪都从这里取价格。

设计要点（详见 docs/DESIGN.md 第 9 节）：

1. **省额度：按"截止时刻"合并批量读**。每次读价都带一个"计划时刻 + 允许误差"。
   到了最早的截止时刻，就把当时攒着的所有读价（不同币、不同用途）合成一次
   `getMultipleAccounts`（最多 100 个曲线账户，只算 1 次请求）。
2. **两种价格**：
   - 精确价：直接读联合曲线账户（花 `http_track` 额度）；
   - 低精度价：DexScreener（免费）。曲线已毕业、额度不够、读不到时用它兜底，并标"低精度"。
3. **可复现**：每次读价都经过 CallLog，用一个**唯一的 key**（例如某个订单的成交价、
   某个持仓某一刻的监控价）记进事件日志；重放时按 key 原样取回，不联网。
   key 唯一，所以不管实时运行时哪些读价被合并在同一批里，重放结果都一样。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Generic, TypeVar

from memebot.chain.curve import FeeSchedule, FeeTier
from memebot.checks.calls import CallFailed, CallLog
from memebot.core.clock import Clock
from memebot.core.logging import get_logger, safe_str
from memebot.core.types import PricePoint, PriceQuality, Snapshot
from memebot.providers.solana_rpc import MAX_MULTIPLE_ACCOUNTS, BudgetExceeded
from memebot.storage.snapshots import snapshot_from_record, snapshot_to_record

log = get_logger(__name__)

K = TypeVar("K")
V = TypeVar("V")
LAMPORTS = 1_000_000_000


class DeadlineBatcher(Generic[K, V]):
    """每个查询有自己的"最晚发出时刻"。到了最早的截止时刻，把攒着的全部一起发。

    - 凑满 `max_size` 立即发；
    - 同时最多 `max_inflight` 批在途（含在限流器里排队）；在途时新来的先攒着，回来后再发；
    - 批量函数收到 (keys, essential)：这一批里只要有一个"必要"查询，整批按必要请求记账。
    """

    def __init__(
        self,
        fetch_many: Callable[[list[K], bool], Awaitable[Mapping[K, V | None]]],
        *,
        max_size: int,
        clock: Clock,
        max_inflight: int = 1,
    ) -> None:
        if max_size < 1 or max_inflight < 1:
            raise ValueError("max_size、max_inflight 至少为 1")
        self._fetch_many = fetch_many
        self._max_size = max_size
        self._max_inflight = max_inflight
        self._clock = clock
        self._pending: list[tuple[K, float, bool, asyncio.Future[V | None]]] = []
        self._timer: asyncio.Task[None] | None = None
        self._timer_at: float | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._inflight = 0
        self.batches = 0
        self.keys = 0

    async def get(self, key: K, deadline: float, *, essential: bool = False) -> V | None:
        fut: asyncio.Future[V | None] = asyncio.get_running_loop().create_future()
        self._pending.append((key, deadline, essential, fut))
        self._schedule()
        return await fut

    def _schedule(self) -> None:
        if not self._pending or self._inflight >= self._max_inflight:
            return  # 在途的一批回来后会再调度
        earliest = min(d for _, d, _, _ in self._pending)
        if len(self._pending) >= self._max_size or earliest <= self._clock.now():
            self._flush()
            return
        if self._timer is not None and self._timer_at is not None and self._timer_at <= earliest:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer_at = earliest
        self._timer = asyncio.create_task(self._fire_at(earliest))

    async def _fire_at(self, t: float) -> None:
        await self._clock.sleep_until(t)
        self._timer = None
        self._timer_at = None
        self._flush()

    def _flush(self) -> None:
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
            self._timer = None
            self._timer_at = None
        while self._pending and self._inflight < self._max_inflight:
            batch, self._pending = (
                self._pending[: self._max_size],
                self._pending[self._max_size :],
            )
            self._inflight += 1
            task = asyncio.create_task(self._run(batch))
            self._tasks.add(task)
            task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._inflight -= 1
        self._schedule()

    async def _run(self, batch: list[tuple[K, float, bool, asyncio.Future[V | None]]]) -> None:
        keys = list(dict.fromkeys(k for k, _, _, _ in batch))
        essential = any(e for _, _, e, _ in batch)
        self.batches += 1
        self.keys += len(keys)
        try:
            result = await self._fetch_many(keys, essential)
        except Exception as exc:
            for *_, fut in batch:
                if not fut.done():
                    fut.set_exception(exc)
            return
        except asyncio.CancelledError:
            for *_, fut in batch:
                fut.cancel()
            raise
        for key, _, _, fut in batch:
            if not fut.done():
                fut.set_result(result.get(key))

    async def aclose(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        for *_, fut in self._pending:
            fut.cancel()
        self._pending.clear()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


# ---------------------------------------------------------------------------
# 一次读价的结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PriceRead:
    """一次读价的结果：曲线快照（精确）和/或 DexScreener 快照（低精度），以及说明。"""

    mint: str
    curve: Snapshot | None = None
    dex: Snapshot | None = None
    note: str = ""

    @property
    def migrated(self) -> bool:
        return self.curve is not None and bool(self.curve.extra.get("complete"))

    @property
    def curve_tradable(self) -> bool:
        """曲线快照可用于精确成交计算（SOL 报价、未毕业）。"""
        return self.curve is not None and self.curve.price_sol is not None and not self.migrated

    def point(self) -> PricePoint | None:
        """给策略看的价格点：曲线可交易就用曲线（精确），否则用 DexScreener（低精度）。"""
        if self.curve_tradable:
            assert self.curve is not None
            liq = self.curve.extra.get("real_quote_reserves")
            return PricePoint(
                mint=self.mint,
                ts=self.curve.ts,
                source=self.curve.source,
                price_sol=self.curve.price_sol,
                quality=PriceQuality.HIGH,
                liquidity_sol=int(liq) / LAMPORTS if liq is not None else None,
            )
        if self.dex is not None and self.dex.price_sol is not None:
            return PricePoint(
                mint=self.mint,
                ts=self.dex.ts,
                source=self.dex.source,
                price_sol=self.dex.price_sol,
                quality=PriceQuality.LOW,
                liquidity_usd=self.dex.liquidity_usd,
                migrated=self.migrated,
            )
        return None

    def to_value(self) -> dict[str, Any]:
        return {
            "curve": snapshot_to_record(self.curve) if self.curve else None,
            "dex": snapshot_to_record(self.dex) if self.dex else None,
            "note": self.note,
        }

    @classmethod
    def from_value(cls, mint: str, value: Mapping[str, Any] | None) -> PriceRead:
        value = value or {}
        curve = value.get("curve")
        dex = value.get("dex")
        return cls(
            mint=mint,
            curve=snapshot_from_record(curve) if curve else None,
            dex=snapshot_from_record(dex) if dex else None,
            note=str(value.get("note") or ""),
        )


@dataclass(frozen=True)
class Fees:
    """模拟成交用的手续费规则。"""

    schedule: FeeSchedule
    block0_tax_bps: int
    source: str  # "chain"（链上实时读取）/ "fallback"（读不到时用配置的备用值）


def _fees_to_value(schedule: FeeSchedule, block0: int) -> dict[str, Any]:
    return {
        "tiers": [asdict(t) for t in schedule.tiers],
        "fallback_protocol_bps": schedule.fallback_protocol_bps,
        "fallback_creator_bps": schedule.fallback_creator_bps,
        "creator_fee_configurable": schedule.creator_fee_configurable,
        "block0_tax_bps": block0,
    }


def _fees_from_value(v: Mapping[str, Any]) -> tuple[FeeSchedule, int]:
    return (
        FeeSchedule(
            tiers=tuple(FeeTier(**t) for t in v.get("tiers") or ()),
            fallback_protocol_bps=int(v["fallback_protocol_bps"]),
            fallback_creator_bps=int(v["fallback_creator_bps"]),
            creator_fee_configurable=bool(v.get("creator_fee_configurable")),
        ),
        int(v.get("block0_tax_bps", 0)),
    )


class PriceService:
    """读价服务。实时时真的去读；重放时由 CallLog 按 key 取回录制的结果。

    依赖（实时才需要）：
    - curve：价格跟踪专用的 SolanaRpcProvider（额度记在 http_track）
    - market：DexScreener 批量读取器（与筛选共用，免费）
    """

    def __init__(
        self,
        calls: CallLog,
        clock: Clock,
        *,
        curve: Any = None,
        market: Any = None,
        on_snapshot: Callable[[Snapshot], None] | None = None,
        fallback_fees: FeeSchedule,
        fee_ttl_s: float = 3600.0,
    ) -> None:
        self._calls = calls
        self._clock = clock
        self._curve = curve
        self._market = market
        self._on_snapshot = on_snapshot
        self._fallback_fees = fallback_fees
        self._fee_ttl_s = fee_ttl_s
        self._fee_tasks: dict[int, asyncio.Task[Fees]] = {}
        self._batcher: DeadlineBatcher[str, Snapshot] = DeadlineBatcher(
            self._fetch_curves, max_size=MAX_MULTIPLE_ACCOUNTS, clock=clock
        )
        self.reads = 0
        self.fallbacks = 0

    async def aclose(self) -> None:
        await self._batcher.aclose()
        for t in self._fee_tasks.values():
            t.cancel()

    @property
    def batches(self) -> int:
        return self._batcher.batches

    # ---- 实时取数据 ----

    async def _fetch_curves(
        self, mints: list[str], essential: bool
    ) -> Mapping[str, Snapshot | None]:
        return await self._curve.get_snapshots(mints, essential=essential)

    async def _fetch_dex(self, mint: str) -> Snapshot | None:
        if self._market is None:
            return None
        rec = await self._market.fetch(mint)
        return snapshot_from_record(rec) if rec else None

    async def _live_curve(self, mint: str, deadline: float, essential: bool) -> dict[str, Any]:
        note = ""
        curve: Snapshot | None = None
        if self._curve is None:
            note = "没有配置链上读取"
        else:
            try:
                curve = await self._batcher.get(mint, deadline, essential=essential)
                if curve is None:
                    note = "读不到联合曲线账户"
            except BudgetExceeded as exc:
                note = f"跟踪额度不足：{safe_str(exc)}"
            except Exception as exc:
                note = f"读曲线失败：{type(exc).__name__}: {safe_str(exc)}"
        read = PriceRead(mint, curve=curve, note=note)
        if not read.curve_tradable:
            # 毕业了、读不到或额度不够 → DexScreener 兜底（低精度）
            self.fallbacks += 1
            try:
                read = PriceRead(mint, curve=curve, dex=await self._fetch_dex(mint), note=note)
            except Exception as exc:
                read = PriceRead(
                    mint, curve=curve, note=f"{note}；DexScreener 也失败：{type(exc).__name__}"
                )
        return read.to_value()

    # ---- 对外接口 ----

    async def _call(self, key: str, mint: str, fetch: Callable[[], Awaitable[Any]]) -> PriceRead:
        self.reads += 1
        try:
            value, _ = await self._calls.call(key, fetch)
        except CallFailed as exc:
            return PriceRead(mint, note=f"读价失败：{exc}")
        read = PriceRead.from_value(mint, value)
        if self._on_snapshot is not None:
            for snap in (read.curve, read.dex):
                if snap is not None:
                    self._on_snapshot(snap)
        return read

    async def curve(
        self, key: str, mint: str, *, due: float, tolerance_s: float, essential: bool
    ) -> PriceRead:
        """在 [due, due + tolerance_s] 内读一次曲线（与其他读价合并）。

        读不到、已毕业或额度不够时用 DexScreener 兜底（低精度）。
        """

        async def fetch() -> dict[str, Any]:
            if due > self._clock.now():
                await self._clock.sleep_until(due)
            return await self._live_curve(mint, due + tolerance_s, essential)

        return await self._call(key, mint, fetch)

    async def dex(self, key: str, mint: str) -> PriceRead:
        """读一次 DexScreener（免费、低精度；与其他查询合并成一次请求）。"""

        async def fetch() -> dict[str, Any]:
            return PriceRead(mint, dex=await self._fetch_dex(mint)).to_value()

        return await self._call(key, mint, fetch)

    async def fees(self, ts: float) -> Fees:
        """当前手续费规则：每 fee_ttl_s 秒读一次链上 Global + FeeConfig（一次请求，记录可重放）。"""
        bucket = int(ts // self._fee_ttl_s)
        task = self._fee_tasks.get(bucket)
        if task is None:
            task = self._fee_tasks[bucket] = asyncio.ensure_future(self._load_fees(bucket))
        return await asyncio.shield(task)

    async def _load_fees(self, bucket: int) -> Fees:
        async def fetch() -> dict[str, Any]:
            if self._curve is None:
                raise RuntimeError("没有配置链上读取")
            info = await self._curve.fee_info(essential=True)
            return _fees_to_value(info.schedule, info.block0_tax_bps)

        try:
            value, _ = await self._calls.call(f"fees:{bucket}", fetch)
        except CallFailed as exc:  # 失败也被记录，重放时同样走备用费率
            log.warning("读手续费规则失败，用配置的备用费率：%s", exc)
            return Fees(self._fallback_fees, 0, "fallback")
        schedule, block0 = _fees_from_value(value)
        return Fees(schedule, block0, "chain")


def fallback_schedule(protocol_bps: int, creator_bps: int) -> FeeSchedule:
    """读不到链上费率时用的备用规则（默认值是录制时链上的实际值：95 + 30 bps）。"""
    return FeeSchedule(
        tiers=(FeeTier(0, protocol_bps, creator_bps),),
        fallback_protocol_bps=protocol_bps,
        fallback_creator_bps=creator_bps,
    )
