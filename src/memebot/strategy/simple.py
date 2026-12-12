"""最简单的策略 simple_entry_exit：筛选通过就买固定金额，任一退出规则触发就全部卖出。

它只产生意图；能不能买、买多少上限，由风控决定。
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import Field

from memebot.core.registry import PluginParams, register
from memebot.core.types import (
    Decision,
    DecisionOutcome,
    OrderIntent,
    Position,
    PositionStatus,
    PricePoint,
    Side,
    TokenEvent,
    sol_to_lamports,
)
from memebot.strategy.base import ExitRule


@register("strategy", "simple_entry_exit")
class SimpleEntryExit:
    class Params(PluginParams):
        size_sol: float = Field(0.1, gt=0, description="每次买入多少 SOL（不含费用）")
        trade_mayhem: bool = Field(False, description="是否买入 Mayhem 模式的币（默认不买）")

    def __init__(
        self, params: SimpleEntryExit.Params, *, exits: Sequence[ExitRule] = (), **_deps: object
    ) -> None:
        self.params = params
        self.exits = list(exits)
        names = [e.name for e in self.exits]
        if len(set(names)) != len(names):
            raise ValueError(f"退出规则重复：{names}")

    @property
    def name(self) -> str:
        return "simple_entry_exit"

    def on_token(
        self, token: TokenEvent, decision: Decision, *, account: str, created_ts: float
    ) -> OrderIntent | None:
        if decision.outcome is not DecisionOutcome.ACCEPT:
            return None
        if "mayhem" in (decision.details.get("tags") or ()) and not self.params.trade_mayhem:
            return None
        return OrderIntent(
            mint=token.mint,
            side=Side.BUY,
            reason="筛选通过",
            created_ts=created_ts,
            account=account,
            buy_lamports=sol_to_lamports(self.params.size_sol),
            strategy=self.name,
        )

    def on_position(
        self, position: Position, point: PricePoint | None, now: float
    ) -> OrderIntent | None:
        if position.status is not PositionStatus.OPEN or position.token_amount <= 0:
            return None
        if point is not None and point.ts > now:
            raise ValueError("价格点的时刻晚于当前时刻（偷看未来）")
        for rule in self.exits:
            reason = rule.check(position, point, now)
            if reason:
                return OrderIntent(
                    mint=position.mint,
                    side=Side.SELL,
                    reason=reason,
                    created_ts=now,
                    account=position.account,
                    sell_fraction=1.0,
                    strategy=self.name,
                )
        return None
