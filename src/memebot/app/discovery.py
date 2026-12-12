"""运行器：发现新币 → 记录 →（配置了检查时）筛选 → 模拟交易（app/trading.py）。

实时（memebot run）：
    来源（rpc_logs / dexscreener_poll）→ 事件日志（先写）→ 解码 → 数据库 tokens 表
    → 筛选流水线（checks/pipeline.py）：检查结果、筛选决策写进数据库，用到的外部数据写进事件日志。
    同时统计：WebSocket 字节数与额度、HTTP 请求与额度、限流事件、各来源发现数量、筛选漏斗。

重放（memebot replay）：
    读事件日志 → 同一套解码器 → 数据库（默认放内存，不影响实时数据）→ 同一套检查，
    外部数据从事件日志取回（checks/calls.py）。输出应与实时完全一致。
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
from pydantic import ValidationError

from memebot.app.config import AppConfig, ConfigError, Secrets
from memebot.app.trading import TradingEngine
from memebot.chain.idl import Idl
from memebot.chain.pump import PumpConfig
from memebot.checks.base import ChainFetcher, CheckServices, MarketFetcher
from memebot.checks.calls import CallLog, LiveCallLog, ReplayCallLog
from memebot.checks.pipeline import FilterPipeline, build_checks
from memebot.core import registry
from memebot.core.budget import BudgetLevel, DailyBudget
from memebot.core.clock import Clock
from memebot.core.logging import get_logger
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.core.registry import RegistryError
from memebot.core.types import TokenEvent
from memebot.execution.paper import PaperBroker
from memebot.providers.solana_rpc import SolanaRpcClient, SolanaRpcProvider
from memebot.risk.manager import RiskManager
from memebot.sources.base import RecordDecoder, Source, merge_streams
from memebot.sources.dexscreener_poll import DexProfilesDecoder, DexScreenerPollSource
from memebot.sources.replay import ReplaySource
from memebot.sources.rpc_logs import Connector, PumpLogsDecoder, websockets_connector
from memebot.storage.journal import Journal
from memebot.storage.sqlite import SqliteRepository
from memebot.tracking.outcomes import OutcomeTracker
from memebot.tracking.prices import PriceService, fallback_schedule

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
    pipeline: FilterPipeline | None = None
    fetchers: list[MarketFetcher | ChainFetcher] = field(default_factory=list)  # 先于 closers 关闭
    rpc: SolanaRpcClient | None = None
    dex: Any = None
    trading: TradingEngine | None = None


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


def _enabled_checks(cfg: AppConfig) -> list[tuple[str, dict[str, Any]]]:
    return [(c.plugin, dict(c.params)) for c in cfg.checks if c.enabled]


def _check_uses(cfg: AppConfig) -> set[str]:
    """启用的检查一共用到哪些外部数据（dex / rpc / jupiter / db）。顺便校验插件名和参数。"""
    registry.discover("memebot.checks")
    uses: set[str] = set()
    problems: list[str] = []
    for i, (name, params) in enumerate(_enabled_checks(cfg)):
        try:
            cls = registry.get("check", name)
            registry.validate_params("check", name, params)
        except RegistryError as e:
            problems.append(f"checks[{i}]：{e}")
            continue
        except ValidationError as e:
            problems.append(f"checks[{i}]（{name}）参数有误：{e.error_count()} 处")
            continue
        uses |= set(getattr(cls, "uses", ()))
    if problems:
        raise ConfigError(problems)
    return uses


def preflight(cfg: AppConfig, secrets: Secrets) -> None:
    """运行前检查：来源配置、检查配置、链上地址、所需密钥。不做任何网络或磁盘操作。"""
    _pump(cfg)
    names = [name for name, _ in _enabled_sources(cfg)]
    if "rpc_logs" in names and (secrets.qn_wss_url is None or secrets.qn_http_url is None):
        raise ConfigError(["rpc_logs 需要环境变量 QN_WSS_URL 和 QN_HTTP_URL（放在 .env）"])
    if "rpc" in _check_uses(cfg) and secrets.qn_http_url is None:
        raise ConfigError(["链上检查（阶段 C）需要环境变量 QN_HTTP_URL（放在 .env）"])


def _pipeline(cfg: AppConfig, services: CheckServices, repo: SqliteRepository) -> FilterPipeline:
    pump = _pump(cfg)
    checks = build_checks(_enabled_checks(cfg), pump=pump, idl=Idl.from_package(pump.idl_file))
    return FilterPipeline(checks, services, repo=repo)


def trading_enabled(cfg: AppConfig) -> bool:
    return cfg.trading.enabled and bool(_enabled_checks(cfg))


def build_trading(
    cfg: AppConfig,
    *,
    calls: CallLog,
    clock: Clock,
    repo: SqliteRepository,
    curve: SolanaRpcProvider | None = None,
    market: MarketFetcher | None = None,
) -> TradingEngine:
    """组装模拟交易：策略（含退出规则）、风控、模拟券商、读价服务、持仓监控、结果跟踪。

    实时：curve / market 是真的读取器；重放：都为 None，读价全部从事件日志取回。
    """
    for pkg in ("memebot.strategy", "memebot.risk", "memebot.execution"):
        registry.discover(pkg)
    t = cfg.trading
    exits = [registry.create("exit", e.plugin, e.params) for e in cfg.exits if e.enabled]
    strategy = registry.create("strategy", t.strategy.plugin, t.strategy.params, exits=exits)
    rules = [registry.create("risk_rule", r.plugin, r.params) for r in cfg.risk_rules if r.enabled]
    fill_model = registry.create("fill_model", t.fill_model.plugin, t.fill_model.params)
    prices = PriceService(
        calls,
        clock,
        curve=curve,
        market=market,
        on_snapshot=repo.save_snapshot,
        fallback_fees=fallback_schedule(
            t.paper.fallback_protocol_fee_bps, t.paper.fallback_creator_fee_bps
        ),
    )
    broker = PaperBroker(
        t.paper,
        prices,
        fill_model,
        clock,
        accounts={t.account: t.paper.exec_latency_s},
        on_fill=repo.save_fill,
        on_position=repo.upsert_position,
    )
    risk = RiskManager(
        rules, estimate_buy_cost=broker.estimated_buy_cost, on_decision=repo.save_decision
    )
    outcomes = (
        OutcomeTracker(
            prices,
            clock,
            t.outcomes,
            paper=t.paper,
            fill_model=fill_model,
            on_outcome=repo.save_outcome,
        )
        if t.outcomes.enabled
        else None
    )
    return TradingEngine(
        account=t.account,
        strategy=strategy,
        risk=risk,
        broker=broker,
        prices=prices,
        monitor_settings=t.monitor,
        outcomes=outcomes,
        calls=calls,
        clock=clock,
        repo=repo,
        stop_file=cfg.stop_file,
    )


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
    jupiter_transport: httpx.AsyncBaseTransport | None = None,
) -> Wiring:
    """按配置组装实时来源和筛选流水线。connector / transport 只在测试时注入假的。"""
    registry.discover("memebot.sources")
    registry.discover("memebot.providers")
    pump = _pump(cfg)
    wiring = Wiring(sources=[])

    def rpc_client() -> SolanaRpcClient:
        """来源（补漏）和链上检查共用同一个 RPC 客户端和限流器。"""
        if wiring.rpc is None:
            if secrets.qn_http_url is None:
                raise ConfigError(["需要环境变量 QN_HTTP_URL（放在 .env）"])
            rpc_params = SolanaRpcProvider.Params(**_provider_params(cfg, "solana_rpc"))
            limiter = wiring.limiters.setdefault(
                "solana_rpc", _limiter(cfg, "solana_rpc", clock, repo)
            )
            wiring.rpc = SolanaRpcClient(
                secrets.qn_http_url.get_secret_value(),
                limiter,
                budget=budget,
                credits_per_call=rpc_params.credits_per_call,
                method_credits=rpc_params.method_credits,
                transport=rpc_transport,
            )
            wiring.closers.append(wiring.rpc.aclose)
        return wiring.rpc

    def dex_provider() -> Any:
        if wiring.dex is None:
            limiter = wiring.limiters.setdefault(
                "dexscreener", _limiter(cfg, "dexscreener", clock, repo)
            )
            wiring.dex = registry.create(
                "provider",
                "dexscreener",
                _provider_params(cfg, "dexscreener"),
                limiter=limiter,
                clock=clock,
                transport=dex_transport,
            )
            wiring.closers.append(wiring.dex.aclose)
        return wiring.dex

    for name, params in _enabled_sources(cfg):
        if name == "rpc_logs":
            if secrets.qn_wss_url is None or secrets.qn_http_url is None:
                raise ConfigError(["rpc_logs 需要环境变量 QN_WSS_URL 和 QN_HTTP_URL（放在 .env）"])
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
                    rpc=rpc_client(),
                    budget=budget,
                    on_event=repo.save_rate_limit_event,
                )
            )
        elif name == "dexscreener_poll":
            wiring.sources.append(
                registry.create(
                    "source",
                    "dexscreener_poll",
                    params,
                    provider=dex_provider(),
                    clock=clock,
                    journal=journal,
                )
            )

    if _enabled_checks(cfg):
        uses = _check_uses(cfg)
        settings = cfg.filter
        market = MarketFetcher(
            dex_provider() if "dex" in uses else None, clock, window_s=settings.batch_window_s
        )
        chain = ChainFetcher(
            rpc_client() if "rpc" in uses else None, clock, window_s=settings.batch_window_s
        )
        wiring.fetchers += [market, chain]
        providers: dict[str, Any] = {}
        if "jupiter" in uses:
            limiter = wiring.limiters.setdefault("jupiter", _limiter(cfg, "jupiter", clock, repo))
            jup = registry.create(
                "provider",
                "jupiter",
                _provider_params(cfg, "jupiter"),
                limiter=limiter,
                clock=clock,
                transport=jupiter_transport,
            )
            wiring.closers.append(jup.aclose)
            providers["jupiter"] = jup
        services = CheckServices(
            calls=LiveCallLog(clock, journal),
            clock=clock,
            settings=settings,
            pump=pump,
            market=market,
            chain=chain,
            repo=repo,
            budget=budget,
            on_snapshot=repo.save_snapshot,
            providers=providers,
        )
        wiring.pipeline = _pipeline(cfg, services, repo)
        if trading_enabled(cfg):
            curve: SolanaRpcProvider | None = None
            if secrets.qn_http_url is not None:
                # 价格跟踪用单独的客户端：与筛选共用限流器，但额度记在 http_track（各自记账）
                rpc_params = SolanaRpcProvider.Params(**_provider_params(cfg, "solana_rpc"))
                track_rpc = SolanaRpcClient(
                    secrets.qn_http_url.get_secret_value(),
                    wiring.limiters.setdefault(
                        "solana_rpc", _limiter(cfg, "solana_rpc", clock, repo)
                    ),
                    budget=budget,
                    budget_category="http_track",
                    credits_per_call=rpc_params.credits_per_call,
                    method_credits=rpc_params.method_credits,
                    transport=rpc_transport,
                )
                wiring.closers.append(track_rpc.aclose)
                curve = SolanaRpcProvider(rpc_params, rpc=track_rpc, pump=pump, clock=clock)
            else:
                log.warning("没有 QN_HTTP_URL：模拟成交只能用 DexScreener 价格（低精度）")
            track_market = MarketFetcher(dex_provider(), clock, window_s=settings.batch_window_s)
            wiring.fetchers.append(track_market)
            wiring.trading = build_trading(
                cfg,
                calls=services.calls,
                clock=clock,
                repo=repo,
                curve=curve,
                market=track_market,
            )
            wiring.pipeline.on_decision = wiring.trading.on_decision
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
    on_new: Callable[[TokenEvent], Any] | None = None,
) -> None:
    """把发现的币写进数据库（每个币只记第一个发现它的来源）；新币交给 on_new（筛选流水线）。"""
    async for ev in events:
        stats.events += 1
        stats.by_source[ev.source] += 1
        stats.first_ts = ev.detected_ts if stats.first_ts is None else stats.first_ts
        stats.last_ts = ev.detected_ts
        if repo.save_token(ev):
            stats.new_tokens += 1
            stats.first_by_source[ev.source] += 1
            if on_new is not None:
                on_new(ev)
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
    jupiter_transport: httpx.AsyncBaseTransport | None = None,
    install_signal_handlers: bool = False,
) -> tuple[DiscoveryStats, Wiring, DailyBudget]:
    """实时发现 + 筛选。到达时长 / 条数上限、或收到 Ctrl+C / SIGTERM 时正常收尾。"""
    preflight(cfg, secrets)  # 配置有问题时，在创建任何文件之前就报错
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    repo = SqliteRepository.open(cfg.storage_params()["path"])
    budget = DailyBudget(cfg.budget, clock)
    for category, usage in repo.load_budget_usage(budget.day).items():
        if category in cfg.budget.daily_credits:
            budget.load(budget.day, category, usage)  # 同一天重启：接着之前的用量算
    budget.load_prior_total(repo.load_budget_totals())  # 试用期总上限：之前各天的用量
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
            jupiter_transport=jupiter_transport,
        )
    except BaseException:
        journal.close()
        repo.close()
        raise
    started = clock.now()
    run_id = "live-" + datetime.fromtimestamp(started, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    pipeline = wiring.pipeline
    repo.begin_run(
        run_id,
        kind="live",
        started_ts=started,
        commitment=_commitment(cfg),
        config=cfg.model_dump(mode="json"),
        notes=(
            "发现 + 筛选 + 模拟交易（paper）"
            if wiring.trading
            else "发现 + 筛选"
            if pipeline
            else "只发现与记录（没有配置检查）"
        ),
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
            log.info("%s", status_line(stats, budget, pipeline))

    async def main() -> None:
        await consume(
            merge_streams(wiring.sources),
            repo,
            stats,
            max_events=max_events,
            on_new=pipeline.submit if pipeline is not None else None,
        )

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
        if pipeline is not None:
            # 来源已经停了；还没判完的币再给一点时间，超时的取消并记录（不写半截结果）
            with contextlib.suppress(Exception):
                await pipeline.drain(cfg.filter.drain_timeout_s)
        if wiring.trading is not None:
            # 还在进行的成交、监控、结果跟踪全部取消（未完成的不写半截结果）
            with contextlib.suppress(Exception):
                await wiring.trading.aclose()
        for fetcher in wiring.fetchers:
            with contextlib.suppress(Exception):
                await fetcher.aclose()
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
) -> tuple[DiscoveryStats, FilterPipeline | None, TradingEngine | None]:
    """从事件日志重放发现、筛选和模拟交易。clock 用 VirtualClock（在 run_virtual 里运行）。"""
    repo = SqliteRepository.open(db_path)
    repo.begin_run(
        "replay-" + datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ"),
        kind="replay",
        started_ts=clock.now(),
        config=cfg.model_dump(mode="json"),
    )
    pipeline: FilterPipeline | None = None
    trading: TradingEngine | None = None
    if _enabled_checks(cfg):
        _check_uses(cfg)  # 校验检查配置
        calls = ReplayCallLog.from_journal(journal_path, clock, since=since, until=until)
        services = CheckServices(
            calls=calls,
            clock=clock,
            settings=cfg.filter,
            pump=_pump(cfg),
            repo=repo,
            on_snapshot=repo.save_snapshot,
        )
        pipeline = _pipeline(cfg, services, repo)
        if trading_enabled(cfg):
            trading = build_trading(cfg, calls=calls, clock=clock, repo=repo)
            pipeline.on_decision = trading.on_decision
    source = ReplaySource(
        ReplaySource.Params(journal_dir=str(journal_path), since=since, until=until),
        decoders=replay_decoders(cfg),
        clock=clock,
    )
    stats = DiscoveryStats()
    try:
        await consume(
            source.stream(),
            repo,
            stats,
            on_new=pipeline.submit if pipeline is not None else None,
        )
        if pipeline is not None:
            await pipeline.drain(None)
        if trading is not None:
            await trading.drain()  # 事件日志到头后，交易、监控、结果跟踪都会自然停下
    finally:
        if trading is not None:
            await trading.aclose()
        repo.finish_run(clock.now())
        repo.close()
    return stats, pipeline, trading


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


def status_line(
    stats: DiscoveryStats, budget: DailyBudget, pipeline: FilterPipeline | None = None
) -> str:
    usage = budget.snapshot()
    parts = [f"已发现 {stats.new_tokens} 个新币（事件 {stats.events}）"]
    if pipeline is not None:
        f = pipeline.stats
        parts.append(f"已筛选 {f.decided} 个（通过 {f.accepted}，进行中 {pipeline.pending}）")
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
