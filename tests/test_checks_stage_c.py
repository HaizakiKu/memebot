"""阶段 C 检查（链上）：真实录制的 mint / 联合曲线 / 代币账户 + 构造的危险样本。"""

from __future__ import annotations

import struct
from collections import Counter
from typing import Any

import pytest

from memebot.chain.base58 import b58decode, decode_pubkey
from memebot.chain.pda import associated_token_address, is_on_curve
from memebot.chain.spl_token import AccountType, ExtensionType, TokenAccountState
from memebot.checks.stage_c import (
    CreatorShareCheck,
    CurveLiquidityMinCheck,
    FreezeAuthorityRevokedCheck,
    MintAuthorityRevokedCheck,
    TokenProgramCheck,
    TopHoldersCheck,
)
from memebot.core.types import CheckResult, CheckStatus, TokenEvent
from memebot.core.virtual_time import VirtualClock, run_virtual
from tests.check_helpers import (
    ACCOUNTS,
    HOLDERS,
    create_tokens,
    ctx_for,
    default_largest,
    make_services,
    rpc_transport,
)
from tests.pump_data import pump_config, pump_idl
from tests.test_chain_spl_token import KEY_A, KEY_B, _mint_bytes, _transfer_fee

TOKENS = create_tokens()
PUMP = pump_config()
T22 = PUMP.token_2022_program
# 有录制持币数据、且创建者 ATA 存在（余额 0）的普通币
MINT = "9qztmon3BMfUWMAvwFwxe3tVB13E5YHYgzVMXAMJpump"


def _run(
    checks: list[Any], token: TokenEvent, **rpc_kw: Any
) -> tuple[list[CheckResult], dict[str, Any]]:
    log: list[str] = []

    async def go() -> tuple[list[CheckResult], dict[str, Any]]:
        services = make_services(VirtualClock(), rpc=rpc_transport(log=log, **rpc_kw))
        ctx = ctx_for(token, services)
        out = [await c.run(token, ctx) for c in checks]
        await services.chain.aclose()  # type: ignore[union-attr]
        return out, {"methods": log, "calls": dict(ctx.calls_by_kind)}

    return run_virtual(go(), start=token.detected_ts)


def _with(address: str, data: bytes, owner: str = T22) -> dict[str, Any]:
    return {**ACCOUNTS, address: {"owner": owner, "lamports": 1, "data_hex": data.hex()}}


def _token_account(mint: str, owner: str, amount: int) -> bytes:
    """Token-2022 代币账户（170 字节：基础 165 + 账户类型 + ImmutableOwner 扩展）。"""
    base = (
        b58decode(mint)
        + b58decode(owner)
        + struct.pack("<Q", amount)
        + bytes(36)  # delegate: 无
        + bytes([TokenAccountState.INITIALIZED])
        + bytes(12 + 8 + 36)  # is_native、delegated_amount、close_authority
    )
    assert len(base) == 165
    return (
        base + bytes([AccountType.ACCOUNT]) + struct.pack("<HH", ExtensionType.IMMUTABLE_OWNER, 0)
    )


AUTH = [
    MintAuthorityRevokedCheck(MintAuthorityRevokedCheck.Params()),
    FreezeAuthorityRevokedCheck(FreezeAuthorityRevokedCheck.Params()),
    TokenProgramCheck(TokenProgramCheck.Params(), pump=PUMP),
]


def test_real_coins_pass_authority_and_program_checks_with_one_request() -> None:
    statuses: Counter[tuple[CheckStatus, ...]] = Counter()
    for token in TOKENS.values():
        results, info = _run(AUTH, token)
        statuses[tuple(r.status for r in results)] += 1
        assert info["methods"] == ["getMultipleAccounts"]  # 三项检查共用一次批量查询
        assert results[2].data["extensions"] == ["metadata_pointer", "token_metadata"]
    assert statuses == {(CheckStatus.PASS,) * 3: 30}


def test_authorities_not_revoked() -> None:
    token = TOKENS[MINT]
    data = _mint_bytes(
        mint_authority=KEY_A,
        freeze_authority=KEY_B,
        extensions=[(ExtensionType.METADATA_POINTER, bytes(64))],
    )
    results, _ = _run(AUTH, token, accounts=_with(token.mint, data))
    assert [r.status for r in results] == [CheckStatus.FAIL, CheckStatus.FAIL, CheckStatus.PASS]
    assert results[0].data["mint_authority"] == KEY_A
    assert results[1].data["freeze_authority"] == KEY_B


@pytest.mark.parametrize(
    ("extensions", "expected"),
    [
        ([(ExtensionType.TRANSFER_FEE_CONFIG, _transfer_fee(0, 300))], "transfer_fee_config"),
        ([(ExtensionType.TRANSFER_HOOK, bytes(32) + b58decode(KEY_A))], "transfer_hook"),
        ([(ExtensionType.PERMANENT_DELEGATE, b58decode(KEY_A))], "permanent_delegate"),
        ([(ExtensionType.NON_TRANSFERABLE, b"")], "non_transferable"),
        ([(ExtensionType.PAUSABLE, b58decode(KEY_B) + b"\x00")], "pausable"),
        ([(ExtensionType.DEFAULT_ACCOUNT_STATE, b"\x02")], "default_account_state=frozen"),
        ([(999, b"\x01\x02")], "unknown_999"),
    ],
)
def test_dangerous_extensions_rejected(extensions: list[tuple[int, bytes]], expected: str) -> None:
    token = TOKENS[MINT]
    data = _mint_bytes(extensions=extensions)
    (res,), _ = _run([AUTH[2]], token, accounts=_with(token.mint, data))
    assert res.status is CheckStatus.FAIL and res.data["rejected"] == [expected]
    if expected == "transfer_fee_config":
        assert res.data["transfer_fee_bps"] == [0, 300]


def test_token_program_other_cases() -> None:
    token = TOKENS[MINT]
    harmless = _mint_bytes(extensions=[(ExtensionType.DEFAULT_ACCOUNT_STATE, b"\x01")])
    (res,), _ = _run([AUTH[2]], token, accounts=_with(token.mint, harmless))
    assert res.passed  # 默认状态为"正常"的不拒绝
    (res,), _ = _run(
        [AUTH[2]], token, accounts=_with(token.mint, _mint_bytes(), owner=PUMP.token_program)
    )
    assert res.passed and "旧版" in res.reason
    (res,), _ = _run([AUTH[2]], token, accounts=_with(token.mint, _mint_bytes(), owner=KEY_A))
    assert res.status is CheckStatus.FAIL and res.reason == "未知的代币程序"
    no_t22 = TokenProgramCheck(TokenProgramCheck.Params(allow_token_2022=False), pump=PUMP)
    (res,), _ = _run([no_t22], token)
    assert res.status is CheckStatus.FAIL
    missing = {k: v for k, v in ACCOUNTS.items() if k != token.mint}
    (res,), _ = _run([AUTH[0]], token, accounts=missing)
    assert res.status is CheckStatus.NO_DATA
    (res,), _ = _run([AUTH[0]], token, accounts=_with(token.mint, b"\x00" * 10))
    assert res.status is CheckStatus.ERROR
    with pytest.raises(ValueError, match="不认识的扩展名"):
        TokenProgramCheck.Params(reject_extensions=["no_such_thing"])


def test_curve_liquidity_on_real_curves() -> None:
    check = CurveLiquidityMinCheck(CurveLiquidityMinCheck.Params(min_sol=0.5), idl=pump_idl())
    seen: Counter[CheckStatus] = Counter()
    for token in TOKENS.values():
        (res,), _ = _run([check], token)
        seen[res.status] += 1
        if res.status is not CheckStatus.NO_DATA:
            assert res.data["real_sol"] >= 0
    assert seen[CheckStatus.NO_DATA] == 5  # 5 个非 SOL 报价的币无法按 SOL 计算
    assert seen[CheckStatus.PASS] + seen[CheckStatus.FAIL] == 25
    (res,), _ = _run([CurveLiquidityMinCheck(CurveLiquidityMinCheck.Params())], TOKENS[MINT])
    assert res.status is CheckStatus.ERROR  # 没给 IDL


def test_creator_share() -> None:
    token = TOKENS[MINT]
    check = CreatorShareCheck(CreatorShareCheck.Params(max_pct=10))
    (res,), _ = _run([check], token)
    assert res.passed and res.data["amount"] == 0  # 真实数据：创建者 ATA 存在但余额 0
    creator_ata = HOLDERS["mints"][MINT]["creator_ata"]
    big = _token_account(MINT, str(token.creator), 150 * 10**12)  # 1.5 亿枚 = 15%
    (res,), _ = _run([check], token, accounts=_with(creator_ata, big))
    assert res.status is CheckStatus.FAIL and res.data["pct"] == pytest.approx(15.0)
    no_ata = {k: v for k, v in ACCOUNTS.items() if k != creator_ata}
    (res,), _ = _run([check], token, accounts=no_ata)
    assert res.passed and res.data["amount"] == 0


def test_top_holders_excludes_curve_and_pdas() -> None:
    token = TOKENS[MINT]
    curve_ata = HOLDERS["mints"][MINT]["curve_ata"]
    wallet = str(token.creator)
    assert is_on_curve(decode_pubkey(wallet))
    pda_owner = PUMP.global_account  # 一个 PDA（不在 ed25519 曲线上）
    assert not is_on_curve(decode_pubkey(pda_owner))
    wallet_acc = associated_token_address(wallet, MINT, T22, PUMP.associated_token_program)
    pda_acc = associated_token_address(pda_owner, MINT, T22, PUMP.associated_token_program)
    accounts = {
        **ACCOUNTS,
        wallet_acc: {
            "owner": T22,
            "lamports": 1,
            "data_hex": _token_account(MINT, wallet, 120 * 10**12).hex(),
        },
        pda_acc: {
            "owner": T22,
            "lamports": 1,
            "data_hex": _token_account(MINT, pda_owner, 400 * 10**12).hex(),
        },
    }
    curve_amount = dict(default_largest()[MINT])[curve_ata]  # 真实的联合曲线 ATA 余额
    largest = {
        MINT: [(pda_acc, 400 * 10**12), (curve_ata, curve_amount), (wallet_acc, 120 * 10**12)]
    }

    check = TopHoldersCheck(TopHoldersCheck.Params(max_single_pct=10, max_total_pct=30))
    (res,), info = _run([check], token, accounts=accounts, largest=largest)
    assert info["methods"] == [
        "getMultipleAccounts",
        "getTokenLargestAccounts",
        "getMultipleAccounts",
    ]
    assert res.data["excluded"] == {curve_ata: "联合曲线", pda_acc: "PDA 持有（疑似池子/金库）"}
    assert res.data["top"] == [[wallet, 12.0]]
    assert res.status is CheckStatus.FAIL and "单一持有人" in res.reason

    loose = TopHoldersCheck(TopHoldersCheck.Params(max_single_pct=20, max_total_pct=30))
    (res,), _ = _run([loose], token, accounts=accounts, largest=largest)
    assert res.passed
    no_pda_rule = TopHoldersCheck(
        TopHoldersCheck.Params(max_single_pct=50, max_total_pct=50, exclude_program_owned=False)
    )
    (res,), _ = _run([no_pda_rule], token, accounts=accounts, largest=largest)
    assert res.status is CheckStatus.FAIL and res.data["total_pct"] == pytest.approx(52.0)
    by_config = TopHoldersCheck(
        TopHoldersCheck.Params(
            exclude_owners=[wallet],
            exclude_program_owned=False,
            max_single_pct=50,
            max_total_pct=50,
        )
    )
    (res,), _ = _run([by_config], token, accounts=accounts, largest=largest)
    assert res.data["excluded"][wallet_acc] == "配置排除" and res.passed


def test_top_holders_real_sample_and_empty() -> None:
    check = TopHoldersCheck(TopHoldersCheck.Params())
    (res,), _ = _run([check], TOKENS[MINT])
    # 真实样本只有联合曲线 ATA 和（余额 0 的）创建者 ATA
    assert res.passed and res.data["total_pct"] == 0.0
    (res,), _ = _run([check], TOKENS[MINT], largest={})
    assert res.status is CheckStatus.NO_DATA
