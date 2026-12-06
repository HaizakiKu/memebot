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


@pytest.mark.parametrize("argv", [["run"], ["replay", "x.jsonl"], ["report"]])
def test_later_phase_commands_say_not_implemented(argv, capsys) -> None:
    assert cli.main(argv) == cli.EXIT_NOT_IMPLEMENTED
    assert "阶段" in capsys.readouterr().err
