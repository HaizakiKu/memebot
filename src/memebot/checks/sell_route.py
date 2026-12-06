"""可选检查 sell_route（默认关闭）：用 Jupiter 报价接口确认"存在卖出路径"。

⚠️ 重要：**路由存在不代表一定能卖出**，不能当作"不是貔貅盘"的证明（需求 §8）。原因包括：
- 报价只是模拟计算，不发送交易；真实卖出时发行方程序（例如转账挂钩）仍可能让交易失败；
- 报价之后池子状态随时会变（被抽走流动性、价格崩塌）；
- 报价接口本身的路由覆盖范围、对新币的支持情况，官方文档没有说明。
它只能排除"连报价都拿不到"的币。

数据流与其他检查一样经过 `ctx`（实时写进事件日志，重放原样取回）。
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from memebot.checks.base import BaseCheck, CheckContext
from memebot.core.registry import PluginParams, register
from memebot.core.types import CheckResult, Stage, TokenEvent

WSOL = "So11111111111111111111111111111111111111112"


@register("check", "sell_route")
class SellRouteCheck(BaseCheck):
    stage = Stage.C
    cost = 5  # 用的是 Jupiter（免费，但每 2 秒才能问 1 次），放在最后
    uses = frozenset({"jupiter"})

    class Params(PluginParams):
        sell_tokens: float = Field(
            1_000_000.0, gt=0, description="假设卖出多少枚（完整单位，按 mint 的小数位换算）"
        )
        decimals: int = Field(6, ge=0, le=18, description="代币小数位（pump 币为 6）")
        slippage_bps: int = Field(500, ge=1, le=10_000, description="报价用的滑点容忍（bps）")

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        provider = ctx.services.providers.get("jupiter")
        amount = round(self.params.sell_tokens * 10**self.params.decimals)

        async def fetch() -> Any:
            if provider is None:
                raise RuntimeError("没有配置 Jupiter 数据提供者（providers.jupiter）")
            return await provider.quote(token.mint, WSOL, amount, self.params.slippage_bps)

        quote = await ctx.external(f"jupiter.quote:{token.mint}", "jupiter", fetch)
        data = {"amount": amount, **quote}
        if quote.get("status") != 200:
            return self.fail(f"拿不到卖出报价（HTTP {quote.get('status')}）", **data)
        if not quote.get("hops") or not quote.get("out_amount"):
            return self.fail("报价里没有卖出路由", **data)
        return self.ok(
            f"有卖出报价（{quote['hops']} 段路由）；注意：有路由不代表一定能卖出", **data
        )
