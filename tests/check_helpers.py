"""检查测试的公共工具：假的 RPC / DexScreener（数据来自真实录制），以及构造检查上下文。"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from memebot.chain.pump import token_event_from_create
from memebot.chain.spl_token import parse_token_account
from memebot.checks.base import ChainFetcher, CheckContext, CheckServices, MarketFetcher
from memebot.checks.calls import LiveCallLog
from memebot.checks.settings import FilterSettings
from memebot.core.budget import DailyBudget
from memebot.core.clock import Clock
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import TokenEvent
from memebot.providers.dexscreener import DexScreenerProvider
from memebot.providers.solana_rpc import SolanaRpcClient
from memebot.storage.journal import Journal
from memebot.storage.sqlite import SqliteRepository
from tests.pump_data import load, log_events, pump_config

SLOT = 400_000_000
DEX_PAIRS: list[dict[str, Any]] = load("dexscreener.json")["tokens_v1"]["body"]
HOLDERS: dict[str, Any] = load("holders.json")
ACCOUNTS: dict[str, Any] = {**load("accounts.json")["accounts"], **HOLDERS["accounts"]}
FAST = RateLimitSettings(rate_per_s=1000, burst=100, max_concurrency=10)


def create_tokens(detected_delay_s: float = 1.5) -> dict[str, TokenEvent]:
    """录制的成功建币交易 → TokenEvent（发现时间 = 链上时间 + 延迟）。"""
    out: dict[str, TokenEvent] = {}
    for item in load("create_transactions.json"):
        tx = item["tx"]
        if tx["meta"]["err"] is not None:
            continue
        for ev in log_events(tx):
            if ev.name == "CreateEvent":
                tok = token_event_from_create(
                    ev,
                    source="rpc_logs",
                    detected_ts=float(ev.fields["timestamp"]) + detected_delay_s,
                    signature=item["signature"],
                    slot=tx.get("slot"),
                )
                out[tok.mint] = tok
    return out


def default_largest() -> dict[str, list[tuple[str, int]]]:
    """按录制的持币账户构造 getTokenLargestAccounts 的结果（联合曲线 ATA、创建者 ATA）。"""
    out: dict[str, list[tuple[str, int]]] = {}
    for mint, m in HOLDERS["mints"].items():
        items = []
        for key in ("curve_ata", "creator_ata"):
            rec = ACCOUNTS.get(m[key])
            if rec is not None:
                info = parse_token_account(m[key], bytes.fromhex(rec["data_hex"]))
                items.append((m[key], info.amount))
        out[mint] = sorted(items, key=lambda x: -x[1])
    return out


def _value(rec: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {
        "data": [base64.b64encode(bytes.fromhex(rec["data_hex"])).decode(), "base64"],
        "owner": rec["owner"],
        "lamports": int(rec["lamports"]),
        "executable": False,
        "rentEpoch": 0,
    }


def rpc_transport(
    *,
    accounts: Mapping[str, Any] | None = None,
    largest: Mapping[str, list[tuple[str, int]]] | None = None,
    log: list[str] | None = None,
) -> httpx.MockTransport:
    """只支持检查用到的两个只读方法；数据来自录制文件（可覆盖）。"""
    accs = dict(ACCOUNTS if accounts is None else accounts)
    big = default_largest() if largest is None else largest

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        method, params = body["method"], body["params"]
        if log is not None:
            log.append(method)
        if method == "getMultipleAccounts":
            result: Any = {
                "context": {"slot": SLOT},
                "value": [_value(accs.get(a)) for a in params[0]],
            }
        elif method == "getTokenLargestAccounts":
            items = big.get(params[0], [])
            result = {
                "context": {"slot": SLOT},
                "value": [
                    {"address": a, "amount": str(n), "decimals": 6, "uiAmount": n / 1e6}
                    for a, n in items
                ],
            }
        else:
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -1, "message": method}},
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    return httpx.MockTransport(handler)


def dex_transport(
    pairs: list[dict[str, Any]] | None = None,
    *,
    hide_first: Mapping[str, int] | None = None,
    log: list[list[str]] | None = None,
) -> httpx.MockTransport:
    """DexScreener /tokens/v1：hide_first[mint] = 前几次查询假装还没收录。"""
    all_pairs = DEX_PAIRS if pairs is None else pairs
    hidden = dict(hide_first or {})

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.startswith("/tokens/v1/solana/"), req.url.path
        wanted = req.url.path.rsplit("/", 1)[1].split(",")
        if log is not None:
            log.append(wanted)
        out = []
        for p in all_pairs:
            mint = p["baseToken"]["address"]
            if mint in wanted:
                if hidden.get(mint, 0) > 0:
                    continue
                out.append(p)
        for m in wanted:
            if hidden.get(m, 0) > 0:
                hidden[m] -= 1
        return httpx.Response(200, json=out)

    return httpx.MockTransport(handler)


def make_services(
    clock: Clock,
    *,
    settings: FilterSettings | None = None,
    rpc: httpx.MockTransport | None = None,
    dex: httpx.MockTransport | None = None,
    repo: SqliteRepository | None = None,
    budget: DailyBudget | None = None,
    journal: Journal | None = None,
    providers: dict[str, Any] | None = None,
) -> CheckServices:
    settings = settings or FilterSettings(
        batch_window_s=0.2, market_retry_s=5, market_max_wait_s=20
    )
    rpc_client = (
        SolanaRpcClient(
            "https://rpc.example.test/",
            RateLimiter("rpc", FAST, clock),
            transport=rpc,
            method_credits={"getTokenLargestAccounts": 120},
            budget=budget,
        )
        if rpc is not None
        else None
    )
    dex_provider = (
        DexScreenerProvider(
            DexScreenerProvider.Params(),
            limiter=RateLimiter("dex", FAST, clock),
            clock=clock,
            transport=dex,
        )
        if dex is not None
        else None
    )
    return CheckServices(
        calls=LiveCallLog(clock, journal),
        clock=clock,
        settings=settings,
        pump=pump_config(),
        market=MarketFetcher(dex_provider, clock, window_s=settings.batch_window_s),
        chain=ChainFetcher(rpc_client, clock, window_s=settings.batch_window_s),
        repo=repo,
        budget=budget,
        on_snapshot=repo.save_snapshot if repo is not None else None,
        providers=providers or {},
    )


def ctx_for(token: TokenEvent, services: CheckServices) -> CheckContext:
    return CheckContext(token, services)


Runner = Callable[..., Any]
