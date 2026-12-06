"""插件注册表。

"一切皆插件"（需求 §5）：检查规则、数据来源、滑点模型等都是插件。
写一个插件只需要两步：

    from memebot.core.registry import PluginParams, register

    @register("check", "mint_authority_revoked")
    class MintAuthorityCheck:
        class Params(PluginParams):      # 可选：声明这个插件接受哪些参数
            allow_if_unknown: bool = False

        def __init__(self, params: Params, **deps):
            self.params = params

主流程根据 config.yaml 里写的名字，用 `create("check", "mint_authority_revoked", {...})`
创建插件实例，完全不需要知道插件类在哪个文件里。

参数校验：插件的 `Params` 是一个 pydantic 模型，并且禁止出现未声明的参数，
所以配置文件里把参数名写错（例如 `min_liqudity`）会在 `check-config` 时直接报错。
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict

# 允许的插件种类。写错种类名（例如 "checks"）会立刻报错，而不是悄悄注册到一个没人用的地方。
KINDS: frozenset[str] = frozenset(
    {
        "source",  # 新币来源
        "provider",  # 行情/链上数据提供者
        "check",  # 筛选检查
        "strategy",  # 策略
        "exit",  # 退出规则
        "risk_rule",  # 风控规则
        "fill_model",  # 滑点/成交模型
        "broker",  # 券商（paper / live 骨架）
        "storage",  # 存储
    }
)


class PluginParams(BaseModel):
    """所有插件参数模型的基类：禁止未声明的参数，参数对象创建后不可修改。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class RegistryError(LookupError):
    """注册表相关错误（种类不存在、重名、找不到插件）。"""


T = TypeVar("T", bound=type)

_registry: dict[str, dict[str, type]] = {kind: {} for kind in KINDS}


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise RegistryError(f"未知的插件种类 {kind!r}，可选：{sorted(KINDS)}")


def register(kind: str, name: str) -> Callable[[T], T]:
    """类装饰器：把一个类登记为某种插件。"""
    _check_kind(kind)
    if not name or not name.replace("_", "").isalnum():
        raise RegistryError(f"插件名只能包含字母、数字和下划线：{name!r}")

    def decorator(cls: T) -> T:
        existing = _registry[kind].get(name)
        # 同一个类被重复导入（例如模块被重新加载）时允许；不同的类抢同一个名字则报错
        if existing is not None and _qualname(existing) != _qualname(cls):
            raise RegistryError(
                f"{kind} 插件名 {name!r} 已被 {_qualname(existing)} 使用，"
                f"不能再注册给 {_qualname(cls)}"
            )
        _registry[kind][name] = cls
        cls.plugin_kind = kind  # type: ignore[attr-defined]
        cls.plugin_name = name  # type: ignore[attr-defined]
        return cls

    return decorator


def _qualname(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def get(kind: str, name: str) -> type:
    """按种类和名字取出插件类；找不到时列出可用的名字。"""
    _check_kind(kind)
    try:
        return _registry[kind][name]
    except KeyError:
        available_names = ", ".join(sorted(_registry[kind])) or "（暂无）"
        raise RegistryError(f"找不到 {kind} 插件 {name!r}。可用的有：{available_names}") from None


def available(kind: str) -> list[str]:
    """列出某种插件的所有已注册名字（按字母排序）。"""
    _check_kind(kind)
    return sorted(_registry[kind])


def params_model(cls: type) -> type[PluginParams]:
    """取出插件的参数模型；插件没声明 Params 时使用空模型（即不接受任何参数）。"""
    model = getattr(cls, "Params", PluginParams)
    if not (isinstance(model, type) and issubclass(model, PluginParams)):
        raise RegistryError(f"{_qualname(cls)}.Params 必须继承 PluginParams")
    return model


def validate_params(kind: str, name: str, params: Mapping[str, Any] | None) -> PluginParams:
    """校验插件参数（不创建插件实例）。`check-config` 用它来提前发现配置错误。"""
    cls = get(kind, name)
    return params_model(cls).model_validate(dict(params or {}))


def create(kind: str, name: str, params: Mapping[str, Any] | None = None, **deps: Any) -> Any:
    """校验参数并创建插件实例。

    `deps` 是运行时依赖（时钟、数据提供者、存储等），原样传给插件的构造函数。
    约定：插件构造函数只保存参数和依赖，不做任何网络或磁盘操作。
    """
    cls = get(kind, name)
    validated = validate_params(kind, name, params)
    return cls(validated, **deps)


def discover(package: str) -> list[str]:
    """导入某个包下的所有模块，让模块里的 @register 生效。返回导入的模块名。

    例如 `discover("memebot.checks")` 会导入 checks 目录下所有检查插件。
    新增一个插件文件后无需修改任何主流程代码。
    """
    pkg = importlib.import_module(package)
    imported: list[str] = []
    for info in pkgutil.walk_packages(pkg.__path__, prefix=f"{package}."):
        importlib.import_module(info.name)
        imported.append(info.name)
    return imported


def _unregister(kind: str, name: str) -> None:
    """仅供测试使用：移除一个注册项。"""
    _registry[kind].pop(name, None)
