"""dexscreener_poll：定时轮询 DexScreener 的"最新代币资料页"接口，作为新币的备用来源。

接口：GET /token-profiles/latest/v1（60 次/分钟，官方 API 文档 https://docs.dexscreener.com/api/reference）

重要局限（会写进报告）：
- 这个接口只列出**有人在 DexScreener 提交了资料页**（头像、简介、链接）的币，不是全部新币；
  资料页通常要付费提交，所以它覆盖的是"更早被包装推广"的一小部分币，发现时间也比链上晚。
  因此它只适合作为备用 / 对照来源，主来源是 rpc_logs。
- 返回里没有建币时间、交易签名，只有代币地址和资料页信息。

和 rpc_logs 一样：每次轮询的原始返回**先写进事件日志**，再交给解码器，重放时走同一个解码器。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from memebot.core.clock import Clock
from memebot.core.logging import get_logger, safe_str
from memebot.core.ratelimit import RetryExhausted, TransientError
from memebot.core.registry import PluginParams, register
from memebot.core.types import TokenEvent
from memebot.providers.dexscreener import DexScreenerHttpError, DexScreenerProvider
from memebot.sources.base import DecodeResult, Deduper
from memebot.storage.journal import Journal, JournalRecord

log = get_logger(__name__)

KIND_PROFILES = "dexscreener.profiles"
SOURCE_NAME = "dexscreener_poll"


class DexProfilesDecoder:
    """把一次轮询的返回解码成 TokenEvent（按代币地址去重，确定性）。"""

    kinds = (KIND_PROFILES,)

    def __init__(
        self,
        *,
        chain_id: str = "solana",
        address_suffix: str | None = None,
        dedup_capacity: int = 200_000,
    ) -> None:
        self.chain_id = chain_id
        self.address_suffix = address_suffix
        self.seen = Deduper(dedup_capacity)
        self.other_chain = 0
        self.suffix_filtered = 0

    def decode(self, record: JournalRecord) -> DecodeResult:
        if record.kind != KIND_PROFILES or not isinstance(record.data, list):
            return DecodeResult()
        events: list[TokenEvent] = []
        for item in record.data:
            if not isinstance(item, Mapping):
                continue
            mint = item.get("tokenAddress")
            if not isinstance(mint, str) or not mint:
                continue
            if item.get("chainId") != self.chain_id:
                self.other_chain += 1
                continue
            if self.address_suffix and not mint.endswith(self.address_suffix):
                self.suffix_filtered += 1
                continue
            if not self.seen.add(mint):
                continue
            events.append(
                TokenEvent(
                    mint=mint,
                    source=SOURCE_NAME,
                    detected_ts=record.ts,
                    raw=_profile_summary(item),
                )
            )
        return DecodeResult(events=events)


def _profile_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    """只保留资料页的概要（有哪些链接、是否社区接管），不存网址本身。"""
    links = item.get("links") if isinstance(item.get("links"), list) else []
    link_kinds = sorted(
        {
            str(x.get("type") or x.get("label") or "other").lower()
            for x in links
            if isinstance(x, dict)
        }
    )
    return {
        "has_profile": True,
        "link_kinds": link_kinds,
        "cto": bool(item.get("cto")),
        "description_len": len(item.get("description") or ""),
    }


@dataclass
class PollStats:
    polls: int = 0
    errors: int = 0
    events: int = 0


@register("source", "dexscreener_poll")
class DexScreenerPollSource:
    class Params(PluginParams):
        interval_s: float = Field(15.0, ge=1.0, description="轮询间隔（秒）；接口上限 60 次/分钟")
        chain_id: str = "solana"
        address_suffix: str | None = Field(
            None,
            description='只保留地址以此结尾的币，例如 "pump"（pump.fun 的靓号后缀，非强制约定）',
        )
        max_polls: int | None = Field(None, ge=1, description="最多轮询几次；不填表示一直运行")

    name = SOURCE_NAME

    def __init__(
        self,
        params: DexScreenerPollSource.Params,
        *,
        provider: DexScreenerProvider,
        clock: Clock,
        journal: Journal,
        decoder: DexProfilesDecoder | None = None,
    ) -> None:
        self.params = params
        self._provider = provider
        self._clock = clock
        self._journal = journal
        self.decoder = decoder or DexProfilesDecoder(
            chain_id=params.chain_id, address_suffix=params.address_suffix
        )
        self._closed = False
        self.stats = PollStats()

    async def aclose(self) -> None:
        self._closed = True

    async def stream(self) -> AsyncIterator[TokenEvent]:
        while not self._closed:
            self.stats.polls += 1
            try:
                body = await self._provider.latest_profiles()
            except (RetryExhausted, TransientError, TimeoutError, DexScreenerHttpError) as e:
                # 备用来源出错不影响主流程：记一笔，下次再试
                self.stats.errors += 1
                log.warning("DexScreener 资料页轮询失败：%s", safe_str(e))
            else:
                rec = self._journal.write(KIND_PROFILES, body, self._clock.now())
                for ev in self.decoder.decode(rec).events:
                    self.stats.events += 1
                    yield ev
            if self.params.max_polls is not None and self.stats.polls >= self.params.max_polls:
                return
            if not self._closed:
                await self._clock.sleep(self.params.interval_s)
