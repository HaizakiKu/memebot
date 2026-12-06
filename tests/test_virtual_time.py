"""严格虚拟时间调度：并发定时器按先后执行、asyncio 超时也走虚拟时间、死锁会报错。

这些测试是普通函数（不用 pytest-asyncio 的事件循环），各自用 run_virtual 跑在虚拟时间循环里。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.virtual_time import VirtualClock, VirtualTimeDeadlock, run_virtual

START = 1_796_500_000.0


def test_concurrent_sleepers_fire_in_deadline_order() -> None:
    clock = VirtualClock()
    order: list[tuple[str, float]] = []

    async def sleeper(name: str, delay: float) -> None:
        await clock.sleep(delay)
        order.append((name, clock.now()))

    async def main() -> None:
        await asyncio.gather(sleeper("a", 5), sleeper("b", 3), sleeper("c", 10), sleeper("d", 3))

    t0 = time.monotonic()
    run_virtual(main(), start=START)
    assert order == [("b", START + 3), ("d", START + 3), ("a", START + 5), ("c", START + 10)]
    assert time.monotonic() - t0 < 1.0  # 虚拟的 10 秒，真实时间几乎为 0


def test_asyncio_timeouts_use_virtual_time() -> None:
    clock = VirtualClock()

    async def main() -> float:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=30)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(60):
                await asyncio.Event().wait()
        return clock.now()

    t0 = time.monotonic()
    assert run_virtual(main(), start=START) == START + 90
    assert time.monotonic() - t0 < 1.0


def test_sleep_until_is_exact_and_lets_earlier_timers_run_first() -> None:
    clock = VirtualClock()
    seen: list[tuple[str, float]] = []

    async def background() -> None:
        await clock.sleep(7)
        seen.append(("timer", clock.now()))

    async def main() -> None:
        task = asyncio.create_task(background())
        target = START + 10.123456789
        await clock.sleep_until(target)
        seen.append(("woke", clock.now()))
        assert clock.now() == target
        await task

    run_virtual(main(), start=START)
    # 睡到 t+10 的过程中，t+7 到期的定时器先在 t+7 执行，而不是被"跳过"到 t+10
    assert seen == [("timer", START + 7), ("woke", START + 10.123456789)]


def test_long_jumps_are_instant() -> None:
    clock = VirtualClock()

    async def main() -> float:
        await clock.sleep(30 * 86_400)  # 30 天
        return clock.now()

    t0 = time.monotonic()
    assert run_virtual(main(), start=START) == START + 30 * 86_400
    assert time.monotonic() - t0 < 1.0


def test_deadlock_is_reported_instead_of_hanging() -> None:
    async def main() -> None:
        await asyncio.Event().wait()  # 永远没人 set，也没有定时器

    with pytest.raises(VirtualTimeDeadlock):
        run_virtual(main(), start=START, deadlock_wait_s=0.05)


def test_real_thread_work_still_completes() -> None:
    async def main() -> str:
        return await asyncio.to_thread(lambda: (time.sleep(0.02), "done")[1])

    assert run_virtual(main(), start=START) == "done"


def test_rate_limiter_paces_in_virtual_time() -> None:
    clock = VirtualClock()

    async def main() -> list[float]:
        limiter = RateLimiter("x", RateLimitSettings(rate_per_s=1, burst=1), clock)
        times: list[float] = []

        async def call() -> None:
            times.append(clock.now())

        await asyncio.gather(*(limiter.call(call) for _ in range(5)))
        return times

    times = run_virtual(main(), start=START)
    # 每秒 1 个：5 个请求跨越 4 秒（第一个立即发出）
    assert [round(t - START, 6) for t in times] == [0, 1, 2, 3, 4]


def test_virtual_clock_requires_virtual_loop() -> None:
    async def main() -> None:
        VirtualClock().now()

    with pytest.raises(RuntimeError, match="VirtualTimeLoop"):
        asyncio.run(main())
    with pytest.raises(RuntimeError, match="VirtualTimeLoop"):
        VirtualClock().now()
    # 运行结束后仍可读到最后的虚拟时间（用于打印汇总）
    clock = VirtualClock()
    run_virtual(clock.sleep(42), start=START)
    assert clock.now() == START + 42
    with pytest.raises(ValueError):
        run_virtual(_set_back(), start=START)


async def _set_back() -> None:
    VirtualClock().set_time(START - 1)
