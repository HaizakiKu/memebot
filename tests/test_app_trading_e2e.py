"""端到端（阶段 3）：发现 → 筛选 → 模拟交易 → 持仓监控 → 卖出，以及结果跟踪。

实时运行一次 → 事件日志 → 重放两次：交易意图、风控决定、订单、成交、持仓、结果跟踪
必须**完全一致**（包括时间戳），而且事件日志里录下的每一条读价都被用上。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from memebot.app.config import AppConfig, PluginSpec
from memebot.app.discovery import run_live, run_replay
from memebot.app.trading import format_trading_summary
from memebot.core.virtual_time import VirtualClock, run_virtual
from tests.check_helpers import dex_transport, rpc_transport
from tests.test_app_filter_e2e import HIDDEN, SECRETS, START, _config, _jupiter
from tests.test_sources_rpc_logs import ACK, OK, FakeWs, connector, notification

TABLES = {
    "decisions": "decision_id, mint, layer, outcome, reason, ts, account, details_json",
    "signals": "*",
    "orders": "*",
    "fills": "*",
    "positions": "*",
    "outcomes": "*",
    "snapshots": "*",
}


def _dump(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    with closing(sqlite3.connect(db)) as conn:
        out = {}
        for t, cols in TABLES.items():
            rows = conn.execute(f"SELECT {cols} FROM {t}").fetchall()
            if cols == "*":  # 去掉第一列 run_id（每次运行不同）
                rows = [r[1:] for r in rows]
            out[t] = sorted(rows, key=repr)
        return out


def _trading_config(tmp_path: Path) -> AppConfig:
    cfg = _config(tmp_path)
    exits = [
        PluginSpec(plugin="stop_loss", params={"pct": 30}),
        PluginSpec(plugin="take_profit", params={"pct": 100}),
        PluginSpec(plugin="time_stop", params={"max_hold_s": 60}),
    ]
    risk = [
        PluginSpec(plugin="max_order_size", params={"max_sol": 0.1}),
        PluginSpec(plugin="max_open_positions", params={"max_positions": 2}),
    ]
    trading = cfg.trading.model_copy(
        update={
            "outcomes": cfg.trading.outcomes.model_copy(update={"anchor_s": 30}),
            "paper": cfg.trading.paper.model_copy(update={"failure_rate": 0.0}),
        }
    )
    return cfg.model_copy(update={"exits": exits, "risk_rules": risk, "trading": trading})


def _live(cfg: AppConfig, duration_s: float = 400) -> Any:
    ws = FakeWs([ACK, *(notification(it) for it in OK[:14])])
    return run_virtual(
        run_live(
            cfg,
            SECRETS,
            clock=VirtualClock(),
            duration_s=duration_s,
            connector=connector([ws]),
            rpc_transport=rpc_transport(),
            dex_transport=dex_transport(hide_first=HIDDEN),
            jupiter_transport=_jupiter(),
        ),
        start=START,
    )


def test_paper_trading_live_then_replay_twice_identical(tmp_path: Path) -> None:
    cfg = _trading_config(tmp_path)
    _, wiring, budget = _live(cfg)
    engine = wiring.trading
    assert engine is not None
    accepted = wiring.pipeline.stats.accepted  # type: ignore[union-attr]
    assert accepted >= 3
    s = engine.stats
    assert s.buy_signals == accepted
    assert s.rejected_by["max_open_positions"] == accepted - 2  # 只允许同时持有 2 个
    book = engine.broker.book(cfg.trading.account)
    assert book.fills >= 4  # 2 笔买入 + 2 笔时间止损卖出
    assert len(book.closed) == 2 and not book.open
    assert all(c.exit_reason.startswith("时间止损") for c in book.closed)
    assert budget.usage("http_track").credits > 0  # 成交、监控读曲线记在跟踪额度上
    assert engine.monitor.rpc_ticks > 0 and engine.monitor.ticks > engine.monitor.rpc_ticks
    text = format_trading_summary(engine)
    assert "样本不足" in text and "不构成任何建议" in text and "成本假设" in text
    assert "结果跟踪" in text

    live = _dump(cfg.data_dir / "memebot.db")
    assert live["signals"] and live["fills"] and live["positions"] and live["outcomes"]
    labels = {r[2] for r in live["outcomes"]}
    assert {"anchor", "1m", "5m"} <= labels  # 跑了 400 秒：30m 之后的检查点没到

    for i in range(2):
        db = tmp_path / f"replay{i}.db"
        _, _, r_engine = run_virtual(
            run_replay(cfg, cfg.data_dir / "journal", clock=VirtualClock(), db_path=str(db)),
            start=START,
        )
        assert r_engine is not None
        assert r_engine._calls.unused() == 0  # type: ignore[attr-defined]
        assert r_engine.stats.errors == 0
        assert _dump(db) == live


def test_kill_switch_state_is_recorded_for_replay(tmp_path: Path) -> None:
    cfg = _trading_config(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    cfg.stop_file.write_text("stop\n")
    _, wiring, _ = _live(cfg, duration_s=120)
    engine = wiring.trading
    assert engine is not None
    assert engine.stats.buy_signals > 0
    assert engine.stats.rejected_by["kill_switch"] == engine.stats.buy_signals
    assert engine.broker.book(cfg.trading.account).fills == 0
    # 删掉急停文件后重放：仍然按当时录下的状态拒绝
    cfg.stop_file.unlink()
    _, _, r_engine = run_virtual(
        run_replay(cfg, cfg.data_dir / "journal", clock=VirtualClock()), start=START
    )
    assert r_engine is not None
    assert r_engine.stats.rejected_by == engine.stats.rejected_by
