"""日志与脱敏。

QuickNode 的端点地址里含有密钥，**日志、报错、测试输出里绝不能出现完整地址**（需求 §2.4）。
这里做两层保护：
1. 任何看起来像网址的文本（http/https/ws/wss 开头）都会被改写成只剩域名，
   而且域名最前面那一段（QuickNode 里通常是你的端点名）也会被遮住：
   `https://<端点名>.solana-mainnet.quiknode.pro/<密钥>/` → `https://***.quiknode.pro/***`
2. 通过 `register_secret()` 登记过的密钥值（例如从 .env 读到的地址），
   即使以不像网址的形式出现（比如只出现了密钥那一段），也会被替换掉。

所有日志都经过 `RedactingFormatter` 输出；程序崩溃时的报错由 `install_excepthook()` 脱敏。
"""

from __future__ import annotations

import ipaddress
import logging
import re
import sys
import threading
import traceback
from types import TracebackType
from typing import TextIO
from urllib.parse import parse_qsl, urlsplit

# 匹配网址：协议 + :// + 一串非空白、非引号/括号的字符
_URL_RE = re.compile(r"(?i)\b(?:https?|wss?)://[^\s'\"<>()\[\]{}]+")

_MIN_SECRET_LEN = 8  # 太短的片段不当作密钥登记，避免误伤普通文字

_lock = threading.Lock()
_secrets: dict[str, str] = {}  # 密钥原文 → 替换文本


def _mask_host(host: str) -> str:
    """遮住主机名的最前面一段：a.b.example.com → ***.example.com；IP 和短域名原样保留。"""
    if not host:
        return "?"
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    return "***." + ".".join(labels[-2:])


def redact_url(url: str) -> str:
    """把一个网址改写成只剩（遮住部分的）域名。路径、参数、账号密码、端口全部去掉。"""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        scheme = parts.scheme.lower() or "?"
    except ValueError:
        return "<已脱敏的地址>"
    masked = f"{scheme}://{_mask_host(host)}"
    has_more = bool(parts.path.strip("/") or parts.query or parts.fragment)
    return masked + "/***" if has_more else masked


def register_secret(value: str | None) -> None:
    """登记一个需要在任何输出中隐藏的值（通常是从环境变量读到的端点地址）。"""
    if not value:
        return
    value = value.strip()
    if len(value) < _MIN_SECRET_LEN:
        return
    with _lock:
        if "://" in value:
            replacement = redact_url(value)
            _secrets[value] = replacement
            _secrets[value.rstrip("/")] = replacement
            try:
                parts = urlsplit(value)
            except ValueError:
                return
            if parts.hostname and len(parts.hostname) >= _MIN_SECRET_LEN:
                _secrets[parts.hostname] = _mask_host(parts.hostname)
            # 路径里的每一段、查询参数的值都可能是密钥
            for segment in parts.path.split("/"):
                if len(segment) >= _MIN_SECRET_LEN:
                    _secrets[segment] = "***"
            for _, v in parse_qsl(parts.query):
                if len(v) >= _MIN_SECRET_LEN:
                    _secrets[v] = "***"
            if parts.password and len(parts.password) >= _MIN_SECRET_LEN:
                _secrets[parts.password] = "***"
        else:
            _secrets[value] = "***"


def clear_secrets() -> None:
    """仅供测试使用：清空已登记的密钥。"""
    with _lock:
        _secrets.clear()


def redact_text(text: str) -> str:
    """对任意文本脱敏：先替换已登记的密钥，再把剩下的网址改写成只剩域名。"""
    if not text:
        return text
    return _URL_RE.sub(lambda m: redact_url(m.group(0)), redact_secrets(text))


def redact_secrets(text: str) -> str:
    """只替换已登记的密钥（端点地址等），不改动其他网址。

    用于事件日志：链上数据里的公开网址（如代币元数据 uri）要原样保留，重放才能与实时一致；
    但万一混进了密钥，必须替换掉。
    """
    if not text:
        return text
    with _lock:
        items = sorted(_secrets.items(), key=lambda kv: len(kv[0]), reverse=True)
    for secret, replacement in items:
        if secret in text:
            text = text.replace(secret, replacement)
    return text


def safe_str(obj: object) -> str:
    """把任意对象（常见是异常）转成脱敏后的字符串，用于写进数据库或报告。"""
    try:
        s = str(obj)
    except Exception:
        s = repr(type(obj))
    return redact_text(s)


class RedactingFormatter(logging.Formatter):
    """在日志输出前对整行文本（包括异常堆栈）做脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


_HANDLER_NAME = "memebot-redacting-handler"


def setup_logging(level: str | int = "INFO", stream: TextIO | None = None) -> logging.Logger:
    """配置根日志：所有输出都经过脱敏。重复调用不会重复添加处理器。"""
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        if h.get_name() == _HANDLER_NAME:
            root.removeHandler(h)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    # 第三方库的请求日志会带完整网址；虽然会被脱敏，但没必要刷屏
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return root


def _redacting_excepthook(
    exc_type: type[BaseException],
    exc: BaseException,
    tb: TracebackType | None,
) -> None:
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    sys.stderr.write(redact_text(text))


def install_excepthook() -> None:
    """程序崩溃时打印的报错也做脱敏。"""
    sys.excepthook = _redacting_excepthook


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
