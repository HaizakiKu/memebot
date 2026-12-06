"""每日额度预算测试：余量、降级、用尽、WSS 单独记账、换日、重启恢复。"""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from memebot.core.budget import BudgetLevel, BudgetSettings, CategoryUsage, DailyBudget
from memebot.core.clock import FakeClock


def _ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


def _budget(clock: FakeClock, changes: list | None = None) -> DailyBudget:
    settings = BudgetSettings(daily_credits={"http": 100.0, "wss": 50.0}, reserve_ratio=0.2)
    cb = (lambda *args: changes.append(args)) if changes is not None else None
    return DailyBudget(settings, clock, on_level_change=cb)


def test_levels_and_callbacks() -> None:
    clock = FakeClock(start=_ts("2026-12-06T10:00:00"))
    changes: list = []
    b = _budget(clock, changes)
    b.spend("http", 79)
    assert b.level("http") is BudgetLevel.OK
    b.spend("http", 1)  # 到达 100 × (1 - 0.2) = 80 → 降级
    assert b.level("http") is BudgetLevel.DEGRADED
    b.spend("http", 20)  # 到达上限 → 用尽
    assert b.level("http") is BudgetLevel.EXHAUSTED
    assert [(c[1], c[2], c[3]) for c in changes] == [
        ("http", BudgetLevel.OK, BudgetLevel.DEGRADED),
        ("http", BudgetLevel.DEGRADED, BudgetLevel.EXHAUSTED),
    ]


def test_can_spend_respects_reserve() -> None:
    clock = FakeClock(start=_ts("2026-12-06T10:00:00"))
    b = _budget(clock)
    b.spend("http", 75)
    assert b.can_spend("http", 4)  # 79 < 80
    assert not b.can_spend("http", 5)  # 80 碰到降级线，非必要请求不允许
    assert b.can_spend("http", 25, essential=True)  # 必要请求可以用到上限
    assert not b.can_spend("http", 26, essential=True)


def test_wss_is_accounted_separately() -> None:
    clock = FakeClock(start=_ts("2026-12-06T10:00:00"))
    b = _budget(clock)
    b.spend("wss", 45, nbytes=300_000, calls=120)
    assert b.level("wss") is BudgetLevel.DEGRADED
    assert b.level("http") is BudgetLevel.OK
    u = b.usage("wss")
    assert (u.credits, u.bytes, u.calls) == (45, 300_000, 120)
    assert b.usage("http").credits == 0


def test_day_rollover_resets_usage() -> None:
    clock = FakeClock(start=_ts("2026-12-06T23:59:59"))
    b = _budget(clock)
    b.spend("http", 100)
    assert b.level("http") is BudgetLevel.EXHAUSTED
    clock.set_time(_ts("2026-12-07T00:00:01"))
    assert b.day == "2026-12-07"
    assert b.level("http") is BudgetLevel.OK
    assert b.usage("http").credits == 0


def test_load_restores_same_day_only() -> None:
    clock = FakeClock(start=_ts("2026-12-06T10:00:00"))
    b = _budget(clock)
    b.load("2026-12-06", "http", CategoryUsage(credits=90, bytes=0, calls=9))
    b.load("2026-12-05", "wss", CategoryUsage(credits=50, bytes=1, calls=1))  # 昨天的，忽略
    assert b.level("http") is BudgetLevel.DEGRADED
    assert b.usage("wss").credits == 0


def test_unknown_category_and_bad_settings() -> None:
    clock = FakeClock()
    b = _budget(clock)
    with pytest.raises(KeyError):
        b.spend("grpc", 1)
    with pytest.raises(ValueError):
        b.spend("http", -1)
    with pytest.raises(ValidationError):
        BudgetSettings(daily_credits={"http": 100.0})  # 缺少 wss
    with pytest.raises(ValidationError):
        BudgetSettings(daily_credits={"http": 100.0, "wss": 0.0})
    with pytest.raises(ValidationError):
        BudgetSettings(reserve_ratio=1.0)
