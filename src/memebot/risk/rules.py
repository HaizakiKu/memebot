"""风控规则插件（需求 §10）。阈值都是示例默认值，写在配置里。"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from memebot.core.registry import PluginParams, register
from memebot.core.types import OrderIntent, RiskState, lamports_to_sol, sol_to_lamports


class _Rule:
    applies_to_sells: ClassVar[bool] = False
    plugin_name: ClassVar[str] = ""

    @property
    def name(self) -> str:
        return self.plugin_name


@register("risk_rule", "trading_switch")
class TradingSwitch(_Rule):
    """全局开关：关掉后不再开新仓（已有持仓照常监控和卖出）。"""

    class Params(PluginParams):
        enabled: bool = Field(True, description="是否允许开新仓")

    def __init__(self, params: TradingSwitch.Params, **_deps: object) -> None:
        self.params = params

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        return None if self.params.enabled else "全局开关已关闭"


@register("risk_rule", "max_order_size")
class MaxOrderSize(_Rule):
    """单笔金额上限。"""

    class Params(PluginParams):
        max_sol: float = Field(0.1, gt=0, description="单笔买入最多多少 SOL")

    def __init__(self, params: MaxOrderSize.Params, **_deps: object) -> None:
        self.params = params

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        if intent.buy_lamports > sol_to_lamports(self.params.max_sol):
            return (
                f"单笔 {lamports_to_sol(intent.buy_lamports):.4f} SOL "
                f"超过上限 {self.params.max_sol} SOL"
            )
        return None


@register("risk_rule", "max_open_positions")
class MaxOpenPositions(_Rule):
    """同一个账户最多同时持有几个币。"""

    class Params(PluginParams):
        max_positions: int = Field(10, ge=1, description="最多同时持仓几个币")

    def __init__(self, params: MaxOpenPositions.Params, **_deps: object) -> None:
        self.params = params

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        if state.open_positions >= self.params.max_positions:
            return f"持仓已满（{state.open_positions}/{self.params.max_positions}）"
        return None


@register("risk_rule", "cooldown")
class Cooldown(_Rule):
    """单币冷却期：同一个币在冷却期内不再买第二次。"""

    class Params(PluginParams):
        seconds: float = Field(3600.0, ge=0, description="冷却期（秒）")

    def __init__(self, params: Cooldown.Params, **_deps: object) -> None:
        self.params = params

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        last = state.last_buy_ts.get(intent.mint)
        if last is not None and intent.created_ts - last < self.params.seconds:
            return f"冷却期内（距上次买入意图 {intent.created_ts - last:.0f} 秒）"
        return None


@register("risk_rule", "daily_max_loss")
class DailyMaxLoss(_Rule):
    """单日最大亏损：今天（UTC）已实现亏损达到上限后，当天不再开新仓。"""

    class Params(PluginParams):
        max_sol: float = Field(1.0, gt=0, description="单日最大亏损（SOL）")

    def __init__(self, params: DailyMaxLoss.Params, **_deps: object) -> None:
        self.params = params

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        loss = -lamports_to_sol(state.realized_today_lamports)
        if loss >= self.params.max_sol:
            return f"今日已亏损 {loss:.4f} SOL，达到上限 {self.params.max_sol} SOL"
        return None


@register("risk_rule", "blacklist")
class Blacklist(_Rule):
    """币种黑名单：列出的代币地址一律不买。"""

    class Params(PluginParams):
        mints: list[str] = Field(default_factory=list, description="不交易的代币地址")

    def __init__(self, params: Blacklist.Params, **_deps: object) -> None:
        self.params = params
        self._mints = set(params.mints)

    def check(self, intent: OrderIntent, state: RiskState) -> str | None:
        return "在黑名单中" if intent.mint in self._mints else None
