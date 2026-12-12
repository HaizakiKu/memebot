"""端到端（需求 §15）：实时运行（发现 + 全部检查）→ 事件日志 → 重放两次，
检查结果、筛选决策、行情快照必须**完全一致**（包括时间戳）。

全部在严格虚拟时间里运行；WebSocket、RPC、DexScreener、Jupiter 都是假的，数据来自真实录制。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from memebot.app.config import AppConfig, ConfigError, PluginSpec, Secrets, load_config
from memebot.app.discovery import run_live, run_replay
from memebot.checks.calls import KIND_CALL, KIND_SUBMITTED
from memebot.checks.pipeline import format_funnel
from memebot.checks.settings import FilterSettings
from memebot.core.virtual_time import VirtualClock, run_virtual
from memebot.storage.journal import read_journal
from tests.check_helpers import create_tokens, dex_transport, rpc_transport
from tests.pump_data import ROOT
from tests.test_sources_rpc_logs import ACK, OK, FakeWs, connector, notification

START = 1_796_538_200.0  # 录制的建币时间之后约 1 分钟
SECRETS = Secrets(
    qn_http_url=SecretStr("https://rpc.example.test/"),
    qn_wss_url=SecretStr("wss://ws.example.test/"),
)
CHECKS = [
    PluginSpec(plugin="top_holders", params={"max_single_pct": 10, "max_total_pct": 30}),
    PluginSpec(plugin="creator_share", params={"max_pct": 10}),
    PluginSpec(plugin="token_program"),
    PluginSpec(plugin="mint_authority_revoked"),
    PluginSpec(plugin="freeze_authority_revoked"),
    PluginSpec(plugin="curve_liquidity_min", params={"min_sol": 0.1}),
    PluginSpec(plugin="sell_route"),
    PluginSpec(plugin="liquidity_min"),
    PluginSpec(plugin="volume_min", params={"min_usd": 50}),
    PluginSpec(plugin="has_real_sells"),
    PluginSpec(plugin="mcap_range", params={"min_usd": 100, "max_usd": 1_000_000}),
    PluginSpec(plugin="age_window", params={"max_age_s": 600}),
    PluginSpec(plugin="name_filter", params={"patterns": [r"\bofficial\b"]}),
    PluginSpec(plugin="creator_history", params={"max_prior_tokens": 0}),
    PluginSpec(plugin="sol_quote"),
    PluginSpec(plugin="mayhem_mode"),
]
TOKENS = create_tokens()
HIDDEN = {  # DexScreener 收录延迟：前几次查不到
    "B6W8SEvmdqQosSXaoj3V9zbnXfaRKeogjWb3S7VNpump": 1,
    "8PiNg2Hy5z49kCXEj4PW4t74yf7Ku5qowaBFBd32pump": 99,  # 一直查不到 → 无数据
}


def _config(tmp_path: Path) -> AppConfig:
    base = load_config(ROOT / "config.example.yaml")
    return base.model_copy(
        update={
            "data_dir": tmp_path / "data",
            "sources": [PluginSpec(plugin="rpc_logs", params={"commitment": "confirmed"})],
            "checks": CHECKS,
            "filter": FilterSettings(
                market_max_wait_s=30, market_retry_s=10, batch_window_s=0.5, drain_timeout_s=5
            ),
        }
    )


def _jupiter() -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        mint = req.url.params["inputMint"]
        if mint.startswith("9"):
            return httpx.Response(400, json={"error": "no route"})
        return httpx.Response(
            200,
            json={"outAmount": "1000", "routePlan": [{"swapInfo": {"label": "Pump.fun"}}]},
        )

    return httpx.MockTransport(handler)


TABLES = {
    "check_results": "mint, check_name, ts, stage, status, passed, reason, data_json, cost, "
    "duration_s",
    "decisions": "decision_id, mint, layer, outcome, reason, ts, account, details_json",
    "snapshots": "*",
    "tokens": "*",
}


def _dump(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    with closing(sqlite3.connect(db)) as conn:
        return {
            t: conn.execute(f"SELECT {cols} FROM {t} ORDER BY 1, 2, 3").fetchall()
            for t, cols in TABLES.items()
        }


def test_live_then_replay_twice_gives_identical_decisions(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    ws = FakeWs([ACK, *(notification(it) for it in OK[:14])])
    stats, wiring, budget = run_virtual(
        run_live(
            cfg,
            SECRETS,
            clock=VirtualClock(),
            duration_s=200,
            connector=connector([ws]),
            rpc_transport=rpc_transport(),
            dex_transport=dex_transport(hide_first=HIDDEN),
            jupiter_transport=_jupiter(),
        ),
        start=START,
    )
    pipe = wiring.pipeline
    assert pipe is not None
    funnel = pipe.stats
    assert stats.new_tokens == 14 and funnel.submitted == funnel.decided == 14
    assert funnel.cancelled == 0 and funnel.replay_missing == 0
    assert funnel.dex_calls == 7 + 1 + 2  # 7 个币各 1 次；晚收录的多 1 次；没收录的多 2 次
    text = format_funnel(funnel, pipe.checks)
    # 漏斗的每一层都出现了（拦截的规则与录制数据一致）
    assert funnel.rejected_by["mayhem_mode"] > 0 and funnel.tags["mayhem"] > 0
    assert funnel.rejected_by["name_filter"] == 1  # "Tesla official"
    assert funnel.no_data_by["liquidity_min"] == 1  # 一直没被 DexScreener 收录的那个币
    assert funnel.accepted > 0
    assert budget.usage("http").credits > 0  # 链上检查花了额度（含 getTokenLargestAccounts 120）
    assert "最终通过" in text

    live = _dump(cfg.data_dir / "memebot.db")
    assert sum(1 for d in live["decisions"] if d[2] == "filter") == 14
    journal = cfg.data_dir / "journal"
    kinds = [r.kind for r in read_journal(journal)]
    assert kinds.count(KIND_SUBMITTED) == 14 and kinds.count(KIND_CALL) > 14

    # ---- 重放两次：不访问任何网络，结果与实时完全一致 ----
    for i in range(2):
        db = tmp_path / f"replay{i}.db"
        _, r_pipe, _ = run_virtual(
            run_replay(cfg, journal, clock=VirtualClock(), db_path=str(db)), start=START
        )
        assert r_pipe is not None
        assert r_pipe.stats.replay_missing == 0
        assert r_pipe.services.calls.unused() == 0  # type: ignore[attr-defined]
        assert r_pipe.stats.rejected_by == funnel.rejected_by
        assert _dump(db) == live


def test_replay_with_changed_threshold_reuses_recorded_data(tmp_path: Path) -> None:
    """改了阈值（只影响判断、不影响取数据）后重放：结论随之改变，数据仍来自事件日志。"""
    cfg = _config(tmp_path)
    ws = FakeWs([ACK, *(notification(it) for it in OK[:6])])
    run_virtual(
        run_live(
            cfg,
            SECRETS,
            clock=VirtualClock(),
            duration_s=120,
            connector=connector([ws]),
            rpc_transport=rpc_transport(),
            dex_transport=dex_transport(),
            jupiter_transport=_jupiter(),
        ),
        start=START,
    )
    strict = [
        PluginSpec(plugin="mcap_range", params={"min_usd": 1e9, "max_usd": 2e9})
        if c.plugin == "mcap_range"
        else c
        for c in CHECKS
    ]
    _, pipe, _ = run_virtual(
        run_replay(
            cfg.model_copy(update={"checks": strict}),
            cfg.data_dir / "journal",
            clock=VirtualClock(),
        ),
        start=START,
    )
    assert pipe is not None and pipe.stats.accepted == 0
    assert pipe.stats.replay_missing == 0
    assert pipe.stats.rejected_by["mcap_range"] > 0


def test_chain_checks_need_http_endpoint(tmp_path: Path) -> None:
    cfg = _config(tmp_path).model_copy(update={"sources": [PluginSpec(plugin="dexscreener_poll")]})

    async def go() -> None:
        await run_live(cfg, Secrets(), clock=VirtualClock(), duration_s=1)

    with pytest.raises(ConfigError, match="QN_HTTP_URL"):
        run_virtual(go(), start=START)
    bad = cfg.model_copy(update={"checks": [PluginSpec(plugin="no_such_check")]})
    with pytest.raises(ConfigError, match="no_such_check"):
        run_virtual(run_live(bad, SECRETS, clock=VirtualClock(), duration_s=1), start=START)
    assert not (tmp_path / "data").exists()
