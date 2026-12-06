"""扫描整个仓库，确认没有任何端点地址或密钥（已确认决策 §6）。

扫描范围：所有会被提交的文件（git 已跟踪的 + 未被 .gitignore 忽略的新文件）。
`.env` 本来就被忽略、不会提交，所以不在扫描范围内；但它里面的真实地址如果
出现在任何会提交的文件里，这里会报错。

报错时只显示"哪个文件、第几行、哪条规则"，**不显示匹配到的内容**，避免测试输出泄露密钥。

注意：本文件里的规则故意用字符串拼接写成，防止规则文本本身被当作"密钥"匹配到。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from memebot.app.config import ENV_HTTP, ENV_WSS, parse_env_file

REPO_ROOT = Path(__file__).resolve().parents[1]
_SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", "data"}

_QN = "quik" + "node"
_RULES: dict[str, re.Pattern[str]] = {
    # QuickNode 端点：https://<端点名>.<网络>.quiknode.pro/<密钥>
    "QuickNode 端点地址": re.compile(
        r"(?i)\b(?:https?|wss?)://[a-z0-9-]+\.[a-z0-9.-]*" + _QN + r"\.pro/[a-z0-9]{8,}"
    ),
    # 网址参数里的密钥：?api-key=xxxx 之类
    "网址中的 API 密钥参数": re.compile(
        r"(?i)[?&](?:api[-_]?key|access[-_]?token|token|secret)=[A-Za-z0-9_\-]{16,}"
    ),
    # Alchemy 一类服务：/v2/<32 位以上密钥>
    "网址路径中的 API 密钥": re.compile(
        r"(?i)\b(?:https?|wss?)://[^\s'\"<>]+/v2/[A-Za-z0-9_\-]{24,}"
    ),
    # Solana 钱包文件格式：64 个 0~255 的数字组成的数组
    "Solana 密钥对数组": re.compile(r"\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]"),
    # 私钥 / 助记词相关的变量赋值（需求 §2.2：不应出现私钥相关的变量赋值）
    "私钥/助记词变量赋值": re.compile(
        r"(?i)\b(?:private" + r"_?key|secret" + r"_?key|seed" + r"_?phrase|mnemo" + r"nic"
        r"|key" + r"pair)\b\s*[:=]\s*(?!\s*None\b)['\"\[bB]"
    ),
    "PEM 私钥": re.compile(r"-----BEGIN [A-Z ]*PRIVATE " + r"KEY-----"),
}


def scan_text(text: str, extra_secrets: list[str] | None = None) -> list[tuple[int, str]]:
    """返回 [(行号, 规则名)]。"""
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for name, pattern in _RULES.items():
            if pattern.search(line):
                hits.append((lineno, name))
        for secret in extra_secrets or []:
            if secret and secret in line:
                hits.append((lineno, "本机 .env / 环境变量中的真实端点"))
    return hits


def _repo_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
        names = [n for n in out.decode("utf-8").split("\0") if n]
        return [REPO_ROOT / n for n in names if (REPO_ROOT / n).is_file()]
    except (OSError, subprocess.SubprocessError):
        files = []
        for root, dirs, filenames in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            files.extend(Path(root) / f for f in filenames if f != ".env")
        return files


def _local_real_secrets() -> list[str]:
    """读取本机真实的端点地址（如果有），以及其中较长的路径片段。只在内存中使用。"""
    values: list[str] = []
    env_file = REPO_ROOT / ".env"
    file_env = parse_env_file(env_file) if env_file.is_file() else {}
    for name in (ENV_HTTP, ENV_WSS):
        v = (os.environ.get(name) or file_env.get(name) or "").strip()
        if not v:
            continue
        values.append(v.rstrip("/"))
        values.extend(seg for seg in v.split("/") if len(seg) >= 16 and "." not in seg)
    return values


def test_no_endpoints_or_keys_in_repo() -> None:
    files = _repo_files()
    assert files, "没有找到任何文件，扫描逻辑可能有问题"
    real = _local_real_secrets()
    problems: list[str] = []
    for path in files:
        if path.resolve() == Path(__file__).resolve():
            continue  # 本文件包含规则本身
        try:
            text = path.read_text("utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # 二进制文件
        for lineno, rule in scan_text(text, real):
            problems.append(f"{path.relative_to(REPO_ROOT)}:{lineno} 命中规则「{rule}」")
    assert not problems, "发现疑似密钥/端点地址（内容已隐藏）：\n" + "\n".join(problems)


def test_env_file_is_ignored_and_example_has_no_values() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text("utf-8").splitlines()
    assert ".env" in [line.strip() for line in gitignore]
    tracked = {p.relative_to(REPO_ROOT).as_posix() for p in _repo_files()}
    assert ".env" not in tracked
    example = parse_env_file(REPO_ROOT / ".env.example")
    assert set(example) == {ENV_HTTP, ENV_WSS}
    assert all(v == "" for v in example.values()), ".env.example 只能写变量名，不能写值"


# ---- 扫描规则自身的测试：确认能抓到典型泄露，也不会误伤正常内容 ----


@pytest.mark.parametrize(
    "leak",
    [
        "url = 'https://abc-def.solana-mainnet." + _QN + ".pro/" + "0123456789abcdef0123/'",
        "wss://abc-def.solana-mainnet." + _QN + ".pro/" + "a1b2c3d4e5f6a7b8",
        "https://rpc.example.com/?api" + "-key=" + "ABCDEFGHIJKLMNOP1234",
        "https://x-mainnet.example.com/v2/" + "a" * 32,
        "[" + ",".join(["12"] * 64) + "]",
        "private" + "_key = '5Jabc'",
        "seed" + '_phrase: "word word"',
        "-----BEGIN RSA PRIVATE " + "KEY-----",
    ],
)
def test_scanner_catches_leaks(leak: str) -> None:
    assert scan_text(leak), "规则没有抓到这种泄露形式"


@pytest.mark.parametrize(
    "ok",
    [
        "QN_HTTP_URL=",
        "https://<端点名>.solana-mainnet." + _QN + ".pro/<密钥>/",
        "https://ipfs.io/ipfs/QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG",
        "https://api.dexscreener.com/latest/dex/tokens/So11111111111111111111111111111111111111112",
        "[1, 2, 3]",
        "private" + "_key = None",
        "签名者接口：私钥永远不进入策略层",
    ],
)
def test_scanner_allows_normal_content(ok: str) -> None:
    assert scan_text(ok) == []


def test_scanner_catches_local_real_secret() -> None:
    fake_real = "https://zz.example-rpc.test/" + "q" * 20
    assert scan_text("see " + fake_real, [fake_real])
