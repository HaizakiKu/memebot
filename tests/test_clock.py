"""时钟的测试。"""

import asyncio

import pytest

from memebot.core.clock import Clock, FakeClock, SystemClock


def test_both_clocks_satisfy_protocol() -> None:
    assert isinstance(SystemClock(), Clock)
    assert isinstance(FakeClock(), Clock)


async def test_fake_clock_manual_advance_wakes_in_order() -> None:
    clock = FakeClock(start=1000.0)
    woke: list[tuple[str, float]] = []

    async def sleeper(name: str, seconds: float) -> None:
        await clock.sleep(seconds)
        woke.append((name, clock.now()))

    tasks = [
        asyncio.create_task(sleeper("late", 5)),
        asyncio.create_task(sleeper("early", 2)),
    ]
    await asyncio.sleep(0)
    assert clock.pending_sleepers == 2

    await clock.advance(1)
    assert woke == []  # 还没到时间
    await clock.advance(1)
    assert woke == [("early", 1002.0)]
    await clock.advance(10)
    assert woke == [("early", 1002.0), ("late", 1005.0)]
    assert clock.now() == 1012.0
    await asyncio.gather(*tasks)


async def test_fake_clock_chained_sleeps_within_one_advance() -> None:
    """被唤醒的任务又 sleep 了一次，只要还在拨动范围内，也应该被唤醒。"""
    clock = FakeClock(start=0.0)
    stamps: list[float] = []

    async def worker() -> None:
        for _ in range(3):
            await clock.sleep(1)
            stamps.append(clock.now())

    task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    await clock.advance(3)
    await task
    assert stamps == [1.0, 2.0, 3.0]


async def test_fake_clock_auto_advance() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    await clock.sleep(30)
    assert clock.now() == 30.0
    assert clock.total_slept == 30.0


async def test_cancelled_sleep_is_ignored() -> None:
    clock = FakeClock(start=0.0)
    task = asyncio.create_task(clock.sleep(5))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert clock.pending_sleepers == 0
    await clock.advance(10)  # 不应报错


def test_time_cannot_go_backwards() -> None:
    clock = FakeClock(start=10.0)
    with pytest.raises(ValueError):
        clock.set_time(5.0)
