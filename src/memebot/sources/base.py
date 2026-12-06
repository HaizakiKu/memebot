"""新币来源（sources）的公共部分。

关键设计：**实时与重放走同一段解码代码**。
每个来源收到原始数据后，先写进事件日志（journal），再把这条日志记录交给"解码器"
（`RecordDecoder`）变成 `TokenEvent`。重放时读出同一条记录、交给同一个解码器，
所以输出必然与实时一致（包括去重结果和检测时间——检测时间取记录里的 ts）。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from memebot.core.logging import get_logger
from memebot.core.types import TokenEvent
from memebot.storage.journal import JournalRecord

log = get_logger(__name__)


@runtime_checkable
class Source(Protocol):
    """新币来源。stream() 持续产出 TokenEvent，内部自己处理断线重连、去重、补漏。"""

    name: str

    def stream(self) -> AsyncIterator[TokenEvent]: ...

    async def aclose(self) -> None: ...


@dataclass
class DecodeResult:
    events: list[TokenEvent] = field(default_factory=list)
    # 需要再查完整交易的签名（例如日志被截断、没看到建币事件）。只有实时来源会去查；
    # 查到的交易会作为单独的日志记录写入，重放时直接读那条记录。
    fetch: list[str] = field(default_factory=list)


class RecordDecoder(Protocol):
    """把一条事件日志记录解码成 TokenEvent。必须是确定性的（同样的输入顺序 → 同样的输出）。"""

    kinds: tuple[str, ...]

    def decode(self, record: JournalRecord) -> DecodeResult: ...


class Deduper:
    """记住最近见过的 key（例如交易签名），用于去重。超过容量时忘掉最旧的。"""

    def __init__(self, capacity: int = 200_000) -> None:
        if capacity <= 0:
            raise ValueError("capacity 必须大于 0")
        self._capacity = capacity
        self._seen: OrderedDict[str, None] = OrderedDict()
        self.duplicates = 0

    def __contains__(self, key: str) -> bool:
        return key in self._seen

    def add(self, key: str) -> bool:
        """第一次见到返回 True；重复返回 False（并计数）。"""
        if key in self._seen:
            self._seen.move_to_end(key)
            self.duplicates += 1
            return False
        self._seen[key] = None
        if len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return True

    def forget(self, key: str) -> None:
        """忘掉一个 key（之后再见到它不算重复）。"""
        self._seen.pop(key, None)

    def __len__(self) -> int:
        return len(self._seen)


async def merge_streams(sources: Sequence[Source]) -> AsyncIterator[TokenEvent]:
    """把多个来源合并成一个流（谁先到先输出）。某个来源出错时记录日志，不影响其他来源。"""
    queue: asyncio.Queue[TokenEvent | None] = asyncio.Queue(maxsize=1000)

    async def pump(src: Source) -> None:
        try:
            async for ev in src.stream():
                await queue.put(ev)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("来源 %s 异常退出", src.name)
        finally:
            await queue.put(None)

    tasks = [asyncio.create_task(pump(s), name=f"source:{s.name}") for s in sources]
    remaining = len(tasks)
    try:
        while remaining:
            item = await queue.get()
            if item is None:
                remaining -= 1
                continue
            yield item
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for s in sources:
            with contextlib.suppress(Exception):
                await s.aclose()
