"""阶段 3：成交模型、定价、风控、模拟券商、退出规则、策略、持仓监控、结果跟踪。

全部用假数据，在虚拟时间里运行（不联网、不真的等待）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from memebot.chain.curve import tokens_for_net_quote
from memebot.core import registry
from memebot.core.types import (
    ApprovedOrder,
    Decision,
    DecisionLayer,
    DecisionOutcome,
    FillStatus,
    OrderIntent,
    Position,
    PositionStatus,
    PricePoint,
    PriceQuality,
    Rejection,
    RiskState,
    Side,
    TokenEvent,
    issue_approval_key,
    sol_to_lamports,
)
from memebot.core.virtual_time import VirtualClock, run_virtual
from memebot.execution.fill_models import ConstantBps, LiquidityImpact
from memebot.execution.live_stub import LiveBroker
from memebot.execution.paper import PaperBroker, PaperSettings
from memebot.execution.pricing import PricingError, price_buy, price_sell
from memebot.risk.manager import RiskManager
from memebot.strategy.exits import LiquidityDrop, StopLoss, TakeProfit, TimeStop, TrailingStop
from memebot.strategy.simple import SimpleEntryExit
from memebot.tracking.monitor import MonitorSettings, PositionMonitor
from memebot.tracking.outcomes import OutcomeSettings, OutcomeTracker
from memebot.tracking.prices import DeadlineBatcher, Fees, PriceRead, fallback_schedule
from tests.trading_helpers import INITIAL, MINT, MINT2, START, curve_after, make_prices

FEES = Fees(fallback_schedule(95, 30), 0, "fallback")


def _rules(*specs: tuple[str, dict[str, Any]]) -> list[Any]:
    registry.discover("memebot.risk")
    return [registry.create("risk_rule", n, p) for n, p in specs]


def _buy(account: str = "actual", mint: str = MINT, ts: float = START, sol: float = 0.1):
    return OrderIntent(
        mint=mint,
        side=Side.BUY,
        reason="test",
        created_ts=ts,
        account=account,
        buy_lamports=sol_to_lamports(sol),
    )


def _sell(account: str = "actual", mint: str = MINT, ts: float = START + 60):
    return OrderIntent(
        mint=mint, side=Side.SELL, reason="退出", created_ts=ts, account=account, sell_fraction=1.0
    )


def _state(**kw: Any) -> RiskState:
    base: dict[str, Any] = dict(
        account="actual",
        now=START,
        balance_lamports=sol_to_lamports(10),
        open_mints=frozenset(),
        realized_today_lamports=0,
    )
    base.update(kw)
    return RiskState(**base)


def _approve(intent: OrderIntent) -> ApprovedOrder:
    out = RiskManager([]).approve(intent, _state(account=intent.account, now=intent.created_ts))
    assert isinstance(out, ApprovedOrder)
    return out


# ---------------------------------------------------------------------------
# 成交模型 / 定价
# ---------------------------------------------------------------------------


def test_fill_models() -> None:
    assert (
        ConstantBps(ConstantBps.Params(bps=40)).extra_slippage_bps(
            Side.BUY, 1, None, exact_curve=False
        )
        == 40
    )
    m = LiquidityImpact(LiquidityImpact.Params())
    assert m.extra_slippage_bps(Side.BUY, 1, 10, exact_curve=True) == 50
    assert m.extra_slippage_bps(Side.BUY, 1, 100, exact_curve=False) == pytest.approx(250)
    assert m.extra_slippage_bps(Side.BUY, 1, None, exact_curve=False) == 1050
    assert m.extra_slippage_bps(Side.BUY, 100, 1, exact_curve=False) == 5000


def _curve_read(state=INITIAL, ts: float = START) -> PriceRead:
    from memebot.providers.solana_rpc import curve_snapshot

    return PriceRead(MINT, curve=curve_snapshot(MINT, state, ts, slot=None, curve_address="c"))


def test_curve_buy_matches_chain_formula_and_fees() -> None:
    read = _curve_read()
    q_budget = sol_to_lamports(0.1)
    ex = price_buy(read, q_budget, FEES, extra_bps=0, post_migration_fee_bps=125)
    # 下单金额全部进入曲线，手续费另付（创建者是默认地址时不收创作者费）
    assert ex.sol_lamports == q_budget
    assert ex.trade_fee_lamports == q_budget * 95 // 10_000
    assert ex.token_amount == tokens_for_net_quote(INITIAL, ex.sol_lamports)
    assert ex.exact_curve and ex.quality is PriceQuality.HIGH
    assert ex.slippage_bps > 0  # 曲线本身的冲击
    worse = price_buy(read, q_budget, FEES, extra_bps=100, post_migration_fee_bps=125)
    assert worse.token_amount < ex.token_amount
    sell = price_sell(read, ex.token_amount, FEES, extra_bps=0, post_migration_fee_bps=125)
    assert sell.sol_lamports < q_budget


def test_dex_pricing_and_missing_price() -> None:
    from memebot.core.types import Snapshot

    dex = Snapshot(mint=MINT, ts=START, source="dexscreener", price_sol=1e-7, liquidity_usd=1e5)
    ex = price_buy(
        PriceRead(MINT, dex=dex),
        sol_to_lamports(1),
        FEES,
        extra_bps=100,
        post_migration_fee_bps=125,
    )
    assert ex.quality is PriceQuality.LOW and not ex.exact_curve
    assert ex.price_sol == pytest.approx(1e-7 * 1.01)
    with pytest.raises(PricingError):
        price_buy(PriceRead(MINT), 1000, FEES, extra_bps=0, post_migration_fee_bps=125)


# ---------------------------------------------------------------------------
# 风控
# ---------------------------------------------------------------------------


def test_only_risk_manager_can_approve() -> None:
    with pytest.raises(PermissionError):
        issue_approval_key()
    with pytest.raises(PermissionError):
        ApprovedOrder(_buy(), START, "d", _key=object())


def test_builtin_checks_kill_switch_duplicate_balance() -> None:
    decisions: list[Decision] = []
    rm = RiskManager([], estimate_buy_cost=lambda x: x * 2, on_decision=decisions.append)
    r = rm.approve(_buy(), _state(kill_switch=True))
    assert isinstance(r, Rejection) and r.rule == "kill_switch"
    # 急停时卖出照常
    assert isinstance(rm.approve(_sell(), _state(kill_switch=True)), ApprovedOrder)
    r = rm.approve(_buy(), _state(open_mints=frozenset({MINT})))
    assert isinstance(r, Rejection) and r.rule == "duplicate_position"
    r = rm.approve(_buy(sol=1), _state(balance_lamports=sol_to_lamports(1.5)))
    assert isinstance(r, Rejection) and r.rule == "insufficient_balance"
    assert all(d.layer is DecisionLayer.RISK for d in decisions)
    assert [d.outcome for d in decisions] == [
        DecisionOutcome.REJECT,
        DecisionOutcome.ACCEPT,
        DecisionOutcome.REJECT,
        DecisionOutcome.REJECT,
    ]
    with pytest.raises(ValueError):
        rm.approve(_buy(account="x"), _state())


def test_plugin_rules() -> None:
    rules = _rules(
        ("max_order_size", {"max_sol": 0.1}),
        ("max_open_positions", {"max_positions": 1}),
        ("cooldown", {"seconds": 600}),
        ("daily_max_loss", {"max_sol": 0.5}),
        ("blacklist", {"mints": [MINT2]}),
        ("trading_switch", {"enabled": True}),
    )
    rm = RiskManager(rules)

    def rule_of(intent: OrderIntent, **kw: Any) -> str | None:
        out = rm.approve(intent, _state(**kw))
        return out.rule if isinstance(out, Rejection) else None

    assert rule_of(_buy()) is None
    assert rule_of(_buy(sol=0.2)) == "max_order_size"
    assert rule_of(_buy(), open_mints=frozenset({MINT2})) == "max_open_positions"
    assert rule_of(_buy(), last_buy_ts={MINT: START - 100}) == "cooldown"
    assert rule_of(_buy(), last_buy_ts={MINT: START - 700}) is None
    assert rule_of(_buy(), realized_today_lamports=-sol_to_lamports(0.5)) == "daily_max_loss"
    assert rule_of(_buy(mint=MINT2)) == "blacklist"
    # 卖出不受开仓类规则限制
    assert rule_of(_sell(), realized_today_lamports=-sol_to_lamports(5)) is None
    off = RiskManager(_rules(("trading_switch", {"enabled": False})))
    assert isinstance(off.approve(_buy(), _state()), Rejection)
    with pytest.raises(ValueError):
        RiskManager(_rules(("blacklist", {}), ("blacklist", {})))


# ---------------------------------------------------------------------------
# 模拟券商
# ---------------------------------------------------------------------------


def _broker(clock: VirtualClock, **settings: Any):
    prices, curve, market = make_prices(clock)
    fills: list[Any] = []
    positions: list[Position] = []
    s = PaperSettings(**{"failure_rate": 0.0, "frontrun_rate": 0.0, **settings})
    broker = PaperBroker(
        s,
        prices,
        ConstantBps(ConstantBps.Params(bps=0)),
        clock,
        accounts={"actual": s.exec_latency_s},
        on_fill=fills.append,
        on_position=positions.append,
    )
    return broker, prices, curve, market, fills, positions


def test_broker_round_trip_accounting() -> None:
    clock = VirtualClock()

    async def main() -> None:
        broker, prices, curve, _, fills, _ = _broker(clock)
        curve.states[MINT] = INITIAL
        start_bal = broker.balance("actual")
        with pytest.raises(TypeError):
            await broker.submit(_buy())  # type: ignore[arg-type]
        task = asyncio.ensure_future(broker.submit(_approve(_buy(ts=START))))
        await asyncio.sleep(0)
        # 在途的买单：风控看到的是"已持有"且资金被预占
        st = broker.risk_state("actual", START, kill_switch=False)
        assert MINT in st.open_mints and st.balance_lamports < start_bal
        fill = await task
        assert fill.status is FillStatus.FILLED
        assert fill.fill_ts == pytest.approx(START + 2.0)  # 执行延迟 2 秒
        assert fill.rent_lamports == 2_074_080
        pos = broker.positions("actual")[0]
        assert pos.cost_lamports == start_bal - broker.balance("actual")
        # 价格涨了再卖
        curve.states[MINT] = curve_after(sol_to_lamports(20))
        sell = await broker.submit(_approve(_sell(ts=START + 60)))
        assert sell.status is FillStatus.FILLED and sell.fill_ts == pytest.approx(START + 62)
        assert not broker.positions("actual")
        closed = broker.book("actual").closed[0]
        assert closed.status is PositionStatus.CLOSED
        pnl = broker.balance("actual") - start_bal
        assert closed.realized_pnl_lamports == pnl
        assert pnl > 0
        assert len(fills) == 2
        await prices.aclose()

    run_virtual(main(), start=START)


def test_broker_failures_cost_fees_and_are_deterministic() -> None:
    clock = VirtualClock()

    async def main() -> None:
        broker, prices, curve, _, _, _ = _broker(clock, failure_rate=1.0)
        curve.states[MINT] = INITIAL
        bal = broker.balance("actual")
        fill = await broker.submit(_approve(_buy()))
        assert fill.status is FillStatus.FAILED
        assert bal - broker.balance("actual") == 5000 + 1_000_000
        assert broker.book("actual").realized_by_day  # 失败的费用记为当天亏损
        assert not broker.positions()
        await prices.aclose()

    run_virtual(main(), start=START)

    # 同一个订单、同一个种子 → 同样的抽样结果
    def outcome(seed: int) -> list[str]:
        clock2 = VirtualClock()

        async def go() -> list[str]:
            broker, prices, curve, _, _, _ = _broker(clock2, failure_rate=0.5, seed=seed)
            curve.states[MINT] = INITIAL
            curve.states[MINT2] = INITIAL
            out = [str((await broker.submit(_approve(_buy(mint=m)))).status) for m in (MINT, MINT2)]
            await prices.aclose()
            return out

        return run_virtual(go(), start=START)

    assert outcome(7) == outcome(7)


def test_broker_no_price_is_a_failed_fill() -> None:
    clock = VirtualClock()

    async def main() -> None:
        broker, prices, _curve, _, _, _ = _broker(clock)
        fill = await broker.submit(_approve(_buy()))  # 曲线和 DexScreener 都没有
        assert fill.status is FillStatus.FAILED
        assert fill.failure_reason
        await prices.aclose()

    run_virtual(main(), start=START)


def test_live_broker_is_only_a_skeleton() -> None:
    with pytest.raises(NotImplementedError):
        LiveBroker()


# ---------------------------------------------------------------------------
# 退出规则 / 策略
# ---------------------------------------------------------------------------


def _pos(**kw: Any) -> Position:
    base: dict[str, Any] = dict(
        position_id="p",
        account="actual",
        mint=MINT,
        status=PositionStatus.OPEN,
        opened_ts=START,
        token_amount=1000,
        cost_lamports=1,
        entry_price_sol=1.0,
        peak_price_sol=1.0,
        entry_liquidity_sol=10.0,
    )
    base.update(kw)
    return Position(**base)


def _pt(price: float | None, ts: float = START + 10, liq: float | None = 10.0) -> PricePoint:
    return PricePoint(MINT, ts, "x", price, PriceQuality.HIGH, liquidity_sol=liq)


def test_exit_rules() -> None:
    now = START + 10
    sl = StopLoss(StopLoss.Params(pct=30))
    assert sl.check(_pos(), _pt(0.69), now) and not sl.check(_pos(), _pt(0.8), now)
    tp = TakeProfit(TakeProfit.Params(pct=100))
    assert tp.check(_pos(), _pt(2.0), now) and not tp.check(_pos(), _pt(1.9), now)
    tr = TrailingStop(TrailingStop.Params(pct=25, activate_pct=30))
    assert not tr.check(_pos(peak_price_sol=1.2), _pt(0.8), now)  # 未启用
    assert tr.check(_pos(peak_price_sol=2.0), _pt(1.5), now)
    assert not tr.check(_pos(peak_price_sol=2.0), _pt(1.6), now)
    ts = TimeStop(TimeStop.Params(max_hold_s=60))
    assert ts.check(_pos(), None, START + 60) and not ts.check(_pos(), None, START + 59)
    ld = LiquidityDrop(LiquidityDrop.Params(drop_pct=50))
    assert ld.check(_pos(), _pt(1.0, liq=5.0), now) and not ld.check(_pos(), _pt(1.0, liq=6), now)
    assert not ld.check(_pos(), _pt(1.0, liq=None), now)
    assert not sl.check(_pos(), None, now)


def _decision(outcome: DecisionOutcome, tags: list[str] | None = None) -> Decision:
    return Decision(
        mint=MINT,
        layer=DecisionLayer.FILTER,
        outcome=outcome,
        reason="",
        ts=START,
        details={"tags": tags or []},
    )


def test_simple_strategy() -> None:
    strat = SimpleEntryExit(
        SimpleEntryExit.Params(size_sol=0.05), exits=[StopLoss(StopLoss.Params(pct=30))]
    )
    tok = TokenEvent(mint=MINT, source="t", detected_ts=START)
    intent = strat.on_token(
        tok, _decision(DecisionOutcome.ACCEPT), account="actual", created_ts=START + 1
    )
    assert intent is not None and intent.buy_lamports == sol_to_lamports(0.05)
    assert intent.created_ts == START + 1
    assert strat.on_token(tok, _decision(DecisionOutcome.REJECT), account="a", created_ts=0) is None
    mayhem = _decision(DecisionOutcome.ACCEPT, ["mayhem"])
    assert strat.on_token(tok, mayhem, account="a", created_ts=0) is None
    sell = strat.on_position(_pos(), _pt(0.5), START + 10)
    assert sell is not None and sell.side is Side.SELL and sell.sell_fraction == 1.0
    assert strat.on_position(_pos(), _pt(0.9), START + 10) is None
    with pytest.raises(ValueError, match="偷看未来"):
        strat.on_position(_pos(), _pt(0.5, ts=START + 11), START + 10)


# ---------------------------------------------------------------------------
# 读价合并 / 持仓监控 / 结果跟踪
# ---------------------------------------------------------------------------


def test_deadline_batcher_merges_until_earliest_deadline() -> None:
    clock = VirtualClock()
    batches: list[tuple[list[str], bool, float]] = []

    async def fetch(keys: list[str], essential: bool) -> dict[str, str]:
        batches.append((sorted(keys), essential, clock.now()))
        return {k: k.upper() for k in keys}

    async def main() -> None:
        b: DeadlineBatcher[str, str] = DeadlineBatcher(fetch, max_size=3, clock=clock)
        r = await asyncio.gather(
            b.get("a", START + 10),
            b.get("b", START + 5, essential=True),
            b.get("c", START + 30),
        )
        assert r == ["A", "B", "C"]
        # 凑满 3 个立即发
        assert batches[0] == (["a", "b", "c"], True, START)
        r2 = await asyncio.gather(b.get("d", START + 10), b.get("e", START + 20))
        assert r2 == ["D", "E"]
        assert batches[1] == (["d", "e"], False, START + 10)
        await b.aclose()

    run_virtual(main(), start=START)


def test_monitor_grid_and_rpc_backstop() -> None:
    clock = VirtualClock()
    seen: list[tuple[float, str]] = []

    async def main() -> None:
        prices, curve, market = make_prices(clock)
        curve.states[MINT] = INITIAL
        market.prices[MINT] = (3e-8, 5000.0)
        holding = {"open": True}

        def on_point(mint: str, point: PricePoint | None, read: PriceRead, now: float) -> None:
            assert point is not None and point.ts <= now
            seen.append((now, point.source))
            if now >= START + 240:
                holding["open"] = False

        mon = PositionMonitor(
            prices,
            clock,
            MonitorSettings(rpc_tolerance_s=0),  # 0：到点立即读（默认 5 秒内合并）
            has_open=lambda m: holding["open"],
            on_point=on_point,
        )
        mon.watch(MINT)
        mon.watch(MINT)  # 重复调用不会开第二个循环
        await asyncio.sleep(300)
        assert not mon.watching()
        sources = [s for _, s in seen]
        assert sources[0] == "bonding_curve"
        # 网格点 5、10、…、240 秒；第 5、125 秒读曲线，其余读 DexScreener
        assert [t - START for t, _ in seen] == [5.0 * i for i in range(1, 49)]
        assert [t - START for t, s in seen if s == "bonding_curve"] == [5.0, 125.0]
        assert all(essential is False for _, essential in curve.calls)
        await prices.aclose()

    run_virtual(main(), start=START)


def test_outcome_tracker_rows() -> None:
    clock = VirtualClock()
    rows: list[dict[str, Any]] = []

    async def main() -> None:
        prices, curve, _market = make_prices(clock)
        curve.states[MINT] = INITIAL
        tracker = OutcomeTracker(
            prices,
            clock,
            OutcomeSettings(),
            paper=PaperSettings(),
            fill_model=ConstantBps(ConstantBps.Params(bps=0)),
            on_outcome=rows.append,
        )
        tok = TokenEvent(mint=MINT, source="t", detected_ts=START)
        tracker.track(tok, "passed")
        tracker.track(tok, "passed")  # 重复调用忽略
        await asyncio.sleep(100)
        curve.states[MINT] = curve_after(sol_to_lamports(30))  # 价格上涨
        await asyncio.sleep(400)
        curve.states[MINT] = INITIAL  # 回到原价
        await asyncio.sleep(86400 + 4000)
        await tracker.aclose()
        await prices.aclose()

    run_virtual(main(), start=START)
    labels = [r["label"] for r in rows]
    assert labels == ["anchor", "1m", "5m", "30m", "60m", "24h"]
    anchor = rows[0]
    assert anchor["read_ts"] == pytest.approx(START + 90)
    assert anchor["details"]["buy_cost_lamports"] > sol_to_lamports(0.1)
    by = {r["label"]: r for r in rows}
    assert by["1m"]["net_return"] > 0.5  # 涨了很多
    # 回到原价：扣掉往返手续费、网络费后是亏的（租金退回）
    assert -0.1 < by["30m"]["net_return"] < 0
    assert not any(r["rugged"] for r in rows)


def test_outcome_late_anchor_and_missing_price() -> None:
    clock = VirtualClock()
    rows: list[dict[str, Any]] = []

    async def main() -> None:
        prices, _curve, _ = make_prices(clock)
        tracker = OutcomeTracker(
            prices,
            clock,
            OutcomeSettings(),
            paper=PaperSettings(),
            fill_model=ConstantBps(ConstantBps.Params(bps=0)),
            on_outcome=rows.append,
        )
        # 结论比锚点晚了 30 秒；而且读不到任何价格
        tracker.track(TokenEvent(mint=MINT, source="t", detected_ts=START - 120), "passed")
        await asyncio.sleep(10)
        await tracker.aclose()
        await prices.aclose()

    run_virtual(main(), start=START)
    assert len(rows) == 1
    assert "锚点迟到" in rows[0]["note"] and rows[0]["price_sol"] is None
