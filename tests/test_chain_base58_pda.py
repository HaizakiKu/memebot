"""Base58 与 PDA：用官方文档给出的地址和真实录制数据验证。"""

from __future__ import annotations

import pytest

from memebot.chain.base58 import b58decode, b58encode, decode_pubkey, is_valid_pubkey
from memebot.chain.pda import (
    associated_token_address,
    create_program_address,
    find_program_address,
    is_on_curve,
)
from memebot.chain.pump import account_keys
from tests.pump_data import all_transactions, load, log_events, pump_config

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
# 与 config.example.yaml 一致（下方测试核对）
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"


# ---- Base58 ----


def test_base58_known_vectors() -> None:
    assert b58encode(b"") == ""
    assert b58encode(b"\0") == "1"
    assert b58encode(b"\0\0\x01") == "112"
    assert b58encode(bytes(32)) == "1" * 32  # 系统程序地址 = 32 个 0 字节
    assert b58decode("1" * 32) == bytes(32)
    assert b58encode(b"hello world") == "StV1DL6CwTryKyV"  # 比特币 Base58 通用测试向量
    assert b58decode("StV1DL6CwTryKyV") == b"hello world"


def test_base58_rejects_invalid_chars() -> None:
    for bad in ("0", "O", "I", "l", "abc!"):
        with pytest.raises(ValueError):
            b58decode(bad)


def test_decode_pubkey_length() -> None:
    assert len(decode_pubkey(PUMP)) == 32
    with pytest.raises(ValueError):
        decode_pubkey("StV1DL6CwTryKyV")  # 11 字节
    assert is_valid_pubkey(PUMP)
    assert not is_valid_pubkey("not-a-key")


def test_base58_roundtrip_on_real_data() -> None:
    """真实数据：链上返回的每个地址和签名，解码再编码必须得到相同文本。"""
    n = 0
    for item in all_transactions():
        texts = [item["signature"], *account_keys(item["tx"])]
        for text in texts:
            raw = b58decode(text)
            assert len(raw) in (32, 64)
            assert b58encode(raw) == text
            n += 1
    for s in load("create_signatures.json")[:200]:
        assert b58encode(b58decode(s["signature"])) == s["signature"]
        n += 1
    assert n > 1000


# ---- PDA ----


def test_official_global_pda() -> None:
    """官方 docs/PUMP_PROGRAM_README.md：Global = PDA(["global"]) = 4wTV1Ymi...。"""
    addr, _bump = find_program_address([b"global"], PUMP)
    assert addr == "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf"


def test_pdas_are_off_curve_and_wallets_on_curve() -> None:
    addr, bump = find_program_address([b"mint-authority"], PUMP)
    assert not is_on_curve(decode_pubkey(addr))
    assert create_program_address([b"mint-authority", bytes([bump])], PUMP) == addr
    # 交易的第一个账户是付费签名者（普通钱包），一定在曲线上
    payers = {item["tx"]["transaction"]["message"]["accountKeys"][0] for item in all_transactions()}
    assert payers
    assert all(is_on_curve(decode_pubkey(p)) for p in payers)


def test_seed_limits() -> None:
    with pytest.raises(ValueError):
        create_program_address([b"x" * 33], PUMP)


def test_config_addresses_match_pda_derivation() -> None:
    """配置里的地址都能由程序地址推导出来（PumpConfig 加载时也会校验）。"""
    cfg = pump_config()
    assert cfg.mint_authority == find_program_address([b"mint-authority"], cfg.program_id)[0]
    assert cfg.event_authority == find_program_address([b"__event_authority"], cfg.program_id)[0]
    assert cfg.associated_token_program == ATA_PROGRAM


def test_bonding_curve_pda_matches_real_create_events() -> None:
    """真实数据：CreateEvent 里的 bonding_curve 等于我们推导的 PDA；
    建币交易的账户列表里有联合曲线的关联代币账户（ATA 推导也正确）。"""
    cfg = pump_config()
    checked = 0
    for item in load("create_transactions.json"):
        tx = item["tx"]
        keys = account_keys(tx)
        for ev in log_events(tx):
            if ev.name != "CreateEvent":
                continue
            f = ev.fields
            assert cfg.bonding_curve_address(f["mint"]) == f["bonding_curve"]
            ata = associated_token_address(
                f["bonding_curve"], f["mint"], f["token_program"], ATA_PROGRAM
            )
            assert ata in keys
            checked += 1
    assert checked >= 25
