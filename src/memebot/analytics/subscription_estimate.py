"""用录制的真实数据估算 WebSocket 订阅的推送量和额度消耗（写进 docs/VERIFICATION.md）。

估算方法：
- 推送频率：getSignaturesForAddress(X, 1000) 返回最近 1000 笔"涉及 X 的交易"，
  用它们的区块时间跨度算出每秒多少笔。logsSubscribe 的 mentions=[X] 用的是同一口径
  （交易的账户列表里出现 X，含执行失败的交易），所以可以直接当作推送频率。
- 每条推送字节数：用录制的完整交易，按 logsNotification 的格式（官方文档的示例结构）
  还原出推送内容，再按紧凑 JSON 计算字节数（服务器发出的是未压缩的紧凑 JSON）。
- 额度：QuickNode 按"未压缩的数据量"计费，0.1 MB = 15 额度（官方 WebSocket Billing 页面；
  其示例"约 100 字节 ≈ 0.015 额度"表明这里 0.1 MB 按 100,000 字节计）。

这是估算：网络状况和市场热度会变，样本也只有一小段时间。报告里要同时给出样本量和时间跨度。
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SECONDS_PER_DAY = 86_400
# QuickNode：0.1 MB（按 100,000 字节）= 15 额度
QN_WSS_CREDITS_PER_BYTE = 15 / 100_000
# WebSocket 帧头：服务器发给客户端的文本帧不加掩码，长度 126~65535 时帧头 4 字节，更长时 10 字节
_WS_FRAME_OVERHEAD = 4


@dataclass(frozen=True)
class RateEstimate:
    count: int  # 样本里的交易笔数
    span_s: float  # 样本覆盖的时间跨度（秒，按区块时间）
    failed_ratio: float  # 其中执行失败的比例（mentions 订阅同样会推送失败交易）

    @property
    def per_second(self) -> float:
        return (self.count - 1) / self.span_s if self.span_s > 0 else float("inf")

    @property
    def per_day(self) -> float:
        return self.per_second * SECONDS_PER_DAY


@dataclass(frozen=True)
class SizeEstimate:
    samples: int
    mean: float
    p50: float
    p95: float
    max: int


@dataclass(frozen=True)
class DailyCost:
    notifications_per_day: float
    bytes_per_day: float
    credits_per_day: float


def rate_from_signatures(sigs: Sequence[Mapping[str, Any]]) -> RateEstimate:
    """由 getSignaturesForAddress 的结果估算每秒笔数。"""
    times = [s["blockTime"] for s in sigs if s.get("blockTime") is not None]
    if len(times) < 2:
        raise ValueError("签名样本太少，无法估算频率")
    failed = sum(1 for s in sigs if s.get("err") is not None)
    return RateEstimate(
        count=len(times), span_s=float(max(times) - min(times)), failed_ratio=failed / len(sigs)
    )


def logs_notification(tx: Mapping[str, Any], signature: str, subscription: int = 1) -> bytes:
    """按 logsNotification 的格式还原一条推送（紧凑 JSON 字节）。"""
    meta = tx.get("meta") or {}
    msg = {
        "jsonrpc": "2.0",
        "method": "logsNotification",
        "params": {
            "result": {
                "context": {"slot": tx.get("slot")},
                "value": {
                    "signature": signature,
                    "err": meta.get("err"),
                    "logs": meta.get("logMessages") or [],
                },
            },
            "subscription": subscription,
        },
    }
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def size_estimate(items: Sequence[Mapping[str, Any]]) -> SizeEstimate:
    """items: [{"signature": ..., "tx": getTransaction 结果}, ...]"""
    sizes = sorted(
        len(logs_notification(it["tx"], it["signature"])) + _WS_FRAME_OVERHEAD for it in items
    )
    if not sizes:
        raise ValueError("没有交易样本")
    p95_index = min(len(sizes) - 1, round(0.95 * (len(sizes) - 1)))
    return SizeEstimate(
        samples=len(sizes),
        mean=statistics.fmean(sizes),
        p50=float(statistics.median(sizes)),
        p95=float(sizes[p95_index]),
        max=sizes[-1],
    )


def daily_cost(
    rate: RateEstimate, size: SizeEstimate, credits_per_byte: float = QN_WSS_CREDITS_PER_BYTE
) -> DailyCost:
    per_day = rate.per_day
    bytes_per_day = per_day * size.mean
    return DailyCost(per_day, bytes_per_day, bytes_per_day * credits_per_byte)
