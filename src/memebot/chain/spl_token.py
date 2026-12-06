"""SPL Token / Token-2022 账户解析（只读）：mint、代币账户、Token-2022 扩展。

全部布局按官方源码核实（2026-12-06，详见 docs/VERIFICATION.md 第 6 节）：
- Mint（82 字节）：mint_authority COption<Pubkey>(36) | supply u64 | decimals u8
  | is_initialized bool | freeze_authority COption<Pubkey>(36)。
  COption 的标签是 4 字节小端 u32（0=无，1=有）。
  出处：solana-program/token interface/src/state.rs
- 代币账户（165 字节）：mint(32) | owner(32) | amount u64 | delegate COption(36) | state u8
  | is_native COption<u64>(12) | delegated_amount u64 | close_authority COption(36)。同上出处。
- Token-2022 扩展（solana-program/token-2022 interface/src/extension/mod.rs）：
  基础数据后补零到 165 字节，第 165 字节是账户类型（1=Mint，2=Account），
  从第 166 字节起是 TLV：类型 u16 小端 + 长度 u16 小端 + 数据；类型为 0 表示结束。
  扩展里的可选地址（MaybeNull<Address>）是 32 字节，全 0 表示"无"（已用真实数据验证）。
ATA 地址推导在 memebot.chain.pda.associated_token_address（PDA([钱包, 代币程序, mint], ATA 程序)，
出处：associated-token-account interface/src/address.rs）。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from enum import IntEnum

from memebot.chain.base58 import b58encode

MINT_BASE_LEN = 82
ACCOUNT_LEN = 165
ACCOUNT_TYPE_OFFSET = 165  # = BASE_ACCOUNT_LENGTH
TLV_START = ACCOUNT_TYPE_OFFSET + 1
MULTISIG_LEN = 355  # 这个长度的账户是多签账户，不带扩展


class SplTokenError(ValueError):
    """账户数据不符合 SPL Token 布局。"""


class AccountType(IntEnum):
    UNINITIALIZED = 0
    MINT = 1
    ACCOUNT = 2


class TokenAccountState(IntEnum):
    UNINITIALIZED = 0
    INITIALIZED = 1
    FROZEN = 2


class ExtensionType(IntEnum):
    """Token-2022 扩展类型编号（#[repr(u16)]，按源码声明顺序）。"""

    UNINITIALIZED = 0
    TRANSFER_FEE_CONFIG = 1
    TRANSFER_FEE_AMOUNT = 2
    MINT_CLOSE_AUTHORITY = 3
    CONFIDENTIAL_TRANSFER_MINT = 4
    CONFIDENTIAL_TRANSFER_ACCOUNT = 5
    DEFAULT_ACCOUNT_STATE = 6
    IMMUTABLE_OWNER = 7
    MEMO_TRANSFER = 8
    NON_TRANSFERABLE = 9
    INTEREST_BEARING_CONFIG = 10
    CPI_GUARD = 11
    PERMANENT_DELEGATE = 12
    NON_TRANSFERABLE_ACCOUNT = 13
    TRANSFER_HOOK = 14
    TRANSFER_HOOK_ACCOUNT = 15
    CONFIDENTIAL_TRANSFER_FEE_CONFIG = 16
    CONFIDENTIAL_TRANSFER_FEE_AMOUNT = 17
    METADATA_POINTER = 18
    TOKEN_METADATA = 19
    GROUP_POINTER = 20
    TOKEN_GROUP = 21
    GROUP_MEMBER_POINTER = 22
    TOKEN_GROUP_MEMBER = 23
    CONFIDENTIAL_MINT_BURN = 24
    SCALED_UI_AMOUNT = 25
    PAUSABLE = 26
    PAUSABLE_ACCOUNT = 27
    PERMISSIONED_BURN = 28


def extension_name(code: int) -> str:
    """扩展编号 → 名称（例如 14 → "transfer_hook"）；不认识的编号返回 "unknown_<编号>"。"""
    try:
        return ExtensionType(code).name.lower()
    except ValueError:
        return f"unknown_{code}"


def _coption_pubkey(raw: bytes) -> str | None:
    tag = struct.unpack_from("<I", raw, 0)[0]
    if tag == 0:
        return None
    if tag == 1:
        return b58encode(raw[4:36])
    raise SplTokenError(f"COption 标签非法：{tag}")


def _maybe_null_pubkey(raw: bytes) -> str | None:
    if len(raw) != 32:
        raise SplTokenError("地址长度应为 32 字节")
    return None if raw == bytes(32) else b58encode(raw)


@dataclass(frozen=True)
class MintInfo:
    program: str  # 所属代币程序（旧版 Token 或 Token-2022）
    mint_authority: str | None  # None = 增发权限已撤销
    supply: int
    decimals: int
    is_initialized: bool
    freeze_authority: str | None  # None = 冻结权限已撤销
    extensions: dict[int, bytes] = field(default_factory=dict)  # 扩展编号 → 原始数据


@dataclass(frozen=True)
class TokenAccountInfo:
    address: str
    mint: str
    owner: str
    amount: int
    delegate: str | None
    state: TokenAccountState
    close_authority: str | None


def parse_tlv(data: bytes, expected: AccountType) -> dict[int, bytes]:
    """解析 Token-2022 的扩展区。没有扩展（长度等于基础长度）时返回空字典。"""
    if len(data) <= ACCOUNT_TYPE_OFFSET or len(data) == MULTISIG_LEN:
        return {}
    account_type = data[ACCOUNT_TYPE_OFFSET]
    if account_type != expected:
        raise SplTokenError(f"账户类型不符：期望 {expected.name}，实际 {account_type}")
    out: dict[int, bytes] = {}
    pos = TLV_START
    while pos + 4 <= len(data):
        ext_type, length = struct.unpack_from("<HH", data, pos)
        if ext_type == ExtensionType.UNINITIALIZED:
            break
        start, end = pos + 4, pos + 4 + length
        if end > len(data):
            raise SplTokenError(f"扩展 {extension_name(ext_type)} 数据被截断")
        out[ext_type] = data[start:end]
        pos = end
    return out


def parse_mint(data: bytes, program: str) -> MintInfo:
    if len(data) < MINT_BASE_LEN:
        raise SplTokenError(f"mint 账户太短：{len(data)} 字节")
    supply, decimals, initialized = struct.unpack_from("<QBB", data, 36)
    if initialized not in (0, 1):
        raise SplTokenError("is_initialized 不是布尔值")
    if len(data) > MINT_BASE_LEN and any(data[MINT_BASE_LEN:ACCOUNT_TYPE_OFFSET]):
        raise SplTokenError("mint 基础数据后的填充区不全为 0")
    return MintInfo(
        program=program,
        mint_authority=_coption_pubkey(data[0:36]),
        supply=supply,
        decimals=decimals,
        is_initialized=bool(initialized),
        freeze_authority=_coption_pubkey(data[46:82]),
        extensions=parse_tlv(data, AccountType.MINT),
    )


def parse_token_account(address: str, data: bytes) -> TokenAccountInfo:
    if len(data) < ACCOUNT_LEN:
        raise SplTokenError(f"代币账户太短：{len(data)} 字节")
    amount = struct.unpack_from("<Q", data, 64)[0]
    return TokenAccountInfo(
        address=address,
        mint=b58encode(data[0:32]),
        owner=b58encode(data[32:64]),
        amount=amount,
        delegate=_coption_pubkey(data[72:108]),
        state=TokenAccountState(data[108]),
        close_authority=_coption_pubkey(data[129:165]),
    )


# ---------------------------------------------------------------------------
# 与"能不能转账"有关的扩展（mint 上的）
# ---------------------------------------------------------------------------


def default_account_state(value: bytes) -> TokenAccountState:
    """DefaultAccountState：1 字节。Frozen 表示新开的代币账户默认被冻结。"""
    if len(value) != 1:
        raise SplTokenError("DefaultAccountState 长度应为 1")
    return TokenAccountState(value[0])


def transfer_fee_bps(value: bytes) -> tuple[int, int]:
    """TransferFeeConfig：返回 (较旧的费率, 较新的费率)，单位 bps。

    布局：authority(32) | withdraw_authority(32) | withheld u64
    | older TransferFee | newer TransferFee，
    TransferFee = epoch u64 | maximum_fee u64 | basis_points u16（共 18 字节）。
    """
    if len(value) != 32 + 32 + 8 + 18 * 2:
        raise SplTokenError("TransferFeeConfig 长度不符")
    older = struct.unpack_from("<H", value, 72 + 16)[0]
    newer = struct.unpack_from("<H", value, 72 + 18 + 16)[0]
    return older, newer


def transfer_hook_program(value: bytes) -> str | None:
    """TransferHook：authority(32) | program_id(32)。返回挂钩程序地址（无则 None）。"""
    if len(value) != 64:
        raise SplTokenError("TransferHook 长度应为 64")
    return _maybe_null_pubkey(value[32:64])


def permanent_delegate(value: bytes) -> str | None:
    if len(value) != 32:
        raise SplTokenError("PermanentDelegate 长度应为 32")
    return _maybe_null_pubkey(value)


def pausable(value: bytes) -> tuple[str | None, bool]:
    """PausableConfig：authority(32) | paused(1)。返回 (暂停权限地址, 当前是否已暂停)。"""
    if len(value) != 33:
        raise SplTokenError("PausableConfig 长度应为 33")
    return _maybe_null_pubkey(value[:32]), value[32] == 1
