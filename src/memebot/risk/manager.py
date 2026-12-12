"""风控管理器 RiskManager（需求 §10）：策略和券商之间的唯一关口。

- **所有意图必须经过它**；只有它能创建 `ApprovedOrder`（模块导入时领取唯一的钥匙）。
- 内置检查（不能关闭）：
  1. 急停：存在 data/STOP 文件时，不再开新仓（卖出照常）；
  2. 同一个账户已持有这个币时不重复买入；
  3. 余额不足（买入金额 + 估计费用 + 租金）时不买。
- 之后依次执行配置里的规则插件，第一个拒绝的规则给出原因。
- 每一次批准或拒绝都产生一条 `Decision`（风控层），写进数据库。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from memebot.core.types import (
    ApprovedOrder,
    Decision,
    DecisionLayer,
    DecisionOutcome,
    OrderIntent,
    Rejection,
    RiskState,
    Side,
    issue_approval_key,
)
from memebot.risk.base import RiskRule

# 整个程序里只有这里拿得到创建 ApprovedOrder 的钥匙
_KEY = issue_approval_key()

KILL_SWITCH = "kill_switch"
DUPLICATE = "duplicate_position"
BALANCE = "insufficient_balance"


class RiskManager:
    def __init__(
        self,
        rules: Sequence[RiskRule],
        *,
        estimate_buy_cost: Callable[[int], int] | None = None,
        on_decision: Callable[[Decision], None] | None = None,
    ) -> None:
        names = [r.name for r in rules]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"风控规则重复：{dup}")
        self.rules = list(rules)
        self._estimate = estimate_buy_cost or (lambda lamports: lamports)
        self._on_decision = on_decision
        self.approved = 0
        self.rejected_by: dict[str, int] = {}

    def _reject_reason(self, intent: OrderIntent, state: RiskState) -> tuple[str, str] | None:
        if intent.side is Side.BUY:
            if state.kill_switch:
                return KILL_SWITCH, "急停：存在 STOP 文件，不再开新仓"
            if intent.mint in state.open_mints:
                return DUPLICATE, "已持有这个币"
            need = self._estimate(intent.buy_lamports)
            if state.balance_lamports < need:
                return BALANCE, f"余额不足（需要约 {need / 1e9:.4f} SOL）"
        for rule in self.rules:
            if intent.side is Side.SELL and not rule.applies_to_sells:
                continue
            reason = rule.check(intent, state)
            if reason:
                return rule.name, reason
        return None

    def approve(self, intent: OrderIntent, state: RiskState) -> ApprovedOrder | Rejection:
        if state.account != intent.account:
            raise ValueError("风控状态与意图不是同一个账户")
        rejected = self._reject_reason(intent, state)
        details = {"intent_id": intent.intent_id, "side": str(intent.side)}
        if rejected is None:
            decision = Decision(
                mint=intent.mint,
                layer=DecisionLayer.RISK,
                outcome=DecisionOutcome.ACCEPT,
                reason=f"批准：{intent.reason}",
                ts=state.now,
                account=intent.account,
                details=details,
            )
            self.approved += 1
            self._emit(decision)
            return ApprovedOrder(intent, state.now, decision.decision_id, _key=_KEY)
        rule, reason = rejected
        decision = Decision(
            mint=intent.mint,
            layer=DecisionLayer.RISK,
            outcome=DecisionOutcome.REJECT,
            reason=f"{rule}：{reason}",
            ts=state.now,
            account=intent.account,
            details={**details, "rule": rule},
        )
        self.rejected_by[rule] = self.rejected_by.get(rule, 0) + 1
        self._emit(decision)
        return Rejection(intent, rule, reason, state.now)

    def _emit(self, decision: Decision) -> None:
        if self._on_decision is not None:
            self._on_decision(decision)
