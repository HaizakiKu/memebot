"""命令行测试。"""

from pathlib import Path

import pytest

from memebot.app import cli
from memebot.app.config import ENV_HTTP, ENV_WSS

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ENV_HTTP, raising=False)
    monkeypatch.delenv(ENV_WSS, raising=False)


def test_stop_creates_stop_file(tmp_path: Path, capsys) -> None:
    assert cli.main(["stop"]) == 0
    assert (tmp_path / "data" / "STOP").is_file()
    assert "已创建急停文件" in capsys.readouterr().out
    # 再执行一次：提示已存在，不报错
    assert cli.main(["stop"]) == 0
    assert "已存在" in capsys.readouterr().out


def test_stop_with_custom_dir(tmp_path: Path) -> None:
    assert cli.main(["stop", "--data-dir", "elsewhere"]) == 0
    assert (tmp_path / "elsewhere" / "STOP").is_file()


def test_stop_reads_data_dir_from_config(tmp_path: Path) -> None:
    (tmp_path / "c.yaml").write_text("data_dir: mydata\n", encoding="utf-8")
    assert cli.main(["stop", "--config", "c.yaml"]) == 0
    assert (tmp_path / "mydata" / "STOP").is_file()


def test_check_config_ok(capsys) -> None:
    code = cli.main(["check-config", str(REPO_ROOT / "config.example.yaml"), "--env-file", "none"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "结论：通过" in out
    assert "未设置" in out


def test_check_config_error(tmp_path: Path, capsys) -> None:
    (tmp_path / "bad.yaml").write_text("mode: live\n", encoding="utf-8")
    assert cli.main(["check-config", "bad.yaml"]) == 1
    assert "未通过" in capsys.readouterr().out


def test_check_config_never_prints_full_endpoint(monkeypatch, capsys) -> None:
    token = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6"
    monkeypatch.setenv(ENV_HTTP, f"https://ep-name.solana-mainnet.example-rpc.test/{token}/")
    cli.main(["check-config", str(REPO_ROOT / "config.example.yaml"), "--env-file", "none"])
    out = capsys.readouterr()
    assert token not in out.out + out.err
    assert "ep-name" not in out.out + out.err
    assert "已设置" in out.out


def test_report_is_not_implemented_yet(capsys) -> None:
    assert cli.main(["report"]) == cli.EXIT_NOT_IMPLEMENTED
    assert "阶段" in capsys.readouterr().err


def test_run_and_replay_report_problems_clearly(tmp_path, capsys) -> None:
    assert cli.main(["run", "--config", str(tmp_path / "missing.yaml")]) == cli.EXIT_ERROR
    cfg = str(REPO_ROOT / "config.example.yaml")
    assert cli.main(["replay", str(tmp_path / "nope"), "--config", cfg]) == cli.EXIT_ERROR
    assert "找不到事件日志" in capsys.readouterr().err
    (tmp_path / "empty").mkdir()
    assert cli.main(["replay", str(tmp_path / "empty"), "--config", cfg]) == cli.EXIT_ERROR
    assert "空的" in capsys.readouterr().err


def test_tests_never_see_real_endpoint_env() -> None:
    import os

    assert "QN_HTTP_URL" not in os.environ and "QN_WSS_URL" not in os.environ


def test_replay_command_on_recorded_notifications(tmp_path, capsys) -> None:
    import json

    from memebot.sources.rpc_logs import KIND_NOTIFICATION
    from memebot.storage.journal import Journal
    from tests.test_sources_rpc_logs import FAILED, OK, notification

    with Journal(tmp_path / "journal") as j:
        for i, item in enumerate([*OK[:3], FAILED[0], OK[0]]):
            msg = json.loads(notification(item))["params"]["result"]
            j.write(KIND_NOTIFICATION, msg, 1_796_500_000.0 + i)
    cfg = str(REPO_ROOT / "config.example.yaml")
    assert cli.main(["replay", str(tmp_path / "journal"), "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "新币：3" in out and "时间跨度：2 秒" in out
