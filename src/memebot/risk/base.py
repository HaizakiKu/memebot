"""风控规则接口。规则是插件（kind="risk_rule"），按配置启用。

规则只看"意图"和"账户状态"（`RiskState`），返回拒绝原因（字符串）或 None（放行）。
默认只对**买入**生效：卖出（平仓）只会降低风险，所以除非规则声明 `applies_to_sells`，一律放行。
"""

from __future__ import annotations

from typing import ClassVar, Protocol

from memebot.core.types import OrderIntent, RiskState


class RiskRule(Protocol):
    name: str
    applies_to_sells: ClassVar[bool]

    def check(self, intent: OrderIntent, state: RiskState) -> str | None: ...
