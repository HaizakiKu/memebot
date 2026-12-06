"""阶段 A 检查（零 RPC）：用真实录制的建币事件。"""

from __future__ import annotations

import dataclasses
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from memebot.checks.stage_a import (
    AgeWindowCheck,
    CreatorHistoryCheck,
    MayhemModeCheck,
    NameFilterCheck,
    SolQuoteCheck,
)
from memebot.core.types import CheckResult, CheckStatus, TokenEvent
from memebot.core.virtual_time import VirtualClock, run_virtual
from memebot.storage.sqlite import SqliteRepository
from tests.check_helpers import create_tokens, ctx_for, make_services

TOKENS = create_tokens()


def _run(
    check: Any, token: TokenEvent, *, repo: SqliteRepository | None = None, at: float = 0.0
) -> CheckResult:
    async def go() -> CheckResult:
        services = make_services(VirtualClock(), repo=repo)
        ctx = ctx_for(token, services)
        if at:
            await ctx.wait_until(at)
        return await check.run(token, ctx)

    return run_virtual(go(), start=token.detected_ts)


def test_sol_quote_rejects_non_sol_coins() -> None:
    check = SolQuoteCheck(SolQuoteCheck.Params())
    results = Counter(_run(check, t).status for t in TOKENS.values())
    # 录制样本：30 个币里 5 个不是 SOL 报价（USDC、其他 pump 币等）
    assert results == {CheckStatus.PASS: 25, CheckStatus.FAIL: 5}
    bad = next(_run(check, t) for t in TOKENS.values() if _run(check, t).status is CheckStatus.FAIL)
    assert bad.reason == "非 SOL 报价"
    no_info = dataclasses.replace(next(iter(TOKENS.values())), raw={})
    assert _run(check, no_info).passed


def test_mayhem_is_rejected_by_default_and_tagged() -> None:
    reject = MayhemModeCheck(MayhemModeCheck.Params())
    tag_only = MayhemModeCheck(MayhemModeCheck.Params(action="tag_only"))
    mayhem = [t for t in TOKENS.values() if t.raw.get("is_mayhem_mode")]
    assert len(mayhem) == 14
    res = _run(reject, mayhem[0])
    assert res.status is CheckStatus.FAIL and "Mayhem" in res.reason
    assert _run(tag_only, mayhem[0]).passed
    normal = next(t for t in TOKENS.values() if not t.raw.get("is_mayhem_mode"))
    assert _run(reject, normal).passed


def test_mayhem_tag_lands_in_context() -> None:
    token = next(t for t in TOKENS.values() if t.raw.get("is_mayhem_mode"))

    async def go() -> set[str]:
        ctx = ctx_for(token, make_services(VirtualClock()))
        await MayhemModeCheck(MayhemModeCheck.Params(action="tag_only")).run(token, ctx)
        return ctx.tags

    assert run_virtual(go(), start=token.detected_ts) == {"mayhem"}


def test_age_window_uses_chain_time_and_context_time() -> None:
    token = next(iter(TOKENS.values()))
    check = AgeWindowCheck(AgeWindowCheck.Params(min_age_s=0, max_age_s=60))
    res = _run(check, token)
    assert res.passed and res.data["age_s"] == pytest.approx(1.5)  # 发现时比链上时间晚 1.5 秒
    late = _run(check, token, at=token.detected_ts + 100)
    assert late.status is CheckStatus.FAIL and "超过上限" in late.reason
    early = _run(AgeWindowCheck(AgeWindowCheck.Params(min_age_s=5)), token)
    assert early.status is CheckStatus.FAIL and "低于下限" in early.reason
    no_chain_time = dataclasses.replace(token, created_ts=None)
    assert _run(check, no_chain_time).data["born_from"] == "detected"


def test_name_filter() -> None:
    check = NameFilterCheck(NameFilterCheck.Params(patterns=[r"\bofficial\b", "^test"]))
    tesla = next(t for t in TOKENS.values() if t.name == "Tesla official")
    res = _run(check, tesla)
    assert res.status is CheckStatus.FAIL and res.data["matched"] == r"\bofficial\b"
    ok = next(t for t in TOKENS.values() if t.name == "Pikolas Cage")
    assert _run(check, ok).passed
    nameless = dataclasses.replace(ok, name="", symbol="")
    assert _run(check, nameless).passed
    strict = NameFilterCheck(NameFilterCheck.Params(require_name=True))
    assert _run(strict, nameless).status is CheckStatus.FAIL
    with pytest.raises(ValidationError, match="无效"):
        NameFilterCheck.Params(patterns=["(unclosed"])


def test_creator_history_counts_only_earlier_tokens(tmp_path: Path) -> None:
    repo = SqliteRepository.open(tmp_path / "db.sqlite")
    token = next(iter(TOKENS.values()))
    earlier = [
        dataclasses.replace(token, mint=f"Earlier{i}", detected_ts=token.detected_ts - 100 + i)
        for i in range(3)
    ]
    later = dataclasses.replace(token, mint="Later", detected_ts=token.detected_ts + 5)
    for t in [*earlier, token, later]:
        repo.save_token(t)
    check = CreatorHistoryCheck(CreatorHistoryCheck.Params(max_prior_tokens=2))
    res = _run(check, token, repo=repo)
    assert res.status is CheckStatus.FAIL and res.data["prior_tokens"] == 3
    loose = CreatorHistoryCheck(CreatorHistoryCheck.Params(max_prior_tokens=3))
    assert _run(loose, token, repo=repo).passed
    anon = dataclasses.replace(token, creator=None)
    assert _run(check, anon, repo=repo).passed
    strict = CreatorHistoryCheck(CreatorHistoryCheck.Params(when_unknown="reject"))
    assert _run(strict, anon, repo=repo).status is CheckStatus.NO_DATA
    repo.close()
