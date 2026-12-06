"""Solana RPC 客户端：用 httpx.MockTransport 模拟服务器，不访问真实网络。"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable

import httpx
import pytest

from memebot.core.budget import BudgetSettings, DailyBudget
from memebot.core.clock import FakeClock
from memebot.core.logging import clear_secrets, register_secret
from memebot.core.ratelimit import RateLimiter, RateLimitSettings, RetryExhausted
from memebot.providers.solana_rpc import (
    BudgetExceeded,
    RpcError,
    RpcHttpError,
    SolanaRpcClient,
    parse_retry_after,
)

SECRET_URL = "https://abc-def.solana-mainnet.example-rpc.test/0123456789abcdef0123456789/"


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    budget: DailyBudget | None = None,
    max_attempts: int = 4,
) -> tuple[SolanaRpcClient, RateLimiter, FakeClock]:
    clock = FakeClock(auto_advance=True)
    limiter = RateLimiter(
        "rpc",
        RateLimitSettings(rate_per_s=100, burst=10, max_attempts=max_attempts, timeout_s=5),
        clock,
    )
    client = SolanaRpcClient(
        SECRET_URL, limiter, budget=budget, transport=httpx.MockTransport(handler)
    )
    return client, limiter, clock


def _ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


async def test_successful_call_and_request_shape() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _ok([{"signature": "s1", "blockTime": 1, "err": None}])

    client, _, _ = _client(handler)
    sigs = await client.get_signatures_for_address("Addr", limit=10, until="s0")
    await client.aclose()
    assert sigs[0]["signature"] == "s1"
    body = seen[0]
    assert body["method"] == "getSignaturesForAddress"
    assert body["params"] == ["Addr", {"limit": 10, "commitment": "confirmed", "until": "s0"}]


async def test_get_transaction_requests_v1_support() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _ok({"slot": 5, "meta": {}, "transaction": {}})

    client, _, _ = _client(handler)
    tx = await client.get_transaction("sig")
    await client.aclose()
    assert tx is not None
    assert seen[0]["params"][1]["maxSupportedTransactionVersion"] == 1
    assert seen[0]["params"][1]["encoding"] == "json"


async def test_429_with_retry_after_then_success() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return _ok({"context": {"slot": 9}, "value": None})

    client, limiter, clock = _client(handler)
    slot, acc = await client.get_account_info("Addr")
    await client.aclose()
    assert (slot, acc) == (9, None)
    assert limiter.stats.rate_limited == 1
    assert clock.total_slept >= 7  # 服从 Retry-After


async def test_5xx_and_transport_errors_are_retried() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503)
        if calls["n"] == 2:
            raise httpx.ConnectError("boom")
        return _ok(None)

    client, limiter, _ = _client(handler)
    assert await client.get_transaction("sig") is None
    await client.aclose()
    assert limiter.stats.transient_errors == 2


async def test_rpc_errors_not_retried_except_node_unavailable() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        err = {"code": -32015, "message": "Transaction version (1) is not supported"}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": err})

    client, _, _ = _client(handler)
    with pytest.raises(RpcError) as ei:
        await client.get_transaction("sig")
    assert ei.value.code == -32015
    assert calls["n"] == 1

    calls["n"] = 0

    def behind(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        err = {"code": -32005, "message": "Node is behind"}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": err})

    client2, _, _ = _client(behind, max_attempts=3)
    with pytest.raises(RetryExhausted):
        await client2.get_transaction("sig")
    assert calls["n"] == 3
    await client.aclose()
    await client2.aclose()


async def test_http_4xx_not_retried() -> None:
    client, _, _ = _client(lambda req: httpx.Response(403))
    with pytest.raises(RpcHttpError):
        await client.get_transaction("sig")
    await client.aclose()


async def test_budget_counts_each_attempt_and_blocks_when_exhausted() -> None:
    clock = FakeClock()
    budget = DailyBudget(
        BudgetSettings(daily_credits={"http": 100, "wss": 100}, reserve_ratio=0.2), clock
    )
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429) if calls["n"] == 1 else _ok(None)

    client, _, _ = _client(handler, budget=budget)
    await client.get_transaction("sig")  # 429 一次 + 成功一次 = 2 次尝试 × 30
    assert budget.usage("http").credits == 60
    assert budget.usage("http").calls == 2
    assert budget.usage("http").bytes > 0
    # 非必要请求只能用到 80（=100×(1−0.2)），再花 30 就超了：不发请求直接报错
    with pytest.raises(BudgetExceeded):
        await client.get_transaction("sig")
    assert calls["n"] == 2
    # 必要请求可以用掉余量（90 ≤ 100）
    await client.get_transaction("sig", essential=True)
    assert budget.usage("http").credits == 90
    await client.aclose()


async def test_get_multiple_accounts_parses_base64() -> None:
    data = base64.b64encode(b"\x01\x02\x03").decode()

    def handler(req: httpx.Request) -> httpx.Response:
        keys = json.loads(req.content)["params"][0]
        assert keys == ["A", "B"]
        value = [{"data": [data, "base64"], "owner": "O", "lamports": 5, "executable": False}, None]
        return _ok({"context": {"slot": 77}, "value": value})

    client, _, _ = _client(handler)
    slot, accs = await client.get_multiple_accounts(["A", "B"])
    await client.aclose()
    assert slot == 77
    assert accs[0] is not None
    assert accs[0].data == b"\x01\x02\x03"
    assert accs[0].owner == "O"
    assert accs[1] is None
    with pytest.raises(ValueError):
        await client.get_multiple_accounts([str(i) for i in range(101)])


async def test_endpoint_url_never_in_errors_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    """端点地址带密钥：报错和日志里不能出现完整地址。"""
    register_secret(SECRET_URL)
    try:

        def handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot connect to {SECRET_URL}")

        client, _, _ = _client(handler, max_attempts=2)
        with caplog.at_level("DEBUG"), pytest.raises(RetryExhausted) as ei:
            await client.get_transaction("sig")
        await client.aclose()
        assert "0123456789abcdef0123456789" not in str(ei.value)
        assert "0123456789abcdef0123456789" not in caplog.text
    finally:
        clear_secrets()


def test_rejects_non_http_url() -> None:
    clock = FakeClock()
    limiter = RateLimiter("x", RateLimitSettings(), clock)
    with pytest.raises(ValueError):
        SolanaRpcClient("wss://x", limiter)


def test_parse_retry_after() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after(None) is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") is None
    assert parse_retry_after("-1") is None
