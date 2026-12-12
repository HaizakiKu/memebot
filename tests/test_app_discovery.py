"""端到端：阶段 1 发现运行器（实时 → 事件日志 + 数据库），再从事件日志重放，两边结果必须一致。

全部跑在严格虚拟时间里：WebSocket、RPC、DexScreener 都是假的（数据来自真实录制）。
"""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from memebot.app.config import AppConfig, ConfigError, PluginSpec, Secrets, load_config
from memebot.app.discovery import format_summary, run_live, run_replay
from memebot.core.virtual_time import VirtualClock, run_virtual
from tests.pump_data import ROOT, load, log_events
from tests.test_sources_rpc_logs import ACK, FAILED, OK, FakeWs, connector, notification

START = 1_796_500_000.0
PROFILES: list[dict[str, Any]] = load("dexscreener.json")["token_profiles_latest_v1"]["body"]
SECRETS = Secrets(
    qn_http_url=SecretStr("https://rpc.example.test/"),
    qn_wss_url=SecretStr("wss://ws.example.test/"),
)


def _config(tmp_path: Path, sources: list[PluginSpec] | None = None) -> AppConfig:
    base = load_config(ROOT / "config.example.yaml")
    if sources is None:
        sources = [
            PluginSpec(plugin="rpc_logs", params={"commitment": "confirmed"}),
            PluginSpec(plugin="dexscreener_poll", params={"interval_s": 15, "max_polls": 2}),
        ]
    # 这里只测"发现"：关掉筛选检查（示例配置里默认开着），避免去请求行情和链上数据
    return base.model_copy(update={"data_dir": tmp_path / "data", "sources": sources, "checks": []})


def _dex_transport() -> httpx.MockTransport:
    # 资料页里加入一个 rpc_logs 也会发现的币，测试跨来源去重
    body = copy.deepcopy(PROFILES)
    body.insert(0, {"chainId": "solana", "tokenAddress": _mint(OK[0])})

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/token-profiles/latest/v1"
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


def _mint(item: dict[str, Any]) -> str:
    return next(e for e in log_events(item["tx"]) if e.name == "CreateEvent").fields["mint"]


def _rpc_transport() -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError(f"本测试不应发 HTTP 请求：{json.loads(req.content)['method']}")

    return httpx.MockTransport(handler)


def _tokens(db: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT * FROM tokens ORDER BY mint").fetchall()


def test_live_then_replay_gives_identical_tokens(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _config(tmp_path)
    ws = FakeWs([ACK, notification(FAILED[0]), *(notification(it) for it in OK[:5])])
    ws.script.append(notification(OK[0]))  # 重复推送

    caplog.set_level(logging.INFO, logger="memebot.app.discovery")
    stats, wiring, budget = run_virtual(
        run_live(
            cfg,
            SECRETS,
            clock=VirtualClock(),
            duration_s=630,
            status_interval_s=60,
            connector=connector([ws]),
            rpc_transport=_rpc_transport(),
            dex_transport=_dex_transport(),
        ),
        start=START,
    )

    # 5 个建币（失败交易和重复推送被丢弃）+ 资料页 28 个 solana 币 + 1 个重叠的币
    assert stats.events == 5 + 29
    assert stats.new_tokens == 33 and stats.already_known == 1
    assert sum(stats.first_by_source.values()) == 33
    rpc_src = next(s for s in wiring.sources if s.name == "rpc_logs")
    assert rpc_src.decoder.failed_skipped == 1  # type: ignore[attr-defined]
    assert rpc_src.stats.wss_bytes > 0  # type: ignore[attr-defined]
    # 120 秒没消息 → 判定连接已死 → 重连（假连接器不再给新连接，所以停在重连上）
    assert rpc_src.stats.disconnects >= 1  # type: ignore[attr-defined]

    db = cfg.data_dir / "memebot.db"
    live_tokens = _tokens(db)
    assert len(live_tokens) == 33
    with closing(sqlite3.connect(db)) as conn:
        finished = conn.execute("SELECT finished_ts - started_ts FROM runs").fetchone()[0]
        usage = dict(conn.execute("SELECT category, bytes FROM budget_usage").fetchall())
    assert finished == pytest.approx(630)  # 按虚拟时间正好运行了 630 秒
    assert usage["wss"] == rpc_src.stats.wss_bytes  # type: ignore[attr-defined]
    status = [r.getMessage() for r in caplog.records if "已发现" in r.getMessage()]
    assert len(status) == 10  # 第 60、120、…、600 秒各一次
    assert "wss 额度" in status[-1] and "正常" in status[-1]
    assert "本次" in format_summary(stats, title="本次运行汇总", budget=budget)

    # ---- 重放：同一份事件日志 → 新数据库，结果必须一模一样 ----
    replay_db = tmp_path / "replay.db"
    replay_stats, replay_pipeline, _ = run_virtual(
        run_replay(cfg, cfg.data_dir / "journal", clock=VirtualClock(), db_path=str(replay_db)),
        start=0.0,
    )
    assert replay_stats.new_tokens == 33 and replay_stats.events == stats.events
    assert replay_pipeline is None and wiring.pipeline is None  # 这个测试没有配置检查
    assert _tokens(replay_db) == live_tokens


def test_config_errors_are_clear(tmp_path: Path) -> None:
    async def go(cfg: AppConfig, secrets: Secrets) -> None:
        await run_live(cfg, secrets, clock=VirtualClock(), duration_s=1)

    with pytest.raises(ConfigError, match="QN_WSS_URL"):
        run_virtual(go(_config(tmp_path), Secrets()), start=START)
    assert not (tmp_path / "data").exists()  # 预检失败时不创建任何文件
    with pytest.raises(ConfigError, match="sources 为空"):
        run_virtual(go(_config(tmp_path, sources=[]), SECRETS), start=START)
    with pytest.raises(ConfigError, match="replay"):
        run_virtual(go(_config(tmp_path, [PluginSpec(plugin="replay")]), SECRETS), start=START)
