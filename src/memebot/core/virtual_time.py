"""严格的虚拟时间调度：用于重放和测试（阶段 3 之前替换 FakeClock 自动模式的局限）。

FakeClock 自动模式的问题：每个 `sleep` 各自把时间往前加，几个任务并发 sleep 时时间会"乱跳"；
而且 asyncio 自带的超时（wait_for / timeout）仍然按真实时间走，与假时钟不一致。

这里的做法：替换 asyncio 事件循环的"时间"和"等待"两件事——
- `loop.time()` 返回虚拟时间（直接用 Unix 秒，便于与事件日志的 ts 对齐）；
- 事件循环本来要"阻塞等待 X 秒直到下一个定时器到期"时，不真的等，而是把虚拟时间直接拨到那个时刻。

因此：
- asyncio.sleep / wait_for / timeout / call_later 全部按虚拟时间运行，并发任务的定时器
  严格按到期先后执行，与真实运行的先后顺序一致；
- 只有"所有任务都在等、且没有任何定时器"时才会真的等一小会儿（给线程池等真实 I/O 机会），
  仍然没有动静就判定为死锁并报错，而不是永远卡住。

只用于不访问网络的场景（重放、测试）。实时运行用真实时钟（SystemClock）。
"""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Coroutine, Mapping
from typing import Any, TypeVar

T = TypeVar("T")


class VirtualTimeDeadlock(RuntimeError):
    """所有任务都在等待，且没有任何定时器会唤醒它们。"""


class _VirtualSelector(selectors.BaseSelector):
    """包装真实的 selector：有真实 I/O 就处理，否则把虚拟时间拨到下一个定时器。"""

    def __init__(self, real: selectors.BaseSelector, deadlock_wait_s: float) -> None:
        self._real = real
        self._deadlock_wait_s = deadlock_wait_s
        self.loop: VirtualTimeLoop | None = None

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        return self._real.register(fileobj, events, data)

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        return self._real.unregister(fileobj)

    def modify(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        return self._real.modify(fileobj, events, data)

    def get_map(self) -> Mapping[Any, selectors.SelectorKey]:
        return self._real.get_map()

    def close(self) -> None:
        self._real.close()

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = self._real.select(0)  # 先看有没有真实 I/O（例如线程池回调）
        if ready or timeout == 0:
            return ready
        if timeout is None:
            # 没有定时器：真的等一会儿，给真实 I/O 机会；还是没动静就是死锁
            ready = self._real.select(self._deadlock_wait_s)
            if not ready:
                raise VirtualTimeDeadlock("虚拟时间：所有任务都在等待，且没有定时器能唤醒它们")
            return ready
        assert self.loop is not None
        self.loop.advance_to(self.loop.time() + timeout)
        return []


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """时间是虚拟的事件循环。"""

    def __init__(self, start: float = 0.0, *, deadlock_wait_s: float = 2.0) -> None:
        selector = _VirtualSelector(selectors.DefaultSelector(), deadlock_wait_s)
        self._virtual_now = float(start)
        super().__init__(selector)
        selector.loop = self
        # asyncio 用 time() + _clock_resolution 判断定时器是否到期。虚拟时间直接用 Unix 秒
        # （约 1.8e9），这个量级的相邻浮点数相差约 2.4e-7 秒，默认分辨率（1e-9）加上去等于没加，
        # 恰好到期的定时器会被判为"未到期"而死循环。所以分辨率取 1 微秒。
        self._clock_resolution = 1e-6

    def time(self) -> float:
        return self._virtual_now

    # 参数签名必须与 asyncio 的同名方法一致
    async def shutdown_default_executor(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        """关闭线程池：按真实时间等线程结束（标准实现的超时走虚拟时间，会瞬间"超时"）。"""
        self._executor_shutdown_called = True
        executor = getattr(self, "_default_executor", None)
        if executor is not None:
            executor.shutdown(wait=True)

    def advance_to(self, t: float) -> None:
        """把虚拟时间往前拨（只能往前）。到期的定时器会在下一轮循环里执行。"""
        if t < self._virtual_now:
            raise ValueError("时间不能倒流")
        self._virtual_now = float(t)


class VirtualClock:
    """`Clock` 接口在虚拟时间事件循环上的实现。必须在 VirtualTimeLoop 里使用。"""

    def __init__(self) -> None:
        self._bound: VirtualTimeLoop | None = None

    def _loop(self) -> VirtualTimeLoop:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 循环已结束（例如运行完后打印汇总）：读时间仍返回结束时的虚拟时间
            if self._bound is not None:
                return self._bound
            raise RuntimeError(
                "VirtualClock 只能在 VirtualTimeLoop 中使用（见 run_virtual）"
            ) from None
        if not isinstance(loop, VirtualTimeLoop):
            raise RuntimeError("VirtualClock 只能在 VirtualTimeLoop 中使用（见 run_virtual）")
        self._bound = loop
        return loop

    def now(self) -> float:
        return self._loop().time()

    def monotonic(self) -> float:
        return self._loop().time()

    async def sleep(self, seconds: float) -> None:
        self._loop()  # 确认在虚拟时间循环里，并记住这个循环
        await asyncio.sleep(max(0.0, seconds))

    async def sleep_until(self, t: float) -> None:
        """睡到时刻 t。期间其他任务的定时器按先后顺序正常执行；醒来时时间精确等于 t。"""
        loop = self._loop()
        delay = t - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        if loop.time() < t:  # 浮点误差：保证醒来时 now() 恰好是 t
            loop.advance_to(t)

    def set_time(self, t: float) -> None:
        """直接把时间拨到 t（只能往前）。一般应优先用 sleep_until，让中间的定时器按时执行。"""
        self._loop().advance_to(t)


def run_virtual(
    coro: Coroutine[Any, Any, T], *, start: float = 0.0, deadlock_wait_s: float = 2.0
) -> T:
    """在虚拟时间事件循环里运行一个协程（类似 asyncio.run）。"""
    with asyncio.Runner(
        loop_factory=lambda: VirtualTimeLoop(start, deadlock_wait_s=deadlock_wait_s)
    ) as runner:
        return runner.run(coro)
