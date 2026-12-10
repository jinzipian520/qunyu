"""读微信 4.x 加密库：正确的页布局、HMAC 判据、逐页解密。

这里有两个容易搞错、而且错了会得出"密钥不对"结论的地方：

1. **页 1 的文件头被 salt 覆盖了。** SQLCipher 把 16 字节随机 salt 放在页 1 开头，
   正好盖住 `SQLite format 3\\0`。所以"解密第一块应该得到文件头"是错的——
   解出来的第一块其实是 SQLite 头部的第 16..31 字节（页大小、WAL 标志、
   每页保留字节数）。用这个当判据会把正确密钥判成错误。
2. **判据只能用 HMAC。** SQLCipher4：mac_key = PBKDF2-SHA512(enc_key, salt^0x3A, 2, 32)，
   HMAC-SHA512 覆盖 page1[16:page_size-64] 再加 4 字节小端页码，与 page1[-64:] 比对。
   对上就是 2^-512 的巧合，可以当成充分条件。

页布局（page_size 4096，reserve 80 = IV 16 + HMAC 64）：
    页 1:  salt(16) | enc(plain[16:4016]) | IV(16) | HMAC(64)
    其他:  enc(plain[0:4016])            | IV(16) | HMAC(64)
还原时，页 1 补回 `SQLite format 3\\0` 作为前 16 字节，尾部 80 字节补零。
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import struct
from dataclasses import dataclass
from pathlib import Path

PAGE_SIZE = 4096
SALT_SZ = 16
IV_SZ = 16
HMAC_SZ = 64
RESERVE = IV_SZ + HMAC_SZ          # 80
CT_END = PAGE_SIZE - RESERVE       # 4016：加密区右边界
SQLITE_HDR = b"SQLite format 3\x00"


def salt_of(page1: bytes) -> bytes:
    return page1[:SALT_SZ]


def mac_key_of(enc_key: bytes, salt: bytes) -> bytes:
    """SQLCipher4 的 HMAC 密钥：salt 异或 0x3A 后只做 2 轮 PBKDF2。"""
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)


def verify_page_hmac(enc_key: bytes, page1: bytes, pgno: int = 1) -> bool:
    if len(page1) < PAGE_SIZE:
        return False
    mac_key = mac_key_of(enc_key, salt_of(page1))
    data = page1[SALT_SZ:CT_END + IV_SZ]        # 密文 + IV
    stored = page1[PAGE_SIZE - HMAC_SZ:PAGE_SIZE]
    h = hmac_mod.new(mac_key, data, hashlib.sha512)
    h.update(struct.pack("<I", pgno))
    return h.digest() == stored


def decrypt_page(raw_page: bytes, enc_key: bytes, pgno: int) -> bytes:
    """解一页，返回标准 SQLite 页（尾部保留区补零）。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if len(raw_page) < PAGE_SIZE:
        return b""
    if pgno == 1:
        body = raw_page[SALT_SZ:CT_END]          # 4000 字节
        iv = raw_page[CT_END:CT_END + IV_SZ]
        prefix = SQLITE_HDR
    else:
        body = raw_page[0:CT_END]
        iv = raw_page[CT_END:CT_END + IV_SZ]
        prefix = b""
    if len(body) % 16:
        return b""
    d = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
    plain = d.update(body) + d.finalize()
    return (prefix + plain).ljust(PAGE_SIZE, b"\x00")


@dataclass
class DecryptStats:
    pages: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    hmac_ok: bool = False
    wal_pages: int = 0


def decrypt_database(src: str | Path, dst: str | Path, enc_key: bytes,
                     progress=None) -> DecryptStats:
    """把加密库整库解成标准 SQLite 文件。先校验第 1 页 HMAC，不对就直接失败。"""
    src, dst = Path(src), Path(dst)
    data = src.read_bytes()
    page1 = data[:PAGE_SIZE]
    if not verify_page_hmac(enc_key, page1):
        raise ValueError(f"{src.name}: 密钥与页 1 HMAC 不匹配，密钥可能不属于这个库")

    stats = DecryptStats(bytes_in=len(data))
    dst.parent.mkdir(parents=True, exist_ok=True)
    out = bytearray()
    total = len(data) // PAGE_SIZE
    for i in range(total):
        pgno = i + 1
        page = decrypt_page(data[i * PAGE_SIZE:(i + 1) * PAGE_SIZE], enc_key, pgno)
        if not page:
            raise ValueError(f"{src.name}: 第 {pgno} 页解密失败")
        out += page
        stats.pages += 1
        if progress and i % 2000 == 0:
            progress(f"{src.name} {pgno}/{total}")
    dst.write_bytes(out)
    stats.bytes_out = len(out)
    stats.hmac_ok = True
    return stats


# ---------------------------------------------------------------- WAL 追加

WAL_MAGIC = (0x377F0682, 0x377F0683)
WAL_HDR = 32
FRAME_HDR = 24


def wal_path_of(src: str | Path) -> Path:
    src = Path(src)
    return src.with_name(src.name + "-wal")


def patch_from_wal(dst: str | Path, wal: str | Path, enc_key: bytes) -> int:
    """把 -wal 里已提交的页叠回解出来的库副本，返回叠加的页数。

    只解主库是不够的：微信用 WAL 模式，最近几十条消息往往还躺在 -wal 里，
    主库文件要等 checkpoint 才会更新。不叠 WAL 的话，界面上永远"差一截"，
    用户会以为软件坏了——这跟密钥没取到是两码事。

    只叠加到最后一条 commit 记录（frame 头里 dbsize != 0 的那帧）为止，
    避免读到还没提交的中间态。
    """
    dst, wal = Path(dst), Path(wal)
    if not wal.exists() or wal.stat().st_size <= WAL_HDR:
        return 0
    blob = wal.read_bytes()
    magic = int.from_bytes(blob[0:4], "big")
    if magic not in WAL_MAGIC:
        return 0
    page_size = int.from_bytes(blob[8:12], "big")
    if page_size != PAGE_SIZE:
        return 0
    # WAL 头里的 salt 标识"本代"帧。checkpoint 之后旧帧还在文件里但 salt 变了，
    # 若把它们一起叠回去，会拿几十条已被覆盖的旧页盖掉新页——表现为
    # "malformed database schema / invalid rootpage"，很容易误判成密钥或解密错。
    hdr_salt1 = int.from_bytes(blob[16:20], "big")
    hdr_salt2 = int.from_bytes(blob[20:24], "big")

    frames: list[tuple[int, bytes, int]] = []
    pos = WAL_HDR
    while pos + FRAME_HDR + PAGE_SIZE <= len(blob):
        pgno = int.from_bytes(blob[pos:pos + 4], "big")
        dbsize = int.from_bytes(blob[pos + 4:pos + 8], "big")
        salt1 = int.from_bytes(blob[pos + 8:pos + 12], "big")
        salt2 = int.from_bytes(blob[pos + 12:pos + 16], "big")
        if salt1 != hdr_salt1 or salt2 != hdr_salt2:
            break
        frames.append((pgno, blob[pos + FRAME_HDR:pos + FRAME_HDR + PAGE_SIZE], dbsize))
        pos += FRAME_HDR + PAGE_SIZE
    if not frames:
        return 0

    last_commit = -1
    for i, (_, _, dbsize) in enumerate(frames):
        if dbsize:
            last_commit = i
    if last_commit < 0:
        return 0
    committed = frames[:last_commit + 1]
    final_pages = frames[last_commit][2]

    with dst.open("r+b") as f:
        applied = 0
        for pgno, raw, _ in committed:
            if pgno <= 0:
                continue
            plain = decrypt_page(raw, enc_key, pgno)
            if not plain:
                continue
            f.seek((pgno - 1) * PAGE_SIZE)
            f.write(plain)
            applied += 1
        # 库可能被 WAL 撑大：文件头里的页数不同步，SQLite 会忽略尾部新页
        if final_pages > 0:
            expected = final_pages * PAGE_SIZE
            if dst.stat().st_size < expected:
                f.truncate(expected)
            f.seek(28)
            f.write(final_pages.to_bytes(4, "big"))
    return applied


def decrypt_database_fresh(src: str | Path, dst: str | Path, enc_key: bytes,
                           progress=None) -> DecryptStats:
    """整库解密 + WAL 叠加，得到"此刻"的数据库快照。"""
    stats = decrypt_database(src, dst, enc_key, progress=progress)
    stats.wal_pages = patch_from_wal(dst, wal_path_of(src), enc_key)
    return stats
