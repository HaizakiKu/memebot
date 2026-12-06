"""核心数据类型的测试。"""

import dataclasses

import pytest

from memebot.core import types as t
from memebot.core.types import (
    ApprovedOrder,
    CheckResult,
    CheckStatus,
    Fill,
    FillStatus,
    OrderIntent,
    Side,
    TokenEvent,
    make_id,
)


def _buy(**kw) -> OrderIntent:
    base = dict(mint="M1", side=Side.BUY, reason="test", created_ts=100.0, buy_lamports=10**8)
    base.update(kw)
    return OrderIntent(**base)


def test_types_are_frozen() -> None:
    ev = TokenEvent(mint="M1", source="replay", detected_ts=1.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ev.mint = "M2"  # type: ignore[misc]


def test_make_id_is_deterministic() -> None:
    assert make_id("a", 1, 2.5) == make_id("a", 1, 2.5)
    assert make_id("a", 1, 2.5) != make_id("a", 1, 2.50001)
    # 字典按键排序后再计算，键的顺序不影响结果
    assert make_id({"x": 1, "y": 2}) == make_id({"y": 2, "x": 1})


def test_event_id_prefers_signature() -> None:
    assert TokenEvent("M", "s", 1.0, signature="SIG").event_id == "sig:SIG"
    assert TokenEvent("M", "s", 1.0).event_id == "s:M"


def test_check_result_passed_property() -> None:
    assert CheckResult("x", CheckStatus.PASS, "ok").passed
    for status in (CheckStatus.FAIL, CheckStatus.NO_DATA, CheckStatus.ERROR):
        assert not CheckResult("x", status, "no").passed


def test_order_intent_validates_amounts() -> None:
    _buy()  # 合法
    with pytest.raises(ValueError):
        _buy(buy_lamports=0)
    with pytest.raises(ValueError):
        OrderIntent(mint="M", side=Side.SELL, reason="r", created_ts=1.0, sell_fraction=0.0)
    with pytest.raises(ValueError):
        OrderIntent(mint="M", side=Side.SELL, reason="r", created_ts=1.0, sell_fraction=1.5)
    OrderIntent(mint="M", side=Side.SELL, reason="r", created_ts=1.0, sell_fraction=1.0)


def test_intent_id_differs_per_account() -> None:
    assert _buy(account="delay_1s").intent_id != _buy(account="delay_3s").intent_id


def test_approved_order_cannot_be_built_without_risk_key() -> None:
    """需求 §10：ApprovedOrder 只能由 RiskManager 构造。"""
    with pytest.raises(PermissionError):
        ApprovedOrder(intent=_buy(), approved_ts=1.0, decision_id="d", _key=None)
    with pytest.raises(PermissionError):
        ApprovedOrder(intent=_buy(), approved_ts=1.0, decision_id="d", _key=object())
    # 用 dataclasses.replace 复制一个已批准的订单时，钥匙随之复制，这是允许的；
    # 这里用测试专用的私有钥匙演示（正式代码只有风控能拿到它）
    ok = ApprovedOrder(intent=_buy(), approved_ts=1.0, decision_id="d", _key=t._APPROVAL_KEY)
    assert ok.order_id == ok.intent.intent_id


def test_fill_net_sol_change() -> None:
    buy = Fill(
        order_id="o",
        mint="M",
        side=Side.BUY,
        account="a",
        status=FillStatus.FILLED,
        requested_ts=0.0,
        fill_ts=1.0,
        delay_s=1.0,
        sol_lamports=1000,
        trade_fee_lamports=10,
        network_fee_lamports=5,
        priority_fee_lamports=20,
    )
    assert buy.total_fees_lamports == 35
    assert buy.net_sol_change_lamports == -1035
    sell = dataclasses.replace(buy, side=Side.SELL)
    assert sell.net_sol_change_lamports == 1000 - 35
    failed = dataclasses.replace(buy, status=FillStatus.FAILED)
    # 失败的交易：没有成交，但网络费和优先费照付
    assert failed.net_sol_change_lamports == -25


def test_sol_lamport_conversion() -> None:
    assert t.sol_to_lamports(0.1) == 100_000_000
    assert t.lamports_to_sol(100_000_000) == pytest.approx(0.1)
