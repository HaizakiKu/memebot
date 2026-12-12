"""核心数据类型。

**模块之间只通过这里定义的类型通信**（需求 §5）。比如：
来源（sources）产出 `TokenEvent` → 检查（checks）产出 `CheckResult`
→ 策略（strategy）产出 `OrderIntent` → 风控（risk）产出 `ApprovedOrder` 或 `Rejection`
→ 模拟券商（execution）产出 `Fill` 并维护 `Position`。

约定：
- 所有类型都是"冻结"的 dataclass：创建后不能修改，想改就用 `dataclasses.replace` 生成新对象。
  这样数据在模块之间传来传去时，不会被谁偷偷改掉。
- 时间一律用"UNIX 秒"（float，UTC），统一由 `core.clock.Clock` 提供。
- 链上数量一律用整数：SOL 用 lamports（1 SOL = 10^9 lamports），代币用最小单位。
- `raw` / `data` / `extra` / `details` 这类字典字段约定为只读，不要修改它们的内容。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any

LAMPORTS_PER_SOL = 1_000_000_000


def make_id(*parts: object) -> str:
    """把若干字段拼起来算一个确定性的 id（相同输入永远得到相同 id）。

    用途：数据库写入的主键。同一条记录重复写入时主键相同，数据库会自动忽略，
    这就是"幂等写入"；同一批数据重放两次，生成的 id 也完全一样，结果才可复现。
    """
    raw = "|".join(_canonical(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _canonical(value: object) -> str:
    if isinstance(value, float):
        return repr(value)  # repr 对同一个浮点数总是给出同样的文本
    if isinstance(value, Mapping | list | tuple):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return str(value)


def sol_to_lamports(sol: float) -> int:
    """SOL → lamports（四舍五入到整数）。"""
    return round(sol * LAMPORTS_PER_SOL)


def lamports_to_sol(lamports: int) -> float:
    """lamports → SOL。"""
    return lamports / LAMPORTS_PER_SOL


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------


class Side(StrEnum):
    """买卖方向。"""

    BUY = "buy"
    SELL = "sell"


class Stage(IntEnum):
    """检查所属阶段，数字越小越便宜，越先执行（需求 §8）。"""

    A = 1  # 零 RPC 成本：只用本地数据
    B = 2  # 行情接口（DexScreener 等）
    C = 3  # 链上 RPC（最贵）


class CheckStatus(StrEnum):
    """单个检查的结果状态。只有 PASS 算通过，其余都会拒绝该币。"""

    PASS = "pass"
    FAIL = "fail"  # 数据齐全，但不满足规则
    NO_DATA = "no_data"  # 查不到数据（例如 DexScreener 还没收录），按规则拒绝并单独计数
    ERROR = "error"  # 检查过程中出错（超时、接口异常等）


class PriceQuality(StrEnum):
    """价格数据的精度等级。"""

    HIGH = "high"  # 由联合曲线储备量精确计算
    LOW = "low"  # 来自聚合行情（如毕业后的 DexScreener 价格）


class FillStatus(StrEnum):
    FILLED = "filled"
    FAILED = "failed"  # 模拟的交易失败（按配置的失败率/被抢跑等）


class PositionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class DecisionLayer(StrEnum):
    """哪一层做出的决定。"""

    FILTER = "filter"  # 筛选流水线
    STRATEGY = "strategy"  # 策略
    RISK = "risk"  # 风控


class DecisionOutcome(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"


# ---------------------------------------------------------------------------
# 发现与行情
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TokenEvent:
    """一个"发现了新币"的事件。"""

    mint: str  # 代币的铸币地址（唯一标识一个币）
    source: str  # 来自哪个来源插件，例如 "rpc_logs"
    detected_ts: float  # 本系统发现它的时刻
    symbol: str = ""
    name: str = ""
    creator: str | None = None  # 创建者地址
    created_ts: float | None = None  # 链上区块时间（如果能拿到）
    signature: str | None = None  # 建币交易的签名
    slot: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False)  # 原始数据

    @property
    def event_id(self) -> str:
        """用于去重的 id：有交易签名就用签名，否则用 来源+mint。"""
        if self.signature:
            return f"sig:{self.signature}"
        return f"{self.source}:{self.mint}"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """某个币在某一时刻的行情快照。

    `ts` 是这份数据"对应的时刻"。防未来数据：在时刻 t 做决定时，只允许使用 ts <= t 的快照。
    """

    mint: str
    ts: float
    source: str  # 例如 "bonding_curve" / "dexscreener"
    price_sol: float | None = None  # 每 1 个完整代币值多少 SOL
    price_usd: float | None = None
    liquidity_usd: float | None = None
    volume_usd: float | None = None
    volume_window_s: int | None = None  # 成交量/买卖笔数统计的时间窗口（秒）
    buys: int | None = None
    sells: int | None = None
    market_cap_usd: float | None = None
    quality: PriceQuality = PriceQuality.HIGH
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)


# ---------------------------------------------------------------------------
# 筛选
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckResult:
    """一次检查的结果。每一次检查（包括不通过的）都会入库。"""

    name: str  # 检查插件名，例如 "mint_authority_revoked"
    status: CheckStatus
    reason: str  # 人能看懂的原因说明
    data: Mapping[str, Any] = field(default_factory=dict, compare=False)  # 检查时看到的关键数据
    cost: int = 0  # 实际消耗的 RPC 次数
    stage: Stage = Stage.A
    mint: str = ""  # 以下字段由流水线填写
    ts: float = 0.0
    duration_s: float = 0.0

    @property
    def passed(self) -> bool:
        return self.status is CheckStatus.PASS


# ---------------------------------------------------------------------------
# 交易意图、风控、成交、持仓
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """策略产生的"交易意图"。它只是一个想法，必须经过风控批准才能执行。"""

    mint: str
    side: Side
    reason: str
    created_ts: float
    account: str = "default"  # 账户（延迟扫描时，每个延迟档位是一个独立账户）
    buy_lamports: int = 0  # 买入：打算花多少 lamports（不含费用）
    sell_fraction: float = 0.0  # 卖出：卖掉持仓的比例，(0, 1]，1 表示全部卖出
    strategy: str = ""

    def __post_init__(self) -> None:
        if self.side is Side.BUY:
            if self.buy_lamports <= 0:
                raise ValueError("买入意图的 buy_lamports 必须大于 0")
            if self.sell_fraction != 0.0:
                raise ValueError("买入意图不应设置 sell_fraction")
        else:
            if not 0.0 < self.sell_fraction <= 1.0:
                raise ValueError("卖出意图的 sell_fraction 必须在 (0, 1] 之间")
            if self.buy_lamports != 0:
                raise ValueError("卖出意图不应设置 buy_lamports")

    @property
    def intent_id(self) -> str:
        return make_id(
            "intent",
            self.account,
            self.mint,
            self.side,
            self.created_ts,
            self.buy_lamports,
            self.sell_fraction,
        )


@dataclass(frozen=True, slots=True)
class Rejection:
    """风控拒绝了一个意图。"""

    intent: OrderIntent
    rule: str  # 哪条风控规则拒绝的
    reason: str
    ts: float


class _ApprovalKey:
    """风控专用的"钥匙"类型。只有持有这把钥匙的代码才能创建 ApprovedOrder。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<ApprovalKey>"


_APPROVAL_KEY = _ApprovalKey()
_approval_key_issued = False


def issue_approval_key() -> _ApprovalKey:
    """把钥匙交给风控模块。整个程序生命周期里只能调用一次。

    风控模块（risk.manager）在被导入时领取这把钥匙；之后任何人再调用都会报错，
    这样别的模块就拿不到钥匙，也就无法绕过风控自己造一个 ApprovedOrder。

    注意：Python 没有真正的"私有"，这只能防止误用，挡不住故意绕过的代码。
    """
    global _approval_key_issued
    if _approval_key_issued:
        raise PermissionError("ApprovedOrder 的钥匙已经发给风控模块，不能再次领取")
    _approval_key_issued = True
    return _APPROVAL_KEY


@dataclass(frozen=True, slots=True)
class ApprovedOrder:
    """经过风控批准的订单。`Broker.submit` 只接受这个类型。

    只能由风控（RiskManager）创建：创建时必须提供风控持有的钥匙，否则直接报错。
    """

    intent: OrderIntent
    approved_ts: float
    decision_id: str
    _key: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._key is not _APPROVAL_KEY:
            raise PermissionError("ApprovedOrder 只能由 RiskManager 创建（缺少风控钥匙）")

    @property
    def order_id(self) -> str:
        return self.intent.intent_id


@dataclass(frozen=True, slots=True)
class Fill:
    """一次（模拟）成交的结果。

    金额约定：
    - BUY：`sol_lamports` 是付给联合曲线/池子的 SOL（不含费用），
      总花费 = sol_lamports + 各项费用。
    - SELL：`sol_lamports` 是从联合曲线/池子换回的 SOL（未扣费用），
      净收入 = sol_lamports - 各项费用。
    """

    order_id: str
    mint: str
    side: Side
    account: str
    status: FillStatus
    requested_ts: float  # 发现新币（或产生卖出意图）的时刻
    fill_ts: float  # 模拟成交时刻 = requested_ts + 延迟
    delay_s: float
    price_sol: float | None = None  # 平均成交价：每 1 个完整代币多少 SOL
    sol_lamports: int = 0
    token_amount: int = 0  # 代币最小单位
    trade_fee_lamports: int = 0  # 平台交易费
    network_fee_lamports: int = 0  # 网络基础费
    priority_fee_lamports: int = 0  # 优先费
    slippage_bps: float = 0.0  # 相对参考价的滑点（基点，1bp = 0.01%）
    quality: PriceQuality = PriceQuality.HIGH
    failure_reason: str = ""
    # 代币账户租金：买入时新建账户要押租金（正数）；卖光后关闭账户退回（卖出时为正数，表示退回）
    rent_lamports: int = 0

    @property
    def total_fees_lamports(self) -> int:
        return self.trade_fee_lamports + self.network_fee_lamports + self.priority_fee_lamports

    @property
    def net_sol_change_lamports(self) -> int:
        """这笔成交让账户 SOL 余额变化了多少（买入为负，卖出为正）。失败的交易仍要付网络费。"""
        if self.status is FillStatus.FAILED:
            return -(self.network_fee_lamports + self.priority_fee_lamports)
        if self.side is Side.BUY:
            return -(self.sol_lamports + self.total_fees_lamports + self.rent_lamports)
        return self.sol_lamports - self.total_fees_lamports + self.rent_lamports


@dataclass(frozen=True, slots=True)
class Position:
    """持仓。"""

    position_id: str
    account: str
    mint: str
    status: PositionStatus
    opened_ts: float
    token_amount: int  # 当前持有的代币数量（最小单位）
    cost_lamports: int  # 买入总成本（含所有费用）
    proceeds_lamports: int = 0  # 已卖出部分的净收入（已扣费用）
    entry_price_sol: float | None = None
    peak_price_sol: float | None = None  # 持仓期间见过的最高价（移动止损用）
    closed_ts: float | None = None
    exit_reason: str = ""
    updated_ts: float = 0.0
    # 入场时的流动性（退出规则 LiquidityDrop 用；不入库）
    entry_liquidity_sol: float | None = field(default=None, compare=False)
    entry_liquidity_usd: float | None = field(default=None, compare=False)

    @property
    def realized_pnl_lamports(self) -> int:
        """已实现盈亏（仅在平仓后有完整意义）。"""
        return self.proceeds_lamports - self.cost_lamports


@dataclass(frozen=True, slots=True)
class RiskState:
    """风控做判断时看到的账户状态（由模拟券商提供，风控只读）。"""

    account: str
    now: float
    balance_lamports: int
    open_mints: frozenset[str]  # 当前有持仓的币
    realized_today_lamports: int  # 今天（UTC）已实现盈亏（含失败交易的费用），亏损为负
    last_buy_ts: Mapping[str, float] = field(default_factory=dict)  # 每个币最近一次买入意图的时刻
    kill_switch: bool = False  # 急停文件 data/STOP 是否存在

    @property
    def open_positions(self) -> int:
        return len(self.open_mints)


@dataclass(frozen=True, slots=True)
class PricePoint:
    """持仓监控时看到的一个价格点（策略的退出规则只能看到它，看不到之后的数据）。

    - price_sol：每 1 个完整代币多少 SOL
    - liquidity_sol：联合曲线里的真实 SOL 储备（只有读曲线时才有）
    - liquidity_usd：DexScreener 的流动性（曲线阶段通常没有）
    - migrated：已毕业（曲线不能再交易，价格只能来自 DexScreener）
    """

    mint: str
    ts: float
    source: str
    price_sol: float | None
    quality: PriceQuality
    liquidity_sol: float | None = None
    liquidity_usd: float | None = None
    migrated: bool = False


@dataclass(frozen=True, slots=True)
class Decision:
    """记录"为什么放行/拒绝"。筛选、策略、风控每做一次决定都会产生一条。"""

    mint: str
    layer: DecisionLayer
    outcome: DecisionOutcome
    reason: str
    ts: float
    account: str = ""
    details: Mapping[str, Any] = field(default_factory=dict, compare=False)

    @property
    def decision_id(self) -> str:
        return make_id(
            "decision", self.mint, self.layer, self.outcome, self.reason, self.ts, self.account
        )


# ---------------------------------------------------------------------------
# 运行状况
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RateLimitEvent:
    """一次被限流/超时/预算超限的记录，最终会出现在报告里。"""

    provider: str  # 例如 "solana_rpc"
    ts: float
    kind: str  # "rate_limited" | "timeout" | "transient_error" | "budget_exceeded"
    attempt: int = 0  # 第几次尝试
    wait_s: float = 0.0  # 因此等待了多久
    detail: str = ""  # 说明（已脱敏）

    @property
    def event_id(self) -> str:
        return make_id("rl", self.provider, self.ts, self.kind, self.attempt, self.wait_s)
