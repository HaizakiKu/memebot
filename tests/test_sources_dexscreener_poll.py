"""dexscreener_poll 来源：轮询、链过滤、按地址去重、出错继续、重放与实时一致。"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from memebot.core.clock import FakeClock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import TokenEvent
from memebot.providers.dexscreener import DexScreenerProvider
from memebot.sources.dexscreener_poll import (
    KIND_PROFILES,
    DexProfilesDecoder,
    DexScreenerPollSource,
)
from memebot.sources.replay import ReplaySource
from memebot.storage.journal import Journal, JournalRecord, read_journal
from tests.pump_data import load

PROFILES: list[dict[str, Any]] = load("dexscreener.json")["token_profiles_latest_v1"]["body"]
SOLANA = [p for p in PROFILES if p["chainId"] == "solana"]


def _source(
    tmp_path: Path, bodies: list[Any], **params: Any
) -> tuple[DexScreenerPollSource, FakeClock, Journal]:
    clock = FakeClock(auto_advance=True)
    script = list(bodies)

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/token-profiles/latest/v1"
        item = script.pop(0)
        if isinstance(item, int):
            return httpx.Response(item)
        return httpx.Response(200, json=item)

    limiter = RateLimiter(
        "dexscreener",
        RateLimitSettings(rate_per_s=100, burst=10, max_attempts=2, timeout_s=5),
        clock,
    )
    provider = DexScreenerProvider(
        DexScreenerProvider.Params(),
        limiter=limiter,
        clock=clock,
        transport=httpx.MockTransport(handler),
    )
    journal = Journal(tmp_path / "journal")
    src = DexScreenerPollSource(
        DexScreenerPollSource.Params(**{"max_polls": len(bodies), **params}),
        provider=provider,
        clock=clock,
        journal=journal,
    )
    return src, clock, journal


async def _collect(it: AsyncIterator[TokenEvent]) -> list[TokenEvent]:
    return [ev async for ev in it]


async def test_poll_filters_chain_and_dedupes(tmp_path: Path) -> None:
    newer = copy.deepcopy(PROFILES)
    newer.insert(0, {"chainId": "solana", "tokenAddress": "NewMint111pump", "links": []})
    src, clock, journal = _source(tmp_path, [PROFILES, PROFILES, newer])
    t0 = clock.now()
    events = await _collect(src.stream())
    journal.close()

    assert len(SOLANA) == 28  # 录制数据里有 2 个 bsc 币
    # 第一次 28 个；第二次全是重复；第三次只有 1 个新币
    assert [e.mint for e in events] == [p["tokenAddress"] for p in SOLANA] + ["NewMint111pump"]
    assert {e.source for e in events} == {"dexscreener_poll"}
    assert events[0].detected_ts == t0
    assert events[-1].detected_ts == t0 + 30  # 第三次轮询，间隔 15 秒
    assert src.stats.polls == 3 and src.stats.errors == 0
    assert src.decoder.other_chain == 4 + 2  # 3 次轮询里的 bsc 条目
    # 只存资料页概要，不存网址
    assert "url" not in events[0].raw and events[0].raw["has_profile"] is True
    assert len(list(read_journal(tmp_path / "journal", kinds=[KIND_PROFILES]))) == 3


async def test_address_suffix_filter(tmp_path: Path) -> None:
    src, _, journal = _source(tmp_path, [PROFILES], address_suffix="pump")
    events = await _collect(src.stream())
    journal.close()
    expected = [p["tokenAddress"] for p in SOLANA if p["tokenAddress"].endswith("pump")]
    assert [e.mint for e in events] == expected
    assert src.decoder.suffix_filtered == len(SOLANA) - len(expected)


async def test_errors_do_not_stop_polling(tmp_path: Path) -> None:
    # 404 不重试；两次 503 会把重试次数（2 次）用完；之后恢复正常
    src, _, journal = _source(tmp_path, [404, 503, 503, PROFILES], max_polls=3)
    events = await _collect(src.stream())
    journal.close()
    assert src.stats.errors == 2
    assert len(events) == 28


async def test_replay_matches_live(tmp_path: Path) -> None:
    newer = [{"chainId": "solana", "tokenAddress": "NewMint111pump"}, *PROFILES]
    src, clock, journal = _source(tmp_path, [PROFILES, newer])
    live = await _collect(src.stream())
    journal.close()

    replay_clock = FakeClock(start=0.0, auto_advance=True)
    replay = ReplaySource(
        ReplaySource.Params(journal_dir=str(tmp_path / "journal")),
        decoders=[DexProfilesDecoder()],
        clock=replay_clock,
    )
    replayed = await _collect(replay.stream())
    assert replayed == live
    assert replay_clock.now() == clock.now()  # 拨到了最后一条记录的时刻


def test_decoder_ignores_garbage() -> None:
    dec = DexProfilesDecoder()
    rec = JournalRecord(seq=1, ts=1.0, kind=KIND_PROFILES, data={"not": "a list"})
    assert dec.decode(rec).events == []
    rec = JournalRecord(
        seq=2, ts=1.0, kind=KIND_PROFILES, data=[None, {"chainId": "solana"}, {"tokenAddress": 5}]
    )
    assert dec.decode(rec).events == []
