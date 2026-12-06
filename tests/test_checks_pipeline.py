"""筛选流水线：排序、短路、额度降级、出错处理、入库、结束时的收尾、漏斗汇总。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest

from memebot.checks.base import BaseCheck, CheckContext
from memebot.checks.calls import KIND_CANCELLED, KIND_SUBMITTED
from memebot.checks.pipeline import (
    BUDGET_GATE,
    FilterPipeline,
    build_checks,
    format_funnel,
)
from memebot.checks.sell_route import SellRouteCheck
from memebot.checks.settings import FilterSettings
from memebot.core.budget import BudgetSettings, DailyBudget
from memebot.core.ratelimit import RateLimiter
from memebot.core.types import CheckResult, CheckStatus, DecisionOutcome, Stage, TokenEvent
from memebot.core.virtual_time import VirtualClock, run_virtual
from memebot.providers.jupiter import JupiterQuoteProvider
from memebot.storage.journal import Journal, read_journal
from memebot.storage.sqlite import SqliteRepository
from tests.check_helpers import (
    FAST,
    create_tokens,
    ctx_for,
    dex_transport,
    make_services,
    rpc_transport,
)
from tests.pump_data import pump_config, pump_idl

TOKENS = create_tokens()
NORMAL = "9qztmon3BMfUWMAvwFwxe3tVB13E5YHYgzVMXAMJpump"
MAYHEM = "AXVyqo3bqTkHYEStr91zSHtiLnn5MWF73soU1U3opump"

SPECS: list[tuple[str, dict[str, Any]]] = [
    ("top_holders", {}),
    ("mint_authority_revoked", {}),
    ("mcap_range", {"min_usd": 100, "max_usd": 100_000}),
    ("sol_quote", {}),
    ("has_real_sells", {}),
    ("mayhem_mode", {}),
    ("age_window", {"max_age_s": 120}),
]


def _checks(specs: list[tuple[str, dict[str, Any]]] = SPECS) -> list[Any]:
    return build_checks(specs, pump=pump_config(), idl=pump_idl())


def test_order_and_budget_gate_insertion() -> None:
    services = make_services(VirtualClock.__new__(VirtualClock))
    names = [c.name for c in FilterPipeline(_checks(), services, repo=None).checks]
    assert names == [
        "sol_quote",  # A（成本 0，按配置顺序）
        "mayhem_mode",
        "age_window",
        "mcap_range",  # B
        "has_real_sells",
        BUDGET_GATE,  # 进入 C 之前看额度
        "mint_authority_revoked",
        "top_holders",  # 成本 3，排在 C 最后
    ]
    only_a = FilterPipeline(_checks([("sol_quote", {})]), services, repo=None)
    assert [c.name for c in only_a.checks] == ["sol_quote"]
    with pytest.raises(ValueError, match="重复"):
        FilterPipeline(_checks([("sol_quote", {}), ("sol_quote", {})]), services, repo=None)


def _evaluate(
    token: TokenEvent,
    *,
    budget_spent: float = 0.0,
    specs: list[tuple[str, dict[str, Any]]] = SPECS,
    **kw: Any,
) -> tuple[Any, list[CheckResult], dict[str, list[Any]]]:
    log: dict[str, list[Any]] = {"rpc": [], "dex": []}

    async def go() -> tuple[Any, list[CheckResult]]:
        clock = VirtualClock()
        budget = DailyBudget(BudgetSettings(daily_credits={"http": 1000, "wss": 100}), clock)
        if budget_spent:
            budget.spend("http", budget_spent)
        services = make_services(
            clock,
            rpc=rpc_transport(log=log["rpc"]),
            dex=dex_transport(log=log["dex"]),
            budget=budget,
            **kw,
        )
        pipe = FilterPipeline(_checks(specs), services, repo=None)
        out = await pipe.evaluate(token)
        await services.market.aclose()  # type: ignore[union-attr]
        await services.chain.aclose()  # type: ignore[union-attr]
        return out

    decision, results = run_virtual(go(), start=token.detected_ts)
    return decision, results, log


def test_accepts_when_everything_passes() -> None:
    decision, results, log = _evaluate(TOKENS[NORMAL])
    assert decision.outcome is DecisionOutcome.ACCEPT, decision.reason
    assert decision.reason == f"全部 {len(results)} 项检查通过"
    assert [r.name for r in results][-1] == "top_holders"
    assert log["dex"] and log["rpc"] == [
        "getMultipleAccounts",
        "getTokenLargestAccounts",
        "getMultipleAccounts",
    ]
    assert decision.details["rpc_calls"] == 3 and decision.details["dex_calls"] == 1
    # 每个结果都带上了 mint、逻辑时间和成本；时间单调不减
    assert all(r.mint == NORMAL for r in results)
    ts = [r.ts for r in results]
    assert ts == sorted(ts) and decision.ts == ts[-1]
    assert sum(r.cost for r in results) == 4


def test_short_circuit_on_stage_a_spends_nothing() -> None:
    decision, results, log = _evaluate(TOKENS[MAYHEM])
    assert decision.outcome is DecisionOutcome.REJECT
    assert decision.details["failed_check"] == "mayhem_mode"
    assert decision.details["tags"] == ["mayhem"]
    assert decision.reason.startswith("mayhem_mode：")
    assert [r.name for r in results] == ["sol_quote", "mayhem_mode"]
    assert log == {"rpc": [], "dex": []}  # 没有任何外部请求
    assert decision.ts == TOKENS[MAYHEM].detected_ts


def test_budget_degraded_skips_chain_checks() -> None:
    decision, results, log = _evaluate(TOKENS[NORMAL], budget_spent=850)  # 85% ≥ 80%
    assert decision.details["failed_check"] == BUDGET_GATE
    assert decision.details["status"] == "no_data"
    assert results[-1].reason == "额度降级：跳过链上检查"
    assert log["rpc"] == [] and log["dex"]


def test_errors_become_error_results() -> None:
    class Boom(BaseCheck):
        plugin_name: ClassVar[str] = "boom"
        stage = Stage.A

        async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
            raise KeyError("缺字段")

    async def go() -> tuple[Any, list[CheckResult]]:
        services = make_services(VirtualClock())
        pipe = FilterPipeline([Boom(BaseCheck.Params())], services, repo=None)
        return await pipe.evaluate(TOKENS[NORMAL])

    decision, results = run_virtual(go(), start=TOKENS[NORMAL].detected_ts)
    assert results[0].status is CheckStatus.ERROR and "KeyError" in results[0].reason
    assert decision.details["status"] == "error"

    # 取数据失败（RPC 返回错误）→ ERROR，原因里有错误信息
    def broken(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32602, "message": "bad"}},
        )

    decision, results, _ = _evaluate(
        TOKENS[NORMAL],
        specs=[("mint_authority_revoked", {})],
        settings=FilterSettings(budget_gate=False),
    )
    assert decision.outcome is DecisionOutcome.ACCEPT

    async def go2() -> tuple[Any, list[CheckResult]]:
        services = make_services(
            VirtualClock(),
            rpc=httpx.MockTransport(broken),
            settings=FilterSettings(budget_gate=False),
        )
        pipe = FilterPipeline(_checks([("mint_authority_revoked", {})]), services, repo=None)
        out = await pipe.evaluate(TOKENS[NORMAL])
        await services.chain.aclose()  # type: ignore[union-attr]
        return out

    decision, results = run_virtual(go2(), start=TOKENS[NORMAL].detected_ts)
    assert results[0].status is CheckStatus.ERROR and results[0].reason.startswith("取数据失败：")


def test_results_saved_atomically_and_funnel(tmp_path: Path) -> None:
    repo = SqliteRepository.open(tmp_path / "db.sqlite")
    repo.begin_run("r1", kind="test", started_ts=0)
    tokens = list(TOKENS.values())

    async def go() -> FilterPipeline:
        clock = VirtualClock()
        services = make_services(
            clock,
            rpc=rpc_transport(),
            dex=dex_transport(),
            repo=repo,
            budget=DailyBudget(BudgetSettings(), clock),
        )
        pipe = FilterPipeline(_checks(), services, repo=repo)
        for t in sorted(tokens, key=lambda t: t.detected_ts):
            await clock.sleep_until(t.detected_ts)
            repo.save_token(t)
            assert pipe.submit(t)
        assert not pipe.submit(tokens[0])  # 同一个币不会送检两次
        await pipe.drain(None)
        await services.market.aclose()  # type: ignore[union-attr]
        await services.chain.aclose()  # type: ignore[union-attr]
        return pipe

    pipe = run_virtual(go(), start=min(t.detected_ts for t in tokens))
    st = pipe.stats
    assert st.submitted == st.decided == 30 and st.skipped == 1
    assert repo.count_rows("decisions") == 30
    assert st.rejected_by["sol_quote"] == 5 and st.tags["mayhem"] == 14
    assert st.accepted + sum(st.rejected_by.values()) == 30
    assert repo.count_rows("snapshots") > 0  # DexScreener 快照也存了下来
    text = format_funnel(st, pipe.checks)
    assert "送检 30 个币" in text and "阶段 A sol_quote：进入 30，拦掉 5" in text
    assert "标记 mayhem：14 个" in text
    repo.close()


def test_drain_timeout_cancels_and_records(tmp_path: Path) -> None:
    repo = SqliteRepository.open(tmp_path / "db.sqlite")
    repo.begin_run("r1", kind="test", started_ts=0)
    token = TOKENS[NORMAL]

    async def go() -> FilterPipeline:
        clock = VirtualClock()
        journal = Journal(tmp_path / "journal")
        services = make_services(
            clock,
            dex=dex_transport(hide_first={NORMAL: 99}),  # 一直查不到 → 一直在等
            repo=repo,
            journal=journal,
            settings=FilterSettings(market_max_wait_s=600, market_retry_s=10, batch_window_s=0.5),
        )
        pipe = FilterPipeline(_checks([("mcap_range", {})]), services, repo=repo)
        pipe.submit(token)
        await clock.sleep(30)
        await pipe.drain(5)
        await services.market.aclose()  # type: ignore[union-attr]
        journal.close()
        return pipe

    pipe = run_virtual(go(), start=token.detected_ts)
    assert pipe.stats.cancelled == 1 and pipe.stats.decided == 0
    assert repo.count_rows("check_results") == 0 and repo.count_rows("decisions") == 0
    kinds = [r.kind for r in read_journal(tmp_path / "journal")]
    assert kinds[0] == KIND_SUBMITTED and kinds[-1] == KIND_CANCELLED
    repo.close()


def test_sell_route_optional_check() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/swap/v1/quote"
        q = dict(req.url.params)
        assert q["outputMint"] == "So11111111111111111111111111111111111111112"
        assert q["amount"] == str(10**12)
        if q["inputMint"] == NORMAL:
            return httpx.Response(
                200,
                json={
                    "outAmount": "12345",
                    "priceImpactPct": "0.1",
                    "routePlan": [{"swapInfo": {"label": "Pump.fun"}, "percent": 100}],
                },
            )
        return httpx.Response(400, json={"error": "no route"})

    async def go(mint: str) -> CheckResult:
        clock = VirtualClock()
        jup = JupiterQuoteProvider(
            JupiterQuoteProvider.Params(),
            limiter=RateLimiter("jupiter", FAST, clock),
            clock=clock,
            transport=httpx.MockTransport(handler),
        )
        services = make_services(clock, providers={"jupiter": jup})
        check = SellRouteCheck(SellRouteCheck.Params())
        try:
            return await check.run(TOKENS[mint], ctx_for(TOKENS[mint], services))
        finally:
            await jup.aclose()

    ok = run_virtual(go(NORMAL), start=TOKENS[NORMAL].detected_ts)
    assert ok.passed and ok.data["labels"] == ["Pump.fun"] and "不代表一定能卖出" in ok.reason
    bad = run_virtual(go(MAYHEM), start=TOKENS[MAYHEM].detected_ts)
    assert bad.status is CheckStatus.FAIL and bad.data["status"] == 400


def test_get_token_largest_accounts_charged_conservatively() -> None:
    async def go() -> float:
        clock = VirtualClock()
        budget = DailyBudget(BudgetSettings(), clock)
        services = make_services(clock, rpc=rpc_transport(), budget=budget)
        ctx = ctx_for(TOKENS[NORMAL], services)
        await ctx.largest_accounts()
        await services.chain.aclose()  # type: ignore[union-attr]
        return budget.usage("http").credits

    assert run_virtual(go(), start=TOKENS[NORMAL].detected_ts) == 120


def test_concurrency_limit() -> None:
    async def go() -> int:
        clock = VirtualClock()
        services = make_services(clock, settings=FilterSettings(max_concurrency=2))
        running = 0
        peak = 0

        class Slow(BaseCheck):
            plugin_name: ClassVar[str] = "slow"

            async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
                nonlocal running, peak
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(1)
                running -= 1
                return self.ok("慢")

        pipe = FilterPipeline([Slow(BaseCheck.Params())], services, repo=None)
        for t in list(TOKENS.values())[:6]:
            pipe.submit(t)
        await pipe.drain(None)
        return peak

    assert run_virtual(go(), start=max(t.detected_ts for t in TOKENS.values())) == 2
