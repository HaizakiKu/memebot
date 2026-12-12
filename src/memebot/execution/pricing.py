"""模拟成交的价格计算（纯函数，不读写任何状态）。模拟券商和结果跟踪共用同一套算法。

两种情况：
1. **曲线可交易（精确）**：按 pump.fun 联合曲线公式精确计算成交数量（这本身就包含了
   "按下单金额占储备的比例产生的价格冲击"），手续费按链上实时费率；
   再叠加成交模型给出的额外不利滑点（代表别人在我们前面成交、价格变动等）。
2. **只有 DexScreener 价格（低精度）**：曲线已毕业或读不到时，按"价格 × (1 ± 滑点)"估算，
   滑点由成交模型按"下单金额 / 流动性"估算，手续费用配置的毕业后费率（TODO(需核实)）。

所有金额用整数（lamports / 代币最小单位）。
"""

from __future__ import annotations

from dataclasses import dataclass

from memebot.chain.curve import (
    CurveError,
    CurveState,
    ceil_fee,
    fee_rates,
    quote_for_tokens,
    tokens_for_net_quote,
)
from memebot.core.types import PriceQuality, Side
from memebot.providers.solana_rpc import curve_state_from_snapshot
from memebot.tracking.prices import Fees, PriceRead

LAMPORTS_PER_SOL = 1_000_000_000
TOKEN_UNIT = 1_000_000  # pump 币 6 位小数
BPS = 10_000


class PricingError(ValueError):
    """没有可用价格（例如曲线已毕业而 DexScreener 也查不到）。"""


@dataclass(frozen=True)
class Execution:
    """一次模拟成交的计算结果。"""

    side: Side
    token_amount: int
    sol_lamports: int  # 进入/离开曲线或池子的 SOL（不含手续费）
    trade_fee_lamports: int
    price_sol: float  # 平均成交价：每 1 个完整代币多少 SOL
    spot_price_sol: float  # 成交前的参考价
    slippage_bps: float  # 相对参考价的不利偏离（含曲线冲击 + 额外滑点）
    quality: PriceQuality
    exact_curve: bool


def _avg_price(sol_lamports: int, tokens: int) -> float:
    return (sol_lamports / LAMPORTS_PER_SOL) / (tokens / TOKEN_UNIT)


def _slippage(side: Side, avg: float, spot: float) -> float:
    if spot <= 0:
        return 0.0
    return (avg / spot - 1.0) * BPS if side is Side.BUY else (1.0 - avg / spot) * BPS


def liquidity_sol(read: PriceRead) -> float | None:
    """流动性（SOL 计）：曲线用真实 SOL 储备；DexScreener 用美元流动性按 SOL 价格换算。"""
    if read.curve_tradable and read.curve is not None:
        v = read.curve.extra.get("real_quote_reserves")
        return int(v) / LAMPORTS_PER_SOL if v is not None else None
    dex = read.dex
    if dex is None or dex.liquidity_usd is None or not dex.price_usd or not dex.price_sol:
        return None
    sol_usd = dex.price_usd / dex.price_sol
    return dex.liquidity_usd / sol_usd if sol_usd > 0 else None


def price_buy(
    read: PriceRead,
    buy_lamports: int,
    fees: Fees,
    *,
    extra_bps: float,
    post_migration_fee_bps: int,
) -> Execution:
    """用 buy_lamports（进入曲线/池子的 SOL，不含费用）买入。"""
    if buy_lamports <= 1:
        raise PricingError("买入金额太小")
    if read.curve_tradable and read.curve is not None:
        curve = curve_state_from_snapshot(read.curve)
        try:
            return _curve_buy(curve, buy_lamports, fees, extra_bps)
        except CurveError as exc:
            raise PricingError(f"曲线无法成交：{exc}") from exc
    dex = read.dex
    if dex is None or not dex.price_sol:
        raise PricingError("没有可用价格（曲线不可交易，DexScreener 也没有价格）")
    eff = dex.price_sol * (1 + extra_bps / BPS)
    tokens = int((buy_lamports / LAMPORTS_PER_SOL) / eff * TOKEN_UNIT)
    if tokens <= 0:
        raise PricingError("买入后得到的代币为 0")
    fee = ceil_fee(buy_lamports, post_migration_fee_bps)
    avg = _avg_price(buy_lamports, tokens)
    return Execution(
        Side.BUY,
        tokens,
        buy_lamports,
        fee,
        avg,
        dex.price_sol,
        _slippage(Side.BUY, avg, dex.price_sol),
        PriceQuality.LOW,
        False,
    )


def _curve_buy(curve: CurveState, q: int, fees: Fees, extra_bps: float) -> Execution:
    if curve.migrated:
        raise CurveError("曲线已毕业")
    rates = fee_rates(curve, fees.schedule)
    tokens = tokens_for_net_quote(curve, q)
    if tokens > curve.real_token_reserves:  # 买到曲线尽头
        tokens = curve.real_token_reserves
        q = quote_for_tokens(curve, tokens)
    tokens = int(tokens * (1 - extra_bps / BPS))  # 额外不利滑点：同样的 SOL 换到更少的币
    if tokens <= 0:
        raise CurveError("买入后得到的代币为 0")
    fee = ceil_fee(q, rates.protocol_bps) + ceil_fee(q, rates.creator_bps)
    spot = curve.spot_price_sol()
    avg = _avg_price(q, tokens)
    return Execution(
        Side.BUY,
        tokens,
        q,
        fee,
        avg,
        spot,
        _slippage(Side.BUY, avg, spot),
        PriceQuality.HIGH,
        True,
    )


def price_sell(
    read: PriceRead,
    tokens: int,
    fees: Fees,
    *,
    extra_bps: float,
    post_migration_fee_bps: int,
) -> Execution:
    """卖出 tokens（最小单位）。"""
    if tokens <= 0:
        raise PricingError("卖出数量必须大于 0")
    if read.curve_tradable and read.curve is not None:
        curve = curve_state_from_snapshot(read.curve)
        try:
            rates = fee_rates(curve, fees.schedule)
        except CurveError as exc:
            raise PricingError(f"曲线无法成交：{exc}") from exc
        gross = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
        sol = int(gross * (1 - extra_bps / BPS))
        fee = ceil_fee(sol, rates.protocol_bps) + ceil_fee(sol, rates.creator_bps)
        spot = curve.spot_price_sol()
        avg = _avg_price(sol, tokens)
        return Execution(
            Side.SELL,
            tokens,
            sol,
            fee,
            avg,
            spot,
            _slippage(Side.SELL, avg, spot),
            PriceQuality.HIGH,
            True,
        )
    dex = read.dex
    if dex is None or not dex.price_sol:
        raise PricingError("没有可用价格（曲线不可交易，DexScreener 也没有价格）")
    sol = int(tokens / TOKEN_UNIT * dex.price_sol * (1 - extra_bps / BPS) * LAMPORTS_PER_SOL)
    fee = ceil_fee(sol, post_migration_fee_bps)
    avg = _avg_price(sol, tokens) if sol > 0 else 0.0
    return Execution(
        Side.SELL,
        tokens,
        sol,
        fee,
        avg,
        dex.price_sol,
        _slippage(Side.SELL, avg, dex.price_sol),
        PriceQuality.LOW,
        False,
    )
