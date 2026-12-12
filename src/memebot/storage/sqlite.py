"""SQLite 存储实现。

要点：
- 用标准库 sqlite3，数据库就是一个文件（默认 data/memebot.db）。
- WAL 模式：写入先进日志再合并，程序被强制关闭也不会把数据库写坏。
- 每条 save_* 语句本身是原子的；多条语句需要一起成功时用 `with repo.transaction():`。
- 主键由内容决定，重复写入用 `ON CONFLICT DO NOTHING` 忽略，因此是幂等的。
- 版本迁移见 schema.sql 文件开头的说明。

注意：sqlite3 是同步调用。本项目写入量很小，直接在事件循环线程里调用即可；
连接只能在创建它的线程中使用。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

from memebot.core.budget import CategoryUsage
from memebot.core.logging import get_logger, redact_text
from memebot.core.registry import PluginParams, register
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

log = get_logger(__name__)

_MIGRATION_RE = re.compile(r"^-- @migration (\d+)\s*$", re.MULTILINE)


class MigrationError(RuntimeError):
    pass


def to_json(obj: Any) -> str:
    """把字典等转成 JSON 文本：键排序、紧凑格式，保证同样的内容得到同样的文本。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def load_migrations(sql_text: str | None = None) -> dict[int, str]:
    """把 schema.sql 按 "-- @migration N" 切成若干段，返回 {N: SQL}。"""
    if sql_text is None:
        sql_text = resources.files("memebot.storage").joinpath("schema.sql").read_text("utf-8")
    matches = list(_MIGRATION_RE.finditer(sql_text))
    if not matches:
        raise MigrationError("schema.sql 中没有找到任何 '-- @migration N' 段")
    migrations: dict[int, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(sql_text)
        migrations[int(m.group(1))] = sql_text[m.end() : end].strip()
    expected = list(range(1, len(migrations) + 1))
    if sorted(migrations) != expected:
        raise MigrationError(f"迁移编号必须从 1 开始连续：实际为 {sorted(migrations)}")
    return migrations


@register("storage", "sqlite")
class SqliteRepository:
    """`Repository` 接口的 SQLite 实现。"""

    class Params(PluginParams):
        path: str = "data/memebot.db"  # 数据库文件路径；":memory:" 表示只放在内存里（测试用）

    def __init__(self, params: Params, **_deps: Any) -> None:
        self.params = params
        path = params.path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：由我们自己显式控制事务（BEGIN/COMMIT）
        self._conn = sqlite3.connect(path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._tx_depth = 0
        self._run_id: str | None = None

    @classmethod
    def open(cls, path: str | Path, *, migrate: bool = True) -> SqliteRepository:
        """便捷构造：打开（或创建）数据库，并执行迁移。"""
        repo = cls(cls.Params(path=str(path)))
        if migrate:
            repo.migrate()
        return repo

    # ------------------------------------------------------------------
    # 生命周期与迁移
    # ------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self, migrations: dict[int, str] | None = None) -> int:
        migrations = migrations if migrations is not None else load_migrations()
        latest = max(migrations)
        current = self.schema_version()
        if current > latest:
            raise MigrationError(
                f"数据库版本 {current} 比程序支持的最新版本 {latest} 还新，请升级程序后再打开"
            )
        for n in range(current + 1, latest + 1):
            script = f"BEGIN;\n{migrations[n]}\nPRAGMA user_version = {n};\nCOMMIT;"
            try:
                self._conn.executescript(script)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            log.info("数据库迁移到版本 %d", n)
        return self.schema_version()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """事务。可以嵌套：只有最外层负责提交或回滚。"""
        if self._tx_depth == 0:
            self._conn.execute("BEGIN IMMEDIATE")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.execute("ROLLBACK")
            raise
        else:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.execute("COMMIT")

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------

    def begin_run(
        self,
        run_id: str,
        *,
        kind: str,
        started_ts: float,
        commitment: str | None = None,
        config: Mapping[str, Any] | None = None,
        notes: str = "",
    ) -> None:
        self._run_id = run_id
        self._conn.execute(
            "INSERT INTO runs (run_id, kind, started_ts, commitment, config_json, notes) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING",
            # 配置里本不应有密钥，这里再脱敏一次以防万一
            (run_id, kind, started_ts, commitment, redact_text(to_json(config or {})), notes),
        )

    def finish_run(self, finished_ts: float) -> None:
        self._conn.execute(
            "UPDATE runs SET finished_ts = ? WHERE run_id = ?", (finished_ts, self.run_id)
        )

    @property
    def run_id(self) -> str:
        if self._run_id is None:
            raise RuntimeError("还没有开始一次运行：请先调用 begin_run()")
        return self._run_id

    # ------------------------------------------------------------------
    # 写入（全部幂等）
    # ------------------------------------------------------------------

    def save_token(self, event: TokenEvent) -> bool:
        cur = self._conn.execute(
            "INSERT INTO tokens (mint, source, detected_ts, symbol, name, creator, created_ts, "
            "signature, slot, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(mint) DO NOTHING",
            (
                event.mint,
                event.source,
                event.detected_ts,
                event.symbol,
                event.name,
                event.creator,
                event.created_ts,
                event.signature,
                event.slot,
                to_json(event.raw),
            ),
        )
        return cur.rowcount == 1

    def save_snapshot(self, snap: Snapshot) -> None:
        self._conn.execute(
            "INSERT INTO snapshots (mint, ts, source, price_sol, price_usd, liquidity_usd, "
            "volume_usd, volume_window_s, buys, sells, market_cap_usd, quality, extra_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(mint, ts, source) DO NOTHING",
            (
                snap.mint,
                snap.ts,
                snap.source,
                snap.price_sol,
                snap.price_usd,
                snap.liquidity_usd,
                snap.volume_usd,
                snap.volume_window_s,
                snap.buys,
                snap.sells,
                snap.market_cap_usd,
                str(snap.quality),
                to_json(snap.extra),
            ),
        )

    def save_check_result(self, result: CheckResult) -> None:
        self._conn.execute(
            "INSERT INTO check_results (run_id, mint, check_name, ts, stage, status, passed, "
            "reason, data_json, cost, duration_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, mint, check_name, ts) DO NOTHING",
            (
                self.run_id,
                result.mint,
                result.name,
                result.ts,
                int(result.stage),
                str(result.status),
                int(result.passed),
                result.reason,
                to_json(result.data),
                result.cost,
                result.duration_s,
            ),
        )

    def save_decision(self, decision: Decision) -> None:
        self._conn.execute(
            "INSERT INTO decisions (run_id, decision_id, mint, layer, outcome, reason, ts, "
            "account, details_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, decision_id) DO NOTHING",
            (
                self.run_id,
                decision.decision_id,
                decision.mint,
                str(decision.layer),
                str(decision.outcome),
                decision.reason,
                decision.ts,
                decision.account,
                to_json(decision.details),
            ),
        )

    def save_signal(self, intent: OrderIntent) -> None:
        self._conn.execute(
            "INSERT INTO signals (run_id, intent_id, mint, account, side, buy_lamports, "
            "sell_fraction, reason, created_ts, strategy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, intent_id) DO NOTHING",
            (
                self.run_id,
                intent.intent_id,
                intent.mint,
                intent.account,
                str(intent.side),
                intent.buy_lamports,
                intent.sell_fraction,
                intent.reason,
                intent.created_ts,
                intent.strategy,
            ),
        )

    def save_order(self, order: ApprovedOrder) -> None:
        i = order.intent
        self._conn.execute(
            "INSERT INTO orders (run_id, order_id, mint, account, side, buy_lamports, "
            "sell_fraction, approved_ts, decision_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, order_id) DO NOTHING",
            (
                self.run_id,
                order.order_id,
                i.mint,
                i.account,
                str(i.side),
                i.buy_lamports,
                i.sell_fraction,
                order.approved_ts,
                order.decision_id,
            ),
        )

    def save_fill(self, fill: Fill) -> None:
        self._conn.execute(
            "INSERT INTO fills (run_id, order_id, mint, side, account, status, requested_ts, "
            "fill_ts, delay_s, price_sol, sol_lamports, token_amount, trade_fee_lamports, "
            "network_fee_lamports, priority_fee_lamports, slippage_bps, quality, failure_reason, "
            "rent_lamports) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, order_id) DO NOTHING",
            (
                self.run_id,
                fill.order_id,
                fill.mint,
                str(fill.side),
                fill.account,
                str(fill.status),
                fill.requested_ts,
                fill.fill_ts,
                fill.delay_s,
                fill.price_sol,
                fill.sol_lamports,
                fill.token_amount,
                fill.trade_fee_lamports,
                fill.network_fee_lamports,
                fill.priority_fee_lamports,
                fill.slippage_bps,
                str(fill.quality),
                fill.failure_reason,
                fill.rent_lamports,
            ),
        )

    def upsert_position(self, position: Position) -> None:
        p = position
        self._conn.execute(
            "INSERT INTO positions (run_id, position_id, account, mint, status, opened_ts, "
            "token_amount, cost_lamports, proceeds_lamports, entry_price_sol, peak_price_sol, "
            "closed_ts, exit_reason, updated_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, position_id) DO UPDATE SET "
            "status = excluded.status, token_amount = excluded.token_amount, "
            "cost_lamports = excluded.cost_lamports, "
            "proceeds_lamports = excluded.proceeds_lamports, "
            "entry_price_sol = excluded.entry_price_sol, peak_price_sol = excluded.peak_price_sol, "
            "closed_ts = excluded.closed_ts, exit_reason = excluded.exit_reason, "
            "updated_ts = excluded.updated_ts",
            (
                self.run_id,
                p.position_id,
                p.account,
                p.mint,
                str(p.status),
                p.opened_ts,
                p.token_amount,
                p.cost_lamports,
                p.proceeds_lamports,
                p.entry_price_sol,
                p.peak_price_sol,
                p.closed_ts,
                p.exit_reason,
                p.updated_ts,
            ),
        )

    def save_outcome(self, row: dict[str, Any]) -> None:
        """写一条结果跟踪记录（同一个币、同一组、同一个检查点只写一次）。"""
        cols = (
            "mint",
            "grp",
            "label",
            "planned_ts",
            "read_ts",
            "price_sol",
            "liquidity_sol",
            "liquidity_usd",
            "quality",
            "source",
            "migrated",
            "net_return",
            "rugged",
            "note",
        )
        values = [row.get(c) for c in cols]
        values[cols.index("quality")] = row.get("quality") or ""
        values[cols.index("source")] = row.get("source") or ""
        values[cols.index("note")] = row.get("note") or ""
        values[cols.index("migrated")] = int(bool(row.get("migrated")))
        values[cols.index("rugged")] = int(bool(row.get("rugged")))
        self._conn.execute(
            f"INSERT INTO outcomes (run_id, {', '.join(cols)}, details_json) "
            f"VALUES ({', '.join('?' * (len(cols) + 2))}) "
            "ON CONFLICT(run_id, mint, grp, label) DO NOTHING",
            (self.run_id, *values, to_json(row.get("details") or {})),
        )

    def save_rate_limit_event(self, event: RateLimitEvent) -> None:
        self._conn.execute(
            "INSERT INTO rate_limit_events (run_id, event_id, provider, ts, kind, attempt, "
            "wait_s, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, event_id) DO NOTHING",
            (
                self.run_id,
                event.event_id,
                event.provider,
                event.ts,
                event.kind,
                event.attempt,
                event.wait_s,
                redact_text(event.detail),
            ),
        )

    def save_budget_usage(self, day: str, category: str, usage: CategoryUsage, ts: float) -> None:
        self._conn.execute(
            "INSERT INTO budget_usage (day, category, credits, bytes, calls, updated_ts) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(day, category) DO UPDATE SET "
            "credits = excluded.credits, bytes = excluded.bytes, calls = excluded.calls, "
            "updated_ts = excluded.updated_ts",
            (day, category, usage.credits, usage.bytes, usage.calls, ts),
        )

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def load_budget_usage(self, day: str) -> dict[str, CategoryUsage]:
        rows = self._conn.execute(
            "SELECT category, credits, bytes, calls FROM budget_usage WHERE day = ?", (day,)
        ).fetchall()
        return {r["category"]: CategoryUsage(r["credits"], r["bytes"], r["calls"]) for r in rows}

    def load_budget_totals(self) -> dict[str, float]:
        """各天（所有类别合计）的额度用量：{日期: 额度}。用于试用期总上限。"""
        rows = self._conn.execute(
            "SELECT day, SUM(credits) AS c FROM budget_usage GROUP BY day"
        ).fetchall()
        return {r["day"]: float(r["c"]) for r in rows}

    def count_tokens_by_creator(self, creator: str, *, before_ts: float, exclude_mint: str) -> int:
        """某个创建者在 before_ts 之前（不含）被发现过多少个币（用于 creator_history 检查）。"""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM tokens WHERE creator = ? AND detected_ts < ? AND mint != ?",
            (creator, before_ts, exclude_mint),
        ).fetchone()
        return int(row[0])

    def count_rows(self, table: str) -> int:
        """统计某张表的行数（测试和诊断用）。表名只允许来自已知表，防止 SQL 注入。"""
        known = {
            r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if table not in known:
            raise ValueError(f"未知的表 {table!r}")
        return int(self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
