"""solana_rpc 数据提供者：用录制的真实账户数据读联合曲线，不访问网络。"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from memebot.chain.base58 import b58encode
from memebot.chain.curve import DEFAULT_PUBKEY, CurveState
from memebot.core.clock import FakeClock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import PriceQuality
from memebot.providers.solana_rpc import (
    SolanaRpcClient,
    SolanaRpcProvider,
    curve_state_from_snapshot,
)
from memebot.storage.snapshots import snapshot_from_record, snapshot_to_record
from tests.pump_data import account_bytes, fees_idl, load, pump_config, pump_idl

ACCOUNTS: dict[str, Any] = load("accounts.json")
SLOT = int(ACCOUNTS["slot"])
MINTS = [p["baseToken"]["address"] for p in load("dexscreener.json")["tokens_v1"]["body"]]


def _account_value(address: str) -> dict[str, Any] | None:
    acc = ACCOUNTS["accounts"].get(address)
    if acc is None:
        return None
    return {
        "data": [base64.b64encode(bytes.fromhex(acc["data_hex"])).decode(), "base64"],
        "owner": acc["owner"],
        "lamports": int(acc["lamports"]),
        "executable": False,
        "rentEpoch": 0,
    }


def _provider(**params: Any) -> tuple[SolanaRpcProvider, list[list[str]], FakeClock]:
    calls: list[list[str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["method"] == "getMultipleAccounts"
        addrs, cfg = body["params"]
        assert cfg == {"encoding": "base64", "commitment": "confirmed"}
        calls.append(addrs)
        result = {"context": {"slot": SLOT}, "value": [_account_value(a) for a in addrs]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    clock = FakeClock(auto_advance=True)
    limiter = RateLimiter("rpc", RateLimitSettings(rate_per_s=100, burst=10), clock)
    rpc = SolanaRpcClient(
        "https://rpc.example.test/", limiter, transport=httpx.MockTransport(handler)
    )
    prov = SolanaRpcProvider(
        SolanaRpcProvider.Params(**params),
        rpc=rpc,
        pump=pump_config(),
        clock=clock,
        idl=pump_idl(),
        fees_idl=fees_idl(),
    )
    return prov, calls, clock


def _curve(mint: str) -> CurveState:
    addr = pump_config().bonding_curve_address(mint)
    return CurveState.from_account(
        pump_idl().decode_account(account_bytes(addr), "BondingCurve").fields
    )


async def test_snapshots_from_real_curves() -> None:
    prov, calls, clock = _provider()
    snaps = await prov.get_snapshots(MINTS)
    assert len(calls) == 1  # 30 个曲线一次请求
    non_sol = 0
    for mint in MINTS:
        s = snaps[mint]
        assert s is not None
        curve = _curve(mint)
        assert s.source == "bonding_curve" and s.quality is PriceQuality.HIGH
        assert s.ts == clock.now()
        assert s.extra["slot"] == SLOT
        assert s.extra["curve_address"] == pump_config().bonding_curve_address(mint)
        assert curve_state_from_snapshot(s) == curve
        if curve.quote_mint != DEFAULT_PUBKEY:
            non_sol += 1
            assert s.price_sol is None and s.extra["non_sol_quote"] is True
        else:
            assert s.price_sol == curve.spot_price_sol()
            assert s.extra["market_cap_sol"] > 0
    assert non_sol == 5  # 与 VERIFICATION.md 记录一致


async def test_price_agrees_with_dexscreener_for_most_coins() -> None:
    # 两个独立来源的交叉验证：多数币完全一致，其余差异来自两次请求之间的价格变化/收录延迟
    prov, _, _ = _provider()
    snaps = await prov.get_snapshots(MINTS)
    pairs = load("dexscreener.json")["tokens_v1"]["body"]
    same = 0
    for p in pairs:
        s = snaps[p["baseToken"]["address"]]
        native = float(p["priceNative"])
        if s is None or s.price_sol is None or native == 0:
            continue
        if abs(s.price_sol / native - 1) < 0.005:
            same += 1
    assert same >= 14


async def test_missing_accounts_and_batching() -> None:
    prov, calls, _ = _provider()
    fake = [b58encode(bytes([i + 1]) * 32) for i in range(120)]  # 不存在的币：账户查不到
    snaps = await prov.get_snapshots([*MINTS, *fake, *MINTS[:2], "not-base58-0OIl"])
    assert len(calls) == 2  # 150 个合法且不同的币 → 100 + 50；非法地址不发请求
    assert [len(c) for c in calls] == [100, 50]
    assert sum(s is None for s in snaps.values()) == 121
    assert await prov.get_snapshot(fake[0]) is None


async def test_snapshot_survives_journal_round_trip() -> None:
    prov, _, _ = _provider()
    s = await prov.get_snapshot(MINTS[0])
    assert s is not None
    again = snapshot_from_record(json.loads(json.dumps(snapshot_to_record(s))))
    assert again == s
    assert curve_state_from_snapshot(again) == curve_state_from_snapshot(s)


async def test_fee_info_matches_chain_and_is_cached() -> None:
    prov, calls, clock = _provider(fee_info_ttl_s=60)
    info = await prov.fee_info()
    assert info.block0_tax_bps == 100  # 链上实际值（官方文档写的是 0，见 VERIFICATION.md）
    assert info.schedule.tiers and info.slot == SLOT
    tier = info.schedule.tiers[0]
    assert (tier.protocol_fee_bps, tier.creator_fee_bps) == (95, 30)
    await prov.fee_info()
    assert len(calls) == 1  # 缓存期内不重复请求
    await clock.advance(61)
    await prov.fee_info()
    assert len(calls) == 2


def test_rejects_non_curve_snapshot() -> None:
    from memebot.core.types import Snapshot

    with pytest.raises(ValueError):
        curve_state_from_snapshot(Snapshot(mint="m", ts=0.0, source="dexscreener"))
