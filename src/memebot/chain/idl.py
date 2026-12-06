"""按 Anchor IDL 解码链上数据（Borsh 格式，标准库实现）。

为什么按 IDL 解码而不是手写字段：程序升级时官方会更新 IDL，我们只需更新 IDL 文件，
不用改代码，也不会凭记忆写错字段（需求 §6：事件结构以官方 IDL 为准，不要硬编码）。

Borsh 规则（本项目用到的部分）：
- 整数：小端序。u8/u16/u32/u64/u128、i8/i16/i32/i64/i128
- bool：1 字节，0 或 1
- string：4 字节长度（u32）+ UTF-8 内容
- pubkey：32 字节（这里转成 Base58 文本）
- vec<T>：4 字节长度 + 逐个元素；option<T>：1 字节标记 + 元素；array[T; n]：n 个元素
- 枚举：1 字节变体编号 + 该变体的字段
- Anchor 的事件和账户数据前面有 8 字节"鉴别码"（discriminator），用来区分是哪种事件/账户

兼容旧数据：pump 程序升级时会在结构**末尾追加字段**。旧账户/旧事件更短，
缺少的尾部字段按官方说明读成 0 / false / 默认地址（见 PUMP_PROGRAM_README.md），
并在结果里标记 `missing_fields`。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from memebot.chain.base58 import b58encode

DEFAULT_PUBKEY = "11111111111111111111111111111111"

_INT_SIZES = {
    "u8": (1, False),
    "u16": (2, False),
    "u32": (4, False),
    "u64": (8, False),
    "u128": (16, False),
    "i8": (1, True),
    "i16": (2, True),
    "i32": (4, True),
    "i64": (8, True),
    "i128": (16, True),
}


class IdlError(ValueError):
    """IDL 内容或数据格式有问题。"""


class _OutOfData(Exception):
    """数据读完了（用于识别"旧版本数据缺少尾部字段"的情况）。"""


@dataclass(frozen=True)
class Decoded:
    """解码结果。"""

    name: str  # 事件名或账户类型名
    fields: dict[str, Any]
    missing_fields: tuple[str, ...] = ()  # 旧数据缺少、按默认值补齐的尾部字段
    extra_bytes: int = 0  # 数据比 IDL 描述的更长（程序新增了字段而 IDL 未更新）


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise _OutOfData
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos


@dataclass
class Idl:
    """一份 Anchor IDL（新格式，Anchor 0.30+）。"""

    raw: Mapping[str, Any]
    types: dict[str, Mapping[str, Any]] = field(init=False)
    events_by_disc: dict[bytes, str] = field(init=False)
    accounts_by_disc: dict[bytes, str] = field(init=False)
    account_disc_by_name: dict[str, bytes] = field(init=False)

    def __post_init__(self) -> None:
        self.types = {t["name"]: t for t in self.raw.get("types", [])}
        self.events_by_disc = {
            bytes(e["discriminator"]): e["name"] for e in self.raw.get("events", [])
        }
        self.accounts_by_disc = {
            bytes(a["discriminator"]): a["name"] for a in self.raw.get("accounts", [])
        }
        self.account_disc_by_name = {v: k for k, v in self.accounts_by_disc.items()}
        for disc in [*self.events_by_disc, *self.accounts_by_disc]:
            if len(disc) != 8:
                raise IdlError("鉴别码必须是 8 字节")

    # ---- 加载 ----

    @classmethod
    def from_file(cls, path: str | Path) -> Idl:
        return cls(json.loads(Path(path).read_text("utf-8")))

    @classmethod
    def from_package(cls, filename: str) -> Idl:
        """从 memebot/chain/idl_data/ 目录加载随项目提供的 IDL 文件。"""
        text = resources.files("memebot.chain.idl_data").joinpath(filename).read_text("utf-8")
        return cls(json.loads(text))

    @property
    def address(self) -> str:
        return str(self.raw.get("address", ""))

    # ---- 解码入口 ----

    def decode_event(self, data: bytes) -> Decoded | None:
        """解码一条事件数据（8 字节鉴别码 + 内容）。不认识的鉴别码返回 None。"""
        name = self.events_by_disc.get(bytes(data[:8]))
        if name is None:
            return None
        return self.decode_struct(name, data[8:])

    def decode_account(self, data: bytes, expected: str | None = None) -> Decoded:
        """解码账户数据。`expected` 给出时，鉴别码必须匹配该类型。"""
        name = self.accounts_by_disc.get(bytes(data[:8]))
        if name is None:
            raise IdlError("账户鉴别码不在 IDL 中")
        if expected is not None and name != expected:
            raise IdlError(f"账户类型不符：期望 {expected}，实际 {name}")
        return self.decode_struct(name, data[8:])

    def decode_struct(self, type_name: str, payload: bytes) -> Decoded:
        """按 IDL 中的结构体解码；容忍"旧数据缺少尾部字段"。"""
        t = self._type(type_name)
        if t["type"]["kind"] != "struct":
            raise IdlError(f"{type_name} 不是结构体")
        r = _Reader(payload)
        out: dict[str, Any] = {}
        missing: list[str] = []
        fields = t["type"].get("fields", [])
        for i, f in enumerate(fields):
            fname, ftype = _field_name_type(f, i)
            if missing:
                out[fname] = self._default(ftype)
                missing.append(fname)
                continue
            start = r.pos
            try:
                out[fname] = self._read(ftype, r)
            except _OutOfData:
                if start != len(payload):
                    raise IdlError(
                        f"{type_name}.{fname} 的数据不完整（在字段中间被截断）"
                    ) from None
                out[fname] = self._default(ftype)
                missing.append(fname)
        return Decoded(type_name, out, tuple(missing), r.remaining)

    # ---- 内部：按类型读取 ----

    def _type(self, name: str) -> Mapping[str, Any]:
        try:
            return self.types[name]
        except KeyError:
            raise IdlError(f"IDL 中没有类型 {name!r}") from None

    def _read(self, t: Any, r: _Reader) -> Any:
        if isinstance(t, str):
            if t in _INT_SIZES:
                size, signed = _INT_SIZES[t]
                return int.from_bytes(r.take(size), "little", signed=signed)
            if t == "bool":
                b = r.take(1)[0]
                if b > 1:
                    raise IdlError(f"bool 的取值只能是 0 或 1，实际为 {b}")
                return b == 1
            if t in ("pubkey", "publicKey"):
                return b58encode(r.take(32))
            if t == "string":
                n = int.from_bytes(r.take(4), "little")
                return r.take(n).decode("utf-8", errors="replace")
            if t == "bytes":
                n = int.from_bytes(r.take(4), "little")
                return r.take(n).hex()
            raise IdlError(f"不支持的基础类型 {t!r}")
        if "vec" in t:
            n = int.from_bytes(r.take(4), "little")
            return [self._read(t["vec"], r) for _ in range(n)]
        if "option" in t:
            tag = r.take(1)[0]
            if tag == 0:
                return None
            if tag == 1:
                return self._read(t["option"], r)
            raise IdlError(f"option 标记只能是 0 或 1，实际为 {tag}")
        if "array" in t:
            inner, n = t["array"]
            return [self._read(inner, r) for _ in range(int(n))]
        if "defined" in t:
            name = t["defined"]["name"] if isinstance(t["defined"], Mapping) else t["defined"]
            return self._read_defined(name, r)
        raise IdlError(f"不支持的类型描述 {t!r}")

    def _read_defined(self, name: str, r: _Reader) -> Any:
        td = self._type(name)["type"]
        if td["kind"] == "struct":
            fields = td.get("fields", [])
            if fields and isinstance(fields[0], str | Mapping) and not _is_named(fields[0]):
                return [self._read(f, r) for f in fields]  # 元组结构体
            return {f["name"]: self._read(f["type"], r) for f in fields}
        if td["kind"] == "enum":
            idx = r.take(1)[0]
            variants = td["variants"]
            if idx >= len(variants):
                raise IdlError(f"枚举 {name} 没有第 {idx} 个变体")
            v = variants[idx]
            vf = v.get("fields")
            if not vf:
                return v["name"]
            if _is_named(vf[0]):
                return {v["name"]: {f["name"]: self._read(f["type"], r) for f in vf}}
            return {v["name"]: [self._read(f, r) for f in vf]}
        raise IdlError(f"不支持的类型种类 {td['kind']!r}")

    def _default(self, t: Any) -> Any:
        """旧数据缺少的字段的默认值：0 / false / 默认地址 / 空。"""
        if isinstance(t, str):
            if t in _INT_SIZES:
                return 0
            return {"bool": False, "pubkey": DEFAULT_PUBKEY, "publicKey": DEFAULT_PUBKEY}.get(t, "")
        if "vec" in t:
            return []
        if "option" in t:
            return None
        if "array" in t:
            inner, n = t["array"]
            return [self._default(inner) for _ in range(int(n))]
        if "defined" in t:
            name = t["defined"]["name"] if isinstance(t["defined"], Mapping) else t["defined"]
            td = self._type(name)["type"]
            if td["kind"] == "struct":
                fields = td.get("fields", [])
                if fields and not _is_named(fields[0]):
                    return [self._default(f) for f in fields]
                return {f["name"]: self._default(f["type"]) for f in fields}
            return None
        return None


def _is_named(f: Any) -> bool:
    return isinstance(f, Mapping) and "name" in f and "type" in f


def _field_name_type(f: Any, i: int) -> tuple[str, Any]:
    if _is_named(f):
        return f["name"], f["type"]
    return str(i), f
