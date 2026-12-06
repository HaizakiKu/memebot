"""pump 日志解析、事件提取、配置校验。"""

from __future__ import annotations

import base64

import pytest
from pydantic import ValidationError

from memebot.chain.pump import (
    EVENT_IX_TAG,
    PumpConfig,
    account_keys,
    create_events,
    events_from_inner_instructions,
    parse_logs,
    token_event_from_create,
)
from tests.pump_data import load, log_events, pump_config, pump_idl

OTHER = "11111111111111111111111111111111"


def _real_create_data() -> bytes:
    """从真实数据里取一条 CreateEvent 的原始 Program data。"""
    tx = load("create_transactions.json")[0]["tx"]
    for line in tx["meta"]["logMessages"]:
        if line.startswith("Program data: G3KpTd7r"):  # CreateEvent 鉴别码的 base64 前缀
            return base64.b64decode(line.split(" ", 2)[2])
    raise AssertionError("样本里没有 CreateEvent")


def _logs(*inner: str, program: str | None = None) -> list[str]:
    p = program or pump_config().program_id
    return [f"Program {p} invoke [1]", *inner, f"Program {p} success"]


def test_parse_only_pump_program_data() -> None:
    """别的程序输出同样格式的 "Program data:" 不能被当成 pump 事件（防伪造）。"""
    data = base64.b64encode(_real_create_data()).decode()
    p = pump_config().program_id
    spoofed = [
        f"Program {OTHER} invoke [1]",
        f"Program data: {data}",
        f"Program {OTHER} success",
    ]
    assert parse_logs(spoofed, p, pump_idl()).events == []
    # pump 调用别的程序，别的程序返回后又轮到 pump 输出：要算
    nested = _logs(
        "Program log: Instruction: CreateV2",
        f"Program {OTHER} invoke [2]",
        f"Program data: {data}",  # 子程序输出：不算
        f"Program {OTHER} success",
        f"Program data: {data}",  # pump 自己输出：算
    )
    r = parse_logs(nested, p, pump_idl())
    assert [e.name for e in r.events] == ["CreateEvent"]
    assert r.instructions == ["CreateV2"]


def test_parse_flags_truncation_failure_and_garbage() -> None:
    p = pump_config().program_id
    logs = [
        f"Program {p} invoke [1]",
        "Program data: !!!not-base64!!!",
        "Program data: " + base64.b64encode(bytes(16)).decode(),  # 不认识的鉴别码
        f"Program {p} failed: custom program error: 0x1",
        "Log truncated",
    ]
    r = parse_logs(logs, p, pump_idl())
    assert r.events == []
    assert r.undecodable == 2
    assert r.truncated
    assert r.pump_failed


def test_multi_segment_program_data() -> None:
    """一行 Program data 可以有多段 base64，拼起来才是完整数据。"""
    raw = _real_create_data()
    a = base64.b64encode(raw[:30]).decode()
    b = base64.b64encode(raw[30:]).decode()
    r = parse_logs(_logs(f"Program data: {a} {b}"), pump_config().program_id, pump_idl())
    assert [e.name for e in r.events] == ["CreateEvent"]


def test_parse_handles_none() -> None:
    assert parse_logs(None, pump_config().program_id, pump_idl()).events == []


# ---- 真实数据 ----


def test_every_create_tx_mentions_mint_authority() -> None:
    """核实"只订阅建币"可行：每笔建币交易（含失败的）的账户列表里都有 mint_authority，
    所以 logsSubscribe 的 mentions=[mint_authority] 能收到全部建币交易。"""
    cfg = pump_config()
    creates = load("create_transactions.json")
    assert len(creates) >= 30
    for item in creates:
        assert cfg.mint_authority in account_keys(item["tx"])


def test_mint_authority_not_in_trade_txs() -> None:
    """反过来：普通买卖交易里没有 mint_authority，所以不会被推送（推送量只与建币数有关）。"""
    cfg = pump_config()
    trades = load("trade_transactions.json")
    assert trades
    for item in trades:
        assert cfg.mint_authority not in account_keys(item["tx"])


def test_successful_creates_have_exactly_one_create_event_in_logs() -> None:
    """建币事件出现在日志的 "Program data:" 里。

    logsSubscribe 推送的就是日志，所以无需再花额度查完整交易。
    """
    ok = 0
    for item in load("create_transactions.json"):
        tx = item["tx"]
        creates = create_events(log_events(tx))
        if tx["meta"]["err"] is None:
            assert len(creates) == 1
            ok += 1
    assert ok >= 25


def test_failed_create_txs_are_flagged() -> None:
    """失败的建币交易也会被推送，而且日志里可能已经有 CreateEvent（之后才失败）。
    数据源必须按推送里的 err 字段丢弃它们——这里确认真实数据中确实存在这种情况。"""
    failed = [it for it in load("create_transactions.json") if it["tx"]["meta"]["err"] is not None]
    assert failed
    with_event = [it for it in failed if create_events(log_events(it["tx"]))]
    assert with_event, "样本中应有'日志里有建币事件但交易失败'的例子"


def test_log_events_equal_cpi_events() -> None:
    """pump 同时用 emit!（日志）和 emit_cpi!（自调用）发事件，两边内容完全一致。"""
    cfg = pump_config()
    for item in load("create_transactions.json"):
        tx = item["tx"]
        from_logs = [(e.name, e.fields) for e in log_events(tx)]
        from_cpi = [
            (e.name, e.fields)
            for e in events_from_inner_instructions(tx, cfg.program_id, pump_idl())
        ]
        assert from_logs == from_cpi


def test_event_ix_tag_matches_real_data() -> None:
    """EVENT_IX_TAG（anchor 的 emit_cpi 前缀）在真实内部指令中出现。"""
    from memebot.chain.base58 import b58decode

    cfg = pump_config()
    tx = load("create_transactions.json")[0]["tx"]
    keys = account_keys(tx)
    found = [
        ix
        for g in tx["meta"]["innerInstructions"]
        for ix in g["instructions"]
        if keys[ix["programIdIndex"]] == cfg.program_id
        and b58decode(ix["data"])[:8] == EVENT_IX_TAG
    ]
    assert found


def test_token_event_from_real_create() -> None:
    item = load("create_transactions.json")[0]
    tx = item["tx"]
    ev = create_events(log_events(tx))[0]
    te = token_event_from_create(
        ev, source="rpc_logs", detected_ts=123.0, signature=item["signature"], slot=tx["slot"]
    )
    assert te.mint == ev.fields["mint"]
    assert te.creator == ev.fields["creator"]
    assert te.created_ts == float(ev.fields["timestamp"])
    assert te.event_id == "sig:" + item["signature"]
    assert te.raw["bonding_curve"] == ev.fields["bonding_curve"]
    assert "quote_mint" in te.raw
    assert "is_mayhem_mode" in te.raw
    with pytest.raises(ValueError):
        trade = next(e for e in log_events(tx) if e.name == "TradeEvent")
        token_event_from_create(trade, source="x", detected_ts=0.0, signature=None, slot=None)


def test_real_sample_contains_non_sol_and_mayhem_coins() -> None:
    """真实样本里有非 SOL 报价（USDC、以其他币报价）和 mayhem 模式的币，后续检查需要区分。"""
    fields = [
        e.fields
        for it in load("create_transactions.json")
        for e in create_events(log_events(it["tx"]))
    ]
    assert any(f["quote_mint"] != OTHER for f in fields)
    assert any(f["is_mayhem_mode"] for f in fields)
    assert all(f["token_program"] == pump_config().token_2022_program for f in fields)


# ---- 配置校验 ----


def test_pump_config_rejects_wrong_addresses() -> None:
    good = pump_config().model_dump()
    with pytest.raises(ValidationError, match="mint_authority"):
        PumpConfig(**{**good, "mint_authority": good["global_account"]})
    with pytest.raises(ValidationError, match="Solana 地址"):
        PumpConfig(**{**good, "program_id": "abc"})
    with pytest.raises(ValidationError):
        PumpConfig(**{**good, "unknown": 1})
