"""确认"测试禁止联网"的防护本身是生效的。"""

import socket

import pytest

from tests.conftest import NetworkAccessBlocked


def test_external_connect_is_blocked() -> None:
    # 203.0.113.0/24 是文档专用的保留地址段，永远不会是真实服务器
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(NetworkAccessBlocked):
            s.connect(("203.0.113.1", 443))
    finally:
        s.close()


def test_external_dns_is_blocked() -> None:
    with pytest.raises(NetworkAccessBlocked):
        socket.getaddrinfo("example.com", 443)


def test_localhost_is_allowed() -> None:
    # 本机地址允许解析（某些测试会在本机起假服务器）
    assert socket.getaddrinfo("127.0.0.1", 80)
