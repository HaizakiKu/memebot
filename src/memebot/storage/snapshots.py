"""快照库：按时间保存每个币的行情快照，并在读取时**防止用到未来数据**（需求：防未来数据）。

规则只有一条：在时刻 t 做决定时，只能看到 ts <= t 的快照，且 t 不能晚于"现在"（时钟）。

- 写入（`add`）：先写事件日志（kind = "snapshot"），再写数据库，最后放进内存索引。
  快照的 ts 是"拿到这份数据的时刻"，不能晚于现在，否则说明有地方算错了时间，直接报错。
- 读取（`as_of` / `history` / `view`）：查询时刻 t 晚于现在 → `LookaheadError`；
  结果只包含 ts <= t 的快照。
- 重放：`load_journal` 会把日志里的全部快照一次性读进来（包括"未来"的），
  但因为读取时有上面的检查，所以策略在 t 时刻依然看不到 t 之后的数据。

这个检查放在数据层而不是策略里，是为了让任何插件（检查、策略、报告）都没法"不小心偷看"。
"""

from __future__ import annotations

import bisect
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from memebot.core.clock import Clock
from memebot.core.types import PriceQuality, Snapshot
from memebot.storage.base import Repository
from memebot.storage.journal import Journal, read_journal

KIND_SNAPSHOT = "snapshot"


class LookaheadError(RuntimeError):
    """试图读取（或写入）晚于当前时刻的数据。出现它说明代码有 bug，必须修，不能吞掉。"""


def snapshot_to_record(snap: Snapshot) -> dict[str, Any]:
    data = asdict(snap)
    data["quality"] = str(snap.quality)
    data["extra"] = dict(snap.extra)
    return data


def snapshot_from_record(data: Mapping[str, Any]) -> Snapshot:
    fields = dict(data)
    fields["quality"] = PriceQuality(fields.get("quality", PriceQuality.HIGH))
    fields["extra"] = dict(fields.get("extra") or {})
    return Snapshot(**fields)


class SnapshotStore:
    def __init__(
        self,
        clock: Clock,
        *,
        journal: Journal | None = None,
        repo: Repository | None = None,
        max_per_mint: int = 5_000,
    ) -> None:
        if max_per_mint <= 0:
            raise ValueError("max_per_mint 必须大于 0")
        self._clock = clock
        self._journal = journal
        self._repo = repo
        self._max = max_per_mint
        # 每个币一个按 ts 排序的列表；_keys 与之平行，只存 ts，方便二分查找
        self._snaps: dict[str, list[Snapshot]] = {}
        self._keys: dict[str, list[float]] = {}

    # ---- 写入 ----

    def add(self, snap: Snapshot) -> None:
        now = self._clock.now()
        if snap.ts > now:
            raise LookaheadError(
                f"快照时间 {snap.ts:.3f} 晚于当前时刻 {now:.3f}（{snap.source} / {snap.mint}）"
            )
        if self._journal is not None:
            self._journal.write(KIND_SNAPSHOT, snapshot_to_record(snap), snap.ts)
        if self._repo is not None:
            self._repo.save_snapshot(snap)
        self._insert(snap)

    def load_journal(
        self, directory: str | Path, *, since: float | None = None, until: float | None = None
    ) -> int:
        """重放用：把事件日志里的快照全部读进内存（不再写日志/数据库）。返回读入条数。"""
        n = 0
        for rec in read_journal(directory, kinds=[KIND_SNAPSHOT], since=since, until=until):
            self._insert(snapshot_from_record(rec.data))
            n += 1
        return n

    def _insert(self, snap: Snapshot) -> None:
        snaps = self._snaps.setdefault(snap.mint, [])
        keys = self._keys.setdefault(snap.mint, [])
        i = bisect.bisect_right(keys, snap.ts)  # 同一时刻的按到达顺序排在后面
        snaps.insert(i, snap)
        keys.insert(i, snap.ts)
        if len(snaps) > self._max:
            del snaps[0]
            del keys[0]

    def forget(self, mint: str) -> None:
        """不再跟踪某个币时释放内存（数据库和日志里的记录保留）。"""
        self._snaps.pop(mint, None)
        self._keys.pop(mint, None)

    # ---- 读取（全部带防未来检查） ----

    def _check_time(self, t: float) -> None:
        now = self._clock.now()
        if t > now:
            raise LookaheadError(f"查询时刻 {t:.3f} 晚于当前时刻 {now:.3f}")

    def as_of(
        self,
        mint: str,
        t: float,
        *,
        source: str | None = None,
        max_age_s: float | None = None,
    ) -> Snapshot | None:
        """t 时刻（含）之前最新的一份快照；可限定来源和最大"年龄"。没有则返回 None。"""
        self._check_time(t)
        snaps = self._snaps.get(mint)
        if not snaps:
            return None
        i = bisect.bisect_right(self._keys[mint], t)
        for snap in reversed(snaps[:i]):
            if max_age_s is not None and t - snap.ts > max_age_s:
                return None
            if source is None or snap.source == source:
                return snap
        return None

    def history(
        self,
        mint: str,
        t: float,
        *,
        since: float | None = None,
        source: str | None = None,
    ) -> list[Snapshot]:
        """[since, t] 之间的快照，按时间先后排列。"""
        self._check_time(t)
        keys = self._keys.get(mint)
        if not keys:
            return []
        lo = 0 if since is None else bisect.bisect_left(keys, since)
        hi = bisect.bisect_right(keys, t)
        return [s for s in self._snaps[mint][lo:hi] if source is None or s.source == source]

    def view(self, t: float) -> SnapshotView:
        """固定在 t 时刻的只读视图，交给检查和策略使用。"""
        self._check_time(t)
        return SnapshotView(self, t)

    def mints(self) -> Iterator[str]:
        return iter(self._snaps)

    def __len__(self) -> int:
        return sum(len(v) for v in self._snaps.values())


class SnapshotView:
    """绑定在某个时刻 t 的只读视图：调用方无法指定别的时刻，所以也就没法偷看未来。"""

    def __init__(self, store: SnapshotStore, t: float) -> None:
        self._store = store
        self.t = t

    def latest(
        self, mint: str, *, source: str | None = None, max_age_s: float | None = None
    ) -> Snapshot | None:
        return self._store.as_of(mint, self.t, source=source, max_age_s=max_age_s)

    def history(
        self, mint: str, *, since: float | None = None, source: str | None = None
    ) -> list[Snapshot]:
        return self._store.history(mint, self.t, since=since, source=source)
