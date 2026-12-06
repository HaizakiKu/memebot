"""检查用到的"外部输入"统一经过这里：实时运行时记进事件日志，重放时原样取回。

为什么需要：筛选结果要能在同一批历史数据上**完全复现**（需求 §15 端到端测试）。
检查会用到 DexScreener 行情、链上账户、本地数据库里的统计、当时的额度状态……
这些东西重放时要么查不到（网络），要么已经变了（数据库、额度）。所以：

- 实时（`LiveCallLog`）：真的去取，取到后把结果（或错误信息）连同"取到的时刻"写进事件日志，
  记录类型 `check.call`，用一个 key 标识（例如 `dex:<mint>`、`chain.accounts:<mint>`）；
- 重放（`ReplayCallLog`）：不访问任何外部服务，按 key 先进先出取出当时的记录，
  并在虚拟时间里"睡到"当时取到结果的时刻，再把结果（或同样的错误）交给检查。

只要检查逻辑和配置不变，重放得到的每个检查结果、每条决策（包括时间戳）都与实时一模一样。
改了配置（例如阈值变了、导致更多币走到链上检查）时，没有录到的数据会报 `ReplayMissing`，
对应的币记为"重放缺少录制数据"并单独计数——这是"录制数据重放"固有的局限，见 docs/DESIGN.md。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.storage.journal import Journal, JournalRecord, read_journal

log = get_logger(__name__)

KIND_CALL = "check.call"  # 一次外部输入：{"key", "value"} 或 {"key", "error"}
KIND_SUBMITTED = "check.submitted"  # 送进筛选流水线的币：{"mint"}
KIND_CANCELLED = "check.cancelled"  # 实时运行结束时还没判完的币：{"mint"}

K = TypeVar("K")
V = TypeVar("V")


class CallFailed(RuntimeError):
    """取数据失败（实时时的异常，或重放时还原的同一个错误）。消息与实时一致。"""


class ReplayMissing(RuntimeError):
    """重放时事件日志里没有这次调用的记录（通常是配置变了）。"""


class CallLog(Protocol):
    async def call(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
        """取数据：返回 (值, 取到的时刻)。值必须能转成 JSON。失败抛 CallFailed。"""
        ...

    def should_evaluate(self, mint: str) -> bool:
        """这个币要不要送检（重放时只送检实时运行送检过、且判完了的币）。"""
        ...

    def submitted(self, mint: str) -> None: ...

    def cancelled(self, mint: str) -> None: ...


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class LiveCallLog:
    """实时：真的取数据，并把结果写进事件日志。"""

    def __init__(self, clock: Clock, journal: Journal | None) -> None:
        self._clock = clock
        self._journal = journal
        self.calls = 0
        self.errors = 0

    async def call(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
        self.calls += 1
        try:
            value = await fetch()
        except Exception as exc:  # 取消（CancelledError）不在这里处理，照常向上传
            self.errors += 1
            message = _describe(exc)
            ts = self._clock.now()
            if self._journal is not None:
                self._journal.write(KIND_CALL, {"key": key, "error": message}, ts)
            raise CallFailed(message) from exc
        ts = self._clock.now()
        if self._journal is not None:
            self._journal.write(KIND_CALL, {"key": key, "value": value}, ts)
        return value, ts

    def should_evaluate(self, mint: str) -> bool:
        return True

    def submitted(self, mint: str) -> None:
        """记录"这个币送进了筛选"（重放时只送检这些币）。"""
        if self._journal is not None:
            self._journal.write(KIND_SUBMITTED, {"mint": mint}, self._clock.now())

    def cancelled(self, mint: str) -> None:
        """记录"这个币到结束时还没判完"（重放时跳过它，与实时保持一致）。"""
        if self._journal is not None:
            self._journal.write(KIND_CANCELLED, {"mint": mint}, self._clock.now())


class _SleepUntilClock(Protocol):
    def now(self) -> float: ...

    async def sleep_until(self, t: float) -> None: ...


class ReplayCallLog:
    """重放：从事件日志按 key 先进先出取回当时的结果，不访问任何外部服务。"""

    def __init__(self, records: Iterable[JournalRecord], clock: _SleepUntilClock) -> None:
        self._clock = clock
        self._queues: dict[str, deque[tuple[float, Mapping[str, Any]]]] = defaultdict(deque)
        self.submitted_mints: set[str] = set()
        self.cancelled_mints: set[str] = set()
        self.loaded = 0
        for rec in records:
            if rec.kind == KIND_CALL:
                self._queues[str(rec.data["key"])].append((rec.ts, rec.data))
                self.loaded += 1
            elif rec.kind == KIND_SUBMITTED:
                self.submitted_mints.add(str(rec.data["mint"]))
            elif rec.kind == KIND_CANCELLED:
                self.cancelled_mints.add(str(rec.data["mint"]))
        # 旧的事件日志（阶段 1 录的）没有送检记录：此时所有新币都送检，
        # 缺的数据按"重放缺少录制数据"处理
        self.legacy = not self.submitted_mints
        self.calls = 0
        self.missing = 0

    @classmethod
    def from_journal(
        cls,
        path: str | Path,
        clock: _SleepUntilClock,
        *,
        since: float | None = None,
        until: float | None = None,
    ) -> ReplayCallLog:
        return cls(
            read_journal(
                path, kinds=(KIND_CALL, KIND_SUBMITTED, KIND_CANCELLED), since=since, until=until
            ),
            clock,
        )

    async def call(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
        self.calls += 1
        queue = self._queues.get(key)
        if not queue:
            self.missing += 1
            raise ReplayMissing(f"事件日志里没有 {key} 的记录")
        ts, data = queue.popleft()
        if ts > self._clock.now():
            await self._clock.sleep_until(ts)
        if "error" in data:
            raise CallFailed(str(data["error"]))
        return data.get("value"), ts

    def should_evaluate(self, mint: str) -> bool:
        if mint in self.cancelled_mints:
            return False
        return self.legacy or mint in self.submitted_mints

    def submitted(self, mint: str) -> None:
        """重放不写事件日志。"""

    def cancelled(self, mint: str) -> None:
        """重放不写事件日志。"""

    def unused(self) -> int:
        """还剩多少条记录没被用到（正常应为 0；不为 0 说明重放与实时走的路径不同）。"""
        return sum(len(q) for q in self._queues.values())


class Batcher(Generic[K, V]):
    """把一小段时间内的多个查询合并成一次批量请求（省额度、省限流配额）。

    `get(key)` 先把 key 放进待发队列：凑满 `max_size` 个立即发；否则等 `window_s` 秒再发。
    批量函数返回 {key: 值}；没有返回的 key 得到 None。
    批量请求失败时，这一批的每个等待者都收到同一个异常。

    `max_inflight`：同时最多几批在途（包括在限流器里排队的）。到了上限，新来的 key 先攒着，
    等在途的一批回来再一起发——负载越高、每批越大，请求数不会超过限流器的放行速度
    （否则每个窗口各发一批，会在限流器里越排越长，筛选越来越慢）。None 表示不限。
    """

    def __init__(
        self,
        fetch_many: Callable[[list[K]], Awaitable[Mapping[K, V | None]]],
        *,
        max_size: int,
        window_s: float,
        clock: Clock,
        max_inflight: int | None = None,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size 至少为 1")
        if max_inflight is not None and max_inflight < 1:
            raise ValueError("max_inflight 至少为 1")
        self._fetch_many = fetch_many
        self._max_size = max_size
        self._window_s = window_s
        self._clock = clock
        self._pending: list[tuple[K, asyncio.Future[V | None]]] = []
        self._timer: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._max_inflight = max_inflight
        self._inflight = 0
        self.batches = 0
        self.keys = 0

    async def get(self, key: K) -> V | None:
        fut: asyncio.Future[V | None] = asyncio.get_running_loop().create_future()
        self._pending.append((key, fut))
        if len(self._pending) >= self._max_size:
            self._flush()
        elif self._timer is None:
            self._timer = asyncio.create_task(self._flush_later())
        return await fut

    async def _flush_later(self) -> None:
        await self._clock.sleep(self._window_s)
        self._timer = None
        self._flush()

    def _flush(self) -> None:
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
            self._timer = None
        while self._pending and (self._max_inflight is None or self._inflight < self._max_inflight):
            batch, self._pending = (
                self._pending[: self._max_size],
                self._pending[self._max_size :],
            )
            self._inflight += 1
            task = asyncio.create_task(self._run(batch))
            self._tasks.add(task)
            task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._inflight -= 1
        # 在途的一批回来了：攒着的 key 已经等了一个请求的时间（相当于合并窗口），立即发
        if self._pending:
            self._flush()

    async def _run(self, batch: list[tuple[K, asyncio.Future[V | None]]]) -> None:
        keys = list(dict.fromkeys(k for k, _ in batch))
        self.batches += 1
        self.keys += len(keys)
        try:
            result = await self._fetch_many(keys)
        except Exception as exc:
            for _, fut in batch:
                if not fut.done():
                    fut.set_exception(exc)
            return
        except asyncio.CancelledError:
            for _, fut in batch:
                fut.cancel()
            raise
        for key, fut in batch:
            if not fut.done():
                fut.set_result(result.get(key))

    async def aclose(self) -> None:
        """取消还没发出或还在进行中的批量请求。"""
        if self._timer is not None:
            self._timer.cancel()
        for _, fut in self._pending:
            fut.cancel()
        self._pending.clear()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
