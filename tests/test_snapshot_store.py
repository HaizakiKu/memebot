"""快照库与防未来数据（专门测试）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from memebot.core.clock import FakeClock
from memebot.core.types import PriceQuality, Snapshot
from memebot.storage.journal import Journal, read_journal
from memebot.storage.snapshots import (
    KIND_SNAPSHOT,
    LookaheadError,
    SnapshotStore,
    snapshot_from_record,
    snapshot_to_record,
)
from memebot.storage.sqlite import SqliteRepository

T0 = 1_796_500_000.0
MINT = "MintA"


def snap(ts: float, price: float, source: str = "bonding_curve", mint: str = MINT) -> Snapshot:
    quality = PriceQuality.HIGH if source == "bonding_curve" else PriceQuality.LOW
    return Snapshot(
        mint=mint, ts=ts, source=source, price_sol=price, quality=quality, extra={"p": price}
    )


def test_as_of_and_history_only_see_the_past() -> None:
    clock = FakeClock(start=T0)
    store = SnapshotStore(clock)
    store.add(snap(T0 - 30, 1.0))
    store.add(snap(T0 - 10, 2.0, source="dexscreener"))
    store.add(snap(T0 - 20, 1.5))  # 乱序到达也能排好
    store.add(snap(T0, 3.0))

    assert store.as_of(MINT, T0).price_sol == 3.0  # type: ignore[union-attr]
    assert store.as_of(MINT, T0 - 15).price_sol == 1.5  # type: ignore[union-attr]
    assert store.as_of(MINT, T0 - 31) is None
    assert store.as_of(MINT, T0, source="dexscreener").price_sol == 2.0  # type: ignore[union-attr]
    # 最新的一份太旧时返回 None，而不是拿陈旧数据冒充
    assert store.as_of(MINT, T0 - 5, max_age_s=2) is None
    assert store.as_of("Other", T0) is None
    assert [s.price_sol for s in store.history(MINT, T0 - 10)] == [1.0, 1.5, 2.0]
    assert [s.price_sol for s in store.history(MINT, T0, since=T0 - 20)] == [1.5, 2.0, 3.0]
    assert [s.price_sol for s in store.history(MINT, T0, source="bonding_curve")] == [1.0, 1.5, 3.0]


def test_lookahead_is_rejected() -> None:
    clock = FakeClock(start=T0)
    store = SnapshotStore(clock)
    store.add(snap(T0, 1.0))
    # 读未来：报错，而不是返回"最新"数据
    with pytest.raises(LookaheadError):
        store.as_of(MINT, T0 + 0.001)
    with pytest.raises(LookaheadError):
        store.history(MINT, T0 + 60)
    with pytest.raises(LookaheadError):
        store.view(T0 + 1)
    # 写入一份"来自未来"的快照也是 bug
    with pytest.raises(LookaheadError):
        store.add(snap(T0 + 1, 2.0))
    assert len(store) == 1


async def test_view_is_pinned_to_its_time() -> None:
    clock = FakeClock(start=T0)
    store = SnapshotStore(clock)
    store.add(snap(T0, 1.0))
    view = store.view(T0)
    await clock.advance(10)
    store.add(snap(T0 + 10, 2.0))
    # 视图停在 T0：时钟往前走、新数据进来，它看到的仍然是 T0 时的世界
    assert view.latest(MINT).price_sol == 1.0  # type: ignore[union-attr]
    assert [s.price_sol for s in view.history(MINT)] == [1.0]
    assert store.view(clock.now()).latest(MINT).price_sol == 2.0  # type: ignore[union-attr]


def test_replay_preload_cannot_leak_future(tmp_path: Path) -> None:
    # 实时：快照先写日志
    live_clock = FakeClock(start=T0)
    with Journal(tmp_path / "j") as journal:
        live = SnapshotStore(live_clock, journal=journal)
        for i in range(5):
            live_clock.set_time(T0 + 10 * i)
            live.add(snap(T0 + 10 * i, float(i)))

    # 重放：一次性读入全部快照（包括"未来"的），但时钟还停在开头
    replay_clock = FakeClock(start=T0 + 15)
    replay = SnapshotStore(replay_clock)
    assert replay.load_journal(tmp_path / "j") == 5
    assert replay.as_of(MINT, replay_clock.now()).price_sol == 1.0  # type: ignore[union-attr]
    assert [s.price_sol for s in replay.history(MINT, replay_clock.now())] == [0.0, 1.0]
    with pytest.raises(LookaheadError):
        replay.as_of(MINT, T0 + 40)
    # 时钟走到末尾后，看到的与实时完全一致
    replay_clock.set_time(T0 + 40)
    assert replay.history(MINT, T0 + 40) == live.history(MINT, T0 + 40)


def test_journal_first_then_database(tmp_path: Path) -> None:
    clock = FakeClock(start=T0)
    repo = SqliteRepository.open(tmp_path / "db.sqlite")
    with Journal(tmp_path / "j") as journal:
        store = SnapshotStore(clock, journal=journal, repo=repo)
        store.add(snap(T0, 1.0))
        store.add(snap(T0, 1.0))  # 数据库按 (mint, ts, source) 幂等
    rows = repo.conn.execute(
        "SELECT mint, ts, source, price_sol, quality FROM snapshots"
    ).fetchall()
    repo.close()
    assert [tuple(r) for r in rows] == [(MINT, T0, "bonding_curve", 1.0, "high")]
    recs = list(read_journal(tmp_path / "j", kinds=[KIND_SNAPSHOT]))
    assert len(recs) == 2 and recs[0].ts == T0


def test_record_round_trip_and_memory_cap() -> None:
    s = snap(T0, 1.5, source="dexscreener")
    assert snapshot_from_record(snapshot_to_record(s)) == s
    assert snapshot_from_record(snapshot_to_record(s)).quality is PriceQuality.LOW

    clock = FakeClock(start=T0 + 100)
    store = SnapshotStore(clock, max_per_mint=3)
    for i in range(5):
        store.add(snap(T0 + i, float(i)))
    assert [x.price_sol for x in store.history(MINT, clock.now())] == [2.0, 3.0, 4.0]
    store.forget(MINT)
    assert store.as_of(MINT, clock.now()) is None
    with pytest.raises(ValueError):
        SnapshotStore(clock, max_per_mint=0)
