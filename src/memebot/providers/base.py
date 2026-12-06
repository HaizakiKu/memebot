"""数据提供者（provider）的公共接口。

provider 负责"查行情 / 查链上数据"，统一经过限流器和每日额度。
其他模块只依赖这里的接口，将来换服务商（例如换掉 QuickNode 或 DexScreener）只需新写一个实现。

约定：
- 查不到数据时返回 None（NO_DATA），而不是抛异常；网络/限流问题按限流器的规则重试后才抛出。
- 快照的 ts 是"拿到数据的时刻"（时钟当前时间），不是数据本身声称的时间，这样不会用到未来数据。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from memebot.core.types import Snapshot


@runtime_checkable
class SnapshotProvider(Protocol):
    name: str

    async def get_snapshot(self, mint: str) -> Snapshot | None: ...

    async def get_snapshots(self, mints: Sequence[str]) -> dict[str, Snapshot | None]:
        """批量版本：实现应尽量合并成少量请求（DexScreener 每次 30 个，RPC 每次 100 个）。"""
        ...

    async def aclose(self) -> None: ...
