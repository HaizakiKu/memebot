"""rpc_logs 来源：用假的 WebSocket 连接和假的 RPC 服务器（数据来自真实录制）测试
断线重连、补漏、去重、失败交易、429、额度用完，以及"重放与实时输出一致"。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from memebot.core.budget import BudgetSettings, DailyBudget
from memebot.core.clock import FakeClock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import RateLimitEvent, TokenEvent
from memebot.providers.solana_rpc import SolanaRpcClient
from memebot.sources.replay import ReplaySource
from memebot.sources.rpc_logs import (
    KIND_NOTIFICATION,
    KIND_STATUS,
    PumpLogsDecoder,
    RpcLogsSource,
)
from memebot.storage.journal import Journal, read_journal
from tests.pump_data import load, pump_config

CREATES = load("create_transactions.json")
OK = [it for it in CREATES if it["tx"]["meta"]["err"] is None]
FAILED = [it for it in CREATES if it["tx"]["meta"]["err"] is not None]


def notification(item: dict[str, Any], sub: int = 7) -> str:
    tx = item["tx"]
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "logsNotification",
            "params": {
                "result": {
                    "context": {"slot": tx["slot"]},
                    "value": {
                        "signature": item["signature"],
                        "err": tx["meta"]["err"],
                        "logs": tx["meta"]["logMessages"],
                    },
                },
                "subscription": sub,
            },
        }
    )


ACK = json.dumps({"jsonrpc": "2.0", "result": 7, "id": 1})


class FakeWs:
    """按脚本依次返回消息；脚本里的异常会被抛出；脚本用完后一直阻塞（像一条安静的连接）。"""

    def __init__(self, script: list[str | BaseException]) -> None:
        self.script = list(script)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def recv(self) -> str:
        if self.closed:
            raise ConnectionError("closed")
        if not self.script:
            await asyncio.Event().wait()
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def connector(conns: list[FakeWs]) -> Callable[[], Any]:
    queue = list(conns)

    async def connect() -> FakeWs:
        if not queue:
            await asyncio.Event().wait()
        return queue.pop(0)

    return connect


def fake_rpc(
    handler: Callable[[dict[str, Any]], httpx.Response], clock: FakeClock
) -> SolanaRpcClient:
    def wrap(req: httpx.Request) -> httpx.Response:
        return handler(json.loads(req.content))

    limiter = RateLimiter("rpc", RateLimitSettings(rate_per_s=100, burst=10), clock)
    return SolanaRpcClient("https://rpc.example.test", limiter, transport=httpx.MockTransport(wrap))


def ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


async def collect(stream: AsyncIterator[TokenEvent], n: int) -> list[TokenEvent]:
    """取前 n 个事件（最多等 10 秒，防止测试卡死）。"""
    out: list[TokenEvent] = []
    async with asyncio.timeout(10):
        async for ev in stream:
            out.append(ev)
            if len(out) >= n:
                break
    return out


def make_source(
    tmp_path: Path,
    conns: list[FakeWs],
    *,
    rpc: SolanaRpcClient | None = None,
    budget: DailyBudget | None = None,
    clock: FakeClock | None = None,
    events: list[RateLimitEvent] | None = None,
    **params: Any,
) -> tuple[RpcLogsSource, Journal]:
    clock = clock or FakeClock(auto_advance=True)
    journal = Journal(tmp_path / "journal")
    src = RpcLogsSource(
        RpcLogsSource.Params(**params),
        pump=pump_config(),
        connector=connector(conns),
        clock=clock,
        journal=journal,
        rpc=rpc,
        budget=budget,
        on_event=events.append if events is not None else None,
    )
    return src, journal


async def test_subscribes_with_mentions_and_commitment(tmp_path: Path) -> None:
    ws = FakeWs([ACK, notification(OK[0])])
    src, _ = make_source(tmp_path, [ws], commitment="processed")
    await collect(src.stream(), 1)
    req = ws.sent[0]
    assert req["method"] == "logsSubscribe"
    assert req["params"] == [
        {"mentions": [pump_config().mint_authority]},
        {"commitment": "processed"},
    ]


async def test_creates_failed_and_duplicates(tmp_path: Path) -> None:
    """成功建币全部输出；失败交易（即使日志里有 CreateEvent）丢弃；重复推送只输出一次。"""
    script = (
        [ACK]
        + [notification(it) for it in FAILED]
        + [notification(OK[0]), notification(OK[0])]  # 重复推送
        + [notification(it) for it in OK[1:]]
    )
    src, journal = make_source(tmp_path, [FakeWs(script)])
    events = await collect(src.stream(), len(OK))
    await src.aclose()
    journal.close()
    assert len(events) == len(OK)
    assert len({e.signature for e in events}) == len(OK)
    failed_sigs = {it["signature"] for it in FAILED}
    assert not failed_sigs & {e.signature for e in events}
    # 每条推送都先写进了日志
    notes = list(read_journal(tmp_path / "journal", kinds=[KIND_NOTIFICATION]))
    assert len(notes) >= len(CREATES)
    assert src.decoder.failed_skipped == len(FAILED)
    assert src.decoder.seen.duplicates == 1
    assert src.stats.wss_bytes > 0


async def test_reconnect_backfill_and_replay_equivalence(tmp_path: Path) -> None:
    """断线 → 退避重连 → 用 HTTP 补抓断线期间的建币（第一次 429）→ 新连接上的重复推送被去重。
    然后用同一份事件日志重放，输出必须与实时完全一致。"""
    first, gap, rest = OK[:8], OK[8:15], OK[12:]  # rest 与 gap 有重叠（12~14）
    by_sig = {it["signature"]: it["tx"] for it in CREATES}
    calls: list[str] = []

    def handler(body: dict[str, Any]) -> httpx.Response:
        calls.append(body["method"])
        if body["method"] == "getSignaturesForAddress":
            assert body["params"][0] == pump_config().mint_authority
            assert body["params"][1]["until"] == first[-1]["signature"]
            # 最新的在前；混进一笔失败交易
            sigs = [{"signature": it["signature"], "err": None} for it in reversed(gap)]
            sigs.insert(2, {"signature": FAILED[0]["signature"], "err": {"x": 1}})
            return ok(sigs)
        if body["method"] == "getTransaction":
            if calls.count("getTransaction") == 1:
                return httpx.Response(429, headers={"Retry-After": "2"})
            return ok(by_sig[body["params"][0]])
        raise AssertionError(body["method"])

    clock = FakeClock(auto_advance=True)
    rpc = fake_rpc(handler, clock)
    events_log: list[RateLimitEvent] = []
    ws1 = FakeWs([ACK] + [notification(it) for it in first] + [ConnectionError("reset")])
    ws2 = FakeWs([ACK] + [notification(it) for it in rest])
    src, journal = make_source(tmp_path, [ws1, ws2], rpc=rpc, clock=clock, events=events_log)
    live = await collect(src.stream(), len(OK))
    await src.aclose()
    await rpc.aclose()
    journal.close()

    assert [e.signature for e in live] == [it["signature"] for it in OK]
    backfilled = [e for e in live if e.raw.get("backfilled")]
    assert [e.signature for e in backfilled] == [it["signature"] for it in gap]
    assert src.stats.disconnects == 1
    assert src.stats.backfilled == len(gap)
    assert calls.count("getTransaction") == len(gap) + 1  # 失败交易不查；429 重试一次
    assert any(ev.kind == "disconnect" for ev in events_log)
    statuses = [r.data["status"] for r in read_journal(tmp_path / "journal", kinds=[KIND_STATUS])]
    assert statuses.count("subscribed") == 2

    # ---- 重放 ----
    replay = ReplaySource(
        ReplaySource.Params(),
        decoders=[PumpLogsDecoder(pump_config())],
        journal_dir=tmp_path / "journal",
        clock=FakeClock(start=0, auto_advance=True),
    )
    replayed = [ev async for ev in replay.stream()]
    assert replayed == live
    assert [e.detected_ts for e in replayed] == [e.detected_ts for e in live]
    assert [e.raw for e in replayed] == [e.raw for e in live]


async def test_subscription_error_then_success(tmp_path: Path) -> None:
    err = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}})
    events_log: list[RateLimitEvent] = []
    src, _ = make_source(
        tmp_path, [FakeWs([err]), FakeWs([ACK, notification(OK[0])])], events=events_log
    )
    events = await collect(src.stream(), 1)
    assert events[0].signature == OK[0]["signature"]
    assert src.stats.disconnects == 1
    assert "SubscriptionError" in events_log[0].detail


async def test_truncated_logs_fetch_full_transaction(tmp_path: Path) -> None:
    """日志被截断、看不到建币事件时，去查完整交易；重放时直接用写进日志的那笔交易。"""
    item = OK[0]
    program = pump_config().program_id
    truncated = {
        "jsonrpc": "2.0",
        "method": "logsNotification",
        "params": {
            "result": {
                "context": {"slot": item["tx"]["slot"]},
                "value": {
                    "signature": item["signature"],
                    "err": None,
                    "logs": [
                        f"Program {program} invoke [1]",
                        "Program log: Instruction: CreateV2",
                        "Log truncated",
                    ],
                },
            },
            "subscription": 7,
        },
    }
    clock = FakeClock(auto_advance=True)
    rpc = fake_rpc(lambda body: ok(item["tx"]), clock)
    src, journal = make_source(
        tmp_path, [FakeWs([ACK, json.dumps(truncated)])], rpc=rpc, clock=clock
    )
    live = await collect(src.stream(), 1)
    await rpc.aclose()
    journal.close()
    assert live[0].signature == item["signature"]
    assert src.decoder.truncated == 1

    replay = ReplaySource(
        ReplaySource.Params(),
        decoders=[PumpLogsDecoder(pump_config())],
        journal_dir=tmp_path / "journal",
    )
    assert [ev async for ev in replay.stream()] == live


async def test_wss_budget_exhausted_pauses_until_next_day(tmp_path: Path) -> None:
    clock = FakeClock(start=1_796_515_100.0, auto_advance=True)  # 离 UTC 零点还有 100 秒
    budget = DailyBudget(
        BudgetSettings(daily_credits={"http": 1000, "wss": 1}, reserve_ratio=0.2), clock
    )
    ws1 = FakeWs([ACK] + [notification(it) for it in OK[:3]])
    ws2 = FakeWs([ACK, notification(OK[5])])
    src, journal = make_source(tmp_path, [ws1, ws2], budget=budget, clock=clock)
    events = await collect(src.stream(), 2)
    journal.close()
    # 第一条推送就把 1 额度用完了：输出这一条后断开，等到第二天再连
    assert [e.signature for e in events] == [OK[0]["signature"], OK[5]["signature"]]
    assert src.stats.budget_pauses == 1
    assert ws1.closed
    statuses = [r.data["status"] for r in read_journal(tmp_path / "journal", kinds=[KIND_STATUS])]
    assert "wss_budget_exhausted" in statuses
    assert budget.usage("wss").bytes > 0


async def test_connect_errors_back_off_exponentially(tmp_path: Path) -> None:
    clock = FakeClock(auto_advance=True)
    attempts = {"n": 0}

    async def flaky() -> FakeWs:
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise OSError("connection refused")
        return FakeWs([ACK, notification(OK[0])])

    journal = Journal(tmp_path / "j")
    src = RpcLogsSource(
        RpcLogsSource.Params(reconnect_base_s=1, reconnect_max_s=100),
        pump=pump_config(),
        connector=flaky,
        clock=clock,
        journal=journal,
    )
    await collect(src.stream(), 1)
    journal.close()
    # 1 + 2 + 4 秒（加最多 20% 抖动）
    assert 7 <= clock.total_slept <= 7 * 1.2 + 1e-9


@pytest.mark.parametrize("bad", ["not json", json.dumps({"method": "other"})])
async def test_garbage_messages_do_not_crash(tmp_path: Path, bad: str) -> None:
    src, _ = make_source(tmp_path, [FakeWs([ACK, bad, notification(OK[0])])])
    events = await collect(src.stream(), 1)
    assert events[0].signature == OK[0]["signature"]
    assert src.stats.disconnects == 0  # 坏消息直接忽略，不断开
