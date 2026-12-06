"""rpc_logs：通过 WebSocket 的 logsSubscribe 实时发现 pump.fun 新币。

订阅方式（核实记录见 docs/VERIFICATION.md 第 1 节）：
    logsSubscribe({"mentions": [mint_authority]}, {"commitment": <配置>})
mint_authority 只出现在建币交易里，所以只会收到建币交易（含失败的），不会收到海量买卖。

处理流程：
1. 连接 → 订阅 → 等订阅确认
2. 每收到一条推送：按字节记 WSS 额度 → **先写事件日志** → 交给解码器 → 输出 TokenEvent
   - 执行失败的交易（err 不为空）直接丢弃：日志里即使有 CreateEvent，交易也已回滚
   - 按交易签名去重
3. 断线 / 长时间没消息：指数退避后重连；重连成功后用 HTTP 补抓断线期间的建币交易
   （getSignaturesForAddress(until=最后见到的签名) + getTransaction），补到的交易同样先写日志
4. WSS 当日额度用完：断开订阅，等到第二天（UTC）额度重置后再连，并记录到报告
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from pydantic import Field

from memebot.analytics.subscription_estimate import QN_WSS_CREDITS_PER_BYTE
from memebot.chain.idl import Idl
from memebot.chain.pump import PumpConfig, create_events, parse_logs, token_event_from_create
from memebot.core.budget import BudgetLevel, DailyBudget
from memebot.core.clock import Clock
from memebot.core.logging import get_logger, safe_str
from memebot.core.registry import PluginParams, register
from memebot.core.types import RateLimitEvent, TokenEvent
from memebot.providers.solana_rpc import BudgetExceeded, SolanaRpcClient
from memebot.sources.base import DecodeResult, Deduper
from memebot.storage.journal import Journal, JournalRecord

log = get_logger(__name__)

KIND_NOTIFICATION = "rpc_logs.notification"
KIND_BACKFILL_TX = "rpc_logs.backfill_tx"
KIND_STATUS = "rpc_logs.status"  # 连接/断线/补漏缺口等状态记录（重放时忽略）
SOURCE_NAME = "rpc_logs"


# ---------------------------------------------------------------------------
# 解码器：实时与重放共用
# ---------------------------------------------------------------------------


class PumpLogsDecoder:
    """把 rpc_logs 的日志记录解码成 TokenEvent（确定性）。"""

    kinds = (KIND_NOTIFICATION, KIND_BACKFILL_TX)

    def __init__(self, pump: PumpConfig, idl: Idl | None = None, dedup_capacity: int = 200_000):
        self.pump = pump
        self.idl = idl or Idl.from_package(pump.idl_file)
        self.seen = Deduper(dedup_capacity)
        self.failed_skipped = 0
        self.truncated = 0

    def decode(self, record: JournalRecord) -> DecodeResult:
        if record.kind == KIND_NOTIFICATION:
            value = record.data.get("value") or {}
            slot = (record.data.get("context") or {}).get("slot")
            return self._decode(
                value.get("signature"),
                value.get("err"),
                value.get("logs"),
                slot,
                record.ts,
                backfilled=False,
            )
        if record.kind == KIND_BACKFILL_TX:
            tx = record.data.get("tx") or {}
            meta = tx.get("meta") or {}
            return self._decode(
                record.data.get("signature"),
                meta.get("err"),
                meta.get("logMessages"),
                tx.get("slot"),
                record.ts,
                backfilled=True,
            )
        return DecodeResult()

    def _decode(
        self,
        signature: str | None,
        err: Any,
        logs: list[str] | None,
        slot: int | None,
        ts: float,
        *,
        backfilled: bool,
    ) -> DecodeResult:
        if not signature or not self.seen.add(signature):
            return DecodeResult()
        if err is not None:
            self.failed_skipped += 1
            return DecodeResult()
        parsed = parse_logs(logs, self.pump.program_id, self.idl)
        creates = create_events(parsed)
        if not creates:
            if parsed.truncated and any(i.startswith("Create") for i in parsed.instructions):
                # 日志太长被截断，建币事件可能没写进来：需要查完整交易（只在实时模式下查）
                self.truncated += 1
                self.seen.forget(signature)
                return DecodeResult(fetch=[signature])
            return DecodeResult()
        events = []
        for ev in creates:
            te = token_event_from_create(
                ev, source=SOURCE_NAME, detected_ts=ts, signature=signature, slot=slot
            )
            if backfilled:
                te = _with_raw(te, backfilled=True)
            events.append(te)
        return DecodeResult(events=events)


def _with_raw(te: TokenEvent, **extra: Any) -> TokenEvent:
    return replace(te, raw={**te.raw, **extra})


# ---------------------------------------------------------------------------
# WebSocket 连接（可注入，测试用假的）
# ---------------------------------------------------------------------------


class WsConnection(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


Connector = Callable[[], Awaitable[WsConnection]]


def websockets_connector(url: str, *, open_timeout: float = 15.0) -> Connector:
    """默认连接器：用 websockets 库连接（地址含密钥，任何报错都经过脱敏）。"""

    async def connect() -> WsConnection:
        import websockets

        return await websockets.connect(
            url,
            open_timeout=open_timeout,
            ping_interval=20,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
            compression=None,  # QuickNode 按未压缩数据量计费，压缩不省额度
        )

    return connect


# ---------------------------------------------------------------------------
# 实时来源
# ---------------------------------------------------------------------------


@dataclass
class RpcLogsStats:
    connects: int = 0
    disconnects: int = 0
    notifications: int = 0
    wss_bytes: int = 0
    creates: int = 0
    backfilled: int = 0
    backfill_gaps: int = 0  # 补漏没补全的次数（额度不足或超过上限）
    budget_pauses: int = 0


class SubscriptionError(Exception):
    """订阅请求被服务器拒绝。"""


@register("source", "rpc_logs")
class RpcLogsSource:
    class Params(PluginParams):
        commitment: Literal["processed", "confirmed", "finalized"] = "confirmed"
        reconnect_base_s: float = Field(1.0, gt=0, description="第一次重连前等待的秒数")
        reconnect_max_s: float = Field(60.0, gt=0, description="重连等待上限")
        idle_timeout_s: float = Field(120.0, gt=0, description="这么久没收到任何消息就认为连接已死")
        subscribe_timeout_s: float = Field(15.0, gt=0)
        backfill: bool = True
        backfill_max: int = Field(
            300, ge=0, description="一次补漏最多补多少笔（防止耗尽 HTTP 额度）"
        )
        wss_credits_per_byte: float = Field(QN_WSS_CREDITS_PER_BYTE, ge=0)
        budget_check_interval_s: float = Field(60.0, gt=0)

    name = SOURCE_NAME

    def __init__(
        self,
        params: RpcLogsSource.Params,
        *,
        pump: PumpConfig,
        connector: Connector,
        clock: Clock,
        journal: Journal,
        rpc: SolanaRpcClient | None = None,
        budget: DailyBudget | None = None,
        decoder: PumpLogsDecoder | None = None,
        on_event: Callable[[RateLimitEvent], None] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.params = params
        self.pump = pump
        self._connector = connector
        self._clock = clock
        self._journal = journal
        self._rpc = rpc
        self._budget = budget
        self.decoder = decoder or PumpLogsDecoder(pump)
        self._on_event = on_event
        self._rng = rng or random.Random(0)
        self._closed = False
        self._conn: WsConnection | None = None
        self.last_signature: str | None = None
        self.stats = RpcLogsStats()

    async def aclose(self) -> None:
        self._closed = True
        if self._conn is not None:
            await _safe_close(self._conn)

    # ---- 主循环 ----

    async def stream(self) -> AsyncIterator[TokenEvent]:
        attempt = 0
        while not self._closed:
            if await self._wait_if_budget_exhausted():
                continue
            try:
                conn = await self._connector()
            except Exception as e:
                attempt += 1
                await self._backoff("connect_error", attempt, e)
                continue
            self._conn = conn
            try:
                await self._subscribe(conn)
                self.stats.connects += 1
                self._status("subscribed", attempt=attempt)
                attempt = 0
                if self.params.backfill and self.last_signature is not None:
                    async for ev in self._backfill():
                        yield ev
                while not self._closed:
                    raw = await asyncio.wait_for(conn.recv(), timeout=self.params.idle_timeout_s)
                    async for ev in self._on_message(raw):
                        yield ev
                    if self._budget_exhausted():
                        self._status("wss_budget_exhausted")
                        break
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as e:
                if self._closed:
                    break
                self.stats.disconnects += 1
                attempt += 1
                await self._backoff("disconnect", attempt, e)
            finally:
                await _safe_close(conn)
                self._conn = None

    async def _subscribe(self, conn: WsConnection) -> None:
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "logsSubscribe",
            "params": [
                {"mentions": [self.pump.mint_authority]},
                {"commitment": self.params.commitment},
            ],
        }
        await conn.send(json.dumps(req))
        while True:
            raw = await asyncio.wait_for(conn.recv(), timeout=self.params.subscribe_timeout_s)
            self._count_bytes(raw)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise SubscriptionError(safe_str(msg["error"]))
                return
            # 订阅确认之前不应该有推送；万一有，按普通推送处理会打乱顺序，这里直接忽略并记录
            log.warning("订阅确认前收到意外消息，已忽略")

    async def _on_message(self, raw: str | bytes) -> AsyncIterator[TokenEvent]:
        self._count_bytes(raw)
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("收到无法解析的消息，已忽略")
            return
        if not isinstance(msg, dict) or msg.get("method") != "logsNotification":
            return
        result = (msg.get("params") or {}).get("result") or {}
        self.stats.notifications += 1
        rec = self._journal.write(KIND_NOTIFICATION, result, self._clock.now())
        sig = (result.get("value") or {}).get("signature")
        if sig:
            self.last_signature = sig
        async for ev in self._decode_and_fetch(rec):
            yield ev

    async def _decode_and_fetch(self, rec: JournalRecord) -> AsyncIterator[TokenEvent]:
        res = self.decoder.decode(rec)
        for ev in res.events:
            self.stats.creates += 1
            yield ev
        for sig in res.fetch:
            tx_rec = await self._fetch_tx(sig)
            if tx_rec is not None:
                for ev in self.decoder.decode(tx_rec).events:
                    self.stats.creates += 1
                    yield ev

    async def _fetch_tx(self, signature: str) -> JournalRecord | None:
        if self._rpc is None:
            return None
        try:
            tx = await self._rpc.get_transaction(signature, commitment="confirmed")
        except BudgetExceeded:
            self.stats.backfill_gaps += 1
            self._status("fetch_skipped_budget", signature=signature)
            return None
        except Exception as e:
            log.warning("查询交易失败：%s", safe_str(e))
            return None
        if tx is None:
            return None
        return self._journal.write(
            KIND_BACKFILL_TX, {"signature": signature, "tx": tx}, self._clock.now()
        )

    # ---- 补漏 ----

    async def _backfill(self) -> AsyncIterator[TokenEvent]:
        """补抓 last_signature 之后、重连之前的建币交易（从旧到新处理）。"""
        if self._rpc is None:
            return
        until = self.last_signature
        sigs: list[Mapping[str, Any]] = []
        before: str | None = None
        complete = False
        try:
            while len(sigs) < self.params.backfill_max:
                limit = min(1000, self.params.backfill_max - len(sigs))
                page = await self._rpc.get_signatures_for_address(
                    self.pump.mint_authority, limit=limit, before=before, until=until
                )
                sigs.extend(page)
                if len(page) < limit:
                    complete = True
                    break
                before = page[-1]["signature"]
        except BudgetExceeded:
            self._status("backfill_skipped_budget")
        except Exception as e:
            log.warning("补漏查询签名失败：%s", safe_str(e))
        if not complete:
            self.stats.backfill_gaps += 1
            self._status("backfill_incomplete", fetched_signatures=len(sigs))
        todo = [
            s
            for s in reversed(sigs)
            if s.get("err") is None and s["signature"] not in self.decoder.seen
        ]
        if sigs:
            self.last_signature = sigs[0]["signature"]  # 最新的
        for s in todo:
            rec = await self._fetch_tx(s["signature"])
            if rec is None:
                continue
            for ev in self.decoder.decode(rec).events:
                self.stats.backfilled += 1
                self.stats.creates += 1
                yield ev

    # ---- 额度 ----

    def _count_bytes(self, raw: str | bytes) -> None:
        n = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
        self.stats.wss_bytes += n
        if self._budget is not None:
            self._budget.spend("wss", n * self.params.wss_credits_per_byte, nbytes=n, calls=1)

    def _budget_exhausted(self) -> bool:
        return self._budget is not None and self._budget.level("wss") == BudgetLevel.EXHAUSTED

    async def _wait_if_budget_exhausted(self) -> bool:
        """额度用完时等待（每隔一段时间检查是否到了新的一天）。返回是否等待过。"""
        if not self._budget_exhausted():
            return False
        self.stats.budget_pauses += 1
        log.warning("今日 WSS 额度已用完，暂停订阅，等待额度重置")
        while self._budget_exhausted() and not self._closed:
            await self._clock.sleep(self.params.budget_check_interval_s)
        return True

    # ---- 记录 ----

    async def _backoff(self, kind: str, attempt: int, err: BaseException) -> None:
        p = self.params
        delay = min(p.reconnect_max_s, p.reconnect_base_s * 2 ** (attempt - 1))
        delay *= 1.0 + 0.2 * self._rng.random()
        detail = f"{type(err).__name__}: {safe_str(err)}"
        log.warning("rpc_logs %s（第 %d 次），%.1f 秒后重连。%s", kind, attempt, delay, detail)
        self._status(kind, attempt=attempt, wait_s=round(delay, 3), detail=detail)
        if self._on_event is not None:
            self._on_event(
                RateLimitEvent(
                    SOURCE_NAME, self._clock.now(), kind, attempt, round(delay, 6), detail
                )
            )
        await self._clock.sleep(delay)

    def _status(self, status: str, **extra: Any) -> None:
        self._journal.write(KIND_STATUS, {"status": status, **extra}, self._clock.now())


async def _safe_close(conn: WsConnection) -> None:
    try:
        await conn.close()
    except Exception:
        log.debug("关闭连接时出错（忽略）", exc_info=True)
