"""Jupiter 报价接口（只读：只问"卖出能换回多少 SOL"，不生成、不发送任何交易）。

只给可选检查 `sell_route` 用（默认关闭）。核实记录（2026-12-06，见 docs/VERIFICATION.md 第 5 节）：
- `GET https://api.jup.ag/swap/v1/quote`，参数 inputMint / outputMint / amount（最小单位）
  / slippageBps；不带 API key 时限速 0.5 次/秒（30 次/分钟）。
  出处：developers.jup.ag 的 get-quote、api-rate-limit 页面。
- 返回里 `outAmount`（字符串）是扣除池子费用后的预计输出，`routePlan` 是路由的每一段。
- 官方文档已把这个 v1 接口标为"不再积极维护、由 Swap V2 取代"（没有给停用日期）。
- `TODO(需核实)`：找不到路由时返回什么（HTTP 状态码、错误体），官方页面没有写。
  这里把"非 200 的 4xx"和"200 但 routePlan 为空"都当作"没有路由"。
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import Field

from memebot.core.clock import Clock
from memebot.core.ratelimit import RateLimited, RateLimiter, TransientError
from memebot.core.registry import PluginParams, register


@register("provider", "jupiter")
class JupiterQuoteProvider:
    class Params(PluginParams):
        base_url: str = "https://api.jup.ag"
        quote_path: str = "/swap/v1/quote"
        restrict_intermediate_tokens: bool = Field(
            True, description="中间代币只用较稳定的币（官方默认 true）"
        )

    name = "jupiter"

    def __init__(
        self,
        params: JupiterQuoteProvider.Params,
        *,
        limiter: RateLimiter,
        clock: Clock,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not params.base_url.startswith("https://"):
            raise ValueError("Jupiter 地址必须是 https")
        self.params = params
        self._limiter = limiter
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=params.base_url,
            transport=transport,
            timeout=None,  # 超时由限流器控制
            headers={"User-Agent": "memebot-readonly", "Accept": "application/json"},
        )
        self.requests = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def quote(
        self, input_mint: str, output_mint: str, amount: int, slippage_bps: int
    ) -> dict[str, Any]:
        """返回概要：{"status": HTTP 状态, "out_amount", "hops", "labels", "price_impact_pct"}。"""
        query = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount),
            "slippageBps": str(slippage_bps),
            "restrictIntermediateTokens": str(self.params.restrict_intermediate_tokens).lower(),
        }

        async def attempt() -> dict[str, Any]:
            self.requests += 1
            try:
                resp = await self._client.get(self.params.quote_path, params=query)
            except httpx.TimeoutException as e:
                raise TimeoutError("jupiter quote 超时") from e
            except httpx.TransportError as e:
                raise TransientError(f"jupiter quote 网络错误：{type(e).__name__}") from e
            if resp.status_code == 429:
                raise RateLimited(None, "jupiter quote HTTP 429")
            if resp.status_code >= 500:
                raise TransientError(f"jupiter quote HTTP {resp.status_code}")
            if resp.status_code != 200:
                return {"status": resp.status_code, "error": resp.text[:200]}
            try:
                body = resp.json()
            except ValueError as e:
                raise TransientError("jupiter quote 返回的不是 JSON") from e
            plan = body.get("routePlan") or []
            labels = [str((step.get("swapInfo") or {}).get("label") or "") for step in plan]
            return {
                "status": 200,
                "out_amount": int(body.get("outAmount") or 0),
                "hops": len(plan),
                "labels": labels,
                "price_impact_pct": body.get("priceImpactPct"),
            }

        return await self._limiter.call(attempt, what="jupiter quote")
