"""存储接口（Repository）。

其他模块只依赖这里的接口，不直接写 SQL。将来想换成别的数据库，只需新写一个实现。
SQLite 是第一个实现，见 `storage/sqlite.py`。

约定：
- 所有 `save_*` 都是**幂等**的：同一条记录写两次，效果和写一次一样。
- 需要"要么全写、要么全不写"的一组操作，放进 `with repo.transaction():` 里。
- 按 run_id 区分的记录，会自动带上 `begin_run()` 设定的当前 run_id。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any, Protocol

from memebot.core.budget import CategoryUsage
from memebot.core.types import (
    ApprovedOrder,
    CheckResult,
    Decision,
    Fill,
    OrderIntent,
    Position,
    RateLimitEvent,
    Snapshot,
    TokenEvent,
)


class Repository(Protocol):
    # ---- 生命周期 ----
    def migrate(self) -> int:
        """执行尚未执行的数据库迁移，返回当前版本号。"""
        ...

    def close(self) -> None: ...

    def transaction(self) -> AbstractContextManager[None]:
        """事务：块内的写入要么全部生效，要么全部回滚。"""
        ...

    # ---- 运行 ----
    def begin_run(
        self,
        run_id: str,
        *,
        kind: str,
        started_ts: float,
        commitment: str | None = None,
        config: Mapping[str, Any] | None = None,
        notes: str = "",
    ) -> None: ...

    def finish_run(self, finished_ts: float) -> None: ...

    @property
    def run_id(self) -> str: ...

    # ---- 写入 ----
    def save_token(self, event: TokenEvent) -> bool:
        """保存新发现的币；返回 True 表示这是第一次见到它。"""
        ...

    def save_snapshot(self, snap: Snapshot) -> None: ...

    def save_check_result(self, result: CheckResult) -> None: ...

    def save_decision(self, decision: Decision) -> None: ...

    def save_signal(self, intent: OrderIntent) -> None: ...

    def save_order(self, order: ApprovedOrder) -> None: ...

    def save_fill(self, fill: Fill) -> None: ...

    def save_outcome(self, row: dict[str, Any]) -> None: ...

    def upsert_position(self, position: Position) -> None:
        """持仓会变化：同一个 position_id 再次写入时覆盖为最新状态。"""
        ...

    def save_rate_limit_event(self, event: RateLimitEvent) -> None: ...

    def save_budget_usage(self, day: str, category: str, usage: CategoryUsage, ts: float) -> None:
        """保存某天某类别的累计用量（覆盖写，因此天然幂等）。"""
        ...

    # ---- 读取 ----
    def load_budget_usage(self, day: str) -> dict[str, CategoryUsage]: ...

    def load_budget_totals(self) -> dict[str, float]: ...
