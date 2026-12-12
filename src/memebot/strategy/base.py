"""策略和退出规则的接口（需求 §9）。

- 策略只产生"交易意图"（OrderIntent），不能直接下单；意图必须经过风控批准。
- 退出规则看"持仓 + 最新价格点"，返回触发原因（字符串）或 None。
  价格点的时刻永远不晚于当前时刻（不偷看未来）。
"""

from __future__ import annotations

from typing import Protocol

from memebot.core.types import Decision, OrderIntent, Position, PricePoint, TokenEvent


class ExitRule(Protocol):
    @property
    def name(self) -> str: ...

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        """触发时返回原因；point 可能为空（读不到价格），这时只有时间类规则能触发。"""
        ...


class Strategy(Protocol):
    @property
    def name(self) -> str: ...

    def on_token(
        self, token: TokenEvent, decision: Decision, *, account: str, created_ts: float
    ) -> OrderIntent | None:
        """筛选通过后：要不要在这个账户买入。created_ts 是意图产生时刻。"""
        ...

    def on_position(
        self, position: Position, point: PricePoint | None, now: float
    ) -> OrderIntent | None:
        """持仓期间每次拿到新价格（或到点）时调用：要不要卖出。"""
        ...
