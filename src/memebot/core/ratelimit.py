"""限流器：控制对外请求的速度，被限流（HTTP 429）时自动退避重试（需求 §7）。

免费档非常紧（实测同时发 3 个请求就触发过 429），所以每个数据提供者都要经过一个 `RateLimiter`：

1. **令牌桶**：桶里最多放 `burst` 个令牌，每秒补充 `rate_per_s` 个；每次请求先拿一个令牌，
   拿不到就排队等。这样请求速度平均不超过 `rate_per_s`。
2. **并发上限**：同一时刻最多 `max_concurrency` 个请求在路上。
3. **退避重试**：遇到 429 / 超时 / 临时错误，等一会儿再试，每次等待时间翻倍（指数退避），
   再加一点随机抖动，避免多个请求同时重试又撞在一起。服务方给了 `Retry-After` 就听它的。
4. **共享冷却**：只要有一个请求收到 429，同一提供者的所有请求都先停一停，而不是继续撞墙。
5. **记录**：每次被限流/超时都生成一条 `RateLimitEvent`，最终写进数据库和报告。

使用方式：

    limiter = RateLimiter("solana_rpc", settings, clock, on_event=repo.save_rate_limit_event)
    result = await limiter.call(lambda: http_client.post(...))

被调用的函数需要把"被限流"翻译成 `RateLimited` 异常、把"可以重试的错误"翻译成 `TransientError`，
这部分由各个数据提供者负责（阶段 1）。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, Field

from memebot.core.clock import Clock
from memebot.core.logging import get_logger, safe_str
from memebot.core.types import RateLimitEvent

T = TypeVar("T")

log = get_logger(__name__)

_EPSILON = 1e-9
_MIN_WAIT_S = 1e-3  # 令牌桶单次最少等 1 毫秒


class RateLimited(Exception):
    """服务方说"太快了"（HTTP 429 或等价的 JSON-RPC 错误）。"""

    def __init__(self, retry_after: float | None = None, detail: str = "") -> None:
        super().__init__(detail or "rate limited")
        self.retry_after = retry_after


class TransientError(Exception):
    """临时性错误（5xx、连接被重置等），稍后重试可能成功。"""


class RetryExhausted(Exception):
    """重试了很多次仍然失败。"""


class RateLimitSettings(BaseModel):
    """单个数据提供者的限流参数。默认值刻意保守。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rate_per_s: float = Field(5.0, gt=0, description="平均每秒最多几个请求")
    burst: int = Field(1, ge=1, description="令牌桶容量：允许短时间内连发几个请求")
    max_concurrency: int = Field(1, ge=1, description="同时在路上的请求数上限")
    timeout_s: float = Field(10.0, gt=0, description="单个请求的超时时间（秒）")
    max_attempts: int = Field(8, ge=1, description="最多尝试几次（含第一次）")
    backoff_base_s: float = Field(0.5, gt=0, description="第一次重试前等待的秒数")
    backoff_max_s: float = Field(30.0, gt=0, description="单次等待的上限（秒）")
    jitter: float = Field(0.2, ge=0, le=1, description="随机抖动比例，0.2 表示多等 0%~20%")


@dataclass
class LimiterStats:
    """限流器的统计数字，用于报告。"""

    requests: int = 0  # 实际发出的请求次数（含重试）
    succeeded: int = 0
    rate_limited: int = 0  # 收到 429 的次数
    timeouts: int = 0
    transient_errors: int = 0
    exhausted: int = 0  # 重试用尽、最终失败的次数


class TokenBucket:
    """令牌桶。所有等待都通过注入的时钟完成，测试中可以用假时钟。"""

    def __init__(self, rate_per_s: float, capacity: int, clock: Clock) -> None:
        self._rate = rate_per_s
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._clock = clock
        self._last = clock.monotonic()
        self._lock = asyncio.Lock()  # 保证排队先来后到

    def _refill(self) -> None:
        now = self._clock.monotonic()
        elapsed = max(0.0, now - self._last)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._last = now

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                self._refill()
                # 浮点数计算会有极小误差（例如 0.9999999999999999），留一点容差，
                # 否则会出现"差一丁点令牌、等一丁点时间、时间却加不上去"的死循环
                if self._tokens >= 1.0 - _EPSILON:
                    self._tokens = max(0.0, self._tokens - 1.0)
                    return
                wait = (1.0 - self._tokens) / self._rate
                await self._clock.sleep(max(wait, _MIN_WAIT_S))


class RateLimiter:
    """一个数据提供者专用的限流器（令牌桶 + 并发上限 + 退避重试 + 记录）。"""

    def __init__(
        self,
        provider: str,
        settings: RateLimitSettings,
        clock: Clock,
        *,
        on_event: Callable[[RateLimitEvent], None] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.provider = provider
        self.settings = settings
        self._clock = clock
        self._bucket = TokenBucket(settings.rate_per_s, settings.burst, clock)
        self._sem = asyncio.Semaphore(settings.max_concurrency)
        self._on_event = on_event
        self._rng = rng or random.Random(0)  # 固定种子：重放时抖动也可复现
        self._cooldown_until = 0.0  # 单调时间；收到 429 后，所有请求都要等到这个时刻
        self.stats = LimiterStats()

    def backoff_delay(self, attempt: int) -> float:
        """第 attempt 次失败后应等待的秒数：base * 2^(attempt-1)，有上限，再加随机抖动。"""
        s = self.settings
        delay = min(s.backoff_max_s, s.backoff_base_s * (2 ** (attempt - 1)))
        return delay * (1.0 + s.jitter * self._rng.random())

    async def _wait_cooldown(self) -> None:
        while True:
            remaining = self._cooldown_until - self._clock.monotonic()
            if remaining <= 0:
                return
            await self._clock.sleep(remaining)

    def _record(self, kind: str, attempt: int, wait_s: float, detail: str) -> None:
        event = RateLimitEvent(
            provider=self.provider,
            ts=self._clock.now(),
            kind=kind,
            attempt=attempt,
            wait_s=round(wait_s, 6),
            detail=detail,
        )
        log.warning(
            "%s: %s（第 %d 次尝试），%.2f 秒后重试。%s",
            self.provider,
            kind,
            attempt,
            wait_s,
            detail,
        )
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # 记录失败不能影响主流程
                log.exception("记录限流事件失败")

    async def call(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        what: str = "",
        retry_forever: bool = False,
    ) -> T:
        """通过限流器执行一次外部调用。

        - `fn`：无参数的异步函数，每次重试都会重新调用它。
        - `what`：简短说明（会进日志，注意不要放地址），例如 "getAccountInfo"。
        - `retry_forever`：为 True 时不受 max_attempts 限制（用于"绝不能丢"的场景，如补漏）。
        """
        attempt = 0
        while True:
            attempt += 1
            await self._wait_cooldown()
            await self._bucket.acquire()

            kind: str
            delay: float
            detail: str
            async with self._sem:
                self.stats.requests += 1
                try:
                    result = await asyncio.wait_for(fn(), timeout=self.settings.timeout_s)
                except RateLimited as e:
                    self.stats.rate_limited += 1
                    kind = "rate_limited"
                    delay = max(e.retry_after or 0.0, self.backoff_delay(attempt))
                    # 共享冷却：让同一提供者的其他请求也先停下
                    self._cooldown_until = max(
                        self._cooldown_until, self._clock.monotonic() + delay
                    )
                    detail = safe_str(e)
                except TimeoutError as e:
                    self.stats.timeouts += 1
                    kind, delay, detail = "timeout", self.backoff_delay(attempt), safe_str(e)
                except TransientError as e:
                    self.stats.transient_errors += 1
                    kind = "transient_error"
                    delay, detail = self.backoff_delay(attempt), safe_str(e)
                else:
                    self.stats.succeeded += 1
                    return result

            # 走到这里说明本次失败了；先释放并发名额，再等待
            if what:
                detail = f"[{what}] {detail}"
            if not retry_forever and attempt >= self.settings.max_attempts:
                self.stats.exhausted += 1
                self._record(kind, attempt, 0.0, detail + "（重试次数已用尽）")
                raise RetryExhausted(f"{self.provider} {what} 重试 {attempt} 次后仍失败：{detail}")
            self._record(kind, attempt, delay, detail)
            await self._clock.sleep(delay)
