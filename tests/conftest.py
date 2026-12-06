"""全局测试配置。

最重要的一件事：**禁止测试访问真实网络**（需求 §2.6）。
这里把 socket 的连接和 DNS 解析函数替换掉，只允许连本机（127.0.0.1 / ::1 / unix socket）。
任何测试只要试图连外网，就会立刻报错，而不是悄悄地发出请求。
"""

from __future__ import annotations

import socket

import pytest

_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


class NetworkAccessBlocked(RuntimeError):
    """测试中试图访问外部网络时抛出。"""


def _is_local(address: object) -> bool:
    # unix socket 的地址是字符串路径；TCP 的地址是 (host, port, ...) 元组
    if isinstance(address, str | bytes):
        return True
    if isinstance(address, tuple) and address:
        return str(address[0]) in _ALLOWED_HOSTS
    return False


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self: socket.socket, address: object) -> None:
        if not _is_local(address):
            raise NetworkAccessBlocked(f"测试禁止访问外部网络: {address!r}")
        return real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: object) -> int:
        if not _is_local(address):
            raise NetworkAccessBlocked(f"测试禁止访问外部网络: {address!r}")
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        h = host.decode() if isinstance(host, bytes) else host
        if h is not None and str(h) not in _ALLOWED_HOSTS:
            raise NetworkAccessBlocked(f"测试禁止解析外部域名: {h!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
