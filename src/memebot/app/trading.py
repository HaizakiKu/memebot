"""模拟交易引擎（阶段 3）：把筛选结论接到 策略 → 风控 → 模拟券商 → 持仓监控 上。

流程（每一步都写进数据库）：
1. 筛选流水线出结论（on_decision）。通过的币同时交给"结果跟踪"（固定检查点测量）。
2. 策略决定要不要买 → 交易意图（signals 表）。
3. 读急停文件（经 CallLog 记录，重放一致）→ 风控审批（decisions 表，风控层）→
   批准的订单（orders 表）→ 模拟券商成交（fills 表）→ 持仓（positions 表）。
4. 买入成交后开始持仓监控；每拿到一个价格点，就让策略判断是否卖出，卖出同样经过风控。

所有读价都经过 CallLog，所以重放时不联网，结果与实时一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import statistics
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from memebot.checks.calls import CallLog, ReplayMissing
from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.types import (
    CheckResult,
    Decision,
    DecisionOutcome,
    FillStatus,
    OrderIntent,
    Position,
    PricePoint,
    Rejection,
    Side,
    TokenEvent,
    lamports_to_sol,
)
from memebot.execution.paper import PaperBroker
from memebot.risk.manager import RiskManager
from memebot.storage.sqlite import SqliteRepository
from memebot.strategy.base import Strategy
from memebot.tracking.monitor import MonitorSettings, PositionMonitor
from memebot.tracking.outcomes import OutcomeTracker
from memebot.tracking.prices import PriceRead, PriceService

log = get_logger(__name__)

MIN_SAMPLE = 30  # 少于这个笔数时，统计结果只作参考
_LABEL_ORDER = {"anchor": 0, "1m": 1, "5m": 2, "30m": 3, "60m": 4, "24h": 5}


@dataclass
class TradingStats:
    buy_signals: int = 0
    sell_signals: int = 0
    approved: int = 0
    rejected_by: Counter[str] = field(default_factory=Counter)
    fills: int = 0
    failed_fills: int = 0
    replay_missing: int = 0
    errors: int = 0


class TradingEngine:
    def __init__(
        self,
        *,
        account: str,
        strategy: Strategy,
        risk: RiskManager,
        broker: PaperBroker,
        prices: PriceService,
        monitor_settings: MonitorSettings,
        outcomes: OutcomeTracker | None,
        calls: CallLog,
        clock: Clock,
        repo: SqliteRepository,
        stop_file: Path | None,
    ) -> None:
        self.account = account
        self.strategy = strategy
        self.risk = risk
        self.broker = broker
        self.prices = prices
        self.outcomes = outcomes
        self._calls = calls
        self._clock = clock
        self._repo = repo
        self._stop_file = stop_file
        self.monitor = PositionMonitor(
            prices, clock, monitor_settings, has_open=broker.has_open, on_point=self._on_point
        )
        self._tasks: set[asyncio.Task[None]] = set()
        self._selling: set[str] = set()  # 已产生卖出意图、还没处理完的持仓
        self.stats = TradingStats()

    # ---- 入口：筛选结论 ----

    def on_decision(
        self, token: TokenEvent, decision: Decision, _results: list[CheckResult]
    ) -> None:
        if decision.outcome is not DecisionOutcome.ACCEPT:
            return
        if self.outcomes is not None:
            self.outcomes.track(token, "passed", {"tags": decision.details.get("tags", [])})
        intent = self.strategy.on_token(
            token, decision, account=self.account, created_ts=decision.ts
        )
        if intent is not None:
            self.stats.buy_signals += 1
            self._spawn(self._execute(intent))

    # ---- 持仓监控回调 ----

    def _on_point(self, mint: str, point: PricePoint | None, _read: PriceRead, now: float) -> None:
        for pos in self.broker.open_for_mint(mint):
            pos = self.broker.observe(pos, point, now)
            if pos.position_id in self._selling or self.broker.exit_pending(pos.position_id):
                continue
            intent = self.strategy.on_position(pos, point, now)
            if intent is not None:
                self.stats.sell_signals += 1
                self._selling.add(pos.position_id)
                self._spawn(self._execute(intent, pos))

    # ---- 执行：急停 → 风控 → 成交 ----

    async def _kill_switch(self, intent: OrderIntent) -> bool:
        stop_file = self._stop_file

        async def read() -> bool:
            return bool(stop_file is not None and stop_file.exists())

        value, _ = await self._calls.call(f"stop:{intent.intent_id}", read)
        return bool(value)

    async def _execute(self, intent: OrderIntent, position: Position | None = None) -> None:
        try:
            self._repo.save_signal(intent)
            kill = await self._kill_switch(intent) if intent.side is Side.BUY else False
            state = self.broker.risk_state(intent.account, self._clock.now(), kill_switch=kill)
            out = self.risk.approve(intent, state)
            if isinstance(out, Rejection):
                self.stats.rejected_by[out.rule] += 1
                return
            self.stats.approved += 1
            self._repo.save_order(out)
            if intent.side is Side.BUY:
                self.broker.note_buy_intent(intent.account, intent.mint, intent.created_ts)
            fill = await self.broker.submit(out)
            if fill.status is FillStatus.FILLED:
                self.stats.fills += 1
                if intent.side is Side.BUY:
                    self.monitor.watch(intent.mint)
            else:
                self.stats.failed_fills += 1
        except ReplayMissing:
            self.stats.replay_missing += 1  # 重放：事件日志到头了，或配置改变后需要没录到的数据
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stats.errors += 1
            log.exception("模拟交易出错：%s", intent.mint)
        finally:
            if position is not None:
                self._selling.discard(position.position_id)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- 收尾 ----

    @property
    def busy(self) -> bool:
        return bool(
            self._tasks
            or self.monitor.watching()
            or (self.outcomes is not None and self.outcomes.active)
        )

    async def drain(self) -> None:
        """重放用：等所有交易、监控、结果跟踪自然结束（事件日志到头时它们都会停下）。"""
        while self.busy:
            pending = [*self._tasks, *self.monitor.tasks(), *self._outcome_tasks()]
            if not pending:
                await asyncio.sleep(0)
                continue
            await asyncio.wait(pending, return_when=asyncio.ALL_COMPLETED)

    def _outcome_tasks(self) -> list[asyncio.Task[None]]:
        return self.outcomes.tasks() if self.outcomes is not None else []

    async def aclose(self) -> None:
        """实时收尾：取消还在进行的交易、监控、结果跟踪（未完成的不写半截结果）。"""
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self.monitor.aclose()
        if self.outcomes is not None:
            await self.outcomes.aclose()
        await self.prices.aclose()


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def _max_drawdown(pnls: list[int]) -> int:
    peak = cum = worst = 0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        worst = min(worst, cum - peak)
    return worst


def format_trading_summary(engine: TradingEngine) -> str:
    """模拟盈亏汇总。只是模拟结果，必须同时展示样本量和成本假设。"""
    s = engine.stats
    p = engine.broker.settings
    lines = ["== 模拟交易汇总（paper，模拟结果，不构成任何建议）=="]
    lines.append(
        f"买入意图 {s.buy_signals}，卖出意图 {s.sell_signals}；风控批准 {s.approved}，"
        f"拒绝 {sum(s.rejected_by.values())}"
        + (f"（{dict(s.rejected_by)}）" if s.rejected_by else "")
    )
    if s.replay_missing or s.errors:
        lines.append(f"重放缺少录制数据 {s.replay_missing}，出错 {s.errors}")
    for name in engine.broker.accounts:
        book = engine.broker.book(name)
        closed = sorted(book.closed, key=lambda x: x.closed_ts or 0)
        pnls = [c.realized_pnl_lamports for c in closed]
        total = sum(book.realized_by_day.values())
        lines.append(f"-- 账户 {name}（执行延迟见下方成本假设）--")
        lines.append(
            f"成交 {book.fills} 笔，失败 {book.failed} 笔；已平仓 {len(closed)}，"
            f"仍持有 {len(book.open)}"
        )
        lines.append(
            f"已实现盈亏合计 {lamports_to_sol(total):+.6f} SOL（含失败交易的网络费），"
            f"余额 {lamports_to_sol(book.balance):.6f} SOL，已付费用 "
            f"{lamports_to_sol(book.fees_paid):.6f} SOL"
        )
        if pnls:
            sol = [lamports_to_sol(x) for x in pnls]
            wins = sum(1 for x in pnls if x > 0)
            lines.append(
                f"每笔平均 {statistics.fmean(sol):+.6f} SOL，中位数 {statistics.median(sol):+.6f}"
                f" SOL，胜率 {wins / len(pnls):.1%}，最大回撤 "
                f"{lamports_to_sol(_max_drawdown(pnls)):.6f} SOL"
            )
            reasons = Counter(c.exit_reason.split("：")[0] for c in closed)
            lines.append(f"平仓原因：{dict(reasons)}")
        if book.open:
            cost = sum(x.cost_lamports for x in book.open.values())
            lines.append(f"未平仓成本 {lamports_to_sol(cost):.6f} SOL（未计入已实现盈亏）")
        if len(pnls) < MIN_SAMPLE:
            lines.append(f"样本不足（{len(pnls)} < {MIN_SAMPLE} 笔已平仓），不足以得出结论")
    lines.append(
        "成本假设：执行延迟 "
        f"{p.exec_latency_s} 秒（卖出 {p.exit_delay_s} 秒），网络费 {p.network_fee_lamports}"
        f" + 优先费 {p.priority_fee_lamports} lamports/笔，代币账户租金 {p.ata_rent_lamports}"
        f" lamports（平仓{'退回' if p.refund_rent_on_close else '不退'}），失败率 "
        f"{p.failure_rate:.0%}，被抢跑概率 {p.frontrun_rate:.0%}（额外 {p.frontrun_extra_bps}"
        f" bps），毕业后手续费 {p.post_migration_fee_bps} bps（TODO(需核实)），"
        f"成交模型 {type(engine.broker._fill_model).__name__}"
    )
    if engine.outcomes is not None:
        lines.extend(format_outcomes(engine.outcomes.results))
    return "\n".join(lines)


def format_outcomes(rows: list[dict[str, Any]]) -> list[str]:
    """结果跟踪：各检查点的固定持有期净收益（与策略的交易无关）。"""
    lines = ["== 结果跟踪（假设锚点买入、持有到检查点卖出；扣全部成本）=="]
    by: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        by.setdefault((r["grp"], r["label"]), []).append(r)
    if not by:
        lines.append("（没有数据）")
        return lines

    def key(item: tuple[tuple[str, str], list[dict[str, Any]]]) -> tuple[str, int]:
        (grp, label), _ = item
        return grp, _LABEL_ORDER.get(label, len(_LABEL_ORDER))

    for (grp, label), items in sorted(by.items(), key=key):
        if label == "anchor":
            late = sum(1 for r in items if "锚点迟到" in (r.get("note") or ""))
            lines.append(f"[{grp}] 锚点：{len(items)} 个币（锚点迟到 {late}）")
            continue
        rets = [r["net_return"] for r in items if r.get("net_return") is not None]
        missed = sum(1 for r in items if r.get("net_return") is None)
        rug = sum(1 for r in items if r.get("rugged"))
        low = sum(1 for r in items if r.get("quality") == "low")
        if rets:
            lines.append(
                f"[{grp}] {label}：样本 {len(rets)}，平均 {statistics.fmean(rets):+.1%}，"
                f"中位数 {statistics.median(rets):+.1%}，为正 "
                f"{sum(1 for x in rets if x > 0) / len(rets):.0%}，归零/跑路 {rug}，"
                f"低精度 {low}，错过/无价格 {missed}"
                + ("（样本不足）" if len(rets) < MIN_SAMPLE else "")
            )
        else:
            lines.append(f"[{grp}] {label}：没有可用样本（错过/无价格 {missed}）")
    return lines
