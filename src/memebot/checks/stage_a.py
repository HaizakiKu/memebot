"""阶段 A 检查：零 RPC 成本，只用建币事件里已有的信息和本地数据库（需求 §8）。

这些检查最先执行，能筛掉大部分币，从而节省后面的行情和链上请求（负责人已确认的额度策略）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, field_validator

from memebot.checks.base import BaseCheck, CheckContext
from memebot.core.registry import PluginParams, register
from memebot.core.types import CheckResult, Stage, TokenEvent

# 建币事件里 quote_mint 为"全 1 地址"（系统程序 / 默认地址）表示用 SOL 报价（pump 官方 IDL 约定）；
# 包装 SOL（WSOL）也视为 SOL
SOL_QUOTE_MINTS = frozenset(
    {"11111111111111111111111111111111", "So11111111111111111111111111111111111111112"}
)


def _raw(token: TokenEvent) -> Mapping[str, Any]:
    return token.raw if isinstance(token.raw, Mapping) else {}


@register("check", "age_window")
class AgeWindowCheck(BaseCheck):
    """币龄（现在 - 链上建币时间）在设定范围内。没有链上时间时用"发现时间"代替。"""

    stage = Stage.A
    cost = 0

    class Params(PluginParams):
        min_age_s: float = Field(0.0, ge=0, description="最小币龄（秒）")
        max_age_s: float = Field(300.0, gt=0, description="最大币龄（秒）：太老的币不再追")

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        born = token.created_ts if token.created_ts is not None else token.detected_ts
        # 链上时间以秒为单位、且与本机时钟可能有几秒偏差，可能出现负数，按 0 处理
        age = max(0.0, ctx.now() - born)
        data = {"age_s": round(age, 3), "born_from": "chain" if token.created_ts else "detected"}
        if age < self.params.min_age_s:
            return self.fail(f"币龄 {age:.0f} 秒，低于下限 {self.params.min_age_s:.0f} 秒", **data)
        if age > self.params.max_age_s:
            return self.fail(f"币龄 {age:.0f} 秒，超过上限 {self.params.max_age_s:.0f} 秒", **data)
        return self.ok(f"币龄 {age:.0f} 秒", **data)


@register("check", "name_filter")
class NameFilterCheck(BaseCheck):
    """名称 / 符号黑名单（正则，不区分大小写），用于拦截冒牌币、测试币等。"""

    stage = Stage.A
    cost = 0

    class Params(PluginParams):
        patterns: list[str] = Field(
            default_factory=list, description="正则表达式列表；名称或符号匹配任意一个就拒绝"
        )
        require_name: bool = Field(False, description="名称和符号都为空时是否拒绝")

        @field_validator("patterns")
        @classmethod
        def _compile(cls, v: list[str]) -> list[str]:
            for p in v:
                try:
                    re.compile(p)
                except re.error as e:
                    raise ValueError(f"正则表达式 {p!r} 无效：{e}") from e
            return v

    params: Params

    def __init__(self, params: Params, **deps: Any) -> None:
        super().__init__(params, **deps)
        self._compiled = [re.compile(p, re.IGNORECASE) for p in params.patterns]

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        fields = {"name": token.name.strip(), "symbol": token.symbol.strip()}
        if not any(fields.values()):
            if self.params.require_name:
                return self.fail("没有名称和符号", **fields)
            return self.ok("来源没有提供名称和符号，跳过", **fields)
        for rx in self._compiled:
            for field_name, value in fields.items():
                if value and rx.search(value):
                    return self.fail(
                        f"{field_name} 匹配黑名单 {rx.pattern!r}", matched=rx.pattern, **fields
                    )
        return self.ok("名称和符号不在黑名单中", **fields)


@register("check", "creator_history")
class CreatorHistoryCheck(BaseCheck):
    """同一创建者在本地数据库里已经发过很多币则拒绝（典型的批量发币）。

    局限：只统计本系统自己发现并记录过的币（运行之前的历史不知道）。
    """

    stage = Stage.A
    cost = 0
    uses = frozenset({"db"})

    class Params(PluginParams):
        max_prior_tokens: int = Field(2, ge=0, description="之前最多允许发过几个币")
        when_unknown: Literal["pass", "reject"] = Field(
            "pass", description="来源没有提供创建者时：pass 放行 / reject 拒绝"
        )

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        count = await ctx.creator_token_count()
        if count is None:
            if self.params.when_unknown == "reject":
                return self.no_data("来源没有提供创建者")
            return self.ok("来源没有提供创建者，跳过")
        data = {"creator": token.creator, "prior_tokens": count}
        if count > self.params.max_prior_tokens:
            return self.fail(
                f"创建者之前已发过 {count} 个币（上限 {self.params.max_prior_tokens}）", **data
            )
        return self.ok(f"创建者之前发过 {count} 个币", **data)


@register("check", "sol_quote")
class SolQuoteCheck(BaseCheck):
    """只接受用 SOL 报价的币（负责人决定：非 SOL 报价默认拒绝）。

    原因：价格单位不同；pump 的手续费公式（阶段 3 模拟成交要用）只支持 SOL 报价。
    """

    stage = Stage.A
    cost = 0

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        quote = _raw(token).get("quote_mint")
        if quote is None:
            return self.ok("来源没有提供报价币信息，跳过", quote_mint=None)
        if str(quote) in SOL_QUOTE_MINTS:
            return self.ok("SOL 报价", quote_mint=str(quote))
        return self.fail("非 SOL 报价", quote_mint=str(quote))


@register("check", "mayhem_mode")
class MayhemModeCheck(BaseCheck):
    """Mayhem 模式的币：打上 "mayhem" 标记单独统计；默认不交易（负责人决定）。

    Mayhem 币的总量是普通币的 2 倍，且有官方代理账户参与交易，行为与普通币不同。
    """

    stage = Stage.A
    cost = 0

    class Params(PluginParams):
        action: Literal["reject", "tag_only"] = Field(
            "reject", description="reject：拒绝（仍打标记）；tag_only：只打标记、放行"
        )

    params: Params

    def tags_for(self, token: TokenEvent) -> set[str]:
        return {"mayhem"} if _raw(token).get("is_mayhem_mode") else set()

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        flag = _raw(token).get("is_mayhem_mode")
        if flag is None:
            return self.ok("来源没有提供 Mayhem 标记，跳过", is_mayhem_mode=None)
        if not flag:
            return self.ok("普通币（非 Mayhem）", is_mayhem_mode=False)
        ctx.tags.add("mayhem")
        if self.params.action == "reject":
            return self.fail("Mayhem 模式（默认不交易，单独统计）", is_mayhem_mode=True)
        return self.ok("Mayhem 模式（只打标记）", is_mayhem_mode=True)
