"""事件日志（journal）：所有原始事件和行情快照，**先写进 JSONL 文件，再处理**（需求 §6）。

为什么：以后改了筛选规则，可以在同一批历史数据上重跑比较（`memebot replay`）。

格式：`<data_dir>/journal/YYYY-MM-DD.jsonl`（按记录时间的 UTC 日期分文件，每天一个），每行一条：

    {"v": 1, "seq": 12, "ts": 1796538160.12, "kind": "rpc_logs.notification", "data": {...}}

- `kind`：记录类型，例如 rpc_logs.notification（实时推送原文）、
  rpc_logs.backfill_tx（补漏抓到的交易）、
  dexscreener.profiles（轮询结果）、snapshot（行情快照）
- `ts`：本系统收到/产生这条数据的时刻（来自 Clock，重放时按它还原时间）
- `seq`：本次进程内的写入序号（每次启动从 1 开始；跨进程的先后以文件中的行序为准）
- `data`：原始数据，**不做任何改写**（重放时要和实时完全一致）

安全：写入前把已登记的密钥（端点地址）替换掉；正常情况下原始数据里本来就不会有端点地址。
每写一行就 flush，进程崩溃时最多丢失操作系统缓冲区里的数据。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from memebot.core.logging import get_logger, redact_secrets

log = get_logger(__name__)

JOURNAL_VERSION = 1


@dataclass(frozen=True)
class JournalRecord:
    seq: int
    ts: float
    kind: str
    data: Any


def day_of(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d")


class Journal:
    """只追加的事件日志。"""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._day: str | None = None
        self._fh: IO[str] | None = None
        self._seq = 0
        self.records_written = 0

    def write(self, kind: str, data: Any, ts: float) -> JournalRecord:
        """追加一条记录并立即 flush。返回写入的记录。"""
        if not kind:
            raise ValueError("kind 不能为空")
        day = day_of(ts)
        if day != self._day:
            self._rotate(day)
        assert self._fh is not None
        self._seq += 1
        rec = {"v": JOURNAL_VERSION, "seq": self._seq, "ts": ts, "kind": kind, "data": data}
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        line = redact_secrets(line)
        self._fh.write(line + "\n")
        self._fh.flush()
        self.records_written += 1
        return JournalRecord(self._seq, ts, kind, data)

    def _rotate(self, day: str) -> None:
        self.close()
        path = self.directory / f"{day}.jsonl"
        self._fh = path.open("a", encoding="utf-8")
        self._day = day
        log.info("事件日志写入 %s", path.name)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
            self._day = None

    def __enter__(self) -> Journal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def journal_files(path: str | Path) -> list[Path]:
    """按日期排序的全部日志文件。也可以直接给一个 .jsonl 文件（只读这一天）。"""
    p = Path(path)
    if p.is_file():
        return [p]
    return sorted(p.glob("*.jsonl"))


def read_journal(
    directory: str | Path,
    *,
    kinds: Iterable[str] | None = None,
    since: float | None = None,
    until: float | None = None,
) -> Iterator[JournalRecord]:
    """按写入顺序读取日志。最后一行如果不完整（写到一半崩溃）会被跳过并告警。"""
    wanted = set(kinds) if kinds is not None else None
    for path in journal_files(directory):
        with path.open(encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    rec: Mapping[str, Any] = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("事件日志 %s 第 %d 行不完整，已跳过", path.name, lineno)
                    continue
                if rec.get("v") != JOURNAL_VERSION:
                    raise ValueError(f"{path.name} 第 {lineno} 行的格式版本不支持：{rec.get('v')}")
                ts = float(rec["ts"])
                if (since is not None and ts < since) or (until is not None and ts > until):
                    continue
                if wanted is not None and rec["kind"] not in wanted:
                    continue
                yield JournalRecord(int(rec["seq"]), ts, str(rec["kind"]), rec["data"])
