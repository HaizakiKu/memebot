"""replay：从本地事件日志（JSONL）重放，用于回测和调试。

与实时来源用**同一个解码器**处理同一条记录，所以输出（包括去重和检测时间）与实时一致。
重放时如果给了可设置时间的时钟（FakeClock / 虚拟时钟），会先把时钟拨到记录的时刻再输出，
这样下游看到的"现在"与当时一致。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Protocol

from pydantic import Field

from memebot.core.logging import get_logger
from memebot.core.registry import PluginParams, register
from memebot.core.types import TokenEvent
from memebot.sources.base import RecordDecoder
from memebot.storage.journal import read_journal

log = get_logger(__name__)


class SettableClock(Protocol):
    def now(self) -> float: ...

    def set_time(self, ts: float) -> None: ...


@register("source", "replay")
class ReplaySource:
    class Params(PluginParams):
        journal_dir: str | None = Field(None, description="默认 <data_dir>/journal")
        since: float | None = None
        until: float | None = None

    name = "replay"

    def __init__(
        self,
        params: ReplaySource.Params,
        *,
        decoders: Sequence[RecordDecoder],
        journal_dir: str | Path | None = None,
        clock: SettableClock | None = None,
    ) -> None:
        directory = params.journal_dir or journal_dir
        if directory is None:
            raise ValueError("需要指定事件日志目录")
        self.directory = Path(directory)
        self.params = params
        self._by_kind = {k: d for d in decoders for k in d.kinds}
        self._clock = clock
        self._closed = False
        self.records_read = 0

    async def aclose(self) -> None:
        self._closed = True

    async def stream(self) -> AsyncIterator[TokenEvent]:
        for rec in read_journal(
            self.directory, kinds=self._by_kind, since=self.params.since, until=self.params.until
        ):
            if self._closed:
                return
            self.records_read += 1
            if self._clock is not None and rec.ts > self._clock.now():
                self._clock.set_time(rec.ts)
            # 重放不会去查完整交易：实时运行时查到的交易已经作为单独的记录写进了日志
            for ev in self._by_kind[rec.kind].decode(rec).events:
                yield ev
