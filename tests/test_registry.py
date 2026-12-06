"""插件注册表的测试。"""

from collections.abc import Iterator

import pytest
from pydantic import ValidationError

from memebot.core import registry
from memebot.core.registry import PluginParams, RegistryError, register


@pytest.fixture
def cleanup() -> Iterator[list[tuple[str, str]]]:
    """测试中注册的插件，在测试结束后移除，避免互相影响。"""
    names: list[tuple[str, str]] = []
    yield names
    for kind, name in names:
        registry._unregister(kind, name)


def test_register_and_create(cleanup) -> None:
    @register("check", "test_dummy")
    class Dummy:
        class Params(PluginParams):
            threshold: float = 1.0

        def __init__(self, params, **deps):
            self.params = params
            self.deps = deps

    cleanup.append(("check", "test_dummy"))
    assert "test_dummy" in registry.available("check")
    obj = registry.create("check", "test_dummy", {"threshold": 2.5}, clock="CLOCK")
    assert obj.params.threshold == 2.5
    assert obj.deps == {"clock": "CLOCK"}
    assert Dummy.plugin_name == "test_dummy"
    assert Dummy.plugin_kind == "check"


def test_unknown_param_is_rejected(cleanup) -> None:
    """配置里把参数名写错，必须报错，而不是被悄悄忽略。"""

    @register("check", "test_strict")
    class Strict:
        class Params(PluginParams):
            min_liquidity: float = 0.0

        def __init__(self, params, **deps):
            pass

    cleanup.append(("check", "test_strict"))
    with pytest.raises(ValidationError):
        registry.validate_params("check", "test_strict", {"min_liqudity": 5})


def test_plugin_without_params_accepts_none(cleanup) -> None:
    @register("exit", "test_noparams")
    class NoParams:
        def __init__(self, params, **deps):
            self.params = params

    cleanup.append(("exit", "test_noparams"))
    registry.create("exit", "test_noparams")
    with pytest.raises(ValidationError):
        registry.create("exit", "test_noparams", {"x": 1})


def test_duplicate_name_with_different_class_fails(cleanup) -> None:
    @register("check", "test_dup")
    class A:
        pass

    cleanup.append(("check", "test_dup"))
    with pytest.raises(RegistryError):

        @register("check", "test_dup")
        class B:
            pass


def test_unknown_kind_and_name() -> None:
    with pytest.raises(RegistryError, match="未知的插件种类"):
        register("checks", "x")
    with pytest.raises(RegistryError, match="找不到"):
        registry.get("check", "does_not_exist")


def test_invalid_plugin_name() -> None:
    with pytest.raises(RegistryError):
        register("check", "bad-name")


def test_params_must_subclass_plugin_params(cleanup) -> None:
    @register("check", "test_badparams")
    class Bad:
        class Params:  # 没有继承 PluginParams
            pass

    cleanup.append(("check", "test_badparams"))
    with pytest.raises(RegistryError):
        registry.validate_params("check", "test_badparams", {})


def test_discover_imports_modules() -> None:
    # core 包本身就能被遍历导入；这里只验证 discover 能正常工作并返回模块名
    names = registry.discover("memebot.core")
    assert "memebot.core.registry" in names
