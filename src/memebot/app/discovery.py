"""阶段 1 的运行器：只做"发现新币 + 记录"，不筛选、不模拟交易（这些在阶段 2、3 加入）。

实时（memebot run）：
    来源（rpc_logs / dexscreener_poll）→ 事件日志（先写）→ 解码 → 数据库 tokens 表
    同时统计：WebSocket 字节数与额度、HTTP 请求与额度、限流事件、各来源发现数量。
    用于在你自己的机器上核对"只订阅建币"的真实推送量和额度消耗
    （与 docs/VERIFICATION.md 的估算对比）。

重放（memebot replay）：
    读事件日志 → 同一套解码器 → 数据库（默认放内存，不影响实时数据）。输出应与实时完全一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from memebot.app.config import AppConfig, ConfigError, Secrets
from memebot.chain.pump import PumpConfig
from memebot.core import registry
from memebot.core.budget import BudgetLevel, DailyBudget
from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.types import TokenEvent
from memebot.providers.solana_rpc import SolanaRpcClient, SolanaRpcProvider
from memebot.sources.base import RecordDecoder, Source, merge_streams
from memebot.sources.dexscreener_poll import DexProfilesDecoder, DexScreenerPollSource
from memebot.sources.replay import ReplaySource
from memebot.sources.rpc_logs import Connector, PumpLogsDecoder, websockets_connector
from memebot.storage.journal import Journal
from memebot.storage.sqlite import SqliteRepository

log = get_logger(__name__)

LIVE_SOURCES = ("rpc_logs", "dexscreener_poll")


@dataclass
class DiscoveryStats:
    events: int = 0
    new_tokens: int = 0
    already_known: int = 0  # 别的来源（或之前的运行）已经发现过
    by_source: Counter[str] = field(default_factory=Counter)
    first_by_source: Counter[str] = field(default_factory=Counter)
    first_ts: float | None = None
    last_ts: float | None = None


@dataclass
class Wiring:
    """一次运行用到的全部对象，便于统一关闭和输出统计。"""

    sources: list[Source]
    limiters: dict[str, RateLimiter] = field(default_factory=dict)
    closers: list[Callable[[], Any]] = field(default_factory=list)


def _pump(cfg: AppConfig) -> PumpConfig:
    if cfg.chain.pump is None:
        raise ConfigError(["缺少 chain.pump 配置（程序地址等），请参考 config.example.yaml"])
    return cfg.chain.pump


def _enabled_sources(cfg: AppConfig) -> list[tuple[str, dict[str, Any]]]:
    out = [(s.plugin, dict(s.params)) for s in cfg.sources if s.enabled]
    unknown = [name for name, _ in out if name not in LIVE_SOURCES]
    if unknown:
        raise ConfigError(
            [f"sources 里的 {n} 不能用于实时运行（可选：{LIVE_SOURCES}）" for n in unknown]
        )
    if not out:
        raise ConfigError(["sources 为空：至少启用一个来源（推荐 rpc_logs）"])
    return out


def _limiter(cfg: AppConfig, provider: str, clock: Clock, repo: SqliteRepository) -> RateLimiter:
    spec = cfg.providers.get(provider)
    settings = spec.rate_limit if spec is not None else RateLimitSettings()
    return RateLimiter(provider, settings, clock, on_event=repo.save_rate_limit_event)


def _provider_params(cfg: AppConfig, provider: str) -> dict[str, Any]:
    spec = cfg.providers.get(provider)
    if spec is not None and spec.plugin != provider:
        raise ConfigError([f"providers.{provider}.plugin 应为 {provider}"])
    return dict(spec.params) if spec is not None else {}


def preflight(cfg: AppConfig, secrets: Secrets) -> None:
    """运行前检查：来源配置、链上地址、所需密钥。不做任何网络或磁盘操作。"""
    _pump(cfg)
    names = [name for name, _ in _enabled_sources(cfg)]
    if "rpc_logs" in names and (secrets.qn_wss_url is None or secrets.qn_http_url is None):
        raise ConfigError(["rpc_logs 需要环境变量 QN_WSS_URL 和 QN_HTTP_URL（放在 .env）"])


def build_live(
    cfg: AppConfig,
    secrets: Secrets,
    *,
    clock: Clock,
    journal: Journal,
    repo: SqliteRepository,
    budget: DailyBudget,
    connector: Connector | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
    dex_transport: httpx.AsyncBaseTransport | None = None,
) -> Wiring:
    """按配置组装实时来源。connector / transport 只在测试时注入假的。"""
    registry.discover("memebot.sources")
    registry.discover("memebot.providers")
    pump = _pump(cfg)
    wiring = Wiring(sources=[])
    for name, params in _enabled_sources(cfg):
        if name == "rpc_logs":
            if secrets.qn_wss_url is None or secrets.qn_http_url is None:
                raise ConfigError(["rpc_logs 需要环境变量 QN_WSS_URL 和 QN_HTTP_URL（放在 .env）"])
            rpc_params = SolanaRpcProvider.Params(**_provider_params(cfg, "solana_rpc"))
            limiter = wiring.limiters.setdefault(
                "solana_rpc", _limiter(cfg, "solana_rpc", clock, repo)
            )
            rpc = SolanaRpcClient(
                secrets.qn_http_url.get_secret_value(),
                limiter,
                budget=budget,
                credits_per_call=rpc_params.credits_per_call,
                method_credits=rpc_params.method_credits,
                transport=rpc_transport,
            )
            wiring.closers.append(rpc.aclose)
            wiring.sources.append(
                registry.create(
                    "source",
                    "rpc_logs",
                    params,
                    pump=pump,
                    connector=connector
                    or websockets_connector(secrets.qn_wss_url.get_secret_value()),
                    clock=clock,
                    journal=journal,
                    rpc=rpc,
                    budget=budget,
                    on_event=repo.save_rate_limit_event,
                )
            )
        elif name == "dexscreener_poll":
            limiter = wiring.limiters.setdefault(
                "dexscreener", _limiter(cfg, "dexscreener", clock, repo)
            )
            provider = registry.create(
                "provider",
                "dexscreener",
                _provider_params(cfg, "dexscreener"),
                limiter=limiter,
                clock=clock,
                transport=dex_transport,
            )
            wiring.closers.append(provider.aclose)
            wiring.sources.append(
                registry.create(
                    "source",
                    "dexscreener_poll",
                    params,
                    provider=provider,
                    clock=clock,
                    journal=journal,
                )
            )
    return wiring


def replay_decoders(cfg: AppConfig) -> list[RecordDecoder]:
    """重放用的解码器：与实时来源的配置保持一致（例如地址后缀过滤）。"""
    decoders: list[RecordDecoder] = []
    for name, params in _enabled_sources(cfg):
        if name == "rpc_logs":
            decoders.append(PumpLogsDecoder(_pump(cfg)))
        elif name == "dexscreener_poll":
            p = DexScreenerPollSource.Params(**params)
            decoders.append(
                DexProfilesDecoder(chain_id=p.chain_id, address_suffix=p.address_suffix)
            )
    return decoders


async def consume(
    events: AsyncIterator[TokenEvent],
    repo: SqliteRepository,
    stats: DiscoveryStats,
    *,
    max_events: int | None = None,
) -> None:
    """把发现的币写进数据库（每个币只记第一个发现它的来源）。"""
    async for ev in events:
        stats.events += 1
        stats.by_source[ev.source] += 1
        stats.first_ts = ev.detected_ts if stats.first_ts is None else stats.first_ts
        stats.last_ts = ev.detected_ts
        if repo.save_token(ev):
            stats.new_tokens += 1
            stats.first_by_source[ev.source] += 1
        else:
            stats.already_known += 1
        if max_events is not None and stats.events >= max_events:
            return


def _save_budget(repo: SqliteRepository, budget: DailyBudget, ts: float) -> None:
    day = budget.day
    for category, usage in budget.snapshot().items():
        repo.save_budget_usage(day, category, usage, ts)


async def run_live(
    cfg: AppConfig,
    secrets: Secrets,
    *,
    clock: Clock,
    duration_s: float | None = None,
    max_events: int | None = None,
    status_interval_s: float = 60.0,
    connector: Connector | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
    dex_transport: httpx.AsyncBaseTransport | None = None,
    install_signal_handlers: bool = False,
) -> tuple[DiscoveryStats, Wiring, DailyBudget]:
    """实时发现。到达时长 / 条数上限、或收到 Ctrl+C / SIGTERM 时正常收尾。"""
    preflight(cfg, secrets)  # 配置有问题时，在创建任何文件之前就报错
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    repo = SqliteRepository.open(cfg.storage_params()["path"])
    budget = DailyBudget(cfg.budget, clock)
    for category, usage in repo.load_budget_usage(budget.day).items():
        budget.load(budget.day, category, usage)  # 同一天重启：接着之前的用量算
    journal = Journal(cfg.data_dir / "journal")
    try:
        wiring = build_live(
            cfg,
            secrets,
            clock=clock,
            journal=journal,
            repo=repo,
            budget=budget,
            connector=connector,
            rpc_transport=rpc_transport,
            dex_transport=dex_transport,
        )
    except BaseException:
        journal.close()
        repo.close()
        raise
    started = clock.now()
    run_id = "live-" + datetime.fromtimestamp(started, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    repo.begin_run(
        run_id,
        kind="live-discovery",
        started_ts=started,
        commitment=_commitment(cfg),
        config=cfg.model_dump(mode="json"),
        notes="阶段 1：只发现与记录，不筛选、不模拟交易",
    )
    stats = DiscoveryStats()
    stop = asyncio.Event()
    if install_signal_handlers:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop.set)

    async def reporter() -> None:
        while True:
            await clock.sleep(status_interval_s)
            _save_budget(repo, budget, clock.now())
            log.info("%s", status_line(stats, budget))

    async def main() -> None:
        await consume(merge_streams(wiring.sources), repo, stats, max_events=max_events)

    tasks = [asyncio.create_task(main()), asyncio.create_task(reporter())]
    waiters = [tasks[0], asyncio.create_task(stop.wait())]
    if duration_s is not None:
        waiters.append(asyncio.create_task(clock.sleep(duration_s)))
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in [*tasks, *waiters]:
            t.cancel()
        for t in [*tasks, *waiters]:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for s in wiring.sources:
            with contextlib.suppress(Exception):
                await s.aclose()
        for close in wiring.closers:
            with contextlib.suppress(Exception):
                await close()
        _save_budget(repo, budget, clock.now())
        repo.finish_run(clock.now())
        journal.close()
        repo.close()
    return stats, wiring, budget


async def run_replay(
    cfg: AppConfig,
    journal_path: str | Path,
    *,
    clock: Any,
    db_path: str = ":memory:",
    since: float | None = None,
    until: float | None = None,
) -> DiscoveryStats:
    """从事件日志重放发现过程。clock 需要能 set_time（FakeClock）。"""
    repo = SqliteRepository.open(db_path)
    repo.begin_run(
        "replay-" + datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ"),
        kind="replay-discovery",
        started_ts=clock.now(),
        config=cfg.model_dump(mode="json"),
    )
    source = ReplaySource(
        ReplaySource.Params(journal_dir=str(journal_path), since=since, until=until),
        decoders=replay_decoders(cfg),
        clock=clock,
    )
    stats = DiscoveryStats()
    try:
        await consume(source.stream(), repo, stats)
    finally:
        repo.finish_run(clock.now())
        repo.close()
    return stats


def _commitment(cfg: AppConfig) -> str | None:
    for s in cfg.sources:
        if s.enabled and s.plugin == "rpc_logs":
            return str(s.params.get("commitment", "confirmed"))
    return None


_LEVEL_TEXT = {
    BudgetLevel.OK: "正常",
    BudgetLevel.DEGRADED: "已降级",
    BudgetLevel.EXHAUSTED: "已用完",
}


def status_line(stats: DiscoveryStats, budget: DailyBudget) -> str:
    usage = budget.snapshot()
    parts = [f"已发现 {stats.new_tokens} 个新币（事件 {stats.events}）"]
    for category, u in usage.items():
        parts.append(
            f"{category} 额度 {u.credits:,.0f}/{budget.limit(category):,.0f}"
            f"（{_LEVEL_TEXT[budget.level(category)]}，{u.calls} 次，{u.bytes:,} 字节）"
        )
    return "；".join(parts)


def format_summary(
    stats: DiscoveryStats,
    *,
    title: str,
    budget: DailyBudget | None = None,
    sources: Sequence[Source] = (),
    limiters: dict[str, RateLimiter] | None = None,
) -> str:
    lines = [f"== {title} ==", f"事件数：{stats.events}，新币：{stats.new_tokens}"]
    if stats.first_ts is not None and stats.last_ts is not None:
        span = stats.last_ts - stats.first_ts
        lines.append(f"时间跨度：{span:,.0f} 秒")
        if span > 0:
            lines.append(f"平均每秒新币：{stats.new_tokens / span:.3f}")
    for src, n in sorted(stats.by_source.items()):
        lines.append(f"  来源 {src}：事件 {n}，最先发现 {stats.first_by_source[src]}")
    if stats.already_known:
        lines.append(f"  已知的币（跨来源重复或之前运行已记录）：{stats.already_known}")
    for s in sources:
        st = getattr(s, "stats", None)
        if st is not None:
            lines.append(f"  {s.name} 统计：{st}")
    for name, lim in (limiters or {}).items():
        lines.append(f"  限流器 {name}：{lim.stats}")
    if budget is not None:
        lines.append("  " + status_line(stats, budget))
    return "\n".join(lines)
