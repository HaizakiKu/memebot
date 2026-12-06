"""测试用：加载 tests/fixtures/pump/ 下的真实录制数据（只含公开链上数据）。"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from memebot.app.config import load_config
from memebot.chain.idl import Decoded, Idl
from memebot.chain.pump import PumpConfig, parse_logs

FIXTURES = Path(__file__).parent / "fixtures" / "pump"
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PUBKEY = "11111111111111111111111111111111"
# Mayhem 程序（官方 COIN_CREATION.md）；它的 sol-vault PDA 是 Mayhem 代理的交易账户
MAYHEM_PROGRAM = "MAyhSmzXzV1pTf7LsNkrNwkWKTo4ougAJ1PPg47MD4e"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text("utf-8"))


@cache
def pump_config() -> PumpConfig:
    cfg = load_config(ROOT / "config.example.yaml").chain.pump
    assert cfg is not None
    return cfg


@cache
def pump_idl() -> Idl:
    return Idl.from_package(pump_config().idl_file)


@cache
def fees_idl() -> Idl:
    return Idl.from_package(pump_config().fee_idl_file)


def all_transactions() -> list[dict[str, Any]]:
    return load("create_transactions.json") + load("trade_transactions.json")


def log_events(tx: dict[str, Any]) -> list[Decoded]:
    meta = tx.get("meta") or {}
    return parse_logs(meta.get("logMessages"), pump_config().program_id, pump_idl()).events


def account_bytes(address: str) -> bytes:
    acc = load("accounts.json")["accounts"][address]
    assert acc is not None, f"录制数据里没有账户 {address}"
    return bytes.fromhex(acc["data_hex"])
