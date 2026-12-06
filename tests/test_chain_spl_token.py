"""SPL Token / Token-2022 解析：真实录制的 mint 与代币账户 + 构造的"危险扩展"样本。"""

from __future__ import annotations

import json
import struct
from typing import Any

import httpx
import pytest

from memebot.chain.base58 import b58decode, b58encode
from memebot.chain.pda import associated_token_address
from memebot.chain.pump import account_keys
from memebot.chain.spl_token import (
    MINT_BASE_LEN,
    AccountType,
    ExtensionType,
    SplTokenError,
    TokenAccountState,
    default_account_state,
    extension_name,
    parse_mint,
    parse_tlv,
    parse_token_account,
    pausable,
    permanent_delegate,
    transfer_fee_bps,
    transfer_hook_program,
)
from memebot.core.clock import FakeClock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.providers.solana_rpc import SolanaRpcClient
from tests.pump_data import load, log_events, pump_config

ACCOUNTS: dict[str, Any] = load("accounts.json")["accounts"]
HOLDERS: dict[str, Any] = load("holders.json")
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
KEY_A = b58encode(bytes([7]) * 32)
KEY_B = b58encode(bytes([9]) * 32)


def _real_mints() -> dict[str, bytes]:
    return {
        addr: bytes.fromhex(acc["data_hex"])
        for addr, acc in ACCOUNTS.items()
        if acc is not None and acc["owner"] == TOKEN_2022
    }


# ---- 真实数据 ----


def test_real_pump_mints() -> None:
    """30 个真实 pump 新币：Token-2022，只有元数据两个扩展，增发/冻结权限都已撤销。"""
    mints = _real_mints()
    assert len(mints) == 30
    supplies = set()
    for data in mints.values():
        info = parse_mint(data, TOKEN_2022)
        assert info.is_initialized and info.decimals == 6
        assert info.mint_authority is None and info.freeze_authority is None
        assert set(info.extensions) == {
            ExtensionType.METADATA_POINTER,
            ExtensionType.TOKEN_METADATA,
        }
        supplies.add(info.supply)
    # 普通币 10 亿枚；Mayhem 模式的币 20 亿枚（录制样本里两种都有）
    assert supplies == {10**15, 2 * 10**15}


def test_real_token_accounts_and_ata() -> None:
    """录制的创建者 ATA 与联合曲线 ATA：地址推导、持有人、mint、扩展全部对得上。"""
    pump = pump_config()
    seen_curve = seen_creator = 0
    for mint, m in HOLDERS["mints"].items():
        for key, owner in (("creator_ata", m["creator"]), ("curve_ata", m["bonding_curve"])):
            addr = m[key]
            assert addr == associated_token_address(
                owner, mint, m["token_program"], pump.associated_token_program
            )
            acc = HOLDERS["accounts"][addr]
            if acc is None:  # 创建者没买或已关闭账户
                continue
            raw = bytes.fromhex(acc["data_hex"])
            info = parse_token_account(addr, raw)
            assert (info.mint, info.owner) == (mint, owner)
            assert info.state is TokenAccountState.INITIALIZED
            assert info.delegate is None and info.close_authority is None
            # Token-2022 的 ATA 自带 ImmutableOwner（持有人不可改）扩展
            assert set(parse_tlv(raw, AccountType.ACCOUNT)) == {ExtensionType.IMMUTABLE_OWNER}
            seen_curve += key == "curve_ata"
            seen_creator += key == "creator_ata"
    assert seen_curve == 8 and seen_creator >= 1


def test_curve_ata_appears_in_real_create_transactions() -> None:
    """用配置里的 ATA 程序推导联合曲线 ATA，每笔真实建币交易的账户列表里都有它。"""
    pump = pump_config()
    checked = 0
    for item in load("create_transactions.json"):
        tx = item["tx"]
        for ev in log_events(tx):
            if ev.name == "CreateEvent":
                f = ev.fields
                ata = associated_token_address(
                    f["bonding_curve"], f["mint"], f["token_program"], pump.associated_token_program
                )
                assert ata in account_keys(tx)
                checked += 1
    assert checked >= 25


# ---- 构造样本：会让持有人卖不掉的扩展 ----


def _mint_bytes(
    *,
    mint_authority: str | None = None,
    freeze_authority: str | None = None,
    extensions: list[tuple[int, bytes]] | None = None,
    supply: int = 10**15,
) -> bytes:
    def coption(key: str | None) -> bytes:
        return (
            struct.pack("<I", 0) + bytes(32)
            if key is None
            else struct.pack("<I", 1) + b58decode(key)
        )

    base = coption(mint_authority) + struct.pack("<QBB", supply, 6, 1) + coption(freeze_authority)
    assert len(base) == MINT_BASE_LEN
    if extensions is None:
        return base
    data = base + bytes(165 - MINT_BASE_LEN) + bytes([AccountType.MINT])
    for ext_type, value in extensions:
        data += struct.pack("<HH", ext_type, len(value)) + value
    return data


def _transfer_fee(older_bps: int, newer_bps: int) -> bytes:
    def fee(epoch: int, bps: int) -> bytes:
        return struct.pack("<QQH", epoch, 10**9, bps)

    return bytes(64) + struct.pack("<Q", 0) + fee(1, older_bps) + fee(2, newer_bps)


def test_legacy_mint_without_extensions() -> None:
    info = parse_mint(_mint_bytes(mint_authority=KEY_A, freeze_authority=KEY_B), TOKEN)
    assert (info.mint_authority, info.freeze_authority) == (KEY_A, KEY_B)
    assert info.extensions == {} and info.supply == 10**15 and info.program == TOKEN


def test_dangerous_extensions_are_decoded() -> None:
    data = _mint_bytes(
        extensions=[
            (ExtensionType.TRANSFER_FEE_CONFIG, _transfer_fee(0, 250)),
            (ExtensionType.TRANSFER_HOOK, b58decode(KEY_A) + b58decode(KEY_B)),
            (ExtensionType.PERMANENT_DELEGATE, b58decode(KEY_A)),
            (ExtensionType.DEFAULT_ACCOUNT_STATE, bytes([TokenAccountState.FROZEN])),
            (ExtensionType.NON_TRANSFERABLE, b""),
            (ExtensionType.PAUSABLE, b58decode(KEY_B) + b"\x01"),
        ]
    )
    ext = parse_mint(data, TOKEN_2022).extensions
    assert transfer_fee_bps(ext[ExtensionType.TRANSFER_FEE_CONFIG]) == (0, 250)
    assert transfer_hook_program(ext[ExtensionType.TRANSFER_HOOK]) == KEY_B
    assert permanent_delegate(ext[ExtensionType.PERMANENT_DELEGATE]) == KEY_A
    assert (
        default_account_state(ext[ExtensionType.DEFAULT_ACCOUNT_STATE]) is TokenAccountState.FROZEN
    )
    assert ext[ExtensionType.NON_TRANSFERABLE] == b""
    assert pausable(ext[ExtensionType.PAUSABLE]) == (KEY_B, True)
    # 全 0 地址表示"没有"
    assert transfer_hook_program(bytes(64)) is None
    assert permanent_delegate(bytes(32)) is None
    assert pausable(bytes(33)) == (None, False)


def test_extension_names() -> None:
    assert extension_name(14) == "transfer_hook"
    assert extension_name(26) == "pausable"
    assert extension_name(999) == "unknown_999"


def test_malformed_data_is_rejected() -> None:
    good = _mint_bytes(extensions=[(ExtensionType.METADATA_POINTER, bytes(64))])
    with pytest.raises(SplTokenError, match="太短"):
        parse_mint(good[:50], TOKEN_2022)
    with pytest.raises(SplTokenError, match="截断"):
        parse_mint(good[:-10], TOKEN_2022)
    wrong_type = bytearray(good)
    wrong_type[165] = AccountType.ACCOUNT
    with pytest.raises(SplTokenError, match="账户类型"):
        parse_mint(bytes(wrong_type), TOKEN_2022)
    bad_padding = bytearray(good)
    bad_padding[100] = 1
    with pytest.raises(SplTokenError, match="填充"):
        parse_mint(bytes(bad_padding), TOKEN_2022)
    bad_tag = bytearray(good)
    bad_tag[0] = 5
    with pytest.raises(SplTokenError, match="COption"):
        parse_mint(bytes(bad_tag), TOKEN_2022)
    with pytest.raises(SplTokenError, match="太短"):
        parse_token_account(KEY_A, bytes(100))
    with pytest.raises(SplTokenError):
        transfer_fee_bps(bytes(10))


# ---- getTokenLargestAccounts（返回格式按 QuickNode 官方文档示例构造） ----


async def test_get_token_largest_accounts() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["method"] == "getTokenLargestAccounts"
        assert body["params"] == [KEY_A, {"commitment": "confirmed"}]
        result = {
            "context": {"apiVersion": "2.1.21", "slot": 335501755},
            "value": [
                {
                    "address": KEY_B,
                    "amount": "12",
                    "decimals": 0,
                    "uiAmount": 12.0,
                    "uiAmountString": "12",
                }
            ],
        }
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    clock = FakeClock(auto_advance=True)
    rpc = SolanaRpcClient(
        "https://rpc.example.test/",
        RateLimiter("rpc", RateLimitSettings(rate_per_s=100, burst=10), clock),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await rpc.get_token_largest_accounts(KEY_A) == (335501755, [(KEY_B, 12)])
    finally:
        await rpc.aclose()
