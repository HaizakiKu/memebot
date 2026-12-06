"""阶段 B 检查（DexScreener）：等待收录、批量合并、各项阈值。数据来自真实录制的交易对。"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest

from memebot.checks.settings import FilterSettings
from memebot.checks.stage_b import (
    HasRealSellsCheck,
    LiquidityMinCheck,
    McapRangeCheck,
    VolumeMinCheck,
)
from memebot.core.types import CheckResult, CheckStatus, TokenEvent
from memebot.core.virtual_time import VirtualClock, run_virtual
from tests.check_helpers import DEX_PAIRS, create_tokens, ctx_for, dex_transport, make_services

TOKENS = create_tokens()
PAIR = {p["baseToken"]["address"]: p for p in DEX_PAIRS}
MINT = "AXVyqo3bqTkHYEStr91zSHtiLnn5MWF73soU1U3opump"  # 录制数据：m5/h1 卖出 44 笔、买入 58 笔


def _run(
    checks: list[Any], token: TokenEvent, **dex_kw: Any
) -> tuple[list[CheckResult], dict[str, Any]]:
    log: list[list[str]] = []

    async def go() -> tuple[list[CheckResult], dict[str, Any]]:
        services = make_services(VirtualClock(), dex=dex_transport(log=log, **dex_kw))
        ctx = ctx_for(token, services)
        out = [await c.run(token, ctx) for c in checks]
        await services.market.aclose()  # type: ignore[union-attr]
        return out, {"t": ctx.now(), "calls": dict(ctx.calls_by_kind), "requests": len(log)}

    return run_virtual(go(), start=token.detected_ts)


def test_four_checks_share_one_snapshot() -> None:
    checks = [
        LiquidityMinCheck(LiquidityMinCheck.Params()),
        VolumeMinCheck(VolumeMinCheck.Params(min_usd=100)),
        HasRealSellsCheck(HasRealSellsCheck.Params()),
        McapRangeCheck(McapRangeCheck.Params(min_usd=100, max_usd=10_000)),
    ]
    results, info = _run(checks, TOKENS[MINT])
    assert [r.status for r in results] == [CheckStatus.PASS] * 4
    assert info["calls"] == {"dex": 1} and info["requests"] == 1  # 只查了一次
    liq, vol, sells, mcap = results
    # 真实数据：DexScreener 对联合曲线阶段的 pump 币没有 liquidity 字段
    assert liq.data["liquidity_usd"] is None and "交给链上检查" in liq.reason
    assert vol.data["volume_usd"] == pytest.approx(473.73)
    assert (sells.data["buys"], sells.data["sells"]) == (58, 44)
    assert mcap.data["market_cap_usd"] == pytest.approx(752.3)
    assert info["t"] == pytest.approx(TOKENS[MINT].detected_ts + 0.2)  # 批量窗口 0.2 秒


def test_waits_for_indexing_then_succeeds() -> None:
    check = VolumeMinCheck(VolumeMinCheck.Params(min_usd=100))
    (res,), info = _run([check], TOKENS[MINT], hide_first={MINT: 2})
    assert res.passed
    assert info["calls"] == {"dex": 3}
    # 第 1 次 0.2 秒（批量窗口）没查到 → 等 5 秒再查（+0.2）→ 再等 5 秒（+0.2）查到
    assert info["t"] == pytest.approx(TOKENS[MINT].detected_ts + 0.2 * 3 + 5 * 2)


def test_never_indexed_is_no_data_after_max_wait() -> None:
    check = LiquidityMinCheck(LiquidityMinCheck.Params())
    (res,), info = _run([check], TOKENS[MINT], hide_first={MINT: 99})
    assert res.status is CheckStatus.NO_DATA and "DexScreener 无数据" in res.reason
    # max_wait 20 秒、每 5 秒一次：0 / 5.2 / 10.4 / 15.6 秒各查一次，下一次会超过 20 秒就停
    assert res.data["attempts"] == 4 and info["requests"] == 4
    assert res.data["waited_s"] <= 20


def test_thresholds() -> None:
    token = TOKENS[MINT]
    strict = [
        VolumeMinCheck(VolumeMinCheck.Params(min_usd=1000)),
        HasRealSellsCheck(HasRealSellsCheck.Params(min_sells=50)),
        McapRangeCheck(McapRangeCheck.Params(min_usd=1000, max_usd=5000)),
        McapRangeCheck(McapRangeCheck.Params(min_usd=1, max_usd=500)),
        LiquidityMinCheck(LiquidityMinCheck.Params(when_missing="reject")),
    ]
    results, _ = _run(strict, token)
    assert [r.status for r in results] == [CheckStatus.FAIL] * 4 + [CheckStatus.NO_DATA]
    assert "低于" in results[2].reason and "高于" in results[3].reason

    # 有 liquidity 字段的交易对（构造：在真实交易对上补一个字段）
    pair = copy.deepcopy(PAIR[MINT])
    pair["liquidity"] = {"usd": 1234.5}
    (low,), _ = _run(
        [LiquidityMinCheck(LiquidityMinCheck.Params(min_usd=2000))], token, pairs=[pair]
    )
    assert low.status is CheckStatus.FAIL and low.data["liquidity_usd"] == pytest.approx(1234.5)


def test_mcap_range_params_validated() -> None:
    with pytest.raises(ValueError, match="小于"):
        McapRangeCheck.Params(min_usd=10, max_usd=10)


def test_batches_across_tokens() -> None:
    """多个币同时查询：合并成一次请求（最多 30 个地址）。"""
    tokens = list(TOKENS.values())[:12]
    log: list[list[str]] = []

    async def go() -> list[CheckResult]:
        clock = VirtualClock()
        services = make_services(
            clock,
            dex=dex_transport(log=log),
            settings=FilterSettings(batch_window_s=1.0, market_retry_s=5, market_max_wait_s=0),
        )
        check = McapRangeCheck(McapRangeCheck.Params())
        out = await asyncio.gather(*(check.run(t, ctx_for(t, services)) for t in tokens))
        await services.market.aclose()  # type: ignore[union-attr]
        return list(out)

    results = run_virtual(go(), start=max(t.detected_ts for t in tokens))
    assert len(log) == 1 and len(log[0]) == 12
    assert all(r.status in (CheckStatus.PASS, CheckStatus.NO_DATA) for r in results)
