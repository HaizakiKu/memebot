"""阶段 C 检查：链上 RPC（最贵，最后执行）（需求 §8）。

数据怎么取（省额度，见 docs/DESIGN.md）：
- `ctx.chain_accounts()`：mint、联合曲线、联合曲线 ATA、创建者 ATA —— 多个币合并成一次
  getMultipleAccounts（一次最多 100 个地址，按 1 次请求计费）；前 5 个检查都只用它；
- `ctx.largest_accounts()`：getTokenLargestAccounts（每个币 1 次，额度按 120 保守记账）；
- `ctx.holders()`：上一步返回的代币账户的持有人（合并成 getMultipleAccounts）。
后两项只有 top_holders 用到，它排在最后。

额度降级时，流水线在进入阶段 C 之前就以"额度降级"拒绝（不会走到这里），见 checks/pipeline.py。
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
from typing import Any, Literal

from pydantic import Field, field_validator

from memebot.chain.base58 import decode_pubkey
from memebot.chain.curve import CurveState
from memebot.chain.idl import Idl, IdlError
from memebot.chain.pda import is_on_curve
from memebot.chain.pump import PumpConfig
from memebot.chain.spl_token import (
    ExtensionType,
    MintInfo,
    SplTokenError,
    TokenAccountState,
    default_account_state,
    extension_name,
    parse_mint,
    parse_token_account,
    transfer_fee_bps,
)
from memebot.checks.base import BaseCheck, ChainAccounts, CheckContext
from memebot.checks.stage_a import SOL_QUOTE_MINTS
from memebot.core.registry import PluginParams, register
from memebot.core.types import LAMPORTS_PER_SOL, CheckResult, Stage, TokenEvent


async def _mint(check: BaseCheck, ctx: CheckContext) -> tuple[MintInfo | None, CheckResult | None]:
    accounts = await ctx.chain_accounts()
    if accounts.mint is None:
        return None, check.no_data("链上查不到 mint 账户")
    try:
        return parse_mint(accounts.mint.data, accounts.mint.owner), None
    except SplTokenError as exc:
        return None, check.error(f"mint 账户解析失败：{exc}")


def _pct(amount: int, supply: int) -> float:
    return round(amount * 100.0 / supply, 4) if supply else 0.0


@register("check", "mint_authority_revoked")
class MintAuthorityRevokedCheck(BaseCheck):
    """增发权限已撤销（否则发行方可以随时增发，稀释持有人）。"""

    stage = Stage.C
    cost = 1
    uses = frozenset({"rpc"})

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        info, early = await _mint(self, ctx)
        if early is not None:
            return early
        assert info is not None
        if info.mint_authority is not None:
            return self.fail("增发权限未撤销", mint_authority=info.mint_authority)
        return self.ok("增发权限已撤销")


@register("check", "freeze_authority_revoked")
class FreezeAuthorityRevokedCheck(BaseCheck):
    """冻结权限已撤销（否则发行方可以冻结你的代币账户，让你卖不掉）。"""

    stage = Stage.C
    cost = 1
    uses = frozenset({"rpc"})

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        info, early = await _mint(self, ctx)
        if early is not None:
            return early
        assert info is not None
        if info.freeze_authority is not None:
            return self.fail("冻结权限未撤销", freeze_authority=info.freeze_authority)
        return self.ok("冻结权限已撤销")


_DEFAULT_REJECT = [
    "transfer_fee_config",  # 转账收费：卖出时被扣一部分，费率还可能被调高
    "transfer_hook",  # 转账挂钩：每次转账都要经过发行方指定的程序，可以让转账失败
    "permanent_delegate",  # 永久代理：发行方可以随时转走或销毁任何人的代币
    "non_transferable",  # 不可转让
    "pausable",  # 可暂停：发行方可以暂停所有转账
]


@register("check", "token_program")
class TokenProgramCheck(BaseCheck):
    """识别代币程序（旧版 SPL Token / Token-2022），并拒绝会让持有人卖不掉或被收割的扩展。

    默认拒绝的扩展（负责人确认的列表，出处见 docs/VERIFICATION.md 第 6 节）：
    转账收费、转账挂钩、永久代理、不可转让、可暂停；以及"新账户默认冻结"（DefaultAccountState=Frozen）。
    不认识的扩展编号默认也拒绝（官方以后新增的扩展，先保守处理）。
    """

    stage = Stage.C
    cost = 1
    uses = frozenset({"rpc"})

    class Params(PluginParams):
        allow_token_2022: bool = Field(True, description="是否接受 Token-2022 的币")
        reject_extensions: list[str] = Field(
            default_factory=lambda: list(_DEFAULT_REJECT),
            description="遇到就拒绝的扩展（名称见 spl_token.ExtensionType，小写）",
        )
        reject_default_frozen: bool = Field(True, description="新账户默认冻结时拒绝")
        reject_unknown_extensions: bool = Field(True, description="遇到不认识的扩展时拒绝")

        @field_validator("reject_extensions")
        @classmethod
        def _known(cls, v: list[str]) -> list[str]:
            known = {e.name.lower() for e in ExtensionType}
            bad = [x for x in v if x not in known]
            if bad:
                raise ValueError(f"不认识的扩展名 {bad}；可选：{sorted(known)}")
            return v

    params: Params

    def __init__(self, params: Params, *, pump: PumpConfig | None = None, **deps: Any) -> None:
        super().__init__(params, pump=pump, **deps)
        self._pump = pump

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        info, early = await _mint(self, ctx)
        if early is not None:
            return early
        assert info is not None
        pump = self._pump or ctx.services.pump
        legacy = pump.token_program if pump else None
        t22 = pump.token_2022_program if pump else None
        names = [extension_name(code) for code in info.extensions]
        data: dict[str, Any] = {"program": info.program, "extensions": names}
        if info.program == legacy:
            return self.ok("旧版 SPL Token（没有扩展）", **data)
        if info.program != t22:
            return self.fail("未知的代币程序", **data)
        if not self.params.allow_token_2022:
            return self.fail("配置为不接受 Token-2022", **data)
        bad: list[str] = []
        for code, value in info.extensions.items():
            name = extension_name(code)
            if name in self.params.reject_extensions:
                if code == ExtensionType.TRANSFER_FEE_CONFIG:
                    with contextlib.suppress(SplTokenError):
                        data["transfer_fee_bps"] = list(transfer_fee_bps(value))
                bad.append(name)
            elif code == ExtensionType.DEFAULT_ACCOUNT_STATE and self.params.reject_default_frozen:
                if default_account_state(value) is TokenAccountState.FROZEN:
                    bad.append("default_account_state=frozen")
            elif name.startswith("unknown_") and self.params.reject_unknown_extensions:
                bad.append(name)
        if bad:
            return self.fail("Token-2022 危险扩展：" + "、".join(bad), rejected=bad, **data)
        return self.ok("Token-2022，没有危险扩展", **data)


@register("check", "curve_liquidity_min")
class CurveLiquidityMinCheck(BaseCheck):
    """联合曲线里真实的 SOL 储备不低于下限（= 已经有多少 SOL 买进来，卖出时能拿回的上限）。

    DexScreener 不给联合曲线阶段的流动性，这个检查用链上数据补上
    （与 mint 同一次批量查询，几乎不额外花额度）。
    已毕业（迁移到 AMM）的币，曲线里没有储备了，此时以 DexScreener 的 liquidity_min 为准，这里放行。
    """

    stage = Stage.C
    cost = 1
    uses = frozenset({"rpc"})

    class Params(PluginParams):
        min_sol: float = Field(0.5, ge=0, description="联合曲线里至少有多少真实 SOL")

    params: Params

    def __init__(self, params: Params, *, idl: Idl | None = None, **deps: Any) -> None:
        super().__init__(params, idl=idl, **deps)
        self._idl = idl

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        accounts = await ctx.chain_accounts()
        pump = ctx.services.pump
        acc = accounts.curve
        if acc is None or pump is None or acc.owner != pump.program_id:
            return self.no_data("链上查不到联合曲线账户", curve=accounts.curve_address)
        if self._idl is None:
            return self.error("缺少 pump IDL，无法解析联合曲线")
        try:
            curve = CurveState.from_account(
                self._idl.decode_account(acc.data, "BondingCurve").fields
            )
        except (IdlError, KeyError, ValueError) as exc:
            return self.error(f"联合曲线解析失败：{exc}")
        data: dict[str, Any] = {
            "real_quote_reserves": curve.real_quote_reserves,
            "complete": curve.complete,
            "quote_mint": curve.quote_mint,
        }
        if curve.migrated:
            return self.ok("已毕业，联合曲线不再有储备（以 DexScreener 流动性为准）", **data)
        if curve.quote_mint not in SOL_QUOTE_MINTS:
            return self.no_data("非 SOL 报价，无法按 SOL 计算", **data)
        sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        data["real_sol"] = round(sol, 9)
        if sol < self.params.min_sol:
            return self.fail(f"联合曲线真实 SOL {sol:.3f} 低于 {self.params.min_sol}", **data)
        return self.ok(f"联合曲线真实 SOL {sol:.3f}", **data)


@register("check", "creator_share")
class CreatorShareCheck(BaseCheck):
    """创建者持仓占比（创建者钱包的关联代币账户余额 ÷ 总量）。

    局限：只看创建者主钱包的关联代币账户；分散到其他钱包（"老鼠仓"）的看不到，需要结合 top_holders。
    """

    stage = Stage.C
    cost = 1
    uses = frozenset({"rpc"})

    class Params(PluginParams):
        max_pct: float = Field(10.0, ge=0, le=100, description="创建者最多可持有总量的百分之几")
        when_unknown: Literal["pass", "reject"] = Field(
            "reject", description="不知道创建者是谁时：pass 放行 / reject 拒绝"
        )

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        info, early = await _mint(self, ctx)
        if early is not None:
            return early
        assert info is not None
        accounts = await ctx.chain_accounts()
        if accounts.creator_ata is None:
            if self.params.when_unknown == "pass":
                return self.ok("来源没有提供创建者，跳过")
            return self.no_data("来源没有提供创建者")
        amount = 0
        if accounts.creator_ata_account is not None:
            try:
                acc = parse_token_account(accounts.creator_ata, accounts.creator_ata_account.data)
            except SplTokenError as exc:
                return self.error(f"创建者代币账户解析失败：{exc}")
            amount = acc.amount
        pct = _pct(amount, info.supply)
        data = {"creator": token.creator, "amount": amount, "supply": info.supply, "pct": pct}
        if pct > self.params.max_pct:
            return self.fail(f"创建者持有 {pct:.2f}%（上限 {self.params.max_pct}%）", **data)
        return self.ok(f"创建者持有 {pct:.2f}%", **data)


def _is_program_owned(owner: str) -> bool:
    """持有人地址不在 ed25519 曲线上 = 它是 PDA（由程序控制的账户，例如池子、金库）。"""
    try:
        return not is_on_curve(decode_pubkey(owner))
    except ValueError:
        return False


@register("check", "top_holders")
class TopHoldersCheck(BaseCheck):
    """前 N 名持有人合计占比、单一持有人占比（排除流动性池 / 联合曲线）。

    排除规则（启发式，报告里会说明局限）：
    1. 联合曲线自己的代币账户（按地址精确推导，确定无误）；
    2. 配置里列出的地址（exclude_owners，例如已知的池子或交易所）；
    3. （默认开启）持有人是 PDA 的账户：PDA 只能由程序控制，通常是 AMM 池子或金库。
       局限：团队也可能用自己控制的程序（锁仓、归属合约等）持币，这些也会被排除，
       从而**低估**集中度；反过来，普通钱包形式的池子不会被识别。
    同一持有人有多个代币账户时合并计算。getTokenLargestAccounts 最多返回 20 个账户。
    """

    stage = Stage.C
    cost = 3
    uses = frozenset({"rpc"})

    class Params(PluginParams):
        top_n: int = Field(10, ge=1, le=20, description="看前几名（最多 20）")
        max_total_pct: float = Field(30.0, ge=0, le=100, description="前 N 名合计最多占百分之几")
        max_single_pct: float = Field(10.0, ge=0, le=100, description="单一持有人最多占百分之几")
        exclude_owners: list[str] = Field(default_factory=list, description="额外排除的持有人地址")
        exclude_program_owned: bool = Field(True, description="排除持有人为 PDA 的账户（见说明）")

    params: Params

    async def run(self, token: TokenEvent, ctx: CheckContext) -> CheckResult:
        info, early = await _mint(self, ctx)
        if early is not None:
            return early
        assert info is not None
        if info.supply <= 0:
            return self.no_data("总量为 0")
        accounts: ChainAccounts = await ctx.chain_accounts()
        slot, largest = await ctx.largest_accounts()
        if not largest:
            return self.no_data("getTokenLargestAccounts 没有返回任何账户")
        others = [(a, n) for a, n in largest if a != accounts.curve_ata]
        holders = await ctx.holders([a for a, _ in others]) if others else {}

        excluded: dict[str, str] = {}
        if accounts.curve_ata in {a for a, _ in largest}:
            excluded[str(accounts.curve_ata)] = "联合曲线"
        by_owner: dict[str, int] = defaultdict(int)
        unknown_owner = 0
        for addr, amount in others:
            h = holders.get(addr)
            owner = str(h["owner"]) if h and "owner" in h else None
            if owner is None:
                unknown_owner += 1
                owner = f"账户:{addr}"  # 查不到持有人（例如账户已关闭）：按账户本身算
            elif owner == accounts.curve_address:
                excluded[addr] = "联合曲线"
                continue
            elif owner in self.params.exclude_owners:
                excluded[addr] = "配置排除"
                continue
            elif self.params.exclude_program_owned and _is_program_owned(owner):
                excluded[addr] = "PDA 持有（疑似池子/金库）"
                continue
            by_owner[owner] += amount
        ranked = sorted(by_owner.items(), key=lambda kv: (-kv[1], kv[0]))[: self.params.top_n]
        total = sum(n for _, n in ranked)
        total_pct = _pct(total, info.supply)
        single_pct = _pct(ranked[0][1], info.supply) if ranked else 0.0
        data = {
            "slot": slot,
            "top": [[o, _pct(n, info.supply)] for o, n in ranked],
            "total_pct": total_pct,
            "single_max_pct": single_pct,
            "excluded": excluded,
            "unknown_owner": unknown_owner,
            "accounts_seen": len(largest),
        }
        if single_pct > self.params.max_single_pct:
            return self.fail(
                f"单一持有人占 {single_pct:.2f}%（上限 {self.params.max_single_pct}%）", **data
            )
        if total_pct > self.params.max_total_pct:
            limit = self.params.max_total_pct
            return self.fail(
                f"前 {self.params.top_n} 名合计 {total_pct:.2f}%（上限 {limit}%）", **data
            )
        return self.ok(
            f"前 {self.params.top_n} 名合计 {total_pct:.2f}%，最大单一 {single_pct:.2f}%", **data
        )
