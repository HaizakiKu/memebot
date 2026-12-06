"""联合曲线成交计算：用真实 TradeEvent 逐笔核对公式和手续费（含整数取整）。"""

from __future__ import annotations

from typing import Any

import pytest

from memebot.chain import curve as C
from memebot.chain.pda import find_program_address
from tests.pump_data import (
    DEFAULT_PUBKEY,
    MAYHEM_PROGRAM,
    account_bytes,
    all_transactions,
    fees_idl,
    log_events,
    pump_config,
    pump_idl,
)

MAYHEM_SOL_VAULT = find_program_address([b"sol-vault"], MAYHEM_PROGRAM)[0]


def _sol_trades() -> list[dict[str, Any]]:
    """成功交易里、SOL 报价、直接在曲线上成交的 TradeEvent（排除多跳兑换）。"""
    out = []
    for item in all_transactions():
        tx = item["tx"]
        if tx["meta"]["err"] is not None:
            continue
        for ev in log_events(tx):
            f = ev.fields
            if (
                ev.name == "TradeEvent"
                and f["quote_mint"] == DEFAULT_PUBKEY
                and f["ix_name"] != "multi_hop_swap"
            ):
                out.append(f)
    return out


def _normal_trades() -> list[dict[str, Any]]:
    """排除 Mayhem 代理（Mayhem 程序的 sol-vault）的免手续费交易：它们不按普通规则成交。"""
    return [f for f in _sol_trades() if f["user"] != MAYHEM_SOL_VAULT]


def _pre_trade_curve(f: dict[str, Any]) -> C.CurveState:
    """TradeEvent 记录的是成交后的储备；倒推成交前的储备。"""
    sign = 1 if f["is_buy"] else -1
    vq = f["virtual_sol_reserves"] - sign * f["sol_amount"]
    vt = f["virtual_token_reserves"] + sign * f["token_amount"]
    return C.CurveState(
        virtual_token_reserves=vt,
        virtual_quote_reserves=vq,
        real_token_reserves=f["real_token_reserves"] + sign * f["token_amount"],
        real_quote_reserves=f["real_sol_reserves"] - sign * f["sol_amount"],
        creator=f["creator"],
        is_mayhem_mode=f["mayhem_mode"],
    )


def _schedule() -> C.FeeSchedule:
    cfg = pump_config()
    g = pump_idl().decode_account(account_bytes(cfg.global_account), "Global").fields
    fc = fees_idl().decode_account(account_bytes(cfg.fee_config), "FeeConfig").fields
    return C.FeeSchedule.from_accounts(fc, g)


def test_sample_size() -> None:
    assert len(_normal_trades()) >= 30
    assert any(not f["is_buy"] for f in _normal_trades())


def test_fees_match_real_trades() -> None:
    """手续费 = ceil(进入/离开曲线的 SOL × 费率 / 10000)，协议费与创作者费分别取整。"""
    for f in _sol_trades():
        assert f["fee"] == C.ceil_fee(f["sol_amount"], f["fee_basis_points"])
        assert f["creator_fee"] == C.ceil_fee(f["sol_amount"], f["creator_fee_basis_points"])


def test_fee_rates_from_fee_config_match_real_trades() -> None:
    """用录制的 FeeConfig/Global 算出的费率，与真实交易收取的费率一致。
    建币槽位内的交易额外收 block0 税（官方 docs/BLOCK0_TAX.md），协议费率 = 档位费率 + 税率。"""
    sched = _schedule()
    g = pump_idl().decode_account(account_bytes(pump_config().global_account), "Global").fields
    taxed = 0
    for f in _normal_trades():
        tax = g["block0_tax_bps"] if f["block0_fee"] else 0
        taxed += bool(tax)
        rates = C.fee_rates(_pre_trade_curve(f), sched, block0_tax_bps=tax)
        assert rates.protocol_bps == f["fee_basis_points"]
        assert rates.creator_bps == f["creator_fee_basis_points"]
        if tax:
            # 事件里的 block0_fee = 总协议费 − 不含税的协议费（两者各自向上取整后相减）
            base = rates.protocol_bps - tax
            assert f["block0_fee"] == f["fee"] - C.ceil_fee(f["sol_amount"], base)
    assert taxed >= 1, "样本里应有被收 block0 税的交易"


def test_buy_exact_tokens_matches_real_trades() -> None:
    """链上 buy（按代币数量买）：进入曲线的 SOL = 代币 × vSOL / (vTok − 代币) + 1。"""
    sched = _schedule()
    n = 0
    for f in _normal_trades():
        if f["is_buy"] and f["ix_name"] == "buy":
            q = C.quote_buy_tokens(_pre_trade_curve(f), sched, f["token_amount"])
            assert q.curve_quote_amount == f["sol_amount"]
            assert q.protocol_fee + q.creator_fee == f["fee"] + f["creator_fee"] - _tax_part(f)
            n += 1
    assert n >= 10


def _tax_part(f: dict[str, Any]) -> int:
    # 本测试不传 block0 税，所以把它从实际收取的手续费里扣掉再比较
    return f["block0_fee"]


def test_buy_exact_in_matches_real_trades() -> None:
    """链上 buy_exact_sol_in / buy_exact_quote_in：代币 = (q − 1) × vTok / (vSOL + q − 1)。"""
    n = 0
    for f in _normal_trades():
        if f["is_buy"] and f["ix_name"] in ("buy_exact_sol_in", "buy_exact_quote_in"):
            assert C.tokens_for_net_quote(_pre_trade_curve(f), f["sol_amount"]) == f["token_amount"]
            n += 1
    assert n >= 5


def test_sell_matches_real_trades() -> None:
    sched = _schedule()
    n = 0
    for f in _normal_trades():
        if not f["is_buy"]:
            q = C.quote_sell_tokens(_pre_trade_curve(f), sched, f["token_amount"])
            assert q.curve_quote_amount == f["sol_amount"]
            assert q.wallet_quote_amount == f["sol_amount"] - f["fee"] - f["creator_fee"]
            n += 1
    assert n >= 1


def test_mayhem_agent_trades_are_fee_free_and_excluded() -> None:
    """Mayhem 代理的交易手续费为 0、成交规则也不同；模拟时我们是普通用户，照常付费。"""
    agent = [f for f in _sol_trades() if f["user"] == MAYHEM_SOL_VAULT]
    assert agent
    assert all(f["fee"] == 0 and f["creator_fee"] == 0 for f in agent)


def test_first_buy_starts_from_initial_reserves() -> None:
    """建币后同一交易里的第一笔买入，成交前储备 = Global 里的初始储备（SOL 报价的币）。"""
    g = pump_idl().decode_account(account_bytes(pump_config().global_account), "Global").fields
    from tests.pump_data import load

    n = 0
    for item in load("create_transactions.json"):
        tx = item["tx"]
        if tx["meta"]["err"] is not None:
            continue
        evs = log_events(tx)
        create = next((e.fields for e in evs if e.name == "CreateEvent"), None)
        trade = next((e.fields for e in evs if e.name == "TradeEvent"), None)
        if (
            not create
            or not trade
            or trade["quote_mint"] != DEFAULT_PUBKEY
            or trade["mint"] != create["mint"]
        ):
            continue
        pre = _pre_trade_curve(trade)
        assert pre.virtual_token_reserves == g["initial_virtual_token_reserves"]
        assert pre.virtual_quote_reserves == g["initial_virtual_sol_reserves"]
        n += 1
    assert n >= 10


# ---- 模拟买入 ----


def _fresh_curve() -> C.CurveState:
    return C.CurveState(
        virtual_token_reserves=1_073_000_000_000_000,
        virtual_quote_reserves=30_000_000_000,
        real_token_reserves=793_100_000_000_000,
        creator="7d9UrALfELrs2aPTvh2a7MFc25Q7XEt6PsJD4K3uGhnw",
    )


def test_buy_with_sol_never_exceeds_budget() -> None:
    sched = _schedule()
    curve = _fresh_curve()
    for budget in (2, 3, 1_000, 100_000_000, 123_456_789, 5_000_000_000):
        q = C.quote_buy_with_sol(curve, sched, budget) if budget > 1_000 else None
        if q is None:
            continue
        assert q.wallet_quote_amount <= budget
        assert budget - q.wallet_quote_amount <= 3  # 只差取整的几个 lamport
        assert q.rates.total_bps == 125
        assert q.token_amount == C.tokens_for_net_quote(curve, q.curve_quote_amount)


def test_buy_then_sell_loses_fees() -> None:
    """买入后立刻全部卖出：拿回的 SOL 比付出的少（两次手续费 + 取整）。"""
    sched = _schedule()
    curve = _fresh_curve()
    buy = C.quote_buy_with_sol(curve, sched, 100_000_000)  # 0.1 SOL
    after = C.apply_trade(curve, buy)
    assert after.virtual_quote_reserves == curve.virtual_quote_reserves + buy.curve_quote_amount
    sell = C.quote_sell_tokens(after, sched, buy.token_amount)
    loss = buy.wallet_quote_amount - sell.wallet_quote_amount
    assert loss > 0
    assert 0.024 < loss / buy.wallet_quote_amount < 0.026  # 约 2 × 1.25%


def test_buy_capped_at_real_reserves() -> None:
    sched = _schedule()
    curve = C.CurveState(
        virtual_token_reserves=300_000_000_000_000,
        virtual_quote_reserves=100_000_000_000,
        real_token_reserves=1_000_000,
        creator="7d9UrALfELrs2aPTvh2a7MFc25Q7XEt6PsJD4K3uGhnw",
    )
    q = C.quote_buy_with_sol(curve, sched, 50_000_000_000)
    assert q.token_amount == 1_000_000
    assert q.curve_quote_amount == C.quote_for_tokens(curve, 1_000_000)


def test_rejects_unsupported_curves() -> None:
    sched = _schedule()
    with pytest.raises(C.CurveError):
        C.quote_buy_with_sol(C.CurveState(0, 0, 0), sched, 100)
    usdc = C.CurveState(1, 1, 1, quote_mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
    with pytest.raises(C.CurveError, match="SOL"):
        C.fee_rates(usdc, sched)
    done = C.CurveState(1, 1, 1, complete=True)
    with pytest.raises(C.CurveError, match="毕业"):
        C.quote_sell_tokens(done, sched, 1)


def test_select_tier() -> None:
    tiers = (
        C.FeeTier(100, 90, 10),
        C.FeeTier(1_000, 80, 10),
        C.FeeTier(10_000, 70, 5),
    )
    assert C.select_tier(tiers, 5).protocol_fee_bps == 90  # 低于第一档
    assert C.select_tier(tiers, 100).protocol_fee_bps == 90
    assert C.select_tier(tiers, 999).protocol_fee_bps == 90
    assert C.select_tier(tiers, 1_000).protocol_fee_bps == 80
    assert C.select_tier(tiers, 10**12).protocol_fee_bps == 70
    with pytest.raises(C.CurveError):
        C.select_tier((), 1)


def test_no_creator_means_no_creator_fee() -> None:
    sched = _schedule()
    rates = C.fee_rates(C.CurveState(1_000, 1_000, 1_000), sched)
    assert rates.creator_bps == 0


def test_spot_price() -> None:
    price = _fresh_curve().spot_price_sol()
    assert price == pytest.approx(30 / 1_073_000_000)
