"""交易相关测试的公共工具：可控的假曲线 / 假 DexScreener，以及搭好的读价服务。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from memebot.chain.curve import CurveState
from memebot.checks.calls import LiveCallLog
from memebot.core.clock import Clock
from memebot.core.types import PriceQuality, Snapshot
from memebot.providers.solana_rpc import FeeInfo, curve_snapshot
from memebot.storage.snapshots import snapshot_to_record
from memebot.tracking.prices import PriceService, fallback_schedule

MINT = "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
MINT2 = "MintBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
START = 1_796_500_000.0

INITIAL = CurveState(
    virtual_token_reserves=1_073_000_000_000_000,
    virtual_quote_reserves=30_000_000_000,
    real_token_reserves=793_100_000_000_000,
    real_quote_reserves=0,
)


def curve_after(sol_in_lamports: int, base: CurveState = INITIAL) -> CurveState:
    """别人净买入（正）或卖出（负）一定 SOL 之后的曲线（忽略手续费，恒定乘积）。"""
    k = base.virtual_token_reserves * base.virtual_quote_reserves
    vq = base.virtual_quote_reserves + sol_in_lamports
    vt = k // vq
    dt = base.virtual_token_reserves - vt
    return replace(
        base,
        virtual_quote_reserves=vq,
        virtual_token_reserves=vt,
        real_quote_reserves=base.real_quote_reserves + sol_in_lamports,
        real_token_reserves=base.real_token_reserves - dt,
    )


class FakeCurve:
    """假的 SolanaRpcProvider：返回当前设置的曲线状态。"""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.states: dict[str, CurveState | None] = {}
        self.calls: list[tuple[list[str], bool]] = []
        self.fee_calls = 0
        self.fail: Exception | None = None

    async def get_snapshots(self, mints: list[str], *, essential: bool = False):
        self.calls.append((list(mints), essential))
        if self.fail is not None:
            raise self.fail
        now = self.clock.now()
        out: dict[str, Snapshot | None] = {}
        for m in mints:
            st = self.states.get(m)
            out[m] = (
                curve_snapshot(m, st, now, slot=None, curve_address="curve-" + m[:6])
                if st
                else None
            )
        return out

    async def fee_info(self, *, essential: bool = False) -> FeeInfo:
        self.fee_calls += 1
        return FeeInfo(fallback_schedule(95, 30), 0, None, self.clock.now())


class FakeMarket:
    """假的 DexScreener 读取器（MarketFetcher.fetch 的接口）。"""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.prices: dict[str, tuple[float, float | None]] = {}  # mint → (SOL 价, 美元流动性)
        self.calls = 0

    async def fetch(self, mint: str) -> dict[str, Any] | None:
        self.calls += 1
        p = self.prices.get(mint)
        if p is None:
            return None
        snap = Snapshot(
            mint=mint,
            ts=self.clock.now(),
            source="dexscreener",
            price_sol=p[0],
            price_usd=p[0] * 200.0,
            liquidity_usd=p[1],
            quality=PriceQuality.LOW,
        )
        return snapshot_to_record(snap)


def make_prices(clock: Clock, journal: Any = None) -> tuple[PriceService, FakeCurve, FakeMarket]:
    curve = FakeCurve(clock)
    market = FakeMarket(clock)
    prices = PriceService(
        LiveCallLog(clock, journal),
        clock,
        curve=curve,
        market=market,
        fallback_fees=fallback_schedule(95, 30),
    )
    return prices, curve, market
