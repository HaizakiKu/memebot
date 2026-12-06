"""pump.fun 程序相关：地址配置、日志解析、事件提取。

数据从哪来：
1. logsSubscribe 推送的日志（只有日志文本，没有完整交易）
2. getTransaction 返回的完整交易（含日志和"内部指令"）

Anchor 程序发事件有两种方式（docs/VERIFICATION.md 有出处，并已用真实录制数据确认 pump 用哪种）：
- `emit!`：在日志里写一行 "Program data: <base64>"，内容 = 8 字节事件鉴别码 + Borsh 数据
- `emit_cpi!`：程序调用自己一次（自调用 CPI），指令数据 = 8 字节 EVENT_IX_TAG + 事件鉴别码 + 数据。
  这种只出现在完整交易的内部指令里，日志里看不到

日志的层级结构（Solana 运行时格式）：
    Program <程序地址> invoke [层级]
    Program log: ...
    Program data: <base64> [<base64> ...]
    Program <程序地址> consumed N of M compute units
    Program <程序地址> success  /  Program <程序地址> failed: <原因>
用一个栈跟踪"当前是哪个程序在输出"，只解码 pump 程序自己输出的 "Program data:"，
防止别的程序伪造同样格式的数据。日志过长时会被截断（出现 "Log truncated"），需标记。
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from memebot.chain.base58 import b58decode, is_valid_pubkey
from memebot.chain.idl import Decoded, Idl
from memebot.chain.pda import find_program_address
from memebot.core.types import TokenEvent

# Anchor 的 emit_cpi! 自调用指令前缀：anchor 源码 lang/src/event.rs 中
# EVENT_IX_TAG = 0x1d9acb512ea545e4，
# 指令数据里按小端序存放。出处见 docs/VERIFICATION.md，并已用真实录制数据核对。
EVENT_IX_TAG = (0x1D9ACB512EA545E4).to_bytes(8, "little")

_INVOKE = " invoke ["
_DATA_PREFIX = "Program data: "
_LOG_PREFIX = "Program log: "
_TRUNCATED = "Log truncated"


class PumpConfig(BaseModel):
    """pump.fun 相关地址（写在配置文件里，不在代码里硬编码；出处见 config.example.yaml 注释）。

    加载时会用 PDA 算法交叉核对：mint_authority / global / event_authority / fee_config
    必须能由 program_id（和 fee_program_id）推导出来，防止配置抄错。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    program_id: str
    fee_program_id: str
    mint_authority: str  # 只出现在建币交易中，用作 logsSubscribe 的 mentions
    global_account: str
    event_authority: str
    fee_config: str
    token_program: str  # 旧版 SPL Token 程序（create 建的币）
    token_2022_program: str  # Token-2022 程序（create_v2 建的币）
    # 关联代币账户（ATA）程序：用来推导"某钱包持有某币的账户地址"（阶段 2 的持仓检查用）
    associated_token_program: str
    idl_file: str = "pump_subset.json"
    fee_idl_file: str = "pump_fees_subset.json"

    @field_validator(
        "program_id",
        "fee_program_id",
        "mint_authority",
        "global_account",
        "event_authority",
        "fee_config",
        "token_program",
        "token_2022_program",
        "associated_token_program",
    )
    @classmethod
    def _pubkey(cls, v: str) -> str:
        if not is_valid_pubkey(v):
            raise ValueError("不是合法的 Solana 地址（Base58，32 字节）")
        return v

    @model_validator(mode="after")
    def _check_pdas(self) -> PumpConfig:
        expected = {
            "mint_authority": find_program_address([b"mint-authority"], self.program_id)[0],
            "global_account": find_program_address([b"global"], self.program_id)[0],
            "event_authority": find_program_address([b"__event_authority"], self.program_id)[0],
            "fee_config": find_program_address(
                [b"fee_config", self.program_id], self.fee_program_id
            )[0],
        }
        wrong = [k for k, v in expected.items() if getattr(self, k) != v]
        if wrong:
            raise ValueError(f"以下地址与 PDA 推导结果不一致，请核对配置：{', '.join(wrong)}")
        return self

    def bonding_curve_address(self, mint: str) -> str:
        """联合曲线账户地址 = PDA(["bonding-curve", mint], pump 程序)。"""
        return find_program_address([b"bonding-curve", mint], self.program_id)[0]


@dataclass
class ParsedLogs:
    """一笔交易日志的解析结果。"""

    events: list[Decoded] = field(default_factory=list)
    instructions: list[str] = field(default_factory=list)  # pump 输出的 "Instruction: Xxx"
    truncated: bool = False
    undecodable: int = 0  # pump 输出了但我们认不出的 "Program data:" 条数
    pump_failed: bool = False  # pump 程序的某次调用失败


def parse_logs(logs: Sequence[str] | None, program_id: str, idl: Idl) -> ParsedLogs:
    """解析一笔交易的日志，取出 pump 程序自己输出的事件。"""
    out = ParsedLogs()
    stack: list[str] = []
    for line in logs or ():
        if line.startswith(_TRUNCATED):
            out.truncated = True
            continue
        if line.startswith("Program ") and _INVOKE in line:
            stack.append(line[len("Program ") : line.index(_INVOKE)])
            continue
        if line.startswith(_DATA_PREFIX):
            if stack and stack[-1] == program_id:
                _decode_data_line(line[len(_DATA_PREFIX) :], idl, out)
            continue
        if line.startswith(_LOG_PREFIX):
            if stack and stack[-1] == program_id:
                msg = line[len(_LOG_PREFIX) :]
                if msg.startswith("Instruction: "):
                    out.instructions.append(msg[len("Instruction: ") :])
            continue
        if line.startswith("Program ") and (line.endswith(" success") or " failed" in line):
            prog = line[len("Program ") :].split(" ", 1)[0]
            if stack and stack[-1] == prog:
                stack.pop()
                if prog == program_id and " failed" in line:
                    out.pump_failed = True
    return out


def _decode_data_line(payload: str, idl: Idl, out: ParsedLogs) -> None:
    # 一行可能有多段 base64（用空格分隔），拼起来才是完整数据
    try:
        data = b"".join(base64.b64decode(part, validate=True) for part in payload.split())
    except (binascii.Error, ValueError):
        out.undecodable += 1
        return
    decoded = idl.decode_event(data) if len(data) >= 8 else None
    if decoded is None:
        out.undecodable += 1
    else:
        out.events.append(decoded)


def events_from_inner_instructions(
    tx: Mapping[str, Any], program_id: str, idl: Idl
) -> list[Decoded]:
    """从 getTransaction（encoding=json）的内部指令中取出 emit_cpi! 事件。

    条件：内部指令的程序是 pump 本身，且数据以 EVENT_IX_TAG 开头。
    """
    keys = account_keys(tx)
    events: list[Decoded] = []
    for group in (tx.get("meta") or {}).get("innerInstructions") or []:
        for ix in group.get("instructions", []):
            idx = ix.get("programIdIndex")
            if idx is None or idx >= len(keys) or keys[idx] != program_id:
                continue
            try:
                data = b58decode(ix.get("data", ""))
            except ValueError:
                continue
            if data[:8] == EVENT_IX_TAG:
                decoded = idl.decode_event(data[8:])
                if decoded is not None:
                    events.append(decoded)
    return events


def account_keys(tx: Mapping[str, Any]) -> list[str]:
    """交易涉及的全部账户（静态账户 + 地址查找表加载的账户），与 mentions 过滤的口径一致。"""
    message = tx.get("transaction", {}).get("message", {})
    keys = [
        k if isinstance(k, str) else k.get("pubkey", "") for k in message.get("accountKeys", [])
    ]
    loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(loaded.get("writable", [])) + list(loaded.get("readonly", []))


def token_event_from_create(
    ev: Decoded,
    *,
    source: str,
    detected_ts: float,
    signature: str | None,
    slot: int | None,
) -> TokenEvent:
    """把 CreateEvent 转成系统内部的 TokenEvent。"""
    if ev.name != "CreateEvent":
        raise ValueError(f"不是建币事件：{ev.name}")
    f = ev.fields
    raw: dict[str, Any] = {
        k: f[k]
        for k in (
            "uri",
            "bonding_curve",
            "user",
            "token_program",
            "is_mayhem_mode",
            "is_cashback_enabled",
            "quote_mint",
            "virtual_token_reserves",
            "virtual_sol_reserves",
            "virtual_quote_reserves",
            "real_token_reserves",
            "token_total_supply",
            "creator_fee_bps",
            "is_holder_reward",
            "depth",
        )
        if k in f
    }
    if ev.missing_fields:
        raw["missing_fields"] = list(ev.missing_fields)
    return TokenEvent(
        mint=f["mint"],
        source=source,
        detected_ts=detected_ts,
        symbol=str(f.get("symbol", "")),
        name=str(f.get("name", "")),
        creator=f.get("creator"),
        created_ts=float(f["timestamp"]) if f.get("timestamp") else None,
        signature=signature,
        slot=slot,
        raw=raw,
    )


def create_events(parsed: ParsedLogs | Iterable[Decoded]) -> list[Decoded]:
    events = parsed.events if isinstance(parsed, ParsedLogs) else list(parsed)
    return [e for e in events if e.name == "CreateEvent"]
