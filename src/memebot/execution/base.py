"""执行层接口：券商（Broker）与成交模型（FillModel）。

- `Broker.submit` **只接受 `ApprovedOrder`**（只有风控能创建它），防止绕过风控。
- 当前只有 `PaperBroker`（模拟）。
- `LiveBroker`（live_stub.py）只有接口骨架，方法全部 NotImplementedError。
"""

from __future__ import annotations

from typing import Protocol

from memebot.core.types import ApprovedOrder, Fill, Position, Side


class Broker(Protocol):
    async def submit(self, order: ApprovedOrder) -> Fill: ...

    def positions(self, account: str | None = None) -> list[Position]: ...

    def balance(self, account: str) -> int: ...


class FillModel(Protocol):
    """成交模型：给出"额外的不利滑点"（基点）。

    - exact_curve=True：价格按联合曲线公式精确计算，曲线冲击已经包含在内，这里只加额外滑点；
    - exact_curve=False：只有 DexScreener 价格，需要按"下单金额 / 流动性"估算冲击。
    """

    name: str

    def extra_slippage_bps(
        self, side: Side, order_sol: float, liquidity_sol: float | None, *, exact_curve: bool
    ) -> float: ...
