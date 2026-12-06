"""IDL 驱动的 Borsh 解码：合成数据测边界情况，真实录制数据测正确性。"""

from __future__ import annotations

import struct

import pytest

from memebot.chain.base58 import b58encode
from memebot.chain.idl import DEFAULT_PUBKEY, Idl, IdlError
from tests.pump_data import (
    account_bytes,
    all_transactions,
    fees_idl,
    log_events,
    pump_config,
    pump_idl,
)

DISC = bytes(range(1, 9))

TOY = Idl(
    {
        "address": "x",
        "events": [{"name": "Ev", "discriminator": list(DISC)}],
        "accounts": [{"name": "Acc", "discriminator": [9] * 8}],
        "types": [
            {
                "name": "Ev",
                "type": {
                    "kind": "struct",
                    "fields": [
                        {"name": "a", "type": "u8"},
                        {"name": "b", "type": "i64"},
                        {"name": "s", "type": "string"},
                        {"name": "k", "type": "pubkey"},
                        {"name": "v", "type": {"vec": "u16"}},
                        {"name": "o", "type": {"option": "u32"}},
                        {"name": "arr", "type": {"array": ["bool", 2]}},
                        {"name": "t", "type": {"defined": {"name": "Tup"}}},
                        {"name": "e", "type": {"defined": {"name": "Kind"}}},
                        {"name": "big", "type": "u128"},
                        {"name": "late_flag", "type": "bool"},
                        {"name": "late_key", "type": "pubkey"},
                    ],
                },
            },
            {"name": "Acc", "type": {"kind": "struct", "fields": [{"name": "x", "type": "u64"}]}},
            {"name": "Tup", "type": {"kind": "struct", "fields": ["u8", "bool"]}},
            {
                "name": "Kind",
                "type": {
                    "kind": "enum",
                    "variants": [
                        {"name": "A"},
                        {"name": "B", "fields": [{"name": "n", "type": "u8"}]},
                    ],
                },
            },
        ],
    }
)

KEY = bytes(range(32))


def _payload(*, with_tail: bool = True) -> bytes:
    body = (
        bytes([7])
        + struct.pack("<q", -5)
        + struct.pack("<I", 3)
        + b"abc"
        + KEY
        + struct.pack("<I", 2)
        + struct.pack("<HH", 1, 65535)
        + bytes([1])
        + struct.pack("<I", 42)
        + bytes([1, 0])
        + bytes([3, 1])
        + bytes([1, 9])
        + (2**100).to_bytes(16, "little")
    )
    if with_tail:
        body += bytes([1]) + KEY
    return body


def test_decode_all_supported_types() -> None:
    d = TOY.decode_event(DISC + _payload())
    assert d is not None
    assert d.name == "Ev"
    assert d.fields == {
        "a": 7,
        "b": -5,
        "s": "abc",
        "k": b58encode(KEY),
        "v": [1, 65535],
        "o": 42,
        "arr": [True, False],
        "t": [3, True],
        "e": {"B": {"n": 9}},
        "big": 2**100,
        "late_flag": True,
        "late_key": b58encode(KEY),
    }
    assert d.missing_fields == ()
    assert d.extra_bytes == 0


def test_old_data_missing_trailing_fields_get_defaults() -> None:
    """程序升级只在末尾加字段：旧数据缺的尾部字段按 0 / false / 默认地址补齐并标记。"""
    d = TOY.decode_event(DISC + _payload(with_tail=False))
    assert d is not None
    assert d.missing_fields == ("late_flag", "late_key")
    assert d.fields["late_flag"] is False
    assert d.fields["late_key"] == DEFAULT_PUBKEY


def test_truncated_in_middle_of_field_is_an_error() -> None:
    data = DISC + _payload()
    with pytest.raises(IdlError, match="截断"):
        TOY.decode_event(data[:-5])  # 截在最后一个 pubkey 中间


def test_extra_bytes_are_reported() -> None:
    d = TOY.decode_event(DISC + _payload() + b"\0\0\0")
    assert d is not None
    assert d.extra_bytes == 3


def test_unknown_discriminator_returns_none() -> None:
    assert TOY.decode_event(bytes(8) + _payload()) is None


def test_invalid_values_rejected() -> None:
    bad_bool = DISC + _payload()[:-33] + bytes([2]) + KEY
    with pytest.raises(IdlError, match="bool"):
        TOY.decode_event(bad_bool)


def test_decode_account_checks_type() -> None:
    acc = bytes([9] * 8) + struct.pack("<Q", 5)
    assert TOY.decode_account(acc, "Acc").fields == {"x": 5}
    with pytest.raises(IdlError):
        TOY.decode_account(acc, "Ev")
    with pytest.raises(IdlError):
        TOY.decode_account(bytes(16))


# ---- 真实数据 ----


def test_subset_idl_has_provenance() -> None:
    raw = pump_idl().raw
    prov = raw["x-provenance"]
    assert prov["commit"] == "e244b35ba70864c029411e81ed1bbd4dee4d2926"
    assert prov["source"].startswith("https://github.com/pump-fun/pump-public-docs/")
    assert len(prov["source_sha256"]) == 64
    assert pump_idl().address == pump_config().program_id
    assert fees_idl().address == pump_config().fee_program_id


def test_real_events_decode_exactly() -> None:
    """真实事件长度与官方 IDL 完全吻合：不缺字段、不多字节。"""
    names: dict[str, int] = {}
    for item in all_transactions():
        for ev in log_events(item["tx"]):
            names[ev.name] = names.get(ev.name, 0) + 1
            assert ev.missing_fields == ()
            assert ev.extra_bytes == 0
    assert names.get("CreateEvent", 0) >= 30
    assert names.get("TradeEvent", 0) >= 30


def test_real_global_account() -> None:
    g = pump_idl().decode_account(account_bytes(pump_config().global_account), "Global")
    assert g.missing_fields == ()
    assert g.extra_bytes == 0
    f = g.fields
    # 与官方 README 一致的初始参数（录制当时的链上值）
    assert f["initial_virtual_token_reserves"] == 1_073_000_000_000_000
    assert f["initial_virtual_sol_reserves"] == 30_000_000_000
    assert f["initial_real_token_reserves"] == 793_100_000_000_000
    assert f["token_total_supply"] == 1_000_000_000_000_000
    # 录制当时的费率（与官方文档写的 100 / 0 不同：这正是要读链上实时值的原因）
    assert f["fee_basis_points"] == 95
    assert f["block0_tax_bps"] == 100


def test_real_fee_config_account() -> None:
    raw = account_bytes(pump_config().fee_config)
    fc = fees_idl().decode_account(raw, "FeeConfig")
    assert fc.missing_fields == ()
    # 账户预留了空间，内容之后全是 0 填充
    assert fc.extra_bytes > 0
    assert set(raw[len(raw) - fc.extra_bytes :]) == {0}
    tiers = fc.fields["fee_tiers"]
    assert tiers
    assert tiers[0]["fees"] == {"lp_fee_bps": 0, "protocol_fee_bps": 95, "creator_fee_bps": 30}


def test_real_bonding_curve_accounts() -> None:
    from tests.pump_data import load

    accounts = load("accounts.json")["accounts"]
    cfg = pump_config()
    decoded = 0
    for addr, acc in accounts.items():
        if acc is None or acc["owner"] != cfg.program_id or addr == cfg.global_account:
            continue
        d = pump_idl().decode_account(bytes.fromhex(acc["data_hex"]), "BondingCurve")
        assert d.extra_bytes == 0
        assert d.fields["virtual_token_reserves"] >= d.fields["real_token_reserves"]
        decoded += 1
    assert decoded >= 25
