"""限流器测试：令牌桶速度、并发上限、429 退避、共享冷却、重试用尽。

全部使用假时钟，"等 10 秒"瞬间完成，不访问网络。
"""

import asyncio

import pytest

from memebot.core.clock import FakeClock
from memebot.core.ratelimit import (
    RateLimited,
    RateLimiter,
    RateLimitSettings,
    RetryExhausted,
    TokenBucket,
    TransientError,
)
from memebot.core.types import RateLimitEvent


def _settings(**kw) -> RateLimitSettings:
    base = dict(rate_per_s=1000.0, burst=10, max_concurrency=4, jitter=0.0, backoff_base_s=0.5)
    base.update(kw)
    return RateLimitSettings(**base)


class Flaky:
    """前 n 次调用失败（抛出指定异常），之后成功。记录每次调用的时刻。"""

    def __init__(self, clock: FakeClock, failures: int, exc_factory) -> None:
        self.clock = clock
        self.failures = failures
        self.exc_factory = exc_factory
        self.call_times: list[float] = []

    async def __call__(self) -> str:
        self.call_times.append(self.clock.now())
        if len(self.call_times) <= self.failures:
            raise self.exc_factory()
        return "ok"


async def test_token_bucket_spaces_requests() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    bucket = TokenBucket(rate_per_s=5.0, capacity=1, clock=clock)
    times = []
    for _ in range(5):
        await bucket.acquire()
        times.append(round(clock.now(), 6))
    # 每秒 5 个 → 每 0.2 秒一个
    assert times == [0.0, 0.2, 0.4, 0.6, 0.8]


async def test_default_settings_are_conservative() -> None:
    s = RateLimitSettings()
    assert s.rate_per_s <= 5
    assert s.max_concurrency <= 2


async def test_429_backoff_then_success() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    events: list[RateLimitEvent] = []
    limiter = RateLimiter("rpc", _settings(), clock, on_event=events.append)
    fn = Flaky(clock, failures=2, exc_factory=lambda: RateLimited(detail="429 Too Many"))

    assert await limiter.call(fn, what="getAccountInfo") == "ok"
    # 第一次失败后等 0.5 秒，第二次失败后等 1.0 秒（指数退避，抖动设为 0）
    assert fn.call_times == [0.0, 0.5, 1.5]
    assert limiter.stats.rate_limited == 2
    assert limiter.stats.succeeded == 1
    assert [e.kind for e in events] == ["rate_limited", "rate_limited"]
    assert [e.wait_s for e in events] == [0.5, 1.0]
    assert all("getAccountInfo" in e.detail for e in events)


async def test_retry_after_is_respected() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    limiter = RateLimiter("rpc", _settings(), clock)
    fn = Flaky(clock, failures=1, exc_factory=lambda: RateLimited(retry_after=7.0))
    await limiter.call(fn)
    assert fn.call_times == [0.0, 7.0]


async def test_backoff_has_cap_and_jitter_is_deterministic() -> None:
    clock = FakeClock()
    s = _settings(backoff_base_s=1.0, backoff_max_s=5.0, jitter=0.2)
    a = RateLimiter("x", s, clock)
    b = RateLimiter("x", s, clock)
    seq_a = [a.backoff_delay(i) for i in range(1, 8)]
    seq_b = [b.backoff_delay(i) for i in range(1, 8)]
    assert seq_a == seq_b  # 固定种子：可复现
    assert all(d <= 5.0 * 1.2 for d in seq_a)  # 有上限
    assert seq_a[0] >= 1.0  # 抖动只会多等，不会少等


async def test_retry_exhausted_raises_and_records() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    events: list[RateLimitEvent] = []
    limiter = RateLimiter("rpc", _settings(max_attempts=3), clock, on_event=events.append)
    fn = Flaky(clock, failures=100, exc_factory=lambda: RateLimited())
    with pytest.raises(RetryExhausted):
        await limiter.call(fn)
    assert len(fn.call_times) == 3
    assert limiter.stats.exhausted == 1
    assert len(events) == 3


async def test_retry_forever_never_gives_up() -> None:
    """ "不得丢事件"的场景：一直重试直到成功。"""
    clock = FakeClock(start=0.0, auto_advance=True)
    limiter = RateLimiter("rpc", _settings(max_attempts=2), clock)
    fn = Flaky(clock, failures=20, exc_factory=lambda: TransientError("502"))
    assert await limiter.call(fn, retry_forever=True) == "ok"
    assert limiter.stats.transient_errors == 20


async def test_timeout_is_retried() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    limiter = RateLimiter("rpc", _settings(timeout_s=0.01), clock)
    calls = 0

    async def slow_then_fast() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(1)  # 真实地慢 1 秒，会被 0.01 秒的超时打断
        return "ok"

    assert await limiter.call(slow_then_fast) == "ok"
    assert limiter.stats.timeouts == 1


async def test_other_exceptions_are_not_retried() -> None:
    """程序 bug 之类的错误不应被重试掩盖，直接抛出。"""
    clock = FakeClock(start=0.0, auto_advance=True)
    limiter = RateLimiter("rpc", _settings(), clock)
    fn = Flaky(clock, failures=1, exc_factory=lambda: ValueError("bug"))
    with pytest.raises(ValueError):
        await limiter.call(fn)
    assert len(fn.call_times) == 1


async def test_max_concurrency_is_enforced() -> None:
    clock = FakeClock(start=0.0, auto_advance=True)
    limiter = RateLimiter("rpc", _settings(max_concurrency=1), clock)
    in_flight = 0
    peak = 0

    async def work() -> None:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        for _ in range(5):
            await asyncio.sleep(0)
        in_flight -= 1

    await asyncio.gather(*(limiter.call(work) for _ in range(5)))
    assert peak == 1


async def test_429_triggers_shared_cooldown() -> None:
    """一个请求收到 429 后，同一提供者的其他请求也要等冷却结束才发出。"""
    clock = FakeClock(start=0.0)  # 手动拨动
    limiter = RateLimiter("rpc", _settings(), clock)
    call_log: list[tuple[str, float]] = []
    a_failed = False

    async def fn_a() -> str:
        nonlocal a_failed
        call_log.append(("A", clock.now()))
        if not a_failed:
            a_failed = True
            raise RateLimited(retry_after=10.0)
        return "a"

    async def fn_b() -> str:
        call_log.append(("B", clock.now()))
        return "b"

    task_a = asyncio.create_task(limiter.call(fn_a))
    for _ in range(5):
        await asyncio.sleep(0)
    assert call_log == [("A", 0.0)]  # A 已经吃了一个 429

    task_b = asyncio.create_task(limiter.call(fn_b))
    for _ in range(5):
        await asyncio.sleep(0)
    assert call_log == [("A", 0.0)]  # B 在冷却期内，不能发请求

    await clock.advance(10.0)
    assert await task_a == "a"
    assert await task_b == "b"
    assert all(t >= 10.0 for name, t in call_log[1:])
