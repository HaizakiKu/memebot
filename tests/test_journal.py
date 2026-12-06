"""事件日志：先写后处理、按 UTC 日期分文件、不完整行跳过、密钥替换。"""

from __future__ import annotations

from pathlib import Path

import pytest

from memebot.core.logging import clear_secrets, register_secret
from memebot.storage.journal import Journal, day_of, journal_files, read_journal

DAY1 = 1_796_428_800.0  # 2026-12-05 00:00:00 UTC
DAY2 = DAY1 + 86_400


def test_write_and_read_back(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        j.write("a", {"x": 1}, DAY1 + 1)
        j.write("b", [1, 2], DAY1 + 2)
        j.write("a", {"uri": "https://ipfs.io/ipfs/Qm"}, DAY1 + 3)
    recs = list(read_journal(tmp_path))
    assert [(r.kind, r.ts) for r in recs] == [("a", DAY1 + 1), ("b", DAY1 + 2), ("a", DAY1 + 3)]
    assert recs[0].data == {"x": 1}
    # 公开网址原样保留（重放要与实时一致）
    assert recs[2].data == {"uri": "https://ipfs.io/ipfs/Qm"}
    assert [r.kind for r in read_journal(tmp_path, kinds=["b"])] == ["b"]
    assert [r.ts for r in read_journal(tmp_path, since=DAY1 + 2, until=DAY1 + 2)] == [DAY1 + 2]


def test_daily_rotation(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        j.write("a", 1, DAY1 + 10)
        j.write("a", 2, DAY2 + 10)
    files = journal_files(tmp_path)
    assert [f.name for f in files] == ["2026-12-05.jsonl", "2026-12-06.jsonl"]
    assert [r.data for r in read_journal(tmp_path)] == [1, 2]
    assert day_of(DAY2) == "2026-12-06"


def test_appends_across_restarts(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        j.write("a", 1, DAY1)
    with Journal(tmp_path) as j:
        j.write("a", 2, DAY1 + 1)
    assert [r.data for r in read_journal(tmp_path)] == [1, 2]


def test_incomplete_last_line_is_skipped(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        j.write("a", 1, DAY1)
    path = journal_files(tmp_path)[0]
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"v":1,"seq":2,"ts":')  # 模拟写到一半崩溃
    assert [r.data for r in read_journal(tmp_path)] == [1]


def test_unknown_version_rejected(tmp_path: Path) -> None:
    (tmp_path / "2026-12-05.jsonl").write_text('{"v":99,"seq":1,"ts":1,"kind":"a","data":1}\n')
    with pytest.raises(ValueError, match="版本"):
        list(read_journal(tmp_path))


def test_registered_secrets_never_written(tmp_path: Path) -> None:
    secret = "https://my-endpoint.example-rpc.test/abcdef0123456789abcdef/"
    register_secret(secret)
    try:
        with Journal(tmp_path) as j:
            j.write("a", {"oops": f"error talking to {secret}"}, DAY1)
        text = journal_files(tmp_path)[0].read_text("utf-8")
        assert "abcdef0123456789abcdef" not in text
    finally:
        clear_secrets()


def test_rejects_nan_and_empty_kind(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        with pytest.raises(ValueError):
            j.write("", 1, DAY1)
        with pytest.raises(ValueError):
            j.write("a", float("nan"), DAY1)


def test_read_single_file(tmp_path: Path) -> None:
    with Journal(tmp_path) as j:
        j.write("a", 1, DAY1 + 10)
        j.write("a", 2, DAY2 + 10)
    day2 = tmp_path / "2026-12-06.jsonl"
    assert journal_files(day2) == [day2]
    assert [r.data for r in read_journal(day2)] == [2]
