"""录制少量真实链上数据，作为测试用的 fixtures（只含公开数据）。

安全约束（用户在阶段 1 的要求）：
- 只用 Solana 官方公共 RPC 和 DexScreener 公共 API；**不读取任何 QN_* 环境变量**，
  地址白名单写死在本脚本里，传入其他地址会直接拒绝。
- 请求量克制：所有请求都走 memebot 的限流器（默认每秒 1 个、并发 1），总共约 70 个请求。
- 录制文件只保存 RPC/API 返回的公开数据，不保存任何端点地址。

用法：
    python tools/record_fixtures.py --out tests/fixtures/pump --creates 30 --trades 10

录制内容：
1. getSignaturesForAddress(mint_authority, 1000)：估算建币频率（mentions 订阅的推送频率）
2. getSignaturesForAddress(pump 程序, 1000)：估算"订阅全部程序日志"时的推送频率（对比用）
3. getTransaction × 约 30 笔建币（含少量失败的）
4. getSignaturesForAddress(几个新币的联合曲线) + getTransaction × 约 10 笔买卖
5. getMultipleAccounts：Global、FeeConfig、录到的币的联合曲线和 mint 账户
6. DexScreener：最新代币资料、按 mint 批量查询（新旧两种接口各一次）
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from memebot.app.config import load_config
from memebot.chain.idl import Idl
from memebot.chain.pump import PumpConfig, parse_logs
from memebot.core.clock import SystemClock
from memebot.core.logging import get_logger, setup_logging
from memebot.core.ratelimit import (
    RateLimited,
    RateLimiter,
    RateLimitSettings,
    TransientError,
)
from memebot.providers.solana_rpc import SolanaRpcClient

log = get_logger("record_fixtures")

# 只允许这些公共地址（官方公共 RPC：https://solana.com/docs/references/clusters）
PUBLIC_RPC_URL = "https://api.mainnet-beta.solana.com"
DEXSCREENER_BASE = "https://api.dexscreener.com"
ALLOWED_HOSTS = {"api.mainnet-beta.solana.com", "api.dexscreener.com"}

ROOT = Path(__file__).resolve().parents[1]


def _check_url(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if urlsplit(url).scheme != "https" or host not in ALLOWED_HOSTS:
        raise SystemExit("录制只允许使用官方公共 RPC 和 DexScreener 公共 API")
    return url


_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
URL_PLACEHOLDER = "https://removed.invalid/"


def strip_urls(obj: Any) -> Any:
    """把第三方 API 返回里的所有网址替换成占位符。

    DexScreener 返回的代币资料里有图片、官网、社交链接等第三方网址；测试用不到它们，
    并且用户要求录制文件里不出现任何网址，所以统一替换掉（字段结构保持不变）。
    """
    if isinstance(obj, str):
        return _URL_RE.sub(URL_PLACEHOLDER, obj)
    if isinstance(obj, list):
        return [strip_urls(v) for v in obj]
    if isinstance(obj, dict):
        return {k: strip_urls(v) for k, v in obj.items()}
    return obj


def _compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


async def _dex_get(client: httpx.AsyncClient, limiter: RateLimiter, path: str) -> tuple[int, Any]:
    url = _check_url(DEXSCREENER_BASE + path)

    async def attempt() -> tuple[int, Any]:
        try:
            resp = await client.get(url)
        except httpx.TimeoutException as e:
            raise TimeoutError("DexScreener 超时") from e
        except httpx.TransportError as e:
            raise TransientError(f"DexScreener 网络错误：{type(e).__name__}") from e
        if resp.status_code == 429:
            raise RateLimited(None, "DexScreener HTTP 429")
        if resp.status_code >= 500:
            raise TransientError(f"DexScreener HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            body = None
        return resp.status_code, body

    return await limiter.call(attempt, what="dexscreener")


async def record(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    """执行录制，返回 (文件名 → 内容, 清单)。写文件在异步函数之外进行。"""
    pump: PumpConfig | None = load_config(args.config).chain.pump
    if pump is None:
        raise SystemExit("配置里缺少 chain.pump")
    idl = Idl.from_package(pump.idl_file)
    clock = SystemClock()
    settings = RateLimitSettings(
        rate_per_s=args.rate, burst=1, max_concurrency=1, timeout_s=30, max_attempts=5,
        backoff_base_s=2.0, backoff_max_s=30.0,
    )  # fmt: skip
    rpc_limiter = RateLimiter("public_rpc", settings, clock)
    dex_limiter = RateLimiter("dexscreener", settings, clock)
    recorded_at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")

    async with SolanaRpcClient(_check_url(PUBLIC_RPC_URL), rpc_limiter) as rpc:
        # 1) 建币签名（mint_authority 只在建币交易中出现）
        create_sigs = await rpc.get_signatures_for_address(pump.mint_authority, limit=1000)
        log.info("mint_authority 签名 %d 条", len(create_sigs))
        # 2) pump 程序全部签名（对比"全量订阅"的推送频率）
        program_sigs = await rpc.get_signatures_for_address(pump.program_id, limit=1000)
        log.info("pump 程序签名 %d 条", len(program_sigs))

        # 3) 建币交易：成功的取前 N 笔，失败的取最多 3 笔
        ok = [s for s in create_sigs if s.get("err") is None][: args.creates]
        failed = [s for s in create_sigs if s.get("err") is not None][:3]
        create_txs = []
        for s in ok + failed:
            tx = await rpc.get_transaction(s["signature"])
            if tx is not None:
                create_txs.append({"signature": s["signature"], "tx": tx})
        log.info("建币交易 %d 笔（其中失败 %d 笔）", len(create_txs), len(failed))

        # 4) 录到的币（只取成功的建币交易；失败交易里的 CreateEvent 不算数）
        mints: list[str] = []
        for item in create_txs:
            meta = item["tx"].get("meta") or {}
            if meta.get("err") is not None:
                continue
            parsed = parse_logs(meta.get("logMessages"), pump.program_id, idl)
            mints += [e.fields["mint"] for e in parsed.events if e.name == "CreateEvent"]
        mints = list(dict.fromkeys(mints))[:30]

        # 5) 买卖交易：直接按程序签名挑会挑到大量"只引用 pump 账户、并不调用 pump"的交易
        #    （录制时实测），所以改为查几个新币的联合曲线账户的签名——那基本都是这个币的买卖
        create_set = {s["signature"] for s in create_sigs}
        curve_sigs: list[list[dict[str, Any]]] = []
        for m in mints[: args.curves]:
            sigs = await rpc.get_signatures_for_address(pump.bonding_curve_address(m), limit=25)
            curve_sigs.append(
                [x for x in sigs if x.get("err") is None and x["signature"] not in create_set]
            )
        curve_sigs.sort(key=len, reverse=True)  # 先取最活跃的曲线
        trade_txs: list[dict[str, Any]] = []
        for sigs in curve_sigs:
            for x in reversed(sigs):  # 从旧到新，便于按顺序核对储备量变化
                if len(trade_txs) >= args.trades:
                    break
                tx = await rpc.get_transaction(x["signature"])
                if tx is None:
                    continue
                logs = (tx.get("meta") or {}).get("logMessages")
                parsed = parse_logs(logs, pump.program_id, idl)
                if any(e.name == "TradeEvent" for e in parsed.events):
                    trade_txs.append({"signature": x["signature"], "tx": tx})
        log.info("买卖交易 %d 笔", len(trade_txs))

        # 6) 账户：Global、FeeConfig、录到的币的联合曲线与 mint
        addresses = [pump.global_account, pump.fee_config]
        for m in mints:
            addresses += [pump.bonding_curve_address(m), m]
        slot, accounts = await rpc.get_multiple_accounts(addresses[:100])
        accounts_json = {
            "slot": slot,
            "accounts": {
                a: None
                if acc is None
                else {
                    "owner": acc.owner,
                    "lamports": acc.lamports,
                    "data_hex": acc.data.hex(),
                    "executable": acc.executable,
                }
                for a, acc in zip(addresses[:100], accounts, strict=True)
            },
        }

    # 7) DexScreener（官方文档 https://docs.dexscreener.com/api/reference）
    dex: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "memebot-readonly"}) as hc:
        dex["token_profiles_latest_v1"] = await _dex_get(
            hc, dex_limiter, "/token-profiles/latest/v1"
        )
        if mints:
            joined = ",".join(mints[:30])
            dex["tokens_v1"] = await _dex_get(hc, dex_limiter, f"/tokens/v1/solana/{joined}")
            dex["latest_dex_tokens"] = await _dex_get(
                hc, dex_limiter, f"/latest/dex/tokens/{joined}"
            )

    files = {
        "create_signatures.json": create_sigs,
        "program_signatures.json": program_sigs,
        "create_transactions.json": create_txs,
        "trade_transactions.json": trade_txs,
        "accounts.json": accounts_json,
        "dexscreener.json": {k: {"status": v[0], "body": strip_urls(v[1])} for k, v in dex.items()},
    }
    manifest = {
        "recorded_at_utc": recorded_at,
        "rpc": "Solana 官方公共 RPC（mainnet-beta）",
        "dex": "DexScreener 公共 API",
        "commitment": "confirmed",
        "requests": {
            "public_rpc": rpc_limiter.stats.requests,
            "dexscreener": dex_limiter.stats.requests,
        },
        "rate_limited": {
            "public_rpc": rpc_limiter.stats.rate_limited,
            "dexscreener": dex_limiter.stats.rate_limited,
        },
        "counts": {
            "create_signatures": len(create_sigs),
            "program_signatures": len(program_sigs),
            "create_transactions": len(create_txs),
            "create_transactions_failed": len(failed),
            "trade_transactions": len(trade_txs),
            "accounts": len(accounts_json["accounts"]),
            "mints": len(mints),
        },
        "idl": pump.idl_file,
        "note": "仅含公开链上数据与公开 API 返回，不含任何端点地址或密钥；"
        "DexScreener 返回中的网址已替换为占位符",
    }
    return files, manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="录制少量真实公开数据作为测试 fixtures")
    ap.add_argument("--config", type=Path, default=ROOT / "config.example.yaml")
    ap.add_argument("--out", type=Path, default=ROOT / "tests" / "fixtures" / "pump")
    ap.add_argument("--creates", type=int, default=30)
    ap.add_argument("--trades", type=int, default=10)
    ap.add_argument("--curves", type=int, default=4, help="查几个新币的联合曲线签名（默认 4）")
    ap.add_argument("--rate", type=float, default=1.0, help="每秒最多几个请求（默认 1）")
    args = ap.parse_args(argv)
    if (
        not 1 <= args.creates <= 50
        or not 1 <= args.trades <= 20
        or not 1 <= args.curves <= 6
        or not 0 < args.rate <= 2
    ):
        raise SystemExit("请求量要克制：creates ≤ 50，trades ≤ 20，rate ≤ 2/秒")
    setup_logging("INFO")
    files, manifest = asyncio.run(record(args))
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (out / name).write_text(_compact(data) + "\n", "utf-8")
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", "utf-8"
    )
    log.info("完成：%s", manifest["counts"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
