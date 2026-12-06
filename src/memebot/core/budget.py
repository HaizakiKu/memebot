"""每日额度预算（已确认决策 §2）。

QuickNode 按 "credits"（额度）计费：HTTP 调用按方法扣额度，WebSocket 按推送的数据量扣额度。
免费试用档总共只有 1000 万额度、用 1 个月，所以必须按天控制花费。

规则：
- 按"类别"分开记账，至少有 `http` 和 `wss` 两类，**WebSocket 流量单独统计**。
- 每类有一个每日上限 `daily_credits[类别]`，并且要**留余量**（`reserve_ratio`）：
  - 用量 < 上限 ×（1 − 余量）：正常（OK）
  - 用量 ≥ 上限 ×（1 − 余量）：降级（DEGRADED）——调用方应停止非必要的请求（例如不做链上检查）
  - 用量 ≥ 上限：用尽（EXHAUSTED）——该类别当天不再发请求
- 每次级别变化都会通过回调通知（写进数据库和报告）。
- 按 UTC 日期换日，新的一天自动清零。
- 每种调用扣多少额度，由数据提供者按配置告诉预算（具体数值在阶段 1 联网核实）。

本模块只负责记账和给出级别，"降级时具体做什么"由调用方决定。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from memebot.core.clock import Clock
from memebot.core.logging import get_logger

log = get_logger(__name__)


class BudgetLevel(IntEnum):
    OK = 0
    DEGRADED = 1
    EXHAUSTED = 2


class BudgetSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    daily_credits: dict[str, float] = Field(
        default_factory=lambda: {"http": 200_000.0, "wss": 100_000.0},
        description="每个类别每天最多花多少额度",
    )
    reserve_ratio: float = Field(
        0.2, ge=0, lt=1, description="余量比例：用到上限的 (1-余量) 就开始降级"
    )

    @field_validator("daily_credits")
    @classmethod
    def _positive(cls, v: dict[str, float]) -> dict[str, float]:
        for k, x in v.items():
            if x <= 0:
                raise ValueError(f"类别 {k!r} 的每日额度必须大于 0")
        if "http" not in v or "wss" not in v:
            raise ValueError("daily_credits 至少要包含 http 和 wss 两个类别")
        return v


@dataclass
class CategoryUsage:
    """某个类别在某一天的用量。"""

    credits: float = 0.0
    bytes: int = 0  # 主要用于 wss：推送了多少字节
    calls: int = 0  # HTTP 调用次数 / WSS 消息条数


LevelCallback = Callable[[str, str, BudgetLevel, BudgetLevel, CategoryUsage], None]


class DailyBudget:
    """按天、按类别记账的额度预算。"""

    def __init__(
        self,
        settings: BudgetSettings,
        clock: Clock,
        *,
        on_level_change: LevelCallback | None = None,
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._on_level_change = on_level_change
        self._day = self._today()
        self._usage: dict[str, CategoryUsage] = {k: CategoryUsage() for k in settings.daily_credits}

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock.now(), tz=UTC).strftime("%Y-%m-%d")

    def _roll_day(self) -> None:
        today = self._today()
        if today != self._day:
            log.info("预算换日：%s → %s，用量清零", self._day, today)
            self._day = today
            self._usage = {k: CategoryUsage() for k in self.settings.daily_credits}

    @property
    def day(self) -> str:
        self._roll_day()
        return self._day

    def _get(self, category: str) -> CategoryUsage:
        if category not in self._usage:
            raise KeyError(f"未配置的预算类别 {category!r}，可选：{sorted(self._usage)}")
        return self._usage[category]

    def load(self, day: str, category: str, usage: CategoryUsage) -> None:
        """程序重启时，从数据库恢复当天已经花掉的额度（避免重启后重复花一遍）。"""
        self._roll_day()
        if day == self._day:
            self._usage[category] = CategoryUsage(usage.credits, usage.bytes, usage.calls)

    def usage(self, category: str) -> CategoryUsage:
        self._roll_day()
        u = self._get(category)
        return CategoryUsage(u.credits, u.bytes, u.calls)

    def limit(self, category: str) -> float:
        return self.settings.daily_credits[category]

    def level(self, category: str) -> BudgetLevel:
        self._roll_day()
        return self._level_for(category, self._get(category).credits)

    def _level_for(self, category: str, credits: float) -> BudgetLevel:
        cap = self.limit(category)
        if credits >= cap:
            return BudgetLevel.EXHAUSTED
        if credits >= cap * (1.0 - self.settings.reserve_ratio):
            return BudgetLevel.DEGRADED
        return BudgetLevel.OK

    def can_spend(self, category: str, credits: float, *, essential: bool = False) -> bool:
        """花这笔额度之后是否仍在允许范围内。

        - 非必要请求（essential=False）：只能用到"降级线"为止。
        - 必要请求（essential=True，例如持仓监控）：可以用掉余量，但不能超过上限。
        """
        self._roll_day()
        after = self._get(category).credits + credits
        cap = self.limit(category)
        if essential:
            return after <= cap
        return after < cap * (1.0 - self.settings.reserve_ratio)

    def spend(self, category: str, credits: float, *, nbytes: int = 0, calls: int = 1) -> None:
        """记一笔花费。即使超过上限也照实记录（已经花掉的就是花掉了）。"""
        if credits < 0 or nbytes < 0 or calls < 0:
            raise ValueError("花费不能为负数")
        self._roll_day()
        u = self._get(category)
        before = self._level_for(category, u.credits)
        u.credits += credits
        u.bytes += nbytes
        u.calls += calls
        after = self._level_for(category, u.credits)
        if after != before:
            log.warning(
                "额度预算 %s 类别级别变化：%s → %s（今日已用 %.0f / 上限 %.0f）",
                category,
                before.name,
                after.name,
                u.credits,
                self.limit(category),
            )
            if self._on_level_change is not None:
                self._on_level_change(
                    self._day, category, before, after, CategoryUsage(u.credits, u.bytes, u.calls)
                )

    def snapshot(self) -> dict[str, CategoryUsage]:
        """当天各类别用量的副本（写数据库、出报告用）。"""
        self._roll_day()
        return {k: CategoryUsage(v.credits, v.bytes, v.calls) for k, v in self._usage.items()}
