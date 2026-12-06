"""命令行入口：`memebot <子命令>`。

memebot run --config config.yaml           # 实时：发现 → 筛选 → 模拟交易（阶段 3）
memebot replay data/journal/xxx.jsonl      # 用历史事件重放（阶段 3）
memebot report [--csv out.csv]             # 输出报告（阶段 4）
memebot check-config config.yaml           # 校验配置
memebot stop                               # 创建急停文件 data/STOP
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from memebot import __version__
from memebot.app.config import ConfigError, check_config, load_config
from memebot.core.logging import install_excepthook, safe_str, setup_logging

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_IMPLEMENTED = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memebot",
        description="Solana 新币监控 + 筛选 + 模拟交易（仅 paper 模式，不含任何实盘功能）",
    )
    parser.add_argument("--version", action="version", version=f"memebot {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<命令>")

    p = sub.add_parser("run", help="实时运行：发现 → 筛选 → 模拟交易")
    p.add_argument("--config", default="config.yaml", help="配置文件路径（默认 config.yaml）")

    p = sub.add_parser("replay", help="用历史事件日志重放")
    p.add_argument("journal", help="事件日志文件（JSONL）")
    p.add_argument("--config", default="config.yaml", help="配置文件路径")

    p = sub.add_parser("report", help="输出分析报告")
    p.add_argument("--config", default="config.yaml", help="配置文件路径")
    p.add_argument("--csv", help="同时导出 CSV 到这个文件")

    p = sub.add_parser("check-config", help="校验配置文件")
    p.add_argument("config", nargs="?", default="config.yaml", help="配置文件路径")
    p.add_argument("--env-file", default=".env", help="密钥文件路径（默认 .env）")

    p = sub.add_parser("stop", help="急停：创建 STOP 文件，系统立即停止开新仓")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--data-dir", help="数据目录（默认 data）")
    group.add_argument("--config", help="从配置文件读取数据目录")
    return parser


def cmd_check_config(args: argparse.Namespace) -> int:
    report = check_config(args.config, env_file=Path(args.env_file))
    print(f"配置文件：{args.config}")
    if report.config is not None:
        print(f"运行模式：{report.config.mode}")
        print(f"数据目录：{report.config.data_dir}")
    if report.secrets is not None:
        for name, state in report.secrets.describe().items():
            print(f"{name}：{state}")
    for w in report.warnings:
        print(f"[警告] {w}")
    for e in report.errors:
        print(f"[错误] {e}")
    print("结论：通过" if report.ok else f"结论：未通过（{len(report.errors)} 个错误）")
    return EXIT_OK if report.ok else EXIT_ERROR


def cmd_stop(args: argparse.Namespace) -> int:
    if args.config:
        try:
            data_dir = load_config(args.config).data_dir
        except ConfigError as e:
            print(safe_str(e), file=sys.stderr)
            return EXIT_ERROR
    else:
        data_dir = Path(args.data_dir or "data")
    stop_file = data_dir / "STOP"
    if stop_file.exists():
        print(f"急停文件已存在：{stop_file}（系统不会开新仓）")
        return EXIT_OK
    data_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(tz=UTC).isoformat(timespec="seconds")
    stop_file.write_text(f"created_at={now}\n", encoding="utf-8")
    print(f"已创建急停文件：{stop_file}")
    print("系统将立即停止开新仓（已有持仓的退出规则照常执行）。删除该文件即可恢复。")
    return EXIT_OK


def cmd_not_implemented(phase: int, what: str) -> int:
    print(f"`{what}` 将在阶段 {phase} 实现，当前还不能使用。", file=sys.stderr)
    return EXIT_NOT_IMPLEMENTED


def main(argv: Sequence[str] | None = None) -> int:
    install_excepthook()  # 崩溃时打印的报错也脱敏
    setup_logging("INFO")
    args = build_parser().parse_args(argv)
    if args.command == "check-config":
        return cmd_check_config(args)
    if args.command == "stop":
        return cmd_stop(args)
    if args.command in ("run", "replay"):
        return cmd_not_implemented(3, f"memebot {args.command}")
    if args.command == "report":
        return cmd_not_implemented(4, "memebot report")
    return EXIT_ERROR  # argparse 已保证不会走到这里


if __name__ == "__main__":
    sys.exit(main())
