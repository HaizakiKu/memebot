"""SQLite 存储测试：建表、迁移、幂等写入、事务回滚、中途退出不留脏数据。"""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from memebot.core import types as t
from memebot.core.budget import CategoryUsage
from memebot.core.types import (
    ApprovedOrder,
    CheckResult,
    CheckStatus,
    Decision,
    DecisionLayer,
    DecisionOutcome,
    Fill,
    FillStatus,
    OrderIntent,
    Position,
    PositionStatus,
    RateLimitEvent,
    Side,
    Snapshot,
    Stage,
    TokenEvent,
)
from memebot.storage.sqlite import MigrationError, SqliteRepository, load_migrations

REQUIRED_TABLES = {
    "tokens",
    "check_results",
    "decisions",
    "signals",
    "orders",
    "fills",
    "positions",
    "snapshots",
    "rate_limit_events",
}


@pytest.fixture
def repo() -> SqliteRepository:
    r = SqliteRepository.open(":memory:")
    r.begin_run("run1", kind="replay", started_ts=0.0, commitment="confirmed")
    return r


def _tables(repo: SqliteRepository) -> set[str]:
    rows = repo.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r[0] for r in rows}


def test_migrate_creates_required_tables() -> None:
    r = SqliteRepository.open(":memory:")
    assert _tables(r) >= REQUIRED_TABLES
    assert r.schema_version() == max(load_migrations())
    # 再迁移一次不会出错，也不会改变版本
    assert r.migrate() == r.schema_version()


def test_failed_migration_rolls_back() -> None:
    r = SqliteRepository.open(":memory:")
    migs = load_migrations()
    v = max(migs)
    bad = dict(migs)
    bad[v + 1] = "CREATE TABLE half_done (x INTEGER);\nTHIS IS NOT SQL;"
    with pytest.raises(sqlite3.OperationalError):
        r.migrate(bad)
    assert r.schema_version() == v  # 版本没变
    assert "half_done" not in _tables(r)  # 半截的表被回滚掉了


def test_newer_database_is_refused() -> None:
    r = SqliteRepository.open(":memory:")
    r.conn.execute("PRAGMA user_version = 999")
    with pytest.raises(MigrationError, match="还新"):
        r.migrate()


def test_migration_numbering_must_be_consecutive() -> None:
    with pytest.raises(MigrationError):
        load_migrations("-- @migration 1\nSELECT 1;\n-- @migration 3\nSELECT 1;\n")
    with pytest.raises(MigrationError):
        load_migrations("SELECT 1;")


def test_run_id_is_required() -> None:
    r = SqliteRepository.open(":memory:")
    with pytest.raises(RuntimeError, match="begin_run"):
        r.save_decision(Decision("M", DecisionLayer.FILTER, DecisionOutcome.REJECT, "r", 1.0))


def _all_records():
    intent = OrderIntent(
        mint="M1", side=Side.BUY, reason="pass", created_ts=10.0, buy_lamports=10**8
    )
    order = ApprovedOrder(intent=intent, approved_ts=10.5, decision_id="d1", _key=t._APPROVAL_KEY)
    return [
        ("save_token", TokenEvent("M1", "replay", 10.0, symbol="AB", signature="S1"), "tokens"),
        ("save_snapshot", Snapshot("M1", 11.0, "bonding_curve", price_sol=1e-7), "snapshots"),
        (
            "save_check_result",
            CheckResult("age_window", CheckStatus.PASS, "ok", stage=Stage.A, mint="M1", ts=10.1),
            "check_results",
        ),
        (
            "save_decision",
            Decision("M1", DecisionLayer.FILTER, DecisionOutcome.ACCEPT, "all pass", 10.2),
            "decisions",
        ),
        ("save_signal", intent, "signals"),
        ("save_order", order, "orders"),
        (
            "save_fill",
            Fill(
                order_id=order.order_id,
                mint="M1",
                side=Side.BUY,
                account="default",
                status=FillStatus.FILLED,
                requested_ts=10.0,
                fill_ts=13.0,
                delay_s=3.0,
                sol_lamports=10**8,
                token_amount=123,
            ),
            "fills",
        ),
        (
            "save_rate_limit_event",
            RateLimitEvent("solana_rpc", 12.0, "rate_limited", attempt=1, wait_s=0.5),
            "rate_limit_events",
        ),
    ]


def test_all_writes_are_idempotent(repo: SqliteRepository) -> None:
    for method, record, table in _all_records():
        getattr(repo, method)(record)
        getattr(repo, method)(record)  # 写第二次
        assert repo.count_rows(table) == 1, table


def test_save_token_reports_new_or_seen(repo: SqliteRepository) -> None:
    ev = TokenEvent("M9", "rpc_logs", 1.0)
    assert repo.save_token(ev) is True
    # 另一个来源后来也发现了同一个币：不重复入库
    assert repo.save_token(TokenEvent("M9", "dexscreener_poll", 5.0)) is False
    row = repo.conn.execute("SELECT source FROM tokens WHERE mint='M9'").fetchone()
    assert row["source"] == "rpc_logs"


def test_position_upsert_updates_state(repo: SqliteRepository) -> None:
    p = Position("P1", "default", "M1", PositionStatus.OPEN, 10.0, 500, 10**8)
    repo.upsert_position(p)
    closed = Position(
        "P1",
        "default",
        "M1",
        PositionStatus.CLOSED,
        10.0,
        0,
        10**8,
        proceeds_lamports=9 * 10**7,
        closed_ts=70.0,
        exit_reason="stop_loss",
    )
    repo.upsert_position(closed)
    assert repo.count_rows("positions") == 1
    row = repo.conn.execute("SELECT status, exit_reason FROM positions").fetchone()
    assert (row["status"], row["exit_reason"]) == ("closed", "stop_loss")


def test_same_data_different_runs_kept_apart(repo: SqliteRepository) -> None:
    """同一批数据用不同规则重跑（不同 run_id），结果分开保存，可以比较。"""
    d = Decision("M1", DecisionLayer.FILTER, DecisionOutcome.REJECT, "low liq", 1.0)
    repo.save_decision(d)
    repo.begin_run("run2", kind="replay", started_ts=0.0)
    repo.save_decision(d)
    assert repo.count_rows("decisions") == 2


def test_transaction_rolls_back_on_error(repo: SqliteRepository) -> None:
    with pytest.raises(RuntimeError), repo.transaction():
        repo.save_token(TokenEvent("MX", "replay", 1.0))
        with repo.transaction():  # 嵌套事务
            repo.save_snapshot(Snapshot("MX", 1.0, "x"))
        raise RuntimeError("中途出错")
    assert repo.count_rows("tokens") == 0
    assert repo.count_rows("snapshots") == 0
    with repo.transaction():
        repo.save_token(TokenEvent("MY", "replay", 1.0))
    assert repo.count_rows("tokens") == 1


def test_budget_usage_roundtrip(repo: SqliteRepository) -> None:
    repo.save_budget_usage("2026-12-06", "wss", CategoryUsage(10.0, 2048, 3), ts=1.0)
    repo.save_budget_usage("2026-12-06", "wss", CategoryUsage(12.0, 4096, 4), ts=2.0)
    got = repo.load_budget_usage("2026-12-06")
    assert got == {"wss": CategoryUsage(12.0, 4096, 4)}
    assert repo.load_budget_usage("2026-12-05") == {}


def test_run_config_is_redacted() -> None:
    r = SqliteRepository.open(":memory:")
    secret = "https://name.solana-mainnet.example-rpc.test/0123456789abcdef0123/"
    r.begin_run("r", kind="live", started_ts=0.0, config={"oops": secret})
    text = r.conn.execute("SELECT config_json FROM runs").fetchone()[0]
    assert "0123456789abcdef0123" not in text


def test_crash_mid_transaction_leaves_no_dirty_data(tmp_path: Path) -> None:
    """模拟程序在事务中途被强制杀死（os._exit），重新打开后不应有半截数据。"""
    db = tmp_path / "crash.db"
    SqliteRepository.open(db).close()
    code = (
        "import os\n"
        "from memebot.storage.sqlite import SqliteRepository\n"
        "from memebot.core.types import TokenEvent\n"
        f"r = SqliteRepository.open({str(db)!r})\n"
        "r.save_token(TokenEvent('COMMITTED', 'replay', 1.0))\n"
        "with r.transaction():\n"
        "    r.save_token(TokenEvent('HALF', 'replay', 2.0))\n"
        "    os._exit(1)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
    assert proc.returncode == 1
    r = SqliteRepository.open(db)
    mints = {row[0] for row in r.conn.execute("SELECT mint FROM tokens")}
    assert mints == {"COMMITTED"}
