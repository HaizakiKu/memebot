"""实盘接口骨架（需求 §11 "日后实盘的预留"）。**只有方法签名，没有任何实现。**

⚠️ 硬性约束：当前阶段不实现任何真实下单，本文件的每个方法都直接 `raise NotImplementedError`。
不要据此开始实现实盘；实盘前必须满足的清单见 docs/DESIGN.md（阶段 4 补全）。

将来实现时的原则（只是说明，不是实现）：
- 密钥永远不进入策略层、不进入日志；由独立的 `Signer` 负责签名，用单独的小额热钱包；
- 每笔交易都有幂等标识（同一订单重复提交不会成交两次）；
- 发送前先模拟（simulate），发送后对账（status）。
"""

from __future__ import annotations

from typing import Any, Protocol

from memebot.core.types import ApprovedOrder, Fill, Position


class Signer(Protocol):
    """签名器接口（只声明，不实现）。私钥只存在于签名器内部，任何其他模块都拿不到。"""

    def public_key(self) -> str: ...

    def sign(self, message: bytes) -> bytes: ...


class LiveBroker:
    """实盘券商骨架：所有方法都不可用。"""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        raise NotImplementedError("实盘功能未实现（当前阶段只允许模拟交易）")

    async def quote(self, order: ApprovedOrder) -> Any:
        raise NotImplementedError("实盘功能未实现")

    async def simulate(self, order: ApprovedOrder) -> Any:
        raise NotImplementedError("实盘功能未实现")

    async def submit(self, order: ApprovedOrder) -> Fill:
        raise NotImplementedError("实盘功能未实现")

    async def status(self, order_id: str) -> Any:
        raise NotImplementedError("实盘功能未实现")

    def positions(self, account: str | None = None) -> list[Position]:
        raise NotImplementedError("实盘功能未实现")

    def balance(self, account: str) -> int:
        raise NotImplementedError("实盘功能未实现")
