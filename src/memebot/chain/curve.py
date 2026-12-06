"""pump.fun 联合曲线（bonding curve）成交计算，含交易费。

公式来源（详见 docs/VERIFICATION.md）：
- 官方 TypeScript SDK `@pump-fun/pump-sdk` 4.3.1（MIT 许可），src/bondingCurve.ts、src/fees.ts
- 官方文档 pump-fun/pump-public-docs（提交 e244b35）

联合曲线是"恒定乘积"做市：虚拟 SOL 储备 × 虚拟代币储备 ≈ 常数。
- 买入：付 SOL，先扣手续费，剩下的 SOL 进入曲线换出代币
- 卖出：卖代币，曲线付出 SOL，再从中扣手续费
- 手续费 = 协议费 + 创作者费，费率按"市值档位"查 FeeConfig 账户（pump_fees 程序）

所有金额都用整数（lamports / 代币最小单位），与链上程序一样做整数除法，避免浮点误差。
本模块只做计算，不发任何交易。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

BPS_DENOMINATOR = 10_000
DEFAULT_PUBKEY = "11111111111111111111111111111111"
# SDK fees.ts：ONE_BILLION_SUPPLY，非 mayhem 币按 10 亿枚（6 位小数）计算市值
ONE_BILLION_SUPPLY = 1_000_000_000_000_000
TOKEN_DECIMALS = 6  # pump 币固定 6 位小数（官方 COIN_CREATION.md：decimals = 6）
SOL_DECIMALS = 9


class CurveError(ValueError):
    """曲线状态不可用（例如已毕业、储备为 0）。"""


@dataclass(frozen=True)
class CurveState:
    """联合曲线账户里与成交计算有关的字段（来自 BondingCurve 账户或 TradeEvent）。"""

    virtual_token_reserves: int
    virtual_quote_reserves: int
    real_token_reserves: int
    real_quote_reserves: int = 0
    token_total_supply: int = ONE_BILLION_SUPPLY
    complete: bool = False
    creator: str = DEFAULT_PUBKEY
    is_mayhem_mode: bool = False
    quote_mint: str = DEFAULT_PUBKEY
    creator_fee_bps: int = 0  # 只对"自定义报价币"的币生效；SOL 币为 0

    @classmethod
    def from_account(cls, f: Mapping[str, Any]) -> CurveState:
        """从解码后的 BondingCurve 账户字段构造。"""
        return cls(
            virtual_token_reserves=int(f["virtual_token_reserves"]),
            virtual_quote_reserves=int(f["virtual_quote_reserves"]),
            real_token_reserves=int(f["real_token_reserves"]),
            real_quote_reserves=int(f["real_quote_reserves"]),
            token_total_supply=int(f["token_total_supply"]),
            complete=bool(f["complete"]),
            creator=str(f["creator"]),
            is_mayhem_mode=bool(f.get("is_mayhem_mode", False)),
            quote_mint=str(f.get("quote_mint", DEFAULT_PUBKEY)),
            creator_fee_bps=int(f.get("creator_fee_bps", 0)),
        )

    @property
    def migrated(self) -> bool:
        """已毕业（迁移到外部池子）：曲线不能再交易。"""
        return self.complete or self.virtual_token_reserves == 0

    @property
    def has_creator(self) -> bool:
        return self.creator != DEFAULT_PUBKEY

    def spot_price_sol(self) -> float:
        """当前边际价格：每 1 枚代币值多少 SOL（仅用于展示/估算，不用于成交）。"""
        if self.virtual_token_reserves == 0:
            raise CurveError("虚拟代币储备为 0（已毕业）")
        sol = self.virtual_quote_reserves / 10**SOL_DECIMALS
        tokens = self.virtual_token_reserves / 10**TOKEN_DECIMALS
        return sol / tokens


@dataclass(frozen=True)
class FeeTier:
    market_cap_lamports_threshold: int
    protocol_fee_bps: int
    creator_fee_bps: int
    lp_fee_bps: int = 0


@dataclass(frozen=True)
class FeeSchedule:
    """手续费规则。

    - tiers：FeeConfig.fee_tiers（SOL 报价的币用这一组）
    - fallback_*：FeeConfig 不可用时，SDK 退回 Global.fee_basis_points / creator_fee_basis_points
    - creator_fee_configurable：Global.creator_fee_configurable，为真时曲线自带的
      creator_fee_bps（非 0）会替代档位里的创作者费率
    """

    tiers: tuple[FeeTier, ...] = ()
    fallback_protocol_bps: int = 0
    fallback_creator_bps: int = 0
    creator_fee_configurable: bool = False

    @classmethod
    def from_accounts(
        cls, fee_config: Mapping[str, Any] | None, global_: Mapping[str, Any]
    ) -> FeeSchedule:
        """由解码后的 FeeConfig 和 Global 账户字段构造。"""
        tiers: Sequence[Mapping[str, Any]] = fee_config["fee_tiers"] if fee_config else ()
        return cls(
            tiers=tuple(
                FeeTier(
                    market_cap_lamports_threshold=int(t["market_cap_lamports_threshold"]),
                    protocol_fee_bps=int(t["fees"]["protocol_fee_bps"]),
                    creator_fee_bps=int(t["fees"]["creator_fee_bps"]),
                    lp_fee_bps=int(t["fees"]["lp_fee_bps"]),
                )
                for t in tiers
            ),
            fallback_protocol_bps=int(global_["fee_basis_points"]),
            fallback_creator_bps=int(global_["creator_fee_basis_points"]),
            creator_fee_configurable=bool(global_.get("creator_fee_configurable", False)),
        )


@dataclass(frozen=True)
class FeeRates:
    protocol_bps: int
    creator_bps: int  # 实际收取的创作者费率（没有创作者的旧曲线为 0）

    @property
    def total_bps(self) -> int:
        return self.protocol_bps + self.creator_bps


@dataclass(frozen=True)
class TradeQuote:
    """一次模拟成交的结果（整数单位）。"""

    side: str  # "buy" / "sell"
    token_amount: int  # 买到/卖出的代币数量（最小单位）
    curve_quote_amount: int  # 进入/离开曲线的 SOL（lamports，不含手续费）
    protocol_fee: int
    creator_fee: int
    rates: FeeRates

    @property
    def fee_total(self) -> int:
        return self.protocol_fee + self.creator_fee

    @property
    def wallet_quote_amount(self) -> int:
        """钱包实际付出（买）或收到（卖）的 SOL，含手续费的影响。"""
        if self.side == "buy":
            return self.curve_quote_amount + self.fee_total
        return self.curve_quote_amount - self.fee_total


def ceil_fee(amount: int, bps: int) -> int:
    """手续费向上取整：ceil(amount × bps / 10000)（SDK fees.ts 的 fee/ceilDiv）。"""
    return (amount * bps + BPS_DENOMINATOR - 1) // BPS_DENOMINATOR


def market_cap_lamports(curve: CurveState) -> int:
    """市值（lamports）= 虚拟 SOL 储备 × 总量 / 虚拟代币储备（SDK bondingCurveMarketCap）。

    非 mayhem 币按 ONE_BILLION_SUPPLY 计算（SDK getFee 的写法）。
    """
    if curve.virtual_token_reserves == 0:
        raise CurveError("虚拟代币储备为 0（已毕业）")
    supply = curve.token_total_supply if curve.is_mayhem_mode else ONE_BILLION_SUPPLY
    return curve.virtual_quote_reserves * supply // curve.virtual_token_reserves


def select_tier(tiers: Sequence[FeeTier], market_cap: int) -> FeeTier:
    """按市值选档（SDK calculateFeeTier）：低于第一档阈值用第一档，否则取阈值 ≤ 市值的最高档。"""
    if not tiers:
        raise CurveError("手续费档位为空")
    if market_cap < tiers[0].market_cap_lamports_threshold:
        return tiers[0]
    for tier in reversed(tiers):
        if market_cap >= tier.market_cap_lamports_threshold:
            return tier
    return tiers[0]


def fee_rates(curve: CurveState, schedule: FeeSchedule, *, block0_tax_bps: int = 0) -> FeeRates:
    """这条曲线当前适用的费率（SDK computeFeesBps + getFee 中"是否收创作者费"的判断）。

    - 只支持 SOL 报价的币；其他报价币（USDC、以其他 pump 币报价等）在调用前就应被过滤掉。
    - block0_tax_bps：在建币的同一个槽位内交易（且不是创建者本人）时，协议费率要再加上
      Global.block0_tax_bps（官方 docs/BLOCK0_TAX.md）。调用方负责判断是否处于建币槽位。
    """
    if curve.quote_mint != DEFAULT_PUBKEY:
        raise CurveError("只支持 SOL 报价的联合曲线")
    if block0_tax_bps < 0:
        raise ValueError("block0_tax_bps 不能为负")
    if schedule.tiers:
        tier = select_tier(schedule.tiers, market_cap_lamports(curve))
        protocol, creator = tier.protocol_fee_bps, tier.creator_fee_bps
    else:
        protocol, creator = schedule.fallback_protocol_bps, schedule.fallback_creator_bps
    if schedule.creator_fee_configurable and curve.creator_fee_bps:
        creator = curve.creator_fee_bps
    if not curve.has_creator:
        creator = 0  # 没有创作者的旧曲线不收创作者费
    return FeeRates(protocol + block0_tax_bps, creator)


def _quote(side: str, tokens: int, curve_quote: int, rates: FeeRates) -> TradeQuote:
    return TradeQuote(
        side=side,
        token_amount=tokens,
        curve_quote_amount=curve_quote,
        protocol_fee=ceil_fee(curve_quote, rates.protocol_bps),
        creator_fee=ceil_fee(curve_quote, rates.creator_bps),
        rates=rates,
    )


def _check_tradable(curve: CurveState) -> None:
    if curve.migrated:
        raise CurveError("曲线已毕业，不能在曲线上交易")


def tokens_for_net_quote(curve: CurveState, net_quote: int) -> int:
    """进入曲线 net_quote lamports（不含手续费）能买到的代币。

    链上实际行为（用真实 TradeEvent 核对，9/9 一致）：
        代币 = (q − 1) × 虚拟代币 / (虚拟 SOL + q − 1)
    储备量增加 q。与 SDK 的 getBuyTokenAmountFromSolAmountQuote 只差这 1 个 lamport 的取整。
    """
    if net_quote <= 1:
        return 0
    x = net_quote - 1
    return x * curve.virtual_token_reserves // (curve.virtual_quote_reserves + x)


def quote_for_tokens(curve: CurveState, tokens: int) -> int:
    """买入指定数量代币需要进入曲线的 SOL。

    = 代币 × 虚拟 SOL / (虚拟代币 − 代币) + 1
    （SDK getBuySolAmountFromTokenAmountQuote；真实数据 20/20 一致）
    """
    if tokens >= curve.virtual_token_reserves:
        raise CurveError("买入数量超过虚拟储备")
    return tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves - tokens) + 1


def quote_buy_with_sol(
    curve: CurveState, schedule: FeeSchedule, budget_lamports: int, *, block0_tax_bps: int = 0
) -> TradeQuote:
    """用固定 SOL 预算买入（对应链上 buy_exact_sol_in）。

    钱包付出 = 进入曲线的 q + 协议费 + 创作者费（费用都按 q 向上取整），且不超过预算。
    先按 q ≈ 预算 × 10000 / (10000 + 总费率) 估算，再逐个下调到不超预算为止。
    代币不超过曲线剩余的真实代币（买到曲线尽头时按尽头算，并反算实际进入曲线的 SOL）。
    """
    _check_tradable(curve)
    if budget_lamports <= 1:
        raise CurveError("买入金额太小")
    rates = fee_rates(curve, schedule, block0_tax_bps=block0_tax_bps)
    q = budget_lamports * BPS_DENOMINATOR // (BPS_DENOMINATOR + rates.total_bps)
    while q > 0 and _quote("buy", 0, q, rates).wallet_quote_amount > budget_lamports:
        q -= 1
    tokens = tokens_for_net_quote(curve, q)
    if tokens > curve.real_token_reserves:
        tokens = curve.real_token_reserves
        q = quote_for_tokens(curve, tokens)
    if tokens <= 0:
        raise CurveError("买入后得到的代币为 0")
    return _quote("buy", tokens, q, rates)


def quote_buy_tokens(
    curve: CurveState, schedule: FeeSchedule, tokens: int, *, block0_tax_bps: int = 0
) -> TradeQuote:
    """买入指定数量代币（对应链上 buy；SDK getBuySolAmountFromTokenAmount）。"""
    _check_tradable(curve)
    tokens = min(tokens, curve.real_token_reserves)
    if tokens <= 0:
        raise CurveError("买入数量必须大于 0")
    rates = fee_rates(curve, schedule, block0_tax_bps=block0_tax_bps)
    return _quote("buy", tokens, quote_for_tokens(curve, tokens), rates)


def quote_sell_tokens(
    curve: CurveState, schedule: FeeSchedule, tokens: int, *, block0_tax_bps: int = 0
) -> TradeQuote:
    """卖出指定数量代币（对应链上 sell；SDK getSellSolAmountFromTokenAmount）。

    曲线付出 SOL = 代币 × 虚拟 SOL / (虚拟代币 + 代币)，再扣协议费和创作者费（向上取整）。
    """
    _check_tradable(curve)
    if tokens <= 0:
        raise CurveError("卖出数量必须大于 0")
    rates = fee_rates(curve, schedule, block0_tax_bps=block0_tax_bps)
    curve_quote = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    return _quote("sell", tokens, curve_quote, rates)


def apply_trade(curve: CurveState, quote: TradeQuote) -> CurveState:
    """成交后的曲线储备（手续费不进入储备）。用于模拟"我们的买单之后"的价格。"""
    sign = 1 if quote.side == "buy" else -1
    return CurveState(
        virtual_token_reserves=curve.virtual_token_reserves - sign * quote.token_amount,
        virtual_quote_reserves=curve.virtual_quote_reserves + sign * quote.curve_quote_amount,
        real_token_reserves=curve.real_token_reserves - sign * quote.token_amount,
        real_quote_reserves=curve.real_quote_reserves + sign * quote.curve_quote_amount,
        token_total_supply=curve.token_total_supply,
        complete=curve.complete,
        creator=curve.creator,
        is_mayhem_mode=curve.is_mayhem_mode,
        quote_mint=curve.quote_mint,
        creator_fee_bps=curve.creator_fee_bps,
    )
