"""时钟。

程序里所有"现在几点""等几秒"都必须通过 `Clock` 接口获取（需求 §5），不要直接调用
`time.time()` 或 `asyncio.sleep()`。好处：
- 实时运行时用 `SystemClock`（真实时间）。
- 测试和回放时用 `FakeClock`（假时钟），时间由测试代码手动拨动，
  "等 30 秒"瞬间完成，而且每次运行结果完全一样。
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    def now(self) -> float:
        """当前时间（UNIX 秒，UTC）。用于给事件、快照打时间戳。"""
        ...

    def monotonic(self) -> float:
        """单调时间（只增不减）。用于计算时间间隔，例如限流器。"""
        ...

    async def sleep(self, seconds: float) -> None:
        """等待指定秒数。"""
        ...

    async def sleep_until(self, t: float) -> None:
        """等到时刻 t（UNIX 秒）。t 已经过去时立即返回。"""
        ...


class SystemClock:
    """真实时钟。"""

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def sleep_until(self, t: float) -> None:
        await asyncio.sleep(max(0.0, t - time.time()))


class FakeClock:
    """测试用的假时钟。

    两种用法：
    - 手动模式（默认）：`await clock.sleep(5)` 会一直等，直到测试代码调用
      `await clock.advance(5)` 把时间往前拨 5 秒。适合精确测试"重试前等了多久"。
    - 自动模式（auto_advance=True）：`sleep(5)` 直接把时间加 5 秒并立即返回。
      适合不关心并发细节、只想让时间快速流逝的场景（例如回放）。
    """

    def __init__(self, start: float = 1_700_000_000.0, *, auto_advance: bool = False) -> None:
        self._t = float(start)
        self.auto_advance = auto_advance
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._seq = itertools.count()  # 同一时刻到期的多个等待者按先来后到唤醒
        self.total_slept = 0.0  # 自动模式下累计"睡"了多久，方便测试断言

    def now(self) -> float:
        return self._t

    def monotonic(self) -> float:
        return self._t

    async def sleep(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        if seconds == 0.0:
            await asyncio.sleep(0)
            return
        if self.auto_advance:
            self._t += seconds
            self.total_slept += seconds
            await asyncio.sleep(0)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._t + seconds, next(self._seq), fut))
        await fut

    @property
    def pending_sleepers(self) -> int:
        """当前还在等待的 sleep 数量（不含已取消的）。"""
        return sum(1 for _, _, f in self._sleepers if not f.done())

    async def advance(self, seconds: float) -> None:
        """把时间往前拨 `seconds` 秒，并依次唤醒到期的 sleep。"""
        if seconds < 0:
            raise ValueError("时间不能倒流")
        target = self._t + seconds
        while self._sleepers and self._sleepers[0][0] <= target:
            deadline, _, fut = heapq.heappop(self._sleepers)
            self._t = max(self._t, deadline)
            if not fut.done():
                fut.set_result(None)
                await _let_others_run()  # 让被唤醒的任务跑起来（它可能又会 sleep）
        self._t = target
        await _let_others_run()

    async def sleep_until(self, t: float) -> None:
        """睡到时刻 t（醒来时 now() 恰好是 t）。自动模式下直接把时间拨到 t。"""
        if self.auto_advance:
            if t > self._t:
                self.total_slept += t - self._t
                self._t = float(t)
            await asyncio.sleep(0)
            return
        delay = t - self._t
        if delay > 0:
            await self.sleep(delay)
        self._t = max(self._t, float(t))

    def set_time(self, t: float) -> None:
        """直接设定当前时间（只能往前）。不会唤醒等待者，适合在没有并发等待时使用。"""
        if t < self._t:
            raise ValueError("时间不能倒流")
        self._t = float(t)


async def _let_others_run(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)
