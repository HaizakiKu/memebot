"""DexScreener 公共 API（只读，无需密钥）。

已核实的接口（https://docs.dexscreener.com/api/reference ，2026-12-06）：
- GET /tokens/v1/{chainId}/{逗号分隔的地址，≤30}   300 次/分钟，返回交易对数组
- GET /token-profiles/latest/v1                     60 次/分钟，返回最新代币资料页
需求文档写的 GET /latest/dex/tokens/{地址} 已不在当前官方文档中
（实测仍可用，返回 {"pairs": [...]}），所以默认用 /tokens/v1，路径可在配置里改回；
两种返回格式都能解析。

DexScreener 的价格是"低精度"数据（聚合、有延迟），只用于毕业后的币和兜底，快照标为 LOW。
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import httpx
from pydantic import Field

from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.ratelimit import RateLimited, RateLimiter, TransientError
from memebot.core.registry import PluginParams, register
from memebot.core.types import PriceQuality, Snapshot

log = get_logger(__name__)

MAX_ADDRESSES_PER_CALL = 30
WSOL = "So11111111111111111111111111111111111111112"
SOURCE = "dexscreener"


class DexScreenerHttpError(Exception):
    """非重试的 HTTP 错误（例如 400/404）。"""


def parse_pairs(body: Any) -> list[dict[str, Any]]:
    """兼容两种返回格式：/tokens/v1 返回数组；/latest/dex/tokens 返回 {"pairs": [...]}。"""
    if isinstance(body, list):
        return [p for p in body if isinstance(p, dict)]
    if isinstance(body, dict):
        pairs = body.get("pairs")
        if isinstance(pairs, list):
            return [p for p in pairs if isinstance(p, dict)]
    return []


def _num(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _price(v: Any) -> float | None:
    """价格必须是正数；DexScreener 偶尔返回 "0"（实测录制数据里就有），当作没有数据。"""
    x = _num(v)
    return x if x is not None and x > 0 and x != float("inf") else None


def _int(v: Any) -> int | None:
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def choose_pair(
    pairs: Sequence[Mapping[str, Any]], mint: str, chain_id: str
) -> Mapping[str, Any] | None:
    """一个币可能有多个交易对：选流动性（美元）最高的；都没有流动性数据时选第一个。"""
    mine = [
        p
        for p in pairs
        if (p.get("baseToken") or {}).get("address") == mint and p.get("chainId") == chain_id
    ]
    if not mine:
        return None
    return max(mine, key=lambda p: _num((p.get("liquidity") or {}).get("usd")) or -1.0)


def _sol_quoted(pair: Mapping[str, Any]) -> bool:
    return (pair.get("quoteToken") or {}).get("address") == WSOL


def implied_sol_usd(pairs: Iterable[Mapping[str, Any]]) -> float | None:
    """从 SOL 计价的交易对推算 SOL 的美元价：priceUsd ÷ priceNative，取中位数。

    这样大多数批次不需要额外请求。没有 SOL 计价的交易对时返回 None。
    """
    vals: list[float] = []
    for p in pairs:
        usd, native = _price(p.get("priceUsd")), _price(p.get("priceNative"))
        if _sol_quoted(p) and usd and native:
            vals.append(usd / native)
    return statistics.median(vals) if vals else None


def pair_to_snapshot(
    pair: Mapping[str, Any], mint: str, ts: float, *, sol_usd: float | None = None
) -> Snapshot:
    """把一个交易对转成快照（成交量、买卖笔数取最近 5 分钟）。"""
    quote = pair.get("quoteToken") or {}
    price_usd = _price(pair.get("priceUsd"))
    if _sol_quoted(pair):
        price_sol = _price(pair.get("priceNative"))
    elif price_usd is not None and sol_usd:
        price_sol = price_usd / sol_usd
    else:
        price_sol = None
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    return Snapshot(
        mint=mint,
        ts=ts,
        source=SOURCE,
        price_sol=price_sol,
        price_usd=price_usd,
        liquidity_usd=_num((pair.get("liquidity") or {}).get("usd")),
        volume_usd=_num((pair.get("volume") or {}).get("m5")),
        volume_window_s=300,
        buys=_int(txns_m5.get("buys")),
        sells=_int(txns_m5.get("sells")),
        market_cap_usd=_num(pair.get("marketCap")) or _num(pair.get("fdv")),
        quality=PriceQuality.LOW,
        extra={
            "dex_id": pair.get("dexId"),
            "pair_address": pair.get("pairAddress"),
            "pair_created_at_ms": pair.get("pairCreatedAt"),
            "quote_address": quote.get("address"),
            "quote_symbol": quote.get("symbol"),
            "volume_h1_usd": _num((pair.get("volume") or {}).get("h1")),
            "txns_h1": (pair.get("txns") or {}).get("h1"),
        },
    )


@register("provider", "dexscreener")
class DexScreenerProvider:
    class Params(PluginParams):
        base_url: str = "https://api.dexscreener.com"
        tokens_path: str = Field(
            "/tokens/v1/{chain}/{addresses}",
            description="按地址批量查询的路径；旧接口为 /latest/dex/tokens/{addresses}",
        )
        profiles_path: str = "/token-profiles/latest/v1"
        chain_id: str = "solana"
        sol_usd_ttl_s: float = Field(60.0, gt=0, description="SOL 美元价缓存秒数")

    name = SOURCE

    def __init__(
        self,
        params: DexScreenerProvider.Params,
        *,
        limiter: RateLimiter,
        clock: Clock,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not params.base_url.startswith("https://"):
            raise ValueError("DexScreener 地址必须是 https")
        self.params = params
        self._limiter = limiter
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=params.base_url,
            transport=transport,
            timeout=None,  # 超时由限流器控制
            headers={"User-Agent": "memebot-readonly", "Accept": "application/json"},
        )
        self._sol_usd: tuple[float, float] | None = None  # (价格, 取得时的单调时间)
        self.requests = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, what: str) -> Any:
        async def attempt() -> Any:
            self.requests += 1
            try:
                resp = await self._client.get(path)
            except httpx.TimeoutException as e:
                raise TimeoutError(f"{what} 超时") from e
            except httpx.TransportError as e:
                raise TransientError(f"{what} 网络错误：{type(e).__name__}") from e
            if resp.status_code == 429:
                raise RateLimited(None, f"{what} HTTP 429")
            if resp.status_code >= 500:
                raise TransientError(f"{what} HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise DexScreenerHttpError(f"{what} HTTP {resp.status_code}")
            try:
                return resp.json()
            except ValueError as e:
                raise TransientError(f"{what} 返回的不是 JSON") from e

        return await self._limiter.call(attempt, what=what)

    # ---- 原始接口 ----

    async def latest_profiles(self) -> Any:
        """最新代币资料页（原始返回）。注意：只覆盖有资料页的币，不是全部新币。"""
        return await self._get(self.params.profiles_path, "token-profiles")

    async def tokens_raw(self, addresses: Sequence[str]) -> Any:
        if not 1 <= len(addresses) <= MAX_ADDRESSES_PER_CALL:
            raise ValueError("一次查询 1~30 个地址")
        path = self.params.tokens_path.format(
            chain=self.params.chain_id, addresses=",".join(addresses)
        )
        return await self._get(path, "tokens")

    # ---- 快照 ----

    async def get_snapshots(self, mints: Sequence[str]) -> dict[str, Snapshot | None]:
        """批量取快照（每 30 个一次请求）。查不到的币对应 None（NO_DATA）。"""
        out: dict[str, Snapshot | None] = {}
        unique = list(dict.fromkeys(mints))
        for i in range(0, len(unique), MAX_ADDRESSES_PER_CALL):
            batch = unique[i : i + MAX_ADDRESSES_PER_CALL]
            pairs = parse_pairs(await self.tokens_raw(batch))
            ts = self._clock.now()
            chosen = {m: choose_pair(pairs, m, self.params.chain_id) for m in batch}
            implied = implied_sol_usd(p for p in chosen.values() if p is not None)
            if implied is not None:
                self._sol_usd = (implied, self._clock.monotonic())
            sol_usd: float | None = implied
            if sol_usd is None and any(p and not _sol_quoted(p) for p in chosen.values()):
                sol_usd = await self.sol_usd()  # 只有非 SOL 计价的币才需要
            for m, pair in chosen.items():
                out[m] = None if pair is None else pair_to_snapshot(pair, m, ts, sol_usd=sol_usd)
        return out

    async def get_snapshot(self, mint: str) -> Snapshot | None:
        return (await self.get_snapshots([mint]))[mint]

    async def sol_usd(self) -> float | None:
        """SOL 的美元价。优先用缓存（含从 SOL 计价交易对推算的值），过期再查 WSOL 交易对。"""
        now = self._clock.monotonic()
        if self._sol_usd is not None and now - self._sol_usd[1] < self.params.sol_usd_ttl_s:
            return self._sol_usd[0]
        pair = choose_pair(parse_pairs(await self.tokens_raw([WSOL])), WSOL, self.params.chain_id)
        price = _price(pair.get("priceUsd")) if pair else None
        if price:
            self._sol_usd = (price, now)
        return price
