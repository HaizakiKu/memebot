"""日志脱敏测试：日志和报错里不能出现完整端点地址（需求 §2.4、§15）。

注意：这里用的都是虚构的地址，不是任何真实端点。
"""

import io
import logging
import subprocess
import sys
from collections.abc import Iterator

import pytest

from memebot.core import logging as mlog

# 虚构的端点：主机名第一段模拟"端点名"，路径模拟"密钥"
FAKE_HOST = "fake-endpoint-name.solana-mainnet.example-rpc.test"
FAKE_TOKEN = "0123456789abcdef0123456789abcdef"
FAKE_HTTP = f"https://{FAKE_HOST}/{FAKE_TOKEN}/"
FAKE_WSS = f"wss://{FAKE_HOST}/{FAKE_TOKEN}/"


@pytest.fixture(autouse=True)
def _clean_secrets() -> Iterator[None]:
    mlog.clear_secrets()
    yield
    mlog.clear_secrets()


def _assert_clean(text: str) -> None:
    assert FAKE_TOKEN not in text
    assert "fake-endpoint-name" not in text
    assert FAKE_HTTP not in text


def test_redact_url_keeps_only_domain() -> None:
    assert mlog.redact_url(FAKE_HTTP) == "https://***.example-rpc.test/***"
    assert mlog.redact_url("https://api.dexscreener.com") == "https://***.dexscreener.com"
    assert mlog.redact_url("https://example.com/") == "https://example.com"
    assert mlog.redact_url("wss://user:pw@h.example.com:8900/x?api-key=abc") == (
        "wss://***.example.com/***"
    )
    assert mlog.redact_url("http://127.0.0.1:8899/abc") == "http://127.0.0.1/***"


def test_redact_text_without_registration() -> None:
    """即使没有登记，任何网址也会被改写成只剩域名。"""
    out = mlog.redact_text(f"连接失败：{FAKE_WSS} 超时")
    _assert_clean(out)
    assert "***.example-rpc.test" in out


def test_registered_secret_hidden_even_without_scheme() -> None:
    mlog.register_secret(FAKE_HTTP)
    out = mlog.redact_text(f"token={FAKE_TOKEN} host={FAKE_HOST}")
    _assert_clean(out)


def test_logger_output_is_redacted() -> None:
    buf = io.StringIO()
    mlog.setup_logging("DEBUG", stream=buf)
    mlog.register_secret(FAKE_HTTP)
    log = logging.getLogger("memebot.test")
    log.info("请求 %s", FAKE_HTTP)
    try:
        raise ConnectionError(f"无法连接 {FAKE_WSS}")
    except ConnectionError:
        log.exception("出错了")
    text = buf.getvalue()
    _assert_clean(text)
    assert "***.example-rpc.test" in text
    assert "出错了" in text


def test_safe_str_redacts_exceptions() -> None:
    err = RuntimeError(f"Client error '429' for url '{FAKE_HTTP}'")
    _assert_clean(mlog.safe_str(err))


def test_crash_output_is_redacted() -> None:
    """程序崩溃时打印到终端的报错，也不能有完整地址。"""
    code = (
        "from memebot.core.logging import install_excepthook\n"
        "install_excepthook()\n"
        f"raise RuntimeError('boom {FAKE_HTTP}')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert "boom" in proc.stderr
    _assert_clean(proc.stderr)
