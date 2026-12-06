"""从 pump 官方 IDL 中提取本项目用到的最小子集，并记录出处。

为什么只取子集：官方仓库 pump-fun/pump-public-docs 没有 LICENSE 文件，
不宜把整份 IDL 原样放进本仓库；我们只保留解码所需的结构定义
（事件、账户、它们引用的类型，以及若干指令的名字和鉴别码），并写明出处和校验和，
方便日后对照官方更新。

用法（需要先自行下载官方 IDL 到本地，本脚本不联网）：
    python tools/extract_idl_subset.py --pump path/to/pump.json \
        --pump-fees path/to/pump_fees.json --commit <官方仓库提交号>

输出：src/memebot/chain/idl_data/pump_subset.json、pump_fees_subset.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Any

REPO = "pump-fun/pump-public-docs"
OUT_DIR = Path(__file__).resolve().parents[1] / "src" / "memebot" / "chain" / "idl_data"

# pump 程序：需要解码的事件、账户和需要识别的指令
PUMP_EVENTS = ["CreateEvent", "TradeEvent", "CompleteEvent"]
PUMP_ACCOUNTS = ["BondingCurve", "Global"]
PUMP_INSTRUCTIONS = [
    "create",
    "create_v2",
    "buy",
    "buy_v2",
    "buy_v3",
    "buy_exact_sol_in",
    "buy_exact_quote_in_v2",
    "buy_exact_quote_in_v3",
    "sell",
    "sell_v2",
    "sell_v3",
]
# pump_fees 程序：手续费档位配置账户
FEES_ACCOUNTS = ["FeeConfig"]


def _referenced_types(t: Any, out: set[str]) -> None:
    """递归收集类型描述里引用到的自定义类型名。"""
    if isinstance(t, dict):
        if "defined" in t:
            d = t["defined"]
            out.add(d["name"] if isinstance(d, dict) else d)
        for v in t.values():
            _referenced_types(v, out)
    elif isinstance(t, list):
        for v in t:
            _referenced_types(v, out)


def _closure(types: dict[str, Any], roots: list[str]) -> list[str]:
    """roots 及其传递引用的全部类型名（保持官方 IDL 中的顺序）。"""
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        if name not in types:
            raise SystemExit(f"官方 IDL 中找不到类型 {name}")
        seen.add(name)
        refs: set[str] = set()
        _referenced_types(types[name]["type"], refs)
        stack.extend(refs - seen)
    return [n for n in types if n in seen]


def _strip_docs(obj: Any) -> Any:
    """去掉 docs 字段（只保留结构），减少体积。"""
    if isinstance(obj, dict):
        return {k: _strip_docs(v) for k, v in obj.items() if k != "docs"}
    if isinstance(obj, list):
        return [_strip_docs(v) for v in obj]
    return obj


def extract(
    idl: dict[str, Any],
    *,
    events: list[str],
    accounts: list[str],
    instructions: list[str],
    provenance: dict[str, Any],
) -> dict[str, Any]:
    types = {t["name"]: t for t in idl["types"]}
    ev = [e for e in idl.get("events", []) if e["name"] in events]
    ac = [a for a in idl.get("accounts", []) if a["name"] in accounts]
    missing = (set(events) - {e["name"] for e in ev}) | (set(accounts) - {a["name"] for a in ac})
    if missing:
        raise SystemExit(f"官方 IDL 中缺少：{sorted(missing)}")
    ins_all = {i["name"]: i for i in idl.get("instructions", [])}
    ins = []
    for name in instructions:
        if name not in ins_all:
            raise SystemExit(f"官方 IDL 中缺少指令 {name}")
        i = ins_all[name]
        # 指令只保留名字、鉴别码、账户顺序和参数（用于识别交易里的指令）
        ins.append(
            {
                "name": i["name"],
                "discriminator": i["discriminator"],
                "accounts": [a["name"] for a in i["accounts"]],
                "args": i.get("args", []),
            }
        )
    roots = [*events, *accounts]
    for i in ins:
        refs: set[str] = set()
        _referenced_types(i["args"], refs)
        roots.extend(refs)
    keep = _closure(types, roots)
    return _strip_docs(
        {
            "x-provenance": provenance,
            "address": idl["address"],
            "metadata": idl.get("metadata", {}),
            "instructions": ins,
            "accounts": ac,
            "events": ev,
            "types": [types[n] for n in keep],
        }
    )


def _provenance(path: Path, commit: str, repo_path: str) -> dict[str, Any]:
    raw = path.read_bytes()
    return {
        "source": f"https://github.com/{REPO}/blob/{commit}/{repo_path}",
        "commit": commit,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "extracted_on": dt.date.today().isoformat(),
        "note": "官方 IDL 的子集，由 tools/extract_idl_subset.py 生成，请勿手改",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pump", type=Path, required=True, help="官方 idl/pump.json 的本地副本")
    ap.add_argument("--pump-fees", type=Path, required=True, help="官方 idl/pump_fees.json")
    ap.add_argument("--commit", required=True, help="下载时官方仓库的提交号（40 位）")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args(argv)
    if len(args.commit) != 40:
        raise SystemExit("--commit 必须是完整的 40 位提交号")

    pump = json.loads(args.pump.read_text("utf-8"))
    fees = json.loads(args.pump_fees.read_text("utf-8"))
    outputs = {
        "pump_subset.json": extract(
            pump,
            events=PUMP_EVENTS,
            accounts=PUMP_ACCOUNTS,
            instructions=PUMP_INSTRUCTIONS,
            provenance=_provenance(args.pump, args.commit, "idl/pump.json"),
        ),
        "pump_fees_subset.json": extract(
            fees,
            events=[],
            accounts=FEES_ACCOUNTS,
            instructions=[],
            provenance=_provenance(args.pump_fees, args.commit, "idl/pump_fees.json"),
        ),
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name, data in outputs.items():
        text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        (args.out_dir / name).write_text(text, "utf-8")
        print(f"已写入 {args.out_dir / name}（{len(text)} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
