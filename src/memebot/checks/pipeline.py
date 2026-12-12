"""筛选流水线：按 阶段 A → B → C、同阶段按成本从小到大执行检查，**不通过立即停止**（需求 §7、§8）。

每个币：
1. 依次执行检查；进入阶段 C（链上，最贵）之前先看一眼额度：降级或用完就以"额度降级"拒绝；
2. 产生一条筛选决策（FILTER 层的 Decision，放行或拒绝，写明原因）；
3. 这个币的全部检查结果 + 决策在**一个事务**里写进数据库（中途退出不会留下半截数据）。

多个币并发处理（大多数时间在等数据），并发数有上限。实时运行结束时，还没判完的币最多等
`drain_timeout_s` 秒；仍没判完的记一条 `check.cancelled`，不写任何结果（重放时同样跳过它们）。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from memebot.checks.base import EXTERNAL_KINDS, BaseCheck, Check, CheckContext, CheckServices
from memebot.checks.calls import CallFailed, ReplayMissing
from memebot.core import registry
from memebot.core.budget import BudgetLevel
from memebot.core.logging import get_logger, safe_str
from memebot.core.types import (
    CheckResult,
    CheckStatus,
    Decision,
    DecisionLayer,
    DecisionOutcome,
    Stage,
    TokenEvent,
)
from memebot.storage.sqlite import SqliteRepository

log = get_logger(__name__)

BUDGET_GATE = "budget_gate"
REPLAY_MISSING_REASON = "重放缺少录制数据"


def _external(ctx: CheckContext) -> int:
    return sum(n for kind, n in ctx.calls_by_kind.items() if kind in EXTERNAL_KINDS)


class BudgetGate(BaseCheck):
    """不是插件：流水线在第一个阶段 C 检查之前自动插入。"""

    plugin_name = BUDGET_GATE
    stage = Stage.C
    cost = -1  # 排在所有阶段 C 检查之前

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        level = await ctx.budget_level()
        if level is BudgetLevel.OK:
            return self.ok("额度正常", level=level.name)
        return self.no_data("额度降级：跳过链上检查", level=level.name)


@dataclass
class FunnelStats:
    """漏斗统计：送检多少 → 每条规则拦掉多少 → 通过多少。"""

    submitted: int = 0
    decided: int = 0
    accepted: int = 0
    rejected_by: Counter[str] = field(default_factory=Counter)  # 检查名 → 拦掉几个
    no_data_by: Counter[str] = field(default_factory=Counter)  # 其中"无数据"
    error_by: Counter[str] = field(default_factory=Counter)  # 其中"出错"
    tags: Counter[str] = field(default_factory=Counter)
    tags_accepted: Counter[str] = field(default_factory=Counter)
    replay_missing: int = 0
    cancelled: int = 0  # 运行结束时没判完
    skipped: int = 0  # 重放时跳过（实时运行没送检或没判完）
    dex_calls: int = 0
    rpc_calls: int = 0


def build_checks(specs: Sequence[tuple[str, dict[str, Any]]], **deps: Any) -> list[Check]:
    """按配置创建检查插件。deps 是检查可能用到的依赖（pump 配置、IDL）。"""
    registry.discover("memebot.checks")
    return [registry.create("check", name, params, **deps) for name, params in specs]


def order_checks(checks: Sequence[Check]) -> list[Check]:
    """阶段 A→B→C，同阶段按成本从小到大；成本相同时保持配置里的顺序。"""
    return sorted(checks, key=lambda c: (int(c.stage), c.cost))


class FilterPipeline:
    def __init__(
        self,
        checks: Sequence[Check],
        services: CheckServices,
        *,
        repo: SqliteRepository | None,
        on_decision: Callable[[TokenEvent, Decision, list[CheckResult]], None] | None = None,
    ) -> None:
        names = [c.name for c in checks]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"检查重复：{dup}")
        ordered = order_checks(checks)
        if services.settings.budget_gate and any(c.stage is Stage.C for c in ordered):
            ordered = order_checks([*ordered, BudgetGate(BaseCheck.Params())])
        self.checks: list[Check] = ordered
        self.services = services
        self.repo = repo
        self.on_decision = on_decision
        self.stats = FunnelStats()
        self._sem = asyncio.Semaphore(services.settings.max_concurrency)
        self._tasks: dict[str, asyncio.Task[None]] = {}

    # ---- 单个币 ----

    async def _run_one(self, check: Check, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        begin = ctx.now()
        calls_before = _external(ctx)
        try:
            res = await check.run(token, ctx)
        except ReplayMissing as exc:
            ctx.tags.add("replay_missing")
            res = CheckResult(
                check.name,
                CheckStatus.ERROR,
                f"{REPLAY_MISSING_REASON}（{exc}）",
                stage=check.stage,
            )
        except CallFailed as exc:
            res = CheckResult(
                check.name, CheckStatus.ERROR, f"取数据失败：{exc}", stage=check.stage
            )
        except Exception as exc:
            log.exception("检查 %s 出错（%s）", check.name, token.mint)
            res = CheckResult(
                check.name,
                CheckStatus.ERROR,
                f"检查出错：{type(exc).__name__}: {safe_str(exc)}",
                stage=check.stage,
            )
        return replace(
            res,
            name=check.name,
            stage=check.stage,
            mint=token.mint,
            ts=ctx.now(),
            duration_s=round(ctx.now() - begin, 6),
            cost=_external(ctx) - calls_before,
        )

    async def evaluate(self, token: TokenEvent) -> tuple[Decision, list[CheckResult]]:
        """对一个币跑完检查（不写数据库）。"""
        ctx = CheckContext(token, self.services)
        for check in self.checks:
            tagger = getattr(check, "tags_for", None)
            if callable(tagger):
                ctx.tags |= set(tagger(token))
        results: list[CheckResult] = []
        failed: CheckResult | None = None
        for check in self.checks:
            res = await self._run_one(check, token, ctx)
            results.append(res)
            if not res.passed:
                failed = res
                break
        details: dict[str, Any] = {
            "tags": sorted(ctx.tags),
            "checks_run": [r.name for r in results],
            "dex_calls": ctx.calls_by_kind["dex"],
            "rpc_calls": ctx.calls_by_kind["rpc"],
            "detected_ts": token.detected_ts,
            "elapsed_s": round(ctx.now() - token.detected_ts, 6),
        }
        if failed is None:
            outcome = DecisionOutcome.ACCEPT
            reason = f"全部 {len(results)} 项检查通过"
        else:
            outcome = DecisionOutcome.REJECT
            reason = f"{failed.name}：{failed.reason}"
            details.update(
                failed_check=failed.name, status=str(failed.status), stage=int(failed.stage)
            )
        decision = Decision(
            mint=token.mint,
            layer=DecisionLayer.FILTER,
            outcome=outcome,
            reason=reason,
            ts=ctx.now(),
            details=details,
        )
        return decision, results

    def _record(self, token: TokenEvent, decision: Decision, results: list[CheckResult]) -> None:
        if self.repo is not None:
            with self.repo.transaction():
                for r in results:
                    self.repo.save_check_result(r)
                self.repo.save_decision(decision)
        st = self.stats
        st.decided += 1
        tags = list(decision.details.get("tags", []))
        st.tags.update(tags)
        st.dex_calls += int(decision.details.get("dex_calls", 0))
        st.rpc_calls += int(decision.details.get("rpc_calls", 0))
        if "replay_missing" in tags:
            st.replay_missing += 1
        if decision.outcome is DecisionOutcome.ACCEPT:
            st.accepted += 1
            st.tags_accepted.update(tags)
        else:
            name = str(decision.details.get("failed_check"))
            st.rejected_by[name] += 1
            status = decision.details.get("status")
            if status == CheckStatus.NO_DATA:
                st.no_data_by[name] += 1
            elif status == CheckStatus.ERROR:
                st.error_by[name] += 1
        if self.on_decision is not None:
            self.on_decision(token, decision, results)

    # ---- 并发 ----

    def submit(self, token: TokenEvent) -> bool:
        """把一个新币送进流水线（后台处理）。重放时实时运行没判完的币会被跳过。"""
        calls = self.services.calls
        if token.mint in self._tasks or not calls.should_evaluate(token.mint):
            self.stats.skipped += 1
            return False
        calls.submitted(token.mint)
        self.stats.submitted += 1
        task = asyncio.create_task(self._guarded(token), name=f"filter:{token.mint}")
        self._tasks[token.mint] = task
        task.add_done_callback(lambda _t, m=token.mint: self._tasks.pop(m, None))
        return True

    async def _guarded(self, token: TokenEvent) -> None:
        async with self._sem:
            decision, results = await self.evaluate(token)
        self._record(token, decision, results)

    @property
    def pending(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout_s: float | None) -> None:
        """等还没判完的币（最多 timeout_s 秒，None 表示一直等）；超时的取消并记录。"""
        tasks = list(self._tasks.items())
        if not tasks:
            return
        done, not_done = await asyncio.wait([t for _, t in tasks], timeout=timeout_s)
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                log.error("筛选任务异常：%s", safe_str(t.exception()))
        for mint, t in tasks:
            if t in not_done:
                t.cancel()
                self.services.calls.cancelled(mint)
                self.stats.cancelled += 1
        for t in not_done:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


def format_funnel(stats: FunnelStats, checks: Sequence[Check]) -> str:
    """漏斗汇总（中文）。"""
    lines = [
        "== 筛选漏斗 ==",
        f"送检 {stats.submitted} 个币，判完 {stats.decided} 个：通过 {stats.accepted}，"
        f"拒绝 {stats.decided - stats.accepted}",
    ]
    remaining = stats.decided
    for c in checks:
        n = stats.rejected_by.get(c.name, 0)
        extra = []
        if stats.no_data_by.get(c.name):
            extra.append(f"其中无数据 {stats.no_data_by[c.name]}")
        if stats.error_by.get(c.name):
            extra.append(f"其中出错 {stats.error_by[c.name]}")
        note = f"（{'，'.join(extra)}）" if extra else ""
        lines.append(f"  阶段 {Stage(c.stage).name} {c.name}：进入 {remaining}，拦掉 {n}{note}")
        remaining -= n
    lines.append(f"  最终通过：{stats.accepted}")
    for tag, n in sorted(stats.tags.items()):
        lines.append(f"  标记 {tag}：{n} 个（其中通过 {stats.tags_accepted.get(tag, 0)}）")
    if stats.cancelled:
        lines.append(f"  运行结束时没判完（未记录结果）：{stats.cancelled}")
    if stats.skipped:
        lines.append(f"  跳过（重复送检，或重放时实时运行没判完）：{stats.skipped}")
    if stats.replay_missing:
        lines.append(f"  ⚠️ 重放缺少录制数据：{stats.replay_missing}（通常是配置与实时运行时不同）")
    lines.append(
        f"  外部请求：DexScreener {stats.dex_calls} 次，链上 {stats.rpc_calls} 次（批量合并前）"
    )
    return "\n".join(lines)
