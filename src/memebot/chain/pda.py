"""程序派生地址（PDA）推导（标准库实现）。

PDA 是由"种子 + 程序地址"算出来的地址，例如：
- pump.fun 的联合曲线账户 = PDA(["bonding-curve", 币的 mint], pump 程序)
- 关联代币账户（ATA）= PDA([持有人, 代币程序, mint], ATA 程序)

算法（Solana 官方定义，见 docs/VERIFICATION.md 的出处）：
    对 bump 从 255 往下试：
        h = sha256(种子1 + 种子2 + ... + [bump] + 程序地址 + "ProgramDerivedAddress")
        如果 h 不是 ed25519 曲线上的点，就是 PDA（这样它就不可能有私钥）
判断"是否在曲线上"需要一点有限域数学：把 32 字节当作压缩点的 y 坐标，
看 x² = (y² − 1) / (d·y² + 1) 在模 p 下是否有平方根。

正确性用官方文档给出的地址验证（pump Global 账户地址），
并用真实录制数据验证（建币事件里的联合曲线地址）。
"""

from __future__ import annotations

import hashlib

from memebot.chain.base58 import b58encode, decode_pubkey

_P = 2**255 - 19  # ed25519 的素数域
_D = (-121665 * pow(121666, _P - 2, _P)) % _P  # 曲线参数 d
_PDA_MARKER = b"ProgramDerivedAddress"
MAX_SEED_LEN = 32
MAX_SEEDS = 16


def is_on_curve(point: bytes) -> bool:
    """32 字节是否能解压成 ed25519 曲线上的点（与 curve25519-dalek 的 decompress 一致）。"""
    if len(point) != 32:
        raise ValueError("点必须是 32 字节")
    y = (int.from_bytes(point, "little") & ((1 << 255) - 1)) % _P
    y2 = y * y % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    if v == 0:
        return u == 0
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return True
    # 欧拉判别法：x2 是平方数 ⇔ x2^((p-1)/2) ≡ 1 (mod p)
    return pow(x2, (_P - 1) // 2, _P) == 1


def _seed_bytes(seed: bytes | str) -> bytes:
    """种子可以是字节，或 Base58 地址文本（会解码成 32 字节）。"""
    if isinstance(seed, str):
        return decode_pubkey(seed)
    return seed


def create_program_address(seeds: list[bytes | str], program_id: str) -> str | None:
    """用给定种子（已含 bump）算地址；若落在曲线上则返回 None。"""
    raw_seeds = [_seed_bytes(s) for s in seeds]
    if len(raw_seeds) > MAX_SEEDS or any(len(s) > MAX_SEED_LEN for s in raw_seeds):
        raise ValueError("种子数量或长度超出限制")
    h = hashlib.sha256(b"".join(raw_seeds) + decode_pubkey(program_id) + _PDA_MARKER).digest()
    return None if is_on_curve(h) else b58encode(h)


def find_program_address(seeds: list[bytes | str], program_id: str) -> tuple[str, int]:
    """推导 PDA：返回 (地址, bump)。"""
    for bump in range(255, -1, -1):
        addr = create_program_address([*seeds, bytes([bump])], program_id)
        if addr is not None:
            return addr, bump
    raise ValueError("找不到有效的 PDA（理论上几乎不可能）")


def associated_token_address(
    owner: str, mint: str, token_program: str, associated_token_program: str
) -> str:
    """关联代币账户（ATA）地址：PDA([owner, token_program, mint], ATA 程序)。"""
    addr, _ = find_program_address([owner, token_program, mint], associated_token_program)
    return addr
