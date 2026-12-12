"""配置加载与校验。

配置分两部分：
1. `config.yaml`：所有可调参数（启用哪些插件、限流、预算……）。不含任何密钥。
2. 环境变量 / `.env` 文件：只放密钥，目前是 `QN_HTTP_URL` 和 `QN_WSS_URL`（QuickNode 端点地址）。

安全约定：
- 密钥读取后立刻登记到日志脱敏器，并用 `SecretStr` 保存（直接打印只会显示 **********）。
- 配置校验出错时，报错信息里**不包含输入值**，只说哪一项、为什么错，避免把地址打印出来。
- 运行模式只能是 `paper`（模拟）。当前阶段不存在任何能切换到实盘的开关。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from memebot.chain.pump import PumpConfig
from memebot.checks.settings import FilterSettings
from memebot.core import registry
from memebot.core.budget import BudgetSettings
from memebot.core.logging import redact_url, register_secret
from memebot.core.ratelimit import RateLimitSettings
from memebot.execution.paper import PaperSettings
from memebot.tracking.monitor import MonitorSettings
from memebot.tracking.outcomes import OutcomeSettings

ENV_HTTP = "QN_HTTP_URL"
ENV_WSS = "QN_WSS_URL"

# 需要自动导入（以便注册插件）的包
PLUGIN_PACKAGES = (
    "memebot.sources",
    "memebot.providers",
    "memebot.checks",
    "memebot.strategy",
    "memebot.risk",
    "memebot.execution",
    "memebot.storage",
)


class ConfigError(ValueError):
    """配置有误。`problems` 是逐条的问题说明。"""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("配置有误：\n" + "\n".join(f"  - {p}" for p in problems))
        self.problems = problems


# ---------------------------------------------------------------------------
# 配置模型
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    """所有配置段的基类：不认识的配置项直接报错（防拼写错误）。"""

    model_config = ConfigDict(extra="forbid")


class LoggingSettings(_Strict):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class PluginSpec(_Strict):
    """配置里的一个插件：用哪个插件、是否启用、参数是什么。"""

    plugin: str
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)


class ProviderSpec(PluginSpec):
    """数据提供者：除了插件本身的参数，还有限流参数。"""

    rate_limit: RateLimitSettings = Field(default_factory=RateLimitSettings)


class StorageSpec(PluginSpec):
    plugin: str = "sqlite"


class ChainSettings(_Strict):
    """链上地址（程序地址等）。写在配置里，不在代码里硬编码（需求 §5.1）。"""

    pump: PumpConfig | None = None


class TradingSettings(_Strict):
    """模拟交易（阶段 3）。只在配置了筛选检查（checks）时生效；只有 paper 模式。"""

    enabled: bool = True
    account: str = "actual"  # "实际可达"账户：从筛选结论起算执行延迟
    strategy: PluginSpec = Field(default_factory=lambda: PluginSpec(plugin="simple_entry_exit"))
    fill_model: PluginSpec = Field(default_factory=lambda: PluginSpec(plugin="liquidity_impact"))
    paper: PaperSettings = Field(default_factory=PaperSettings)
    monitor: MonitorSettings = Field(default_factory=MonitorSettings)
    outcomes: OutcomeSettings = Field(default_factory=OutcomeSettings)


class AppConfig(_Strict):
    """整个 config.yaml 对应的结构。后续阶段会继续增加配置段。"""

    mode: Literal["paper"] = "paper"  # 只能是 paper
    data_dir: Path = Path("data")  # 相对路径按"运行命令时所在的目录"解析
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    chain: ChainSettings = Field(default_factory=ChainSettings)
    providers: dict[str, ProviderSpec] = Field(default_factory=dict)
    sources: list[PluginSpec] = Field(default_factory=list)
    filter: FilterSettings = Field(default_factory=FilterSettings)
    checks: list[PluginSpec] = Field(default_factory=list)
    exits: list[PluginSpec] = Field(default_factory=list)
    risk_rules: list[PluginSpec] = Field(default_factory=list)
    trading: TradingSettings = Field(default_factory=TradingSettings)
    storage: StorageSpec = Field(default_factory=StorageSpec)

    @property
    def stop_file(self) -> Path:
        """急停文件：只要它存在，就立即停止开新仓（需求 §10）。"""
        return self.data_dir / "STOP"

    def storage_params(self) -> dict[str, Any]:
        """存储插件参数；没写 path 时默认放在 data_dir 下。"""
        params = dict(self.storage.params)
        params.setdefault("path", str(self.data_dir / "memebot.db"))
        return params


# ---------------------------------------------------------------------------
# 密钥（环境变量 / .env）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Secrets:
    """从环境变量读到的密钥。用 SecretStr 包装，误打印时只显示星号。"""

    qn_http_url: SecretStr | None = None
    qn_wss_url: SecretStr | None = None
    problems: tuple[str, ...] = field(default=())

    def describe(self) -> dict[str, str]:
        """给人看的状态（只显示是否设置、以及脱敏后的域名）。"""
        out = {}
        for name, value in ((ENV_HTTP, self.qn_http_url), (ENV_WSS, self.qn_wss_url)):
            out[name] = (
                "未设置" if value is None else f"已设置（{redact_url(value.get_secret_value())}）"
            )
        return out


def parse_env_file(path: Path) -> dict[str, str]:
    """读取 .env 文件：每行 KEY=VALUE，# 开头是注释，值两边的引号会被去掉。"""
    result: dict[str, str] = {}
    for raw_line in path.read_text("utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def load_secrets(
    env_file: Path | None = Path(".env"), environ: dict[str, str] | None = None
) -> Secrets:
    """读取密钥：环境变量优先，其次是 .env 文件。读到后立即登记脱敏。"""
    env = dict(os.environ if environ is None else environ)
    if env_file is not None and env_file.is_file():
        for k, v in parse_env_file(env_file).items():
            env.setdefault(k, v)  # 已有的环境变量不被 .env 覆盖

    problems: list[str] = []
    values: dict[str, SecretStr | None] = {}
    for name, schemes in ((ENV_HTTP, ("https://",)), (ENV_WSS, ("wss://",))):
        raw = (env.get(name) or "").strip()
        if not raw:
            values[name] = None
            continue
        register_secret(raw)  # 先登记，再做任何可能打印它的事
        if not raw.lower().startswith(schemes):
            # 注意：报错里只提格式要求，不回显值
            problems.append(f"{name} 格式不对：应以 {' 或 '.join(schemes)} 开头")
        values[name] = SecretStr(raw)
    return Secrets(values[ENV_HTTP], values[ENV_WSS], tuple(problems))


# ---------------------------------------------------------------------------
# 加载与校验
# ---------------------------------------------------------------------------

_ERROR_HINTS = {
    "extra_forbidden": "不认识的配置项（可能拼写错误）",
    "missing": "缺少必填项",
    "literal_error": "取值不在允许范围内",
}


def _format_validation_error(err: ValidationError, prefix: str = "") -> list[str]:
    """把 pydantic 的报错整理成中文条目，并且**不包含输入值**。"""
    problems = []
    for e in err.errors(include_input=False, include_url=False):
        loc = ".".join(str(x) for x in e["loc"])
        where = f"{prefix}{loc}" if loc else prefix.rstrip(".") or "(根)"
        hint = _ERROR_HINTS.get(e["type"])
        msg = f"{hint}（{e['msg']}）" if hint else e["msg"]
        problems.append(f"{where}：{msg}")
    return problems


def load_config(path: str | Path) -> AppConfig:
    """读取并校验 config.yaml 的结构（不检查插件名，插件检查见 check_config）。"""
    path = Path(path)
    if not path.is_file():
        raise ConfigError([f"找不到配置文件：{path}"])
    try:
        data = yaml.safe_load(path.read_text("utf-8"))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"第 {mark.line + 1} 行" if mark is not None else "未知位置"
        raise ConfigError([f"YAML 语法错误（{where}）：{getattr(e, 'problem', e)}"]) from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(["配置文件的最外层必须是 键: 值 的形式"])
    try:
        return AppConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_format_validation_error(e)) from None


def load_builtin_plugins() -> None:
    """导入所有内置插件包，让 @register 生效。"""
    for pkg in PLUGIN_PACKAGES:
        registry.discover(pkg)


def _check_plugin(kind: str, spec: PluginSpec, where: str, problems: list[str]) -> None:
    try:
        registry.validate_params(kind, spec.plugin, spec.params)
    except registry.RegistryError as e:
        problems.append(f"{where}.plugin：{e}")
    except ValidationError as e:
        problems.extend(_format_validation_error(e, prefix=f"{where}.params."))


@dataclass
class CheckReport:
    config: AppConfig | None
    errors: list[str]
    warnings: list[str]
    secrets: Secrets | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def check_config(path: str | Path, env_file: Path | None = Path(".env")) -> CheckReport:
    """完整校验：结构、插件名与参数、密钥格式。返回错误和警告列表，不抛异常。"""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        cfg = load_config(path)
    except ConfigError as e:
        return CheckReport(None, e.problems, [])

    load_builtin_plugins()
    for name, spec in cfg.providers.items():
        _check_plugin("provider", spec, f"providers.{name}", errors)
    for kind, section in (
        ("source", "sources"),
        ("check", "checks"),
        ("exit", "exits"),
        ("risk_rule", "risk_rules"),
    ):
        for i, spec in enumerate(getattr(cfg, section)):
            _check_plugin(kind, spec, f"{section}[{i}]", errors)
    _check_plugin("storage", cfg.storage, "storage", errors)
    _check_plugin("strategy", cfg.trading.strategy, "trading.strategy", errors)
    _check_plugin("fill_model", cfg.trading.fill_model, "trading.fill_model", errors)
    if cfg.trading.enabled and cfg.checks and "http_track" not in cfg.budget.daily_credits:
        errors.append("budget.daily_credits 缺少 http_track（价格跟踪的 HTTP 额度）")

    secrets = load_secrets(env_file)
    errors.extend(secrets.problems)
    for name, value in ((ENV_HTTP, secrets.qn_http_url), (ENV_WSS, secrets.qn_wss_url)):
        if value is None:
            warnings.append(f"环境变量 {name} 未设置：实时运行（memebot run）时需要它")
    if cfg.stop_file.exists():
        warnings.append(f"急停文件 {cfg.stop_file} 存在：系统不会开新仓（删除该文件即可恢复）")
    return CheckReport(cfg, errors, warnings, secrets)
