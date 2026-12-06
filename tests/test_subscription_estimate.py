"""用录制数据重算推送量与额度估算（docs/VERIFICATION.md 中的数字由此得出）。"""

from __future__ import annotations

import json

import pytest

from memebot.analytics.subscription_estimate import (
    QN_WSS_CREDITS_PER_BYTE,
    daily_cost,
    logs_notification,
    rate_from_signatures,
    size_estimate,
)
from tests.pump_data import load


def test_credit_rate_matches_official_example() -> None:
    """官方示例：约 100 字节的推送 ≈ 0.015 额度。"""
    credits = 100 * QN_WSS_CREDITS_PER_BYTE
    assert credits == pytest.approx(0.015)


def test_notification_shape() -> None:
    item = load("create_transactions.json")[0]
    raw = logs_notification(item["tx"], item["signature"])
    msg = json.loads(raw)
    assert msg["method"] == "logsNotification"
    value = msg["params"]["result"]["value"]
    assert value["signature"] == item["signature"]
    assert value["logs"] == item["tx"]["meta"]["logMessages"]


def test_mentions_subscription_estimate_is_within_budget() -> None:
    """只订阅建币（mentions=[mint_authority]）：每天的 WSS 额度远低于预算上限。"""
    rate = rate_from_signatures(load("create_signatures.json"))
    size = size_estimate(load("create_transactions.json"))
    cost = daily_cost(rate, size)
    assert rate.count == 1000
    assert 0.05 < rate.per_second < 5  # 录制时约 0.34 笔/秒
    assert 1_000 < size.mean < 50_000  # 录制时平均约 9 KB
    assert cost.credits_per_day < 100_000  # config.example.yaml 的 wss 每日预算


def test_full_program_subscription_would_blow_the_budget() -> None:
    """对比：订阅全部 pump 程序日志，推送频率高出约三个数量级，每天额度远超整个试用额度。"""
    creates = rate_from_signatures(load("create_signatures.json"))
    program = rate_from_signatures(load("program_signatures.json"))
    trade_size = size_estimate(load("trade_transactions.json"))
    assert program.per_second > 100 * creates.per_second
    assert daily_cost(program, trade_size).credits_per_day > 1_000_000


def test_rate_needs_two_samples() -> None:
    with pytest.raises(ValueError):
        rate_from_signatures([{"blockTime": 1}])
