"""持仓监控（方案 A，负责人确认）：

- 每 `dex_interval_s` 秒（默认 5 秒）读一次 DexScreener 价格（免费，低精度），判断是否触发卖出；
- 每 `rpc_interval_s` 秒（默认 120 秒）改读一次联合曲线（精确，花 http_track 额度），
  既用于判断，也用于校准 DexScreener 的延迟。这类读价是"非必要"的：
  跟踪额度用到 80% 后不再读曲线，自动改用 DexScreener。

每个币一个监控循环（同一个币在多个账户里都有持仓时共用）。tick 落在全局时间网格上
（时刻是 interval 的整数倍），每次读价的 key 由"币 + 第几轮监控 + 第几个 tick"决定，
所以重放时读到的就是实时运行那一刻录下的价格。没有持仓了，循环自动结束。
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field

from memebot.checks.calls import ReplayMissing
from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.types import PricePoint
from memebot.tracking.prices import PriceRead, PriceService

log = get_logger(__name__)


class MonitorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dex_interval_s: float = Field(5.0, gt=0, description="多久读一次 DexScreener 价格（秒）")
    rpc_interval_s: float = Field(
        120.0, gt=0, description="多久改读一次链上曲线价格（秒，非必要读价）"
    )
    rpc_tolerance_s: float = Field(5.0, ge=0, description="链上读价允许推迟多久（用于合并批量）")


class PositionMonitor:
    def __init__(
        self,
        prices: PriceService,
        clock: Clock,
        settings: MonitorSettings,
        *,
        has_open: Callable[[str], bool],
        on_point: Callable[[str, PricePoint | None, PriceRead, float], None],
    ) -> None:
        self._prices = prices
        self._clock = clock
        self.settings = settings
        self._has_open = has_open
        self._on_point = on_point
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._generation: dict[str, int] = {}
        self.ticks = 0
        self.rpc_ticks = 0

    def watch(self, mint: str) -> None:
        """开始监控这个币（已经在监控则什么都不做）。"""
        task = self._tasks.get(mint)
        if task is not None and not task.done():
            return
        gen = self._generation.get(mint, 0) + 1
        self._generation[mint] = gen
        self._tasks[mint] = asyncio.ensure_future(self._loop(mint, gen))

    def watching(self) -> list[str]:
        return [m for m, t in self._tasks.items() if not t.done()]

    async def _loop(self, mint: str, gen: int) -> None:
        s = self.settings
        step = s.dex_interval_s
        k = math.floor(self._clock.now() / step) + 1
        last_rpc = -math.inf
        try:
            while True:
                t = k * step
                if t > self._clock.now():
                    await self._clock.sleep_until(t)
                if not self._has_open(mint):
                    return
                if t - last_rpc >= s.rpc_interval_s:
                    last_rpc = t
                    self.rpc_ticks += 1
                    read = await self._prices.curve(
                        f"mon.rpc:{mint}:{gen}:{k}",
                        mint,
                        due=t,
                        tolerance_s=s.rpc_tolerance_s,
                        essential=False,
                    )
                else:
                    read = await self._prices.dex(f"mon.dex:{mint}:{gen}:{k}", mint)
                self.ticks += 1
                now = self._clock.now()
                point = read.point()
                if point is not None and point.ts > now:  # 不偷看未来
                    log.warning("丢弃时刻晚于当前的价格点：%s", mint)
                    point = None
                self._on_point(mint, point, read, now)
                # 读价花的时间超过一个间隔时，跳到下一个还没过去的网格点
                k = max(k + 1, math.floor(self._clock.now() / step) + 1)
        except ReplayMissing:
            return  # 重放：事件日志到头了（实时运行在这里结束）

    def tasks(self) -> list[asyncio.Task[None]]:
        return [t for t in self._tasks.values() if not t.done()]

    async def aclose(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):  # 关闭时忽略
                await t
