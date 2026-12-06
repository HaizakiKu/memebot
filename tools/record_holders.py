"""补录持币数据（阶段 2 的 top_holders / creator_share 检查用），只含公开链上数据。

安全约束与 record_fixtures.py 相同：
- 只用 Solana 官方公共 RPC；**不读取任何 QN_* 环境变量**，地址写死在脚本里。
- 所有请求走 memebot 的限流器（每秒 1 个、并发 1）；总共 1 个请求。
- 录制文件只保存 RPC 返回的公开数据，不保存任何端点地址。

用法：
    python tools/record_holders.py --fixtures tests/fixtures/pump --mints 8

录制内容（mint 取自已录制的建币交易，6 个普通币 + 2 个 Mayhem 币）：
getMultipleAccounts 一次：每个币的"创建者 ATA"和"联合曲线 ATA"（真实的 Token-2022 代币账户数据）。

没有录 getTokenLargestAccounts：官方公共 RPC 对这个方法单独限流
（2026-12-06 实测：对 pump 币带退避重试 5 次、20 秒后换一个 mint 再试 1 次，全部返回
429 "Too many requests for a specific RPC call"），
所以它的返回格式按官方文档在测试里构造，持仓计算逻辑用上面的真实代币账户验证。
注意：这些币是在建币后数小时才补录的，持币情况与建币当时不同；测试只用它验证解析和计算逻辑。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from memebot.app.config import load_config
from memebot.chain.idl import Idl
from memebot.chain.pda import associated_token_address
from memebot.chain.pump import create_events, parse_logs
from memebot.core.clock import SystemClock
from memebot.core.logging import get_logger, setup_logging
from memebot.core.ratelimit import RateLimiter, RateLimitSettings
from memebot.providers.solana_rpc import MAX_MULTIPLE_ACCOUNTS, SolanaRpcClient

log = get_logger("record_holders")

PUBLIC_RPC_URL = "https://api.mainnet-beta.solana.com"  # 官方公共 RPC（唯一允许的地址）
ROOT = Path(__file__).resolve().parents[1]
MAX_REQUESTS = 20


def pick_mints(fixtures: Path, n: int) -> list[dict[str, Any]]:
    pump = load_config(ROOT / "config.example.yaml").chain.pump
    assert pump is not None
    idl = Idl.from_package(pump.idl_file)
    normal: list[dict[str, Any]] = []
    mayhem: list[dict[str, Any]] = []
    for item in json.loads((fixtures / "create_transactions.json").read_text("utf-8")):
        meta = item["tx"]["meta"]
        if meta["err"] is not None:
            continue
        for ev in create_events(parse_logs(meta["logMessages"], pump.program_id, idl)):
            f = ev.fields
            info = {
                "mint": f["mint"],
                "creator": f["creator"],
                "bonding_curve": f["bonding_curve"],
                "token_program": f["token_program"],
                "is_mayhem_mode": bool(f.get("is_mayhem_mode")),
                "quote_mint": f.get("quote_mint"),
            }
            if info["quote_mint"] != "11111111111111111111111111111111":
                continue
            (mayhem if info["is_mayhem_mode"] else normal).append(info)
    n_mayhem = min(2, n // 4)
    return normal[: n - n_mayhem] + mayhem[:n_mayhem]


async def record(args: argparse.Namespace) -> dict[str, Any]:
    pump = load_config(ROOT / "config.example.yaml").chain.pump
    assert pump is not None
    limiter = RateLimiter(
        "public_rpc",
        RateLimitSettings(
            rate_per_s=1.0,
            burst=1,
            max_concurrency=1,
            timeout_s=30,
            max_attempts=3,
            backoff_base_s=2.0,
        ),
        SystemClock(),
    )
    rpc = SolanaRpcClient(PUBLIC_RPC_URL, limiter, user_agent="memebot-fixture-recorder")
    mints = pick_mints(Path(args.fixtures), args.mints)
    out: dict[str, Any] = {"mints": {}, "accounts": {}}
    try:
        addresses: list[str] = []
        for m in mints:
            creator_ata = associated_token_address(
                m["creator"],
                m["mint"],
                m["token_program"],
                pump.associated_token_program,
            )
            curve_ata = associated_token_address(
                m["bonding_curve"],
                m["mint"],
                m["token_program"],
                pump.associated_token_program,
            )
            out["mints"][m["mint"]] = {**m, "creator_ata": creator_ata, "curve_ata": curve_ata}
            addresses += [creator_ata, curve_ata]
        unique = list(dict.fromkeys(addresses))
        for i in range(0, len(unique), MAX_MULTIPLE_ACCOUNTS):
            batch = unique[i : i + MAX_MULTIPLE_ACCOUNTS]
            slot, accounts = await rpc.get_multiple_accounts(batch)
            out["accounts_slot"] = slot
            for addr, acc in zip(batch, accounts, strict=True):
                out["accounts"][addr] = (
                    None
                    if acc is None
                    else {"owner": acc.owner, "lamports": acc.lamports, "data_hex": acc.data.hex()}
                )
        if limiter.stats.requests > MAX_REQUESTS:
            raise SystemExit("请求量超出预期，已停止")
    finally:
        await rpc.aclose()
    out["recorded_at_utc"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    out["rpc"] = "Solana 官方公共 RPC（mainnet-beta）"
    out["requests"] = limiter.stats.requests
    out["rate_limited"] = limiter.stats.rate_limited
    out["note"] = "仅含公开链上数据；建币后约数小时补录，持币情况与建币当时不同"
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixtures", default="tests/fixtures/pump")
    parser.add_argument("--mints", type=int, default=8)
    args = parser.parse_args(argv)
    setup_logging("INFO")
    data = asyncio.run(record(args))
    path = Path(args.fixtures) / "holders.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", "utf-8")
    print(
        f"已写入 {path}：{len(data['mints'])} 个币，{len(data['accounts'])} 个账户，"
        f"{data['requests']} 次请求（其中 {data['rate_limited']} 次被限流）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
