"""检查用的外部输入记录与重放（checks/calls.py）以及批量合并器。全部在虚拟时间里跑。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from memebot.checks.calls import (
    KIND_CALL,
    Batcher,
    CallFailed,
    LiveCallLog,
    ReplayCallLog,
    ReplayMissing,
)
from memebot.core.virtual_time import VirtualClock, run_virtual
from memebot.storage.journal import Journal, read_journal

START = 1_796_500_000.0


def test_live_records_then_replay_returns_same_values_at_same_times(tmp_path: Path) -> None:
    async def live() -> list[tuple[object, float]]:
        clock = VirtualClock()
        log = LiveCallLog(clock, Journal(tmp_path))
        out = []

        async def slow(v: object, delay: float) -> object:
            await clock.sleep(delay)
            return v

        out.append(await log.call("dex:A", lambda: slow({"p": 1}, 0.4)))
        out.append(await log.call("dex:A", lambda: slow(None, 2.0)))
        out.append(await log.call("db:A", lambda: slow(3, 0.0)))

        async def boom() -> object:
            await clock.sleep(1.0)
            raise TimeoutError("超时了")

        with pytest.raises(CallFailed, match="TimeoutError: 超时了"):
            await log.call("rpc:A", boom)
        log.submitted("A")
        log.cancelled("B")
        return out

    recorded = run_virtual(live(), start=START)
    assert [ts - START for _, ts in recorded] == pytest.approx([0.4, 2.4, 2.4])
    kinds = [r.kind for r in read_journal(tmp_path)]
    assert kinds.count(KIND_CALL) == 4

    async def replay() -> list[tuple[object, float]]:
        clock = VirtualClock()
        log = ReplayCallLog.from_journal(tmp_path, clock)
        assert log.should_evaluate("A") and not log.should_evaluate("B")
        assert not log.should_evaluate("C")  # 实时没送检过

        async def never() -> object:
            raise AssertionError("重放不应访问外部服务")

        out = [await log.call("dex:A", never), await log.call("dex:A", never)]
        out.append(await log.call("db:A", never))
        assert clock.now() == pytest.approx(START + 2.4)  # 睡到了当时取到数据的时刻
        with pytest.raises(CallFailed, match="TimeoutError: 超时了"):
            await log.call("rpc:A", never)
        with pytest.raises(ReplayMissing):
            await log.call("dex:A", never)  # 记录用完了
        assert log.unused() == 0 and log.missing == 1
        return out

    assert run_virtual(replay(), start=START) == recorded


def test_replay_of_old_journal_evaluates_everything(tmp_path: Path) -> None:
    async def go() -> None:
        log = ReplayCallLog.from_journal(tmp_path, VirtualClock())
        assert log.legacy and log.should_evaluate("anything")

    Journal(tmp_path).close()
    run_virtual(go(), start=START)


def test_batcher_merges_by_window_and_size() -> None:
    calls: list[list[str]] = []

    async def fetch_many(keys: list[str]) -> dict[str, int]:
        calls.append(keys)
        await asyncio.sleep(0.5)
        return {k: len(k) for k in keys if k != "missing"}

    async def go() -> None:
        clock = VirtualClock()
        b: Batcher[str, int] = Batcher(fetch_many, max_size=3, window_s=1.0, clock=clock)

        async def later(key: str, delay: float) -> int | None:
            await clock.sleep(delay)
            return await b.get(key)

        got = await asyncio.gather(
            later("a", 0), later("bb", 0.2), later("missing", 0.9), later("dddd", 1.5)
        )
        assert got == [1, 2, None, 4]
        # 前 3 个凑满立即发；第 4 个单独等满 1 秒窗口
        assert calls == [["a", "bb", "missing"], ["dddd"]]
        assert clock.now() == pytest.approx(START + 1.5 + 1.0 + 0.5)
        await b.aclose()

    run_virtual(go(), start=START)


def test_batcher_failure_reaches_every_waiter() -> None:
    async def fetch_many(keys: list[str]) -> dict[str, int]:
        raise ConnectionError("挂了")

    async def go() -> None:
        b: Batcher[str, int] = Batcher(fetch_many, max_size=10, window_s=0.1, clock=VirtualClock())
        results = await asyncio.gather(b.get("x"), b.get("y"), return_exceptions=True)
        assert all(isinstance(r, ConnectionError) for r in results)

    run_virtual(go(), start=START)


def test_batcher_accumulates_while_a_batch_is_in_flight() -> None:
    """限流器很慢时（每个请求 2 秒）：在途的一批没回来，后来的 key 攒成下一批，
    而不是每个窗口各发一批。"""
    calls: list[tuple[float, list[str]]] = []

    async def go() -> None:
        clock = VirtualClock()

        async def fetch_many(keys: list[str]) -> dict[str, int]:
            calls.append((clock.now() - START, keys))
            await clock.sleep(2.0)
            return {k: len(k) for k in keys}

        b: Batcher[str, int] = Batcher(
            fetch_many, max_size=30, window_s=0.5, clock=clock, max_inflight=1
        )

        async def later(key: str, delay: float) -> int | None:
            await clock.sleep(delay)
            return await b.get(key)

        keys = [("k" * (i + 1), 0.6 * i) for i in range(8)]  # 每 0.6 秒来一个，共 4.2 秒
        got = await asyncio.gather(*(later(k, d) for k, d in keys))
        assert got == [len(k) for k, _ in keys]
        await b.aclose()

    run_virtual(go(), start=START)
    # 不限在途时会发 8 批；限 1 批在途：0.5 秒发第 1 批，2.5 秒发第 2 批（期间攒了 4 个）……
    assert [len(k) for _, k in calls] == [1, 4, 3]
    assert [t for t, _ in calls] == pytest.approx([0.5, 2.5, 4.5])
    with pytest.raises(ValueError, match="max_inflight"):
        Batcher(lambda keys: None, max_size=1, window_s=0, clock=VirtualClock(), max_inflight=0)  # type: ignore[arg-type,return-value]
