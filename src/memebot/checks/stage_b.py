"""阶段 B 检查：行情接口（DexScreener，免费、按 30 个币合并成一次请求）（需求 §8）。

四个检查共用同一份快照（`ctx.market()`）。DexScreener 收录新币有延迟：查不到时每隔
`filter.market_retry_s` 秒再查，最多等 `filter.market_max_wait_s` 秒；仍查不到就以
"无数据"（NO_DATA）拒绝，并在漏斗里单独计数——报告要提示这会带来**选择偏差**
（被收录得快的币不一定代表全体新币）。

DexScreener 的成交量 / 买卖笔数只有固定窗口（5 分钟 m5、1 小时 h1……）。新币刚出现时，
h1 窗口就等于"上线以来全部"，所以默认用 h1。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, model_validator

from memebot.checks.base import BaseCheck, CheckContext
from memebot.core.registry import PluginParams, register
from memebot.core.types import CheckResult, Snapshot, Stage, TokenEvent

Window = Literal["m5", "h1"]


async def _snapshot(
    check: BaseCheck, ctx: CheckContext
) -> tuple[Snapshot | None, CheckResult | None]:
    info = await ctx.market()
    if info.snapshot is None:
        return None, check.no_data(
            f"DexScreener 无数据（查了 {info.attempts} 次，等了 {info.waited_s:.0f} 秒）",
            attempts=info.attempts,
            waited_s=round(info.waited_s, 3),
        )
    return info.snapshot, None


def _volume(snap: Snapshot, window: Window) -> float | None:
    if window == "m5":
        return snap.volume_usd
    value = snap.extra.get("volume_h1_usd")
    return float(value) if value is not None else None


def _sells(snap: Snapshot, window: Window) -> tuple[int | None, int | None]:
    if window == "m5":
        return snap.buys, snap.sells
    txns = snap.extra.get("txns_h1")
    if not isinstance(txns, Mapping):
        return None, None
    buys, sells = txns.get("buys"), txns.get("sells")
    return (int(buys) if buys is not None else None, int(sells) if sells is not None else None)


def _common(snap: Snapshot) -> dict[str, Any]:
    return {"snapshot_ts": snap.ts, "dex_id": snap.extra.get("dex_id")}


@register("check", "liquidity_min")
class LiquidityMinCheck(BaseCheck):
    """最低流动性（美元）。

    注意（真实数据，见 docs/VERIFICATION.md 第 5 节）：DexScreener 对还在联合曲线上的 pump 币
    **不提供 liquidity 字段**。`when_missing: pass` 时这种情况放行，由阶段 C 的
    `curve_liquidity_min`（读联合曲线里真实的 SOL 储备）把关。
    """

    stage = Stage.B
    cost = 1
    uses = frozenset({"dex"})

    class Params(PluginParams):
        min_usd: float = Field(5000.0, ge=0, description="最低流动性（美元）")
        when_missing: Literal["pass", "reject"] = Field(
            "pass", description="DexScreener 没给流动性时：pass 放行（交给链上检查）/ reject 拒绝"
        )

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        snap, early = await _snapshot(self, ctx)
        if early is not None:
            return early
        assert snap is not None
        data = {**_common(snap), "liquidity_usd": snap.liquidity_usd}
        if snap.liquidity_usd is None:
            if self.params.when_missing == "pass":
                return self.ok("DexScreener 未提供流动性（联合曲线阶段常见），交给链上检查", **data)
            return self.no_data("DexScreener 未提供流动性", **data)
        if snap.liquidity_usd < self.params.min_usd:
            return self.fail(
                f"流动性 ${snap.liquidity_usd:,.0f} 低于 ${self.params.min_usd:,.0f}", **data
            )
        return self.ok(f"流动性 ${snap.liquidity_usd:,.0f}", **data)


@register("check", "volume_min")
class VolumeMinCheck(BaseCheck):
    """最低成交量（美元，按 DexScreener 的统计窗口）。"""

    stage = Stage.B
    cost = 1
    uses = frozenset({"dex"})

    class Params(PluginParams):
        min_usd: float = Field(1000.0, ge=0, description="最低成交量（美元）")
        window: Window = Field("h1", description="统计窗口：m5（5 分钟）或 h1（1 小时）")

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        snap, early = await _snapshot(self, ctx)
        if early is not None:
            return early
        assert snap is not None
        vol = _volume(snap, self.params.window)
        data = {**_common(snap), "window": self.params.window, "volume_usd": vol}
        if vol is None:
            return self.no_data(f"DexScreener 没有 {self.params.window} 成交量", **data)
        if vol < self.params.min_usd:
            return self.fail(
                f"{self.params.window} 成交量 ${vol:,.0f} 低于 ${self.params.min_usd:,.0f}", **data
            )
        return self.ok(f"{self.params.window} 成交量 ${vol:,.0f}", **data)


@register("check", "has_real_sells")
class HasRealSellsCheck(BaseCheck):
    """出现过卖出（只有买、没有卖是危险信号：可能卖不掉）。

    局限：只能看到"有卖出交易"，分辨不出是不是开发者自己的账户在刷；有卖出也不代表你一定能卖。
    """

    stage = Stage.B
    cost = 1
    uses = frozenset({"dex"})

    class Params(PluginParams):
        min_sells: int = Field(1, ge=1, description="至少几笔卖出")
        window: Window = Field("h1", description="统计窗口：m5 或 h1")

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        snap, early = await _snapshot(self, ctx)
        if early is not None:
            return early
        assert snap is not None
        buys, sells = _sells(snap, self.params.window)
        data = {**_common(snap), "window": self.params.window, "buys": buys, "sells": sells}
        if sells is None:
            return self.no_data(f"DexScreener 没有 {self.params.window} 买卖笔数", **data)
        if sells < self.params.min_sells:
            return self.fail(
                f"{self.params.window} 内卖出 {sells} 笔（买入 {buys} 笔），少于 "
                f"{self.params.min_sells} 笔",
                **data,
            )
        return self.ok(f"{self.params.window} 内卖出 {sells} 笔、买入 {buys} 笔", **data)


@register("check", "mcap_range")
class McapRangeCheck(BaseCheck):
    """市值（美元）在范围内。"""

    stage = Stage.B
    cost = 1
    uses = frozenset({"dex"})

    class Params(PluginParams):
        min_usd: float = Field(0.0, ge=0, description="最低市值（美元）")
        max_usd: float = Field(1_000_000.0, gt=0, description="最高市值（美元）")

        @model_validator(mode="after")
        def _order(self) -> McapRangeCheck.Params:
            if self.min_usd >= self.max_usd:
                raise ValueError("min_usd 必须小于 max_usd")
            return self

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        snap, early = await _snapshot(self, ctx)
        if early is not None:
            return early
        assert snap is not None
        mcap = snap.market_cap_usd
        data = {**_common(snap), "market_cap_usd": mcap}
        if mcap is None:
            return self.no_data("DexScreener 没有市值", **data)
        if mcap < self.params.min_usd:
            return self.fail(f"市值 ${mcap:,.0f} 低于 ${self.params.min_usd:,.0f}", **data)
        if mcap > self.params.max_usd:
            return self.fail(f"市值 ${mcap:,.0f} 高于 ${self.params.max_usd:,.0f}", **data)
        return self.ok(f"市值 ${mcap:,.0f}", **data)
