"""验证 WAL 叠加：造一个符合 SQLCipher 页格式的加密库 + WAL，看暂存页能否读回来。

不依赖真实微信库，也不靠"跑一次看起来没错"。做法是把一份明文 SQLite 逐页加密成
SQLCipher 的样子，再用另一份"多了几行"的库生成同代 WAL 帧，最后要求叠加后的副本
在**可用区**（前 4016 字节）与后者逐页一致。

注意：断言只比可用区，不比每页尾部 80 字节。真实加密库的尾部是 IV+HMAC，
SQLite 自己不使用；而测试用的明文库里这部分是构造过程留下的空洞，
拿它比对会把"机制对不对"变成"尾巴填什么"，测试就失去意义了。
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import os
import sqlite3
import struct
import tempfile
import unittest

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from qunyu.collectors.wechat_db import (
    CT_END,
    IV_SZ,
    PAGE_SIZE,
    SALT_SZ,
    SQLITE_HDR,
    decrypt_database_fresh,
    mac_key_of,
)


def encrypt_page(plain: bytes, key: bytes, pgno: int, salt: bytes, iv: bytes) -> bytes:
    """decrypt_page 的逆运算，严格按 SQLCipher 页布局。"""
    assert len(plain) == PAGE_SIZE and len(iv) == IV_SZ and len(salt) == SALT_SZ
    if pgno == 1:
        assert plain[:SALT_SZ] == SQLITE_HDR
        body = plain[SALT_SZ:CT_END]
    else:
        body = plain[:CT_END]
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(body) + enc.finalize()
    data = ct + iv
    mac = hmac_mod.new(mac_key_of(key, salt), data + struct.pack("<I", pgno),
                       hashlib.sha512).digest()
    return (salt if pgno == 1 else b"") + data + mac


def _pages(path: str) -> list[bytes]:
    with open(path, "rb") as f:
        blob = f.read()
    return [blob[i:i + PAGE_SIZE] for i in range(0, len(blob), PAGE_SIZE)]


def build_encrypted_db(src_plain: str, dst_enc: str, key: bytes, salt: bytes) -> None:
    out = bytearray()
    for i, page in enumerate(_pages(src_plain), start=1):
        out += encrypt_page(page, key, i, salt, os.urandom(IV_SZ))
    with open(dst_enc, "wb") as f:
        f.write(out)


def build_wal(old_plain: str, new_plain: str, path: str, key: bytes,
              salt: bytes, seq: int = 7) -> int:
    """把 new 相对 old 变化过的页写成同代 WAL 帧，返回帧数。"""
    old, new = _pages(old_plain), _pages(new_plain)
    changed = [(i + 1, p) for i, p in enumerate(new) if i >= len(old) or p != old[i]]
    s1, s2 = int.from_bytes(salt[0:4], "big"), int.from_bytes(salt[4:8], "big")
    hdr = (struct.pack(">IIII", 0x377F0682, 3007000, PAGE_SIZE, seq)
           + struct.pack(">II", s1, s2) + b"\x00" * 8)
    frames = bytearray()
    for n, (pgno, page) in enumerate(changed, start=1):
        enc = encrypt_page(page, key, pgno, salt, os.urandom(IV_SZ))
        commit = len(new) if n == len(changed) else 0
        frames += struct.pack(">IIII", pgno, commit, s1, s2) + b"\x00" * 8 + enc
    with open(path, "wb") as f:
        f.write(hdr + bytes(frames))
    return len(changed)


def _make_plain_db(path: str, rows: int) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA page_size=4096")
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("CREATE TABLE t(a TEXT)")
    c.executemany("INSERT INTO t VALUES(?)", [(f"第{i}条",) for i in range(rows)])
    c.commit()
    c.close()


def _usable(page: bytes) -> bytes:
    return page[SALT_SZ:CT_END] if page[:SALT_SZ] == SQLITE_HDR else page[:CT_END]


class WalOverlayTest(unittest.TestCase):
    def test_overlay_brings_pages_still_in_wal(self):
        tmp = tempfile.mkdtemp()
        old_db, new_db = os.path.join(tmp, "o.db"), os.path.join(tmp, "n.db")
        _make_plain_db(old_db, 1)
        _make_plain_db(new_db, 40)

        key, salt = os.urandom(32), os.urandom(SALT_SZ)
        enc = os.path.join(tmp, "message_0.db")
        build_encrypted_db(old_db, enc, key, salt)
        frames = build_wal(old_db, new_db, enc + "-wal", key, salt)
        self.assertGreater(frames, 0)

        copy = os.path.join(tmp, "copy.db")
        stats = decrypt_database_fresh(enc, copy, key)
        self.assertEqual(stats.wal_pages, frames)

        got = _pages(copy)
        want = _pages(new_db)
        self.assertEqual(len(got), len(want), "WAL 把库撑大后，文件长度必须跟上")
        for i, (g, w) in enumerate(zip(got, want), start=1):
            self.assertEqual(_usable(g), _usable(w), f"第 {i} 页没叠对")

        # 文件头里的页数也要同步，否则 SQLite 会忽略尾部新增页
        self.assertEqual(int.from_bytes(got[0][28:32], "big"), len(want))

    def test_stale_wal_generation_is_ignored(self):
        """checkpoint 之后旧代的帧不能叠回去，否则会把新页盖成旧页。"""
        tmp = tempfile.mkdtemp()
        old_db, new_db = os.path.join(tmp, "o.db"), os.path.join(tmp, "n.db")
        _make_plain_db(old_db, 1)
        _make_plain_db(new_db, 5)

        key, salt = os.urandom(32), os.urandom(SALT_SZ)
        enc = os.path.join(tmp, "m.db")
        build_encrypted_db(old_db, enc, key, salt)
        build_wal(old_db, new_db, enc + "-wal", key, salt)

        with open(enc + "-wal", "rb") as f:
            blob = bytearray(f.read())
        blob[16:24] = os.urandom(8)                    # 模拟上一代 WAL
        with open(enc + "-wal", "wb") as f:
            f.write(bytes(blob))

        copy = os.path.join(tmp, "c.db")
        stats = decrypt_database_fresh(enc, copy, key)
        self.assertEqual(stats.wal_pages, 0)
        self.assertEqual(_usable(_pages(copy)[1]), _usable(_pages(old_db)[1]))

    def test_wrong_key_rejected_before_writing(self):
        tmp = tempfile.mkdtemp()
        plain = os.path.join(tmp, "p.db")
        _make_plain_db(plain, 2)
        enc = os.path.join(tmp, "k.db")
        build_encrypted_db(plain, enc, os.urandom(32), os.urandom(SALT_SZ))
        with self.assertRaises(ValueError):
            decrypt_database_fresh(enc, os.path.join(tmp, "x.db"), os.urandom(32))


if __name__ == "__main__":
    unittest.main(verbosity=2)
