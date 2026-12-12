"""结果跟踪：不管策略怎么交易，固定地测量"假设在锚点买入、持有到各检查点再卖出"的净收益。

用途：评估筛选规则本身选出来的币好不好（与策略的止盈止损分开）。
阶段 3 第一步只跟踪"通过筛选"的币（grp="passed"）；第二步加对照组（grp="control"）。

- 锚点 = 发现时刻 + anchor_s（默认 90 秒）。这个时刻晚于几乎所有筛选结论；
  如果结论比锚点还晚，就在结论出来时读，并标"锚点迟到"。
- 检查点：锚点后 1 分钟 / 5 分钟 / 30 分钟 / 60 分钟 / 24 小时，各有允许误差（越往后越宽）。
  读价晚于允许窗口的记为"错过"，不拿更晚的价格冒充。
- 成交和手续费用与模拟券商相同的算法（曲线精确公式 + 成交模型的额外滑点 + 网络费、
  优先费、代币账户租金），但不抽样失败和抢跑（只测币本身的走势）。
- 归零/跑路判定：价格比锚点跌了 rug_price_drop_pct%，或曲线里的 SOL 少了 rug_liquidity_drop_pct%。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from memebot.checks.calls import ReplayMissing
from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.types import Side, TokenEvent, sol_to_lamports
from memebot.execution.base import FillModel
from memebot.execution.paper import PaperSettings
from memebot.execution.pricing import (
    Execution,
    PricingError,
    liquidity_sol,
    price_buy,
    price_sell,
)
from memebot.tracking.prices import Fees, PriceRead, PriceService

log = get_logger(__name__)


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    after_s: float = Field(gt=0, description="锚点之后多少秒")
    tolerance_s: float = Field(ge=0, description="允许晚多少秒读到")


DEFAULT_CHECKPOINTS = (
    Checkpoint(label="1m", after_s=60, tolerance_s=15),
    Checkpoint(label="5m", after_s=300, tolerance_s=60),
    Checkpoint(label="30m", after_s=1800, tolerance_s=300),
    Checkpoint(label="60m", after_s=3600, tolerance_s=600),
    Checkpoint(label="24h", after_s=86400, tolerance_s=3600),
)


class OutcomeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    anchor_s: float = Field(90.0, ge=0, description="锚点：发现后多少秒假设买入")
    anchor_tolerance_s: float = Field(5.0, ge=0)
    checkpoints: tuple[Checkpoint, ...] = DEFAULT_CHECKPOINTS
    size_sol: float = Field(0.1, gt=0, description="假设买入多少 SOL（用于计算冲击和固定成本）")
    rug_price_drop_pct: float = Field(90.0, gt=0, le=100)
    rug_liquidity_drop_pct: float = Field(80.0, gt=0, le=100)


class OutcomeTracker:
    def __init__(
        self,
        prices: PriceService,
        clock: Clock,
        settings: OutcomeSettings,
        *,
        paper: PaperSettings,
        fill_model: FillModel,
        on_outcome: Callable[[dict[str, Any]], None],
    ) -> None:
        self._prices = prices
        self._clock = clock
        self.settings = settings
        self._paper = paper
        self._fill_model = fill_model
        self._on_outcome = on_outcome
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self.rows = 0
        self.results: list[dict[str, Any]] = []  # 本次运行的结果（用于结束时的汇总）

    def track(self, token: TokenEvent, grp: str, details: dict[str, Any] | None = None) -> None:
        key = (grp, token.mint)
        if not self.settings.enabled or key in self._tasks:
            return
        self._tasks[key] = asyncio.ensure_future(self._run(token, grp, dict(details or {})))

    @property
    def active(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    # ---- 成本模型（与模拟券商一致，不含失败和抢跑抽样）----

    def _extra_bps(self, side: Side, order_sol: float, read: PriceRead) -> float:
        return self._fill_model.extra_slippage_bps(
            side, order_sol, liquidity_sol(read), exact_curve=read.curve_tradable
        )

    def _buy_cost(self, ex: Execution) -> int:
        p = self._paper
        return (
            ex.sol_lamports
            + ex.trade_fee_lamports
            + p.network_fee_lamports
            + p.priority_fee_lamports
            + p.ata_rent_lamports
        )

    def _sell_proceeds(self, ex: Execution) -> int:
        p = self._paper
        rent = p.ata_rent_lamports if p.refund_rent_on_close else 0
        return (
            ex.sol_lamports
            - ex.trade_fee_lamports
            - p.network_fee_lamports
            - p.priority_fee_lamports
            + rent
        )

    # ---- 跟踪流程 ----

    def _row(
        self, token: TokenEvent, grp: str, label: str, planned: float, read: PriceRead | None
    ) -> dict[str, Any]:
        point = read.point() if read is not None else None
        return {
            "mint": token.mint,
            "grp": grp,
            "label": label,
            "planned_ts": planned,
            "read_ts": point.ts if point else None,
            "price_sol": point.price_sol if point else None,
            "liquidity_sol": point.liquidity_sol if point else None,
            "liquidity_usd": point.liquidity_usd if point else None,
            "quality": str(point.quality) if point else "",
            "source": point.source if point else "",
            "migrated": bool(read and read.migrated),
            "net_return": None,
            "rugged": False,
            "note": "",
            "details": {},
        }

    def _emit(self, row: dict[str, Any]) -> None:
        self.rows += 1
        self.results.append(row)
        self._on_outcome(row)

    async def _run(self, token: TokenEvent, grp: str, extra: dict[str, Any]) -> None:
        s = self.settings
        mint = token.mint
        try:
            planned = token.detected_ts + s.anchor_s
            now = self._clock.now()
            late = max(0.0, now - planned)
            due = max(planned, now)
            fees = await self._prices.fees(due)
            read = await self._prices.curve(
                f"out:{grp}:{mint}:anchor",
                mint,
                due=due,
                tolerance_s=s.anchor_tolerance_s,
                essential=True,
            )
            row = self._row(token, grp, "anchor", planned, read)
            notes = []
            if late > s.anchor_tolerance_s:
                notes.append(f"锚点迟到 {late:.1f} 秒")
            if read.note:
                notes.append(read.note)
            buy: Execution | None = None
            buy_lamports = sol_to_lamports(s.size_sol)
            try:
                buy = price_buy(
                    read,
                    buy_lamports,
                    fees,
                    extra_bps=self._extra_bps(Side.BUY, s.size_sol, read),
                    post_migration_fee_bps=self._paper.post_migration_fee_bps,
                )
            except PricingError as exc:
                notes.append(f"锚点无法估算买入：{exc}")
            cost = self._buy_cost(buy) if buy is not None else None
            row["note"] = "；".join(notes)
            row["details"] = {
                **extra,
                "late_s": round(late, 3),
                "fees_source": fees.source,
                "buy_cost_lamports": cost,
                "tokens": buy.token_amount if buy else None,
                "buy_slippage_bps": round(buy.slippage_bps, 3) if buy else None,
            }
            self._emit(row)
            anchor_point = read.point()
            if buy is None or anchor_point is None or cost is None:
                return  # 锚点没有价格：后面的检查点没有意义
            anchor_ts = anchor_point.ts
            anchor_liq = anchor_point.liquidity_sol
            for cp in s.checkpoints:
                cp_due = anchor_ts + cp.after_s
                cp_fees = await self._prices.fees(cp_due)  # 先取费率：读价之后不再有 await
                read = await self._prices.curve(
                    f"out:{grp}:{mint}:{cp.label}",
                    mint,
                    due=cp_due,
                    tolerance_s=cp.tolerance_s,
                    essential=True,
                )
                self._emit(
                    self._checkpoint_row(
                        token,
                        grp,
                        cp,
                        cp_due,
                        read,
                        cp_fees,
                        buy,
                        cost,
                        anchor_point.price_sol,
                        anchor_liq,
                    )
                )
        except ReplayMissing:
            return  # 重放：事件日志到头了
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("结果跟踪出错：%s", mint)

    def _checkpoint_row(
        self,
        token: TokenEvent,
        grp: str,
        cp: Checkpoint,
        due: float,
        read: PriceRead,
        fees: Fees,
        buy: Execution,
        cost: int,
        anchor_price: float | None,
        anchor_liq: float | None,
    ) -> dict[str, Any]:
        s = self.settings
        row = self._row(token, grp, cp.label, due, read)
        point = read.point()
        notes = [read.note] if read.note else []
        details: dict[str, Any] = {}
        if point is None:
            notes.append("无价格")
        elif point.ts > due + cp.tolerance_s + 1e-9:
            # 晚于允许窗口：记为"错过"，不拿更晚的价格冒充这个检查点
            notes.append(f"错过（晚了 {point.ts - due:.1f} 秒）")
            details["late_price_sol"] = point.price_sol
            row["price_sol"] = None
        else:
            try:
                sell = price_sell(
                    read,
                    buy.token_amount,
                    fees,
                    extra_bps=self._extra_bps(
                        Side.SELL, (point.price_sol or 0.0) * buy.token_amount / 1e6, read
                    ),
                    post_migration_fee_bps=self._paper.post_migration_fee_bps,
                )
                proceeds = self._sell_proceeds(sell)
                row["net_return"] = proceeds / cost - 1.0
                details.update(proceeds_lamports=proceeds, sell_slippage_bps=sell.slippage_bps)
            except PricingError as exc:
                notes.append(f"无法估算卖出：{exc}")
        if point is not None and anchor_price:
            price_drop = (1.0 - (point.price_sol or 0.0) / anchor_price) * 100.0
            liq_drop = (
                (1.0 - point.liquidity_sol / anchor_liq) * 100.0
                if anchor_liq and point.liquidity_sol is not None
                else None
            )
            row["rugged"] = price_drop >= s.rug_price_drop_pct or (
                liq_drop is not None and liq_drop >= s.rug_liquidity_drop_pct
            )
        row["note"] = "；".join(notes)
        row["details"] = details
        return row

    def tasks(self) -> list[asyncio.Task[None]]:
        return [t for t in self._tasks.values() if not t.done()]

    async def aclose(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
