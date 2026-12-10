"""微信图片解密：`wxpic.py` 的地基测试。

这个模块最怕的不是"报错"，而是"不报错但解错了"——密钥错一位、补足长度差一块，
解出来都是乱码，`ok` 仍然是 True，图库会安静地把 5,886 张图全存成打不开的文件。
所以这里不测"跑通"，测的是**逐字节对得上**：

1. **AES 实现本身**。拿 FIPS-197 附录 C.1 的标准向量验单块解密；
   再用同一套原语写一个加密器，验证"解(加(x)) == x"——加密器本身也拿标准向量
   验过，否则两个错的东西互相抵消也能"通过"。
2. **容器切分**。V2 头里 `aes_len` 是**明文**长度，密文要按 PKCS#7 补足，
   正好整除时还要多加一整块。这两条各来一个用例，因为差一块的时候
   解出来是"前半段对、后半段错"，肉眼极难发现。
3. **不是容器就别硬解**。早期文件或用户手动丢进来的图本来就是明文，
   这时候必须原样返回，不能因为认不出 magic 就报失败。
"""

from __future__ import annotations

import hashlib
import struct
import tempfile
import unittest
from pathlib import Path

from qunyu import wxpic

# FIPS-197 附录 C.1（AES-128）
FIPS_KEY = bytes(range(16))
FIPS_PT = bytes.fromhex("00112233445566778899aabbccddeeff")
FIPS_CT = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")


def _enc_block(block: bytes, rk: list[list[int]]) -> bytes:
    """测试用的单块加密。只用 `wxpic` 里的 S 盒与 GF 乘法，不另建一套表。"""
    s = [block[i] ^ rk[0][i] for i in range(16)]
    for rnd in range(1, 11):
        # ShiftRows：状态按列优先存，第 r 行左移 r 位
        s = [wxpic._SBOX[s[(i % 4) + 4 * ((i // 4 + i % 4) % 4)]] for i in range(16)]
        if rnd != 10:                                   # 最后一轮不做列混合
            t: list[int] = []
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                g = wxpic._gmul
                t += [g(a[0], 2) ^ g(a[1], 3) ^ a[2] ^ a[3],
                      a[0] ^ g(a[1], 2) ^ g(a[2], 3) ^ a[3],
                      a[0] ^ a[1] ^ g(a[2], 2) ^ g(a[3], 3),
                      g(a[0], 3) ^ a[1] ^ a[2] ^ g(a[3], 2)]
            s = t
        s = [s[i] ^ rk[rnd][i] for i in range(16)]
    return bytes(s)


def _encrypt(data: bytes, key: bytes) -> bytes:
    rk = wxpic._expand_key(key)
    assert len(data) % 16 == 0
    return b"".join(_enc_block(data[i:i + 16], rk) for i in range(0, len(data), 16))


def make_dat(payload: bytes, aes_len: int, xor_len: int,
             key: bytes = FIPS_KEY, xork: int = 0x5A) -> bytes:
    """按 V2 格式拼一个 .dat，模拟微信写出来的样子。"""
    cut = len(payload) - xor_len if xor_len else len(payload)
    head, mid, tail = payload[:aes_len], payload[aes_len:cut], payload[cut:]
    pad = 16 - len(head) % 16 or 16                   # PKCS#7：整除时补一整块
    enc = _encrypt(head + bytes([pad]) * pad, key)
    tail = wxpic._xor_byte(tail, xork)
    return struct.pack("<6sLLx", b"\x07\x08V2", aes_len, xor_len) + enc + mid + tail


def fake_jpeg(w: int, h: int) -> bytes:
    """最小 JPEG 头：SOI + SOF0，只够 `_jpeg_size` 读出尺寸。"""
    return (b"\xff\xd8" + b"\xff\xc0" + struct.pack(">H", 11) + b"\x08"
            + struct.pack(">HH", h, w) + b"\x03" + b"\x00" * 9 + b"\xff\xd9")


class AesTest(unittest.TestCase):
    def test_fips197_vector(self):
        self.assertEqual(wxpic.aes128_ecb_decrypt(FIPS_CT, FIPS_KEY), FIPS_PT)

    def test_round_trip_through_own_encryptor(self):
        """加密器也过一遍标准向量，否则"两边一起错"也会让下面几条绿着。"""
        self.assertEqual(_encrypt(FIPS_PT, FIPS_KEY), FIPS_CT)
        for n in (16, 48, 256):
            raw = bytes((i * 37 + 11) & 0xFF for i in range(n))
            self.assertEqual(wxpic.aes128_ecb_decrypt(_encrypt(raw, FIPS_KEY), FIPS_KEY), raw)

    def test_rejects_bad_length(self):
        with self.assertRaises(ValueError):
            wxpic.aes128_ecb_decrypt(FIPS_CT + b"\x00", FIPS_KEY)
        with self.assertRaises(ValueError):
            wxpic._expand_key(b"short")

    def test_cross_check_with_cryptography(self):
        """装了 `cryptography` 就逐组比对，没装就跳过。

        自己写的 AES 只被自己的加密器验过，等于没验——标准向量只有一组，
        只覆盖"全零密钥 + 固定明文"。这里用真实库随机比对 60 组。
        """
        try:
            from cryptography.hazmat.primitives.ciphers import (Cipher, algorithms,
                                                                modes)
        except ImportError:
            self.skipTest("没装 cryptography")
        for i in range(60):
            key = hashlib.sha256(f"k{i}".encode()).digest()[:16]
            raw = hashlib.sha256(f"p{i}".encode()).digest() * (1 + i % 3)
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            want = dec.update(raw) + dec.finalize()
            self.assertEqual(wxpic.aes128_ecb_decrypt(raw, key), want, f"第 {i} 组")


class ContainerTest(unittest.TestCase):
    def test_aligned_payload(self):
        """aes_len 正好是 16 的倍数——最容易少解一块的情况。"""
        payload = fake_jpeg(1080, 1920) + b"MIDDLE" * 5 + b"TAILTAILTA"
        blob = make_dat(payload, aes_len=32, xor_len=10)
        got = wxpic.decrypt_bytes(blob, FIPS_KEY, 0x5A)
        self.assertTrue(got["ok"], got["err"])
        self.assertEqual(got["data"], payload)
        self.assertEqual(got["fmt"], "jpeg")

    def test_unaligned_payload(self):
        payload = fake_jpeg(210, 210) + b"XYZ" * 7
        blob = make_dat(payload, aes_len=21, xor_len=0)
        got = wxpic.decrypt_bytes(blob, FIPS_KEY, 0x5A)
        self.assertTrue(got["ok"], got["err"])
        self.assertEqual(got["data"], payload)

    def test_wrong_key_gives_garbage_not_error(self):
        """错密钥不报错——所以 `keys()` 必须靠"认不认得出图头"来验，不能靠返回值。"""
        blob = make_dat(fake_jpeg(100, 100), aes_len=30, xor_len=0)
        got = wxpic.decrypt_bytes(blob, b"0123456789abcdef", 0x5A)
        self.assertTrue(got["ok"])
        self.assertEqual(got["fmt"], "")

    def test_truncated_is_refused(self):
        blob = make_dat(fake_jpeg(100, 100), aes_len=30, xor_len=0)
        got = wxpic.decrypt_bytes(blob[:wxpic.HEADER_LEN + 8], FIPS_KEY, 0x5A)
        self.assertFalse(got["ok"])
        self.assertIn("截断", got["err"])

    def test_too_short(self):
        self.assertFalse(wxpic.decrypt_bytes(b"\x07\x08V2", FIPS_KEY, 0)["ok"])

    def test_plain_file_passes_through(self):
        """认不出 magic 的原样返回：用户手动丢进来的图不能因为"不是容器"就失败。"""
        raw = fake_jpeg(64, 64)
        got = wxpic.decrypt_bytes(raw, FIPS_KEY, 0)
        self.assertTrue(got["ok"])
        self.assertEqual(got["data"], raw)
        self.assertEqual(got["fmt"], "jpeg")


class ProbeTest(unittest.TestCase):
    """建索引时只解头部，所以 `probe` 必须和 `decrypt_bytes` 得出一样的结论。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_size_from_header_only(self):
        payload = fake_jpeg(1080, 1920) + b"\x00" * 3000
        p = self.tmp / "a_t.dat"
        p.write_bytes(make_dat(payload, aes_len=40, xor_len=16))
        got = wxpic.probe(p, FIPS_KEY, 0x5A)
        self.assertTrue(got["ok"], got["err"])
        self.assertEqual((got["fmt"], got["w"], got["h"]), ("jpeg", 1080, 1920))

    def test_png_size(self):
        payload = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                   + struct.pack(">II", 640, 480) + b"\x08\x02\x00\x00\x00")
        p = self.tmp / "b_h.dat"
        p.write_bytes(make_dat(payload, aes_len=len(payload), xor_len=0))
        got = wxpic.probe(p, FIPS_KEY, 0x5A)
        self.assertEqual((got["fmt"], got["w"], got["h"]), ("png", 640, 480))

    def test_plain_file_probe(self):
        p = self.tmp / "c.dat"
        p.write_bytes(fake_jpeg(320, 240))
        got = wxpic.probe(p, FIPS_KEY, 0)
        self.assertEqual((got["ok"], got["w"], got["h"]), (True, 320, 240))


class MiscTest(unittest.TestCase):
    def test_sniff(self):
        cases = [(b"wxgf\x00\x00", "wxgf"), (b"\xff\xd8\xff\xe0", "jpeg"),
                 (b"\x89PNG\r\n", "png"), (b"GIF89a", "gif"), (b"????", "")]
        for raw, want in cases:
            self.assertEqual(wxpic._sniff(raw), want, raw)

    def test_chat_hash_is_md5_of_chat_key(self):
        key = "12345678@chatroom"
        self.assertEqual(wxpic.chat_hash(key), hashlib.md5(key.encode()).hexdigest())

    def test_xor_byte(self):
        self.assertEqual(wxpic._xor_byte(b"\x01\x02\x03", 0xFF), b"\xfe\xfd\xfc")
        self.assertEqual(wxpic._xor_byte(b"\x01\x02", 0), b"\x01\x02")
        self.assertEqual(wxpic._xor_byte(b"", 0x33), b"")

    def test_to_display_passes_images_and_refuses_unknown(self):
        self.assertEqual(wxpic.to_display(b"\x89PNG", "png")["mime"], "image/png")
        self.assertFalse(wxpic.to_display(b"??", "")["ok"])

    def test_wxids_strips_instance_suffix(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "wxid_abc123_22ef").mkdir()
        (tmp / "all_users").mkdir()
        self.assertEqual(wxpic._wxids(tmp), ["wxid_abc123"])


if __name__ == "__main__":
    unittest.main()
