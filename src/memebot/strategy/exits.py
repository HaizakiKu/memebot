"""退出规则插件（需求 §9）。阈值是示例默认值，写在配置里，未经验证。

价格比较都用"价格点"（PricePoint）的价格：
- 曲线阶段是链上精确价（高精度）；
- 毕业后或额度不够时是 DexScreener 价（低精度，可能有延迟）。
入场价是模拟成交的平均价（已含滑点，不含手续费）。手续费在盈亏统计里另算。
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from memebot.core.registry import PluginParams, register
from memebot.core.types import Position, PricePoint


class _Exit:
    plugin_name: ClassVar[str] = ""

    @property
    def name(self) -> str:
        return self.plugin_name


def _change_pct(position: Position, point: PricePoint | None) -> float | None:
    """当前价相对入场价的涨跌（百分比）。"""
    if point is None or point.price_sol is None or not position.entry_price_sol:
        return None
    return (point.price_sol / position.entry_price_sol - 1.0) * 100.0


@register("exit", "stop_loss")
class StopLoss(_Exit):
    """止损：比入场价跌了 pct% 就全部卖出。"""

    class Params(PluginParams):
        pct: float = Field(30.0, gt=0, lt=100, description="下跌多少百分比止损")

    def __init__(self, params: StopLoss.Params, **_deps: object) -> None:
        self.params = params

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        chg = _change_pct(position, point)
        if chg is not None and chg <= -self.params.pct:
            return f"止损：较入场价 {chg:+.1f}%"
        return None


@register("exit", "take_profit")
class TakeProfit(_Exit):
    """止盈：比入场价涨了 pct% 就全部卖出。"""

    class Params(PluginParams):
        pct: float = Field(100.0, gt=0, description="上涨多少百分比止盈")

    def __init__(self, params: TakeProfit.Params, **_deps: object) -> None:
        self.params = params

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        chg = _change_pct(position, point)
        if chg is not None and chg >= self.params.pct:
            return f"止盈：较入场价 {chg:+.1f}%"
        return None


@register("exit", "trailing_stop")
class TrailingStop(_Exit):
    """移动止损：最高价先涨过 activate_pct% 才启用；之后从最高价回落 pct% 就卖出。"""

    class Params(PluginParams):
        pct: float = Field(25.0, gt=0, lt=100, description="从最高价回落多少百分比卖出")
        activate_pct: float = Field(30.0, ge=0, description="最高价较入场价涨多少才启用")

    def __init__(self, params: TrailingStop.Params, **_deps: object) -> None:
        self.params = params

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        if point is None or point.price_sol is None:
            return None
        entry, peak = position.entry_price_sol, position.peak_price_sol
        if not entry or not peak:
            return None
        if (peak / entry - 1.0) * 100.0 < self.params.activate_pct:
            return None
        drop = (1.0 - point.price_sol / peak) * 100.0
        if drop >= self.params.pct:
            return f"移动止损：从最高价回落 {drop:.1f}%"
        return None


@register("exit", "time_stop")
class TimeStop(_Exit):
    """时间止损：持有超过 max_hold_s 秒就卖出（读不到价格时也会触发）。"""

    class Params(PluginParams):
        max_hold_s: float = Field(1800.0, gt=0, description="最长持有秒数")

    def __init__(self, params: TimeStop.Params, **_deps: object) -> None:
        self.params = params

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        held = now - position.opened_ts
        if held >= self.params.max_hold_s:
            return f"时间止损：已持有 {held:.0f} 秒"
        return None


@register("exit", "liquidity_drop")
class LiquidityDrop(_Exit):
    """流动性骤降：池子里的 SOL（或美元流动性）比买入时少了 drop_pct% 就卖出。

    曲线阶段比较曲线里的真实 SOL；毕业后比较 DexScreener 的美元流动性。
    两次的单位不同时（例如买入时在曲线上、现在已毕业）无法比较，不触发。
    """

    class Params(PluginParams):
        drop_pct: float = Field(50.0, gt=0, lt=100, description="流动性下降多少百分比卖出")

    def __init__(self, params: LiquidityDrop.Params, **_deps: object) -> None:
        self.params = params

    def check(self, position: Position, point: PricePoint | None, now: float) -> str | None:
        if point is None:
            return None
        pairs = (
            (position.entry_liquidity_sol, point.liquidity_sol, "SOL"),
            (position.entry_liquidity_usd, point.liquidity_usd, "USD"),
        )
        for before, after, unit in pairs:
            if before and after is not None:
                drop = (1.0 - after / before) * 100.0
                if drop >= self.params.drop_pct:
                    return f"流动性骤降：{unit} 流动性下降 {drop:.1f}%"
                return None
        return None
