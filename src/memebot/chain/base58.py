"""Base58 编解码（标准库实现）。

Solana 的地址（公钥，32 字节）和交易签名（64 字节）都用 Base58 文本表示。
字母表与比特币相同：去掉了容易看混的 0、O、I、l。

正确性用真实录制数据验证（见 tests/test_chain_base58.py）：
把链上返回的地址解码成字节再编码回去，必须得到完全相同的文本。
"""

from __future__ import annotations

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_INDEX = {c: i for i, c in enumerate(ALPHABET)}


def b58encode(data: bytes) -> str:
    """字节 → Base58 文本。开头的每个 0 字节对应一个字符 "1"。"""
    n = int.from_bytes(data, "big")
    chars: list[str] = []
    while n:
        n, r = divmod(n, 58)
        chars.append(ALPHABET[r])
    leading_zeros = len(data) - len(data.lstrip(b"\0"))
    return "1" * leading_zeros + "".join(reversed(chars))


def b58decode(text: str) -> bytes:
    """Base58 文本 → 字节。遇到字母表之外的字符会报错。"""
    n = 0
    for c in text:
        try:
            n = n * 58 + _INDEX[c]
        except KeyError:
            raise ValueError(f"不是合法的 Base58 字符：{c!r}") from None
    leading_ones = len(text) - len(text.lstrip("1"))
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * leading_ones + body


def decode_pubkey(text: str) -> bytes:
    """解码一个 Solana 地址，并确认它正好是 32 字节。"""
    raw = b58decode(text)
    if len(raw) != 32:
        raise ValueError(f"Solana 地址应为 32 字节，实际 {len(raw)} 字节")
    return raw


def is_valid_pubkey(text: str) -> bool:
    try:
        decode_pubkey(text)
    except ValueError:
        return False
    return True
