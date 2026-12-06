"""DexScreener 数据提供者：用录制的真实返回（网址已替换）+ MockTransport，不访问网络。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from memebot.core.clock import FakeClock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import PriceQuality
from memebot.providers.dexscreener import (
    WSOL,
    DexScreenerHttpError,
    DexScreenerProvider,
    implied_sol_usd,
    parse_pairs,
)
from tests.pump_data import load, log_events

DS = load("dexscreener.json")
V1_PAIRS: list[dict[str, Any]] = DS["tokens_v1"]["body"]
SOL_QUOTED = [p for p in V1_PAIRS if p["quoteToken"]["address"] == WSOL]
OTHER_QUOTED = [p for p in V1_PAIRS if p["quoteToken"]["address"] != WSOL]


def _v1_handler(
    extra: Callable[[httpx.Request], httpx.Response | None] | None = None,
    seen: list[str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """模拟 /tokens/v1/solana/{addrs}：只返回被问到的币的交易对。"""

    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req.url.path)
        if extra is not None and (resp := extra(req)) is not None:
            return resp
        prefix = "/tokens/v1/solana/"
        assert req.url.path.startswith(prefix), req.url.path
        wanted = set(req.url.path[len(prefix) :].split(","))
        return httpx.Response(
            200, json=[p for p in V1_PAIRS if p["baseToken"]["address"] in wanted]
        )

    return handler


def _provider(
    handler: Callable[[httpx.Request], httpx.Response], **params: Any
) -> tuple[DexScreenerProvider, RateLimiter, FakeClock]:
    clock = FakeClock(auto_advance=True)
    limiter = RateLimiter(
        "dexscreener",
        RateLimitSettings(rate_per_s=100, burst=10, max_attempts=4, timeout_s=5),
        clock,
    )
    prov = DexScreenerProvider(
        DexScreenerProvider.Params(**params),
        limiter=limiter,
        clock=clock,
        transport=httpx.MockTransport(handler),
    )
    return prov, limiter, clock


def _bonding_curves() -> dict[str, str]:
    out = {}
    for item in load("create_transactions.json"):
        for ev in log_events(item["tx"]):
            if ev.name == "CreateEvent":
                out[ev.fields["mint"]] = ev.fields["bonding_curve"]
    return out


def test_fixture_shape_is_what_we_expect() -> None:
    assert sum(float(p["priceNative"]) == 0 for p in SOL_QUOTED) == 1
    # 录制时 30 个币全被收录；部分非 SOL 计价、部分缺 priceUsd，正好覆盖边界情况
    assert len(V1_PAIRS) == 30
    assert len(SOL_QUOTED) == 25 and len(OTHER_QUOTED) == 5
    assert any("priceUsd" not in p for p in OTHER_QUOTED)
    assert all("liquidity" not in p for p in V1_PAIRS)  # 联合曲线阶段没有流动性字段


def test_parse_both_response_formats() -> None:
    old = parse_pairs(DS["latest_dex_tokens"]["body"])
    new = parse_pairs(V1_PAIRS)
    assert len(old) == len(new) == 30
    assert {p["baseToken"]["address"] for p in old} == {p["baseToken"]["address"] for p in new}
    assert parse_pairs({"schemaVersion": "1.0.0", "pairs": None}) == []
    assert parse_pairs("garbage") == []


def test_implied_sol_usd_from_sol_quoted_pairs() -> None:
    v = implied_sol_usd(SOL_QUOTED)
    assert v is not None and 58.5 < v < 58.7  # 录制时 SOL ≈ 58.6 美元，24 个交易对相互一致
    assert implied_sol_usd(OTHER_QUOTED) is None


async def test_batch_snapshots_from_real_fixture() -> None:
    seen: list[str] = []
    prov, _, clock = _provider(_v1_handler(seen=seen))
    mints = [p["baseToken"]["address"] for p in V1_PAIRS]
    snaps = await prov.get_snapshots(mints)
    await prov.aclose()

    assert len(seen) == 1  # 30 个一次请求；SOL 价由同批数据推算，不额外请求
    curves = _bonding_curves()
    sol_usd = implied_sol_usd(SOL_QUOTED)
    assert sol_usd is not None
    for pair in V1_PAIRS:
        mint = pair["baseToken"]["address"]
        s = snaps[mint]
        assert s is not None
        assert s.source == "dexscreener" and s.quality is PriceQuality.LOW
        assert s.ts == clock.now()
        assert s.volume_window_s == 300
        assert s.buys == pair["txns"]["m5"]["buys"] and s.sells == pair["txns"]["m5"]["sells"]
        assert s.market_cap_usd == (pair.get("marketCap") or pair.get("fdv"))
        assert s.liquidity_usd is None
        # 联合曲线阶段，DexScreener 的交易对地址就是联合曲线账户
        assert s.extra["pair_address"] == curves[mint]
        assert s.extra["dex_id"] == "pumpfun"
        if pair["quoteToken"]["address"] == WSOL:
            native = float(pair["priceNative"])
            # 录制数据里有一个币的 priceNative 是 "0"：当作没有数据，而不是价格为 0
            assert s.price_sol == (native if native > 0 else None)
        elif "priceUsd" in pair:
            assert s.price_sol == pytest.approx(float(pair["priceUsd"]) / sol_usd)
        else:
            assert s.price_sol is None  # 非 SOL 计价且没有美元价：宁可缺失也不瞎换算


async def test_unknown_mint_is_no_data_and_batches_of_30() -> None:
    seen: list[str] = []
    prov, _, _ = _provider(_v1_handler(seen=seen))
    mints = [p["baseToken"]["address"] for p in V1_PAIRS] + ["UnknownMint1111111111111111111111"]
    snaps = await prov.get_snapshots(mints + mints[:3])  # 重复的会被合并
    await prov.aclose()
    assert len(seen) == 2  # 31 个不同的币 → 2 次请求
    assert snaps["UnknownMint1111111111111111111111"] is None
    assert sum(s is not None for s in snaps.values()) == 30


async def test_old_endpoint_path_is_configurable() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, json=DS["latest_dex_tokens"]["body"])

    prov, _, _ = _provider(handler, tokens_path="/latest/dex/tokens/{addresses}")
    mint = SOL_QUOTED[0]["baseToken"]["address"]
    snap = await prov.get_snapshot(mint)
    await prov.aclose()
    assert seen == [f"/latest/dex/tokens/{mint}"]
    assert snap is not None and snap.price_sol is not None


async def test_non_sol_quote_falls_back_to_wsol_price_and_caches() -> None:
    wsol_pairs = [
        {
            "chainId": "solana",
            "baseToken": {"address": WSOL},
            "quoteToken": {"address": "USDC"},
            "priceUsd": "50.0",
            "liquidity": {"usd": 1e6},
        },
        {
            "chainId": "solana",
            "baseToken": {"address": WSOL},
            "quoteToken": {"address": "USDT"},
            "priceUsd": "99.0",
            "liquidity": {"usd": 10.0},  # 流动性小的不选
        },
    ]

    def extra(req: httpx.Request) -> httpx.Response | None:
        if req.url.path.endswith("/" + WSOL):
            return httpx.Response(200, json=wsol_pairs)
        return None

    seen: list[str] = []
    prov, _, _ = _provider(_v1_handler(extra, seen))
    target = next(p for p in OTHER_QUOTED if "priceUsd" in p)
    mint = target["baseToken"]["address"]
    snap = await prov.get_snapshot(mint)
    snap2 = await prov.get_snapshot(mint)  # 60 秒内复用缓存
    await prov.aclose()
    assert snap is not None and snap2 is not None
    assert snap.price_sol == pytest.approx(float(target["priceUsd"]) / 50.0)
    assert sum(path.endswith(WSOL) for path in seen) == 1
    assert len(seen) == 3


async def test_429_is_retried_through_limiter() -> None:
    calls = {"n": 0}

    def extra(req: httpx.Request) -> httpx.Response | None:
        calls["n"] += 1
        return httpx.Response(429) if calls["n"] == 1 else None

    prov, limiter, _ = _provider(_v1_handler(extra))
    snap = await prov.get_snapshot(SOL_QUOTED[0]["baseToken"]["address"])
    await prov.aclose()
    assert snap is not None
    assert limiter.stats.rate_limited == 1
    assert prov.requests == 2


async def test_client_error_is_not_retried() -> None:
    prov, _, _ = _provider(lambda req: httpx.Response(404))
    with pytest.raises(DexScreenerHttpError):
        await prov.get_snapshot(SOL_QUOTED[0]["baseToken"]["address"])
    await prov.aclose()
    assert prov.requests == 1


async def test_latest_profiles_and_validation() -> None:
    body = DS["token_profiles_latest_v1"]["body"]
    prov, _, _ = _provider(lambda req: httpx.Response(200, json=body))
    assert await prov.latest_profiles() == body
    with pytest.raises(ValueError):
        await prov.tokens_raw([])
    with pytest.raises(ValueError):
        await prov.tokens_raw(["x"] * 31)
    await prov.aclose()
    with pytest.raises(ValueError, match="https"):
        _provider(lambda req: httpx.Response(200), base_url="http://api.dexscreener.com")
