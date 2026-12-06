"""筛选流水线的公共参数（config.yaml 的 `filter` 段）。

单独放一个文件，配置模块导入它时不会牵连其他模块。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class FilterSettings(BaseModel):
    """筛选流水线的公共参数（config.yaml 的 `filter` 段）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_concurrency: int = Field(200, ge=1, description="同时在判的币最多几个（多数时间在等数据）")
    market_max_wait_s: float = Field(
        60.0, ge=0, description="DexScreener 查不到时最多等多久（秒），超时按'无数据'拒绝"
    )
    market_retry_s: float = Field(10.0, gt=0, description="查不到时每隔多久再查一次（秒）")
    batch_window_s: float = Field(
        1.0, ge=0, description="批量合并窗口：这么长时间内的查询合并成一次请求（秒）"
    )
    budget_category: str = Field("http", description="链上检查花的是哪一类额度")
    budget_gate: bool = Field(
        True, description="额度降级（或用完）时，不做链上检查，直接以'额度降级'拒绝"
    )
    drain_timeout_s: float = Field(
        30.0, ge=0, description="运行结束时，等还没判完的币最多多久（秒），超时的不记录结果"
    )
