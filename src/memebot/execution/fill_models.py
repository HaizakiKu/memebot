"""成交模型插件（需求 §11）：ConstantBps 与 LiquidityImpact。

联合曲线阶段的价格冲击由曲线公式精确算出（见 execution/pricing.py），成交模型只负责
"公式之外"的部分：别人抢在我们前面成交、报价到成交之间价格变动等。宁可悲观。
"""

from __future__ import annotations

from pydantic import Field

from memebot.core.registry import PluginParams, register
from memebot.core.types import Side


@register("fill_model", "constant_bps")
class ConstantBps:
    """固定额外滑点：每笔成交都按不利方向多偏离 bps 个基点。"""

    class Params(PluginParams):
        bps: float = Field(50.0, ge=0, le=5000, description="额外不利滑点（基点，100 = 1%）")

    def __init__(self, params: ConstantBps.Params, **_deps: object) -> None:
        self.params = params

    def extra_slippage_bps(
        self, side: Side, order_sol: float, liquidity_sol: float | None, *, exact_curve: bool
    ) -> float:
        return self.params.bps


@register("fill_model", "liquidity_impact")
class LiquidityImpact:
    """按"下单金额占流动性的比例"估算冲击（只对没有曲线公式的情况生效）。

    冲击（基点）= 基础滑点 + 系数 × 下单 SOL / 流动性 SOL × 10000，最多 max_bps。
    恒定乘积池子里，用 x 买入、池子单边 SOL 为 L/2 时，价格冲击约为 2x/L，所以系数默认 2。
    曲线可精确计算时只加基础滑点；不知道流动性时按 missing_liquidity_bps（悲观）计。
    """

    class Params(PluginParams):
        base_bps: float = Field(50.0, ge=0, le=5000, description="基础额外滑点（基点）")
        impact_factor: float = Field(2.0, ge=0, description="冲击系数")
        max_bps: float = Field(5000.0, gt=0, le=9000, description="冲击上限（基点）")
        missing_liquidity_bps: float = Field(
            1000.0, ge=0, le=9000, description="不知道流动性时按多少基点计（悲观）"
        )

    def __init__(self, params: LiquidityImpact.Params, **_deps: object) -> None:
        self.params = params

    def extra_slippage_bps(
        self, side: Side, order_sol: float, liquidity_sol: float | None, *, exact_curve: bool
    ) -> float:
        p = self.params
        if exact_curve:
            return p.base_bps
        if not liquidity_sol or liquidity_sol <= 0:
            return min(p.base_bps + p.missing_liquidity_bps, p.max_bps)
        return min(p.base_bps + p.impact_factor * order_sol / liquidity_sol * 10_000, p.max_bps)
