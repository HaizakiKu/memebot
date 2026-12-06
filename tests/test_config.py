"""配置加载与校验测试。"""

from pathlib import Path

import pytest

from memebot.app import config as cfgmod
from memebot.app.config import (
    ENV_HTTP,
    ENV_WSS,
    ConfigError,
    check_config,
    load_config,
    load_secrets,
    parse_env_file,
)
from memebot.core import logging as mlog

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = REPO_ROOT / "config.example.yaml"

# 虚构的地址，不是真实端点
FAKE_TOKEN = "fedcba9876543210fedcba9876543210"
FAKE_HTTP = f"https://my-endpoint.solana-mainnet.example-rpc.test/{FAKE_TOKEN}/"
FAKE_WSS = f"wss://my-endpoint.solana-mainnet.example-rpc.test/{FAKE_TOKEN}/"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv(ENV_HTTP, raising=False)
    monkeypatch.delenv(ENV_WSS, raising=False)
    monkeypatch.chdir(tmp_path)  # 避免读到开发者本机的 .env
    mlog.clear_secrets()
    yield
    mlog.clear_secrets()


def _write(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_example_config_is_valid() -> None:
    report = check_config(EXAMPLE, env_file=None)
    assert report.ok, report.errors
    assert report.config is not None
    assert report.config.mode == "paper"
    # 没设置环境变量时只是警告，不是错误
    assert any(ENV_HTTP in w for w in report.warnings)


def test_mode_live_is_rejected(tmp_path: Path) -> None:
    """当前阶段只允许 paper 模式。"""
    with pytest.raises(ConfigError) as ei:
        load_config(_write(tmp_path, "mode: live\n"))
    assert "mode" in str(ei.value)


def test_unknown_key_is_rejected_with_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as ei:
        load_config(_write(tmp_path, "budgte:\n  reserve_ratio: 0.2\n"))
    assert "不认识的配置项" in str(ei.value)
    assert "budgte" in str(ei.value)


def test_unknown_plugin_is_reported(tmp_path: Path) -> None:
    p = _write(tmp_path, "checks:\n  - plugin: no_such_check\n")
    report = check_config(p, env_file=None)
    assert not report.ok
    assert any("no_such_check" in e for e in report.errors)


def test_yaml_syntax_error_reports_line(tmp_path: Path) -> None:
    p = _write(tmp_path, "mode: paper\nbudget: [unclosed\n")
    with pytest.raises(ConfigError) as ei:
        load_config(p)
    assert "YAML 语法错误" in str(ei.value)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="找不到配置文件"):
        load_config(tmp_path / "nope.yaml")


def test_validation_error_does_not_echo_input(tmp_path: Path) -> None:
    """配置写错时，报错不能把输入值回显出来（万一用户把地址填错了位置）。"""
    p = _write(tmp_path, f"logging:\n  level: '{FAKE_HTTP}'\n")
    with pytest.raises(ConfigError) as ei:
        load_config(p)
    assert FAKE_TOKEN not in str(ei.value)
    assert "logging.level" in str(ei.value)


def test_defaults_and_paths() -> None:
    cfg = load_config(EXAMPLE)
    assert cfg.stop_file == Path("data") / "STOP"
    assert cfg.storage_params()["path"] == str(Path("data") / "memebot.db")


# ---- 密钥 ----


def test_parse_env_file(tmp_path: Path) -> None:
    env = _write(
        tmp_path,
        "# 注释\n\nexport A=1\nB = 'two'\nC=\"three\"\nNOEQUALS\nD=\n",
        name=".env",
    )
    assert parse_env_file(env) == {"A": "1", "B": "two", "C": "three", "D": ""}


def test_load_secrets_from_env_file_and_precedence(tmp_path: Path) -> None:
    env = _write(tmp_path, f"{ENV_HTTP}={FAKE_HTTP}\n{ENV_WSS}=wss://from-file.test/x\n", ".env")
    s = load_secrets(env, environ={ENV_WSS: FAKE_WSS})
    assert s.qn_http_url is not None and s.qn_http_url.get_secret_value() == FAKE_HTTP
    # 环境变量优先于 .env
    assert s.qn_wss_url is not None and s.qn_wss_url.get_secret_value() == FAKE_WSS
    assert not s.problems
    # 直接打印不会泄露
    assert FAKE_TOKEN not in repr(s)
    assert FAKE_TOKEN not in str(s.describe())
    assert "***.example-rpc.test" in s.describe()[ENV_HTTP]
    # 读取后已登记脱敏
    assert FAKE_TOKEN not in mlog.redact_text(f"oops {FAKE_TOKEN}")


def test_bad_scheme_reported_without_value() -> None:
    s = load_secrets(None, environ={ENV_HTTP: FAKE_WSS, ENV_WSS: FAKE_HTTP})
    assert len(s.problems) == 2
    assert all(FAKE_TOKEN not in p for p in s.problems)


def test_check_config_reports_secret_problems(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(ENV_HTTP, "ftp://bad.example.com/abcdefghijklmnop")
    report = check_config(EXAMPLE, env_file=None)
    assert not report.ok
    assert any(ENV_HTTP in e for e in report.errors)
    assert all("abcdefghijklmnop" not in e for e in report.errors)


def test_stop_file_warning(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "STOP").write_text("x")
    report = check_config(EXAMPLE, env_file=None)
    assert any("急停" in w for w in report.warnings)


def test_plugin_packages_exist() -> None:
    cfgmod.load_builtin_plugins()  # 不应报错
