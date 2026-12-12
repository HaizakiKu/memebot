"""模拟券商 PaperBroker（需求 §11）：尽量真实，宁可悲观。

一笔订单的模拟过程：
1. 成交时刻 = 意图产生时刻 + 延迟（买入：执行延迟；卖出：卖出延迟），在这个时刻**读一次价格**
   （与其他读价合并批量；结果写进事件日志，重放时原样取回）；
2. 用固定随机种子 + 订单 id 决定这笔是否**失败**、是否**被抢跑**（同一订单永远得到同样的结果）：
   - 失败：只付网络费和优先费，没有成交；
   - 被抢跑：额外再加 `frontrun_extra_bps` 的不利滑点；
3. 按联合曲线公式（或毕业后的 DexScreener 价格）计算成交数量和平台手续费，
   再加上成交模型给的额外滑点；
4. 记账：网络费、优先费、代币账户租金（第一次买入时押，卖光关闭账户时退回）。

本模块不发送任何交易，不接触任何私钥。
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.types import (
    ApprovedOrder,
    Fill,
    FillStatus,
    Position,
    PositionStatus,
    PricePoint,
    RiskState,
    Side,
    lamports_to_sol,
    make_id,
    sol_to_lamports,
)
from memebot.execution.base import FillModel
from memebot.execution.pricing import (
    Execution,
    PricingError,
    liquidity_sol,
    price_buy,
    price_sell,
)
from memebot.tracking.prices import PriceRead, PriceService

log = get_logger(__name__)


class PaperSettings(BaseModel):
    """模拟成交的成本假设（config.yaml 的 `paper` 段）。报告会原样展示这些假设。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    starting_balance_sol: float = Field(10.0, gt=0, description="每个模拟账户的初始余额（SOL）")
    exec_latency_s: float = Field(
        2.0, ge=0, description="从筛选通过到买入成交的延迟（秒）：下单、发送、上链"
    )
    exit_delay_s: float = Field(2.0, ge=0, description="从触发卖出到成交的延迟（秒）")
    fill_tolerance_s: float = Field(
        0.0,
        ge=0,
        description=(
            "成交读价允许晚多少秒（>0 时可与更多读价合并，但实际延迟会相应变长；"
            "0 = 到点立即读，只与当时已在排队的读价合并）"
        ),
    )
    network_fee_lamports: int = Field(
        5000, ge=0, description="网络基础费：每个签名 5000 lamports（Anza fee-structure 源码）"
    )
    priority_fee_lamports: int = Field(
        1_000_000, ge=0, description="每笔交易的优先费（lamports），默认 0.001 SOL，偏悲观"
    )
    ata_rent_lamports: int = Field(
        2_074_080,
        ge=0,
        description="代币账户租金：Token-2022 关联代币账户 170 字节，(128+170)×6960 lamports",
    )
    refund_rent_on_close: bool = Field(True, description="卖光后关闭代币账户、退回租金")
    failure_rate: float = Field(0.05, ge=0, le=1, description="交易失败概率（失败只付网络费）")
    frontrun_rate: float = Field(0.10, ge=0, le=1, description="被抢跑的概率")
    frontrun_extra_bps: float = Field(300.0, ge=0, description="被抢跑时额外的不利滑点（基点）")
    post_migration_fee_bps: int = Field(
        125, ge=0, le=10_000, description="毕业后（DexScreener 价格）按多少手续费计；TODO(需核实)"
    )
    fallback_protocol_fee_bps: int = Field(
        95, ge=0, description="读不到链上费率时的协议费（录制时链上实际值）"
    )
    fallback_creator_fee_bps: int = Field(
        30, ge=0, description="读不到链上费率时的创作者费（录制时链上实际值）"
    )
    seed: int = Field(20261212, description="随机种子：失败/抢跑的抽样可复现")


@dataclass
class AccountBook:
    """一个模拟账户的账本。"""

    name: str
    balance: int
    open: dict[str, Position] = field(default_factory=dict)  # mint → 持仓
    closed: list[Position] = field(default_factory=list)
    realized_by_day: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    last_buy_ts: dict[str, float] = field(default_factory=dict)
    fills: int = 0
    failed: int = 0
    fees_paid: int = 0


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


class PaperBroker:
    """模拟券商。账户之间互不影响（延迟扫描时每个延迟档位是一个账户）。"""

    def __init__(
        self,
        settings: PaperSettings,
        prices: PriceService,
        fill_model: FillModel,
        clock: Clock,
        *,
        accounts: Mapping[str, float],
        on_fill: Callable[[Fill], None] | None = None,
        on_position: Callable[[Position], None] | None = None,
    ) -> None:
        """accounts：账户名 → 买入延迟（秒，从意图产生时刻算起）。"""
        if not accounts:
            raise ValueError("至少要有一个模拟账户")
        self.settings = settings
        self._prices = prices
        self._fill_model = fill_model
        self._clock = clock
        self._entry_delay = dict(accounts)
        self._books = {
            name: AccountBook(name, sol_to_lamports(settings.starting_balance_sol))
            for name in accounts
        }
        self._on_fill = on_fill
        self._on_position = on_position
        self._exiting: set[str] = set()  # 已发出卖单、还没成交的持仓
        # 已批准、还没成交的买单：(账户, 币) → 预估占用的资金。风控据此防止重复买入和超额。
        self._pending_buys: dict[tuple[str, str], int] = {}
        self._entry_cost: dict[str, int] = {}  # 持仓 id → 开仓时的成本（不含之后卖出失败的费用）

    # ---- 查询 ----

    @property
    def accounts(self) -> list[str]:
        return list(self._books)

    def book(self, account: str) -> AccountBook:
        return self._books[account]

    def balance(self, account: str) -> int:
        return self._books[account].balance

    def positions(self, account: str | None = None) -> list[Position]:
        books = [self._books[account]] if account else list(self._books.values())
        return [p for b in books for p in b.open.values()]

    def open_for_mint(self, mint: str) -> list[Position]:
        return [b.open[mint] for b in self._books.values() if mint in b.open]

    def has_open(self, mint: str) -> bool:
        return any(mint in b.open for b in self._books.values())

    def exit_pending(self, position_id: str) -> bool:
        return position_id in self._exiting

    def note_buy_intent(self, account: str, mint: str, ts: float) -> None:
        """风控冷却期用：记录买入意图时刻（不管最后是否成交）。"""
        self._books[account].last_buy_ts[mint] = ts

    def risk_state(self, account: str, now: float, *, kill_switch: bool) -> RiskState:
        b = self._books[account]
        pending = {m: c for (a, m), c in self._pending_buys.items() if a == account}
        return RiskState(
            account=account,
            now=now,
            balance_lamports=b.balance - sum(pending.values()),
            open_mints=frozenset(b.open) | frozenset(pending),
            realized_today_lamports=b.realized_by_day.get(_day(now), 0),
            last_buy_ts=dict(b.last_buy_ts),
            kill_switch=kill_switch,
        )

    def estimated_buy_cost(self, buy_lamports: int) -> int:
        """风控检查余额用：买入金额 + 估计的平台费（按 2% 粗估）+ 网络费 + 优先费 + 租金。"""
        s = self.settings
        return (
            buy_lamports
            + buy_lamports * 2 // 100
            + s.network_fee_lamports
            + s.priority_fee_lamports
            + s.ata_rent_lamports
        )

    def observe(self, position: Position, point: PricePoint | None, now: float) -> Position:
        """持仓监控看到新价格：更新持仓期间的最高价（移动止损用）。"""
        if point is None or point.price_sol is None:
            return position
        book = self._books[position.account]
        cur = book.open.get(position.mint)
        if cur is None or cur.position_id != position.position_id:
            return position
        if cur.peak_price_sol is None or point.price_sol > cur.peak_price_sol:
            cur = replace(cur, peak_price_sol=point.price_sol, updated_ts=now)
            book.open[position.mint] = cur
            if self._on_position is not None:
                self._on_position(cur)
        return cur

    # ---- 下单 ----

    async def submit(self, order: ApprovedOrder) -> Fill:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("PaperBroker.submit 只接受 ApprovedOrder（必须先经过风控）")
        intent = order.intent
        if intent.account not in self._books:
            raise ValueError(f"未知的模拟账户：{intent.account}")
        book = self._books[intent.account]
        position = book.open.get(intent.mint)
        pending_key = (intent.account, intent.mint)
        if intent.side is Side.SELL:
            if position is None:
                raise ValueError("卖出时没有持仓")
            self._exiting.add(position.position_id)
        else:
            if position is not None or pending_key in self._pending_buys:
                raise ValueError("这个账户已持有（或正在买入）这个币")
            self._pending_buys[pending_key] = self.estimated_buy_cost(intent.buy_lamports)
        try:
            delay = (
                self._entry_delay[intent.account]
                if intent.side is Side.BUY
                else self.settings.exit_delay_s
            )
            due = intent.created_ts + delay
            # 先取费率再读成交价：读到成交价之后到记账之间不再有 await，
            # 这样"录下了成交价却没记账"的情况不会出现（重放与实时一致）
            fees = await self._prices.fees(due)
            read = await self._prices.curve(
                f"fill:{order.order_id}",
                intent.mint,
                due=due,
                tolerance_s=self.settings.fill_tolerance_s,
                essential=True,
            )
            fill = self._simulate(order, read, fees, delay, position)
        finally:
            if position is not None:
                self._exiting.discard(position.position_id)
            if intent.side is Side.BUY:
                self._pending_buys.pop(pending_key, None)
        self._apply(order, fill, position, read)
        return fill

    def _simulate(
        self,
        order: ApprovedOrder,
        read: PriceRead,
        fees: object,
        delay: float,
        position: Position | None,
    ) -> Fill:
        s = self.settings
        intent = order.intent
        rng = random.Random(int(make_id("paper", s.seed, order.order_id), 16))
        failed = rng.random() < s.failure_rate
        frontrun = rng.random() < s.frontrun_rate
        point = read.point()
        fill_ts = max(point.ts if point else self._clock.now(), intent.created_ts + delay)
        base = {
            "order_id": order.order_id,
            "mint": intent.mint,
            "side": intent.side,
            "account": intent.account,
            "requested_ts": intent.created_ts,
            "fill_ts": fill_ts,
            "delay_s": fill_ts - intent.created_ts,
            "network_fee_lamports": s.network_fee_lamports,
            "priority_fee_lamports": s.priority_fee_lamports,
        }
        if failed:
            reason = "模拟交易失败（按失败率抽样）"
            return Fill(status=FillStatus.FAILED, failure_reason=reason, **base)
        if intent.side is Side.BUY:
            order_sol = lamports_to_sol(intent.buy_lamports)
            tokens = 0
        else:
            assert position is not None
            tokens = max(1, int(position.token_amount * intent.sell_fraction))
            order_sol = (point.price_sol or 0.0) * tokens / 1e6 if point else 0.0
        extra = self._fill_model.extra_slippage_bps(
            intent.side, order_sol, liquidity_sol(read), exact_curve=read.curve_tradable
        )
        if frontrun:
            extra += s.frontrun_extra_bps
        try:
            ex: Execution
            if intent.side is Side.BUY:
                ex = price_buy(
                    read,
                    intent.buy_lamports,
                    fees,  # type: ignore[arg-type]
                    extra_bps=extra,
                    post_migration_fee_bps=s.post_migration_fee_bps,
                )
            else:
                ex = price_sell(
                    read,
                    tokens,
                    fees,  # type: ignore[arg-type]
                    extra_bps=extra,
                    post_migration_fee_bps=s.post_migration_fee_bps,
                )
        except PricingError as exc:
            reason = f"{exc}（{read.note}）" if read.note else str(exc)
            return Fill(status=FillStatus.FAILED, failure_reason=reason, **base)
        # 租金：买入时新建代币账户要押；卖光且配置为关闭账户时退回
        closing = position is not None and tokens >= position.token_amount
        opening = intent.side is Side.BUY
        rent = s.ata_rent_lamports if opening or (s.refund_rent_on_close and closing) else 0
        note = "被抢跑" if frontrun else ""
        return Fill(
            status=FillStatus.FILLED,
            price_sol=ex.price_sol,
            sol_lamports=ex.sol_lamports,
            token_amount=ex.token_amount,
            trade_fee_lamports=ex.trade_fee_lamports,
            slippage_bps=round(ex.slippage_bps, 4),
            quality=ex.quality,
            failure_reason=note,
            rent_lamports=rent,
            **base,
        )

    # ---- 记账 ----

    def _apply(
        self, order: ApprovedOrder, fill: Fill, position: Position | None, read: PriceRead
    ) -> None:
        intent = order.intent
        book = self._books[intent.account]
        book.balance += fill.net_sol_change_lamports
        day = _day(fill.fill_ts)
        if fill.status is FillStatus.FAILED:
            book.failed += 1
            cost = fill.network_fee_lamports + fill.priority_fee_lamports
            book.fees_paid += cost
            book.realized_by_day[day] -= cost  # 失败交易的费用算作当天亏损
            if position is not None:  # 卖出失败：费用记进这笔持仓的成本
                cur = book.open[intent.mint]
                book.open[intent.mint] = replace(
                    cur, cost_lamports=cur.cost_lamports + cost, updated_ts=fill.fill_ts
                )
                self._emit_position(book.open[intent.mint])
            self._emit_fill(fill)
            return
        book.fills += 1
        book.fees_paid += fill.total_fees_lamports
        if intent.side is Side.BUY:
            point = read.point()
            pos = Position(
                position_id=make_id("pos", intent.account, intent.mint, order.order_id),
                account=intent.account,
                mint=intent.mint,
                status=PositionStatus.OPEN,
                opened_ts=fill.fill_ts,
                token_amount=fill.token_amount,
                cost_lamports=-fill.net_sol_change_lamports,
                entry_price_sol=fill.price_sol,
                peak_price_sol=fill.price_sol,
                updated_ts=fill.fill_ts,
                entry_liquidity_sol=point.liquidity_sol if point else None,
                entry_liquidity_usd=point.liquidity_usd if point else None,
            )
            book.open[intent.mint] = pos
            self._emit_fill(fill)
            self._emit_position(pos)
            return
        assert position is not None
        cur = book.open[intent.mint]
        left = cur.token_amount - fill.token_amount
        proceeds = cur.proceeds_lamports + fill.net_sol_change_lamports
        if left <= 0:
            closed = replace(
                cur,
                status=PositionStatus.CLOSED,
                token_amount=0,
                proceeds_lamports=proceeds,
                closed_ts=fill.fill_ts,
                exit_reason=intent.reason,
                updated_ts=fill.fill_ts,
            )
            del book.open[intent.mint]
            book.closed.append(closed)
            # 已实现盈亏记在平仓当天（失败交易的费用已经单独记过，这里扣掉避免重复）
            book.realized_by_day[day] += closed.realized_pnl_lamports + self._failed_cost(cur)
            self._emit_fill(fill)
            self._emit_position(closed)
            return
        cur = replace(cur, token_amount=left, proceeds_lamports=proceeds, updated_ts=fill.fill_ts)
        book.open[intent.mint] = cur
        self._emit_fill(fill)
        self._emit_position(cur)

    def _failed_cost(self, pos: Position) -> int:
        """持仓成本里"卖出失败付的费用"（已在失败当天计入亏损）。"""
        return pos.cost_lamports - self._entry_cost.get(pos.position_id, pos.cost_lamports)

    def _emit_fill(self, fill: Fill) -> None:
        if self._on_fill is not None:
            self._on_fill(fill)

    def _emit_position(self, pos: Position) -> None:
        if pos.status is PositionStatus.OPEN and pos.position_id not in self._entry_cost:
            self._entry_cost[pos.position_id] = pos.cost_lamports
        if self._on_position is not None:
            self._on_position(pos)
