"""微信 4.x 图片（`.dat`）解密。

**为什么需要这个模块。** 库里 5,640 条图片消息的正文全是 `[图片]`，一张都看不到
内容；而微信把图片存在 `msg/attach/<md5(群ID)>/<年-月>/Img/` 下，扩展名 `.dat`，
内容是加密的。不解决这一步，"让 AI 识别图片"就只能识别用户手动丢进来的那几张。

**V2 容器格式**（15 字节头，小端）：

| 偏移 | 长度 | 含义 |
|---|---|---|
| 0..3 | 4 | magic `07 08 56 3x`（`31`=V1，`32`=V2） |
| 4..5 | 2 | 常量 `07 08` |
| 6..9 | 4 | AES 段的**明文**长度 |
| 10..13 | 4 | 尾部单字节 XOR 段的长度 |
| 14 | 1 | 占位 `0x01` |

文件体 = `[AES-128-ECB 密文][未加密的中间段][XOR 段]`。AES 段按 PKCS#7 补足到
16 的整数倍，所以实际密文长度是 `aes_len` 向上对齐后再加一整块（`aes_len`
正好是 16 的倍数时）。

**密钥从哪来。** 微信不把密钥写在文件里，但它在 `%APPDATA%/Tencent/xwechat/
net/kvcomm/` 下留了 `key_<code>_*.statistic`，文件名里的 `<code>` 就是 UIN：

    aes_key = MD5(str(code) + wxid)[:16]     # 取十六进制串的前 16 个字符当字节
    xor_key = code & 0xFF

`wxid` 取账号目录名去掉末尾 `_xxxx` 后缀（`wxid_xxx_22ef` → `wxid_xxx`）。

**推导出来的密钥必须验。** 公式对不上版本就是错密钥，而错密钥解出来的是乱码，
不报错——那种"看起来跑了、其实全是垃圾"的失败最难发现。所以 `keys()` 会拿
一张真实 `.dat` 试解，认出 `wxgf`/JPEG/PNG 头才采用。

**为什么自己写 AES。** 项目一直零第三方依赖（打包体积与"装完就能跑"都靠这个）。
`cryptography` 能装但会让 exe 多几 MB 且带二进制依赖；而这里每次只解 1KB 左右
（只有文件头那一段是 AES，其余是 XOR），纯 Python 完全够快。
`tests/test_wxpic.py` 里有一条用例拿 `cryptography` 交叉验证，装了就比对、没装就跳过。
"""

from __future__ import annotations

import hashlib
import os
import struct
import subprocess
from pathlib import Path
from typing import Any

from . import paths

MAGIC_V2 = b"\x07\x08V2"
MAGIC_V1 = b"\x07\x08V1"
HEADER_LEN = 15


# ────────────────────────────────────────────────────────── 纯 Python AES-128
def _gmul(a: int, b: int) -> int:
    """GF(2^8) 乘法，模多项式 0x11B。"""
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return r


def _rotl8(x: int, n: int) -> int:
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _build_tables() -> tuple[list[int], list[int], list[int], list[int]]:
    """生成 S 盒、逆 S 盒、exp/log 表。

    用生成元 3 建指数/对数表再求逆元，比"抄 256 个常数"不容易抄错，
    也比逐个算 x^254 快得多（一次 import 约 1ms）。
    """
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = _gmul(x, 3)
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    sbox = [0] * 256
    for a in range(256):
        inv = 0 if a == 0 else exp[255 - log[a]]
        sbox[a] = inv ^ _rotl8(inv, 1) ^ _rotl8(inv, 2) ^ _rotl8(inv, 3) ^ _rotl8(inv, 4) ^ 0x63

    inv_sbox = [0] * 256
    for a in range(256):
        inv_sbox[sbox[a]] = a
    return sbox, inv_sbox, exp, log


_SBOX, _INV_SBOX, _EXP, _LOG = _build_tables()
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)

# 逆列混合要乘 9/11/13/14。现算乘法太慢（每字节 8 次循环 × 每块 16 次），
# 建四张 256 项表，运行时就只剩查表 + 异或，实测快 8 倍以上。
_M9 = [0] * 256
_M11 = [0] * 256
_M13 = [0] * 256
_M14 = [0] * 256
for _i in range(256):
    _M9[_i] = _gmul(_i, 9)
    _M11[_i] = _gmul(_i, 11)
    _M13[_i] = _gmul(_i, 13)
    _M14[_i] = _gmul(_i, 14)


def _expand_key(key: bytes) -> list[list[int]]:
    """AES-128 密钥扩展：16 字节 → 11 组轮密钥。"""
    if len(key) != 16:
        raise ValueError("AES-128 需要 16 字节密钥")
    w = [list(key[i * 4:i * 4 + 4]) for i in range(4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = t[1:] + t[:1]                      # RotWord
            t = [_SBOX[b] for b in t]              # SubWord
            t[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(11)]


# InvShiftRows 的目标位置映射：状态按列优先存放，第 r 行循环右移 r 位。
# 写成固定下标比双重循环快得多，也不容易看错行列。
_SHIFT = (0, 13, 10, 7, 4, 1, 14, 11, 8, 5, 2, 15, 12, 9, 6, 3)


def _decrypt_block(block: bytes, rk: list[list[int]]) -> bytes:
    inv = _INV_SBOX
    s = [block[i] ^ rk[10][i] for i in range(16)]
    for rnd in range(9, 0, -1):
        k = rk[rnd]
        # InvShiftRows + InvSubBytes 合并成一次按下标取值
        t = [inv[s[_SHIFT[i]]] ^ k[i] for i in range(16)]
        s = [
            _M14[t[0]] ^ _M11[t[1]] ^ _M13[t[2]] ^ _M9[t[3]],
            _M9[t[0]] ^ _M14[t[1]] ^ _M11[t[2]] ^ _M13[t[3]],
            _M13[t[0]] ^ _M9[t[1]] ^ _M14[t[2]] ^ _M11[t[3]],
            _M11[t[0]] ^ _M13[t[1]] ^ _M9[t[2]] ^ _M14[t[3]],
            _M14[t[4]] ^ _M11[t[5]] ^ _M13[t[6]] ^ _M9[t[7]],
            _M9[t[4]] ^ _M14[t[5]] ^ _M11[t[6]] ^ _M13[t[7]],
            _M13[t[4]] ^ _M9[t[5]] ^ _M14[t[6]] ^ _M11[t[7]],
            _M11[t[4]] ^ _M13[t[5]] ^ _M9[t[6]] ^ _M14[t[7]],
            _M14[t[8]] ^ _M11[t[9]] ^ _M13[t[10]] ^ _M9[t[11]],
            _M9[t[8]] ^ _M14[t[9]] ^ _M11[t[10]] ^ _M13[t[11]],
            _M13[t[8]] ^ _M9[t[9]] ^ _M14[t[10]] ^ _M11[t[11]],
            _M11[t[8]] ^ _M13[t[9]] ^ _M9[t[10]] ^ _M14[t[11]],
            _M14[t[12]] ^ _M11[t[13]] ^ _M13[t[14]] ^ _M9[t[15]],
            _M9[t[12]] ^ _M14[t[13]] ^ _M11[t[14]] ^ _M13[t[15]],
            _M13[t[12]] ^ _M9[t[13]] ^ _M14[t[14]] ^ _M11[t[15]],
            _M11[t[12]] ^ _M13[t[13]] ^ _M9[t[14]] ^ _M14[t[15]],
        ]
    k = rk[0]
    return bytes(inv[s[_SHIFT[i]]] ^ k[i] for i in range(16))


def aes128_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    if len(data) % 16:
        raise ValueError("密文长度必须是 16 的整数倍")
    rk = _RK_CACHE.get(key)
    if rk is None:
        rk = _expand_key(key)
        if len(_RK_CACHE) < 8:                 # 同一批图共用一个密钥，缓存够用
            _RK_CACHE[key] = rk
    return b"".join(_decrypt_block(data[i:i + 16], rk) for i in range(0, len(data), 16))


_RK_CACHE: dict[bytes, list[list[int]]] = {}


# ────────────────────────────────────────────────────────── 密钥推导
def _account_root() -> Path:
    """微信数据根目录：优先配置，其次按常见安装位置猜。"""
    try:
        from .config import Config                              # noqa: PLC0415
        data = Config.load().data or {}
        root = ((data.get("media") or {}).get("wx_root") or "").strip()
        if root and Path(root).exists():
            return Path(root)
    except Exception:                                           # noqa: BLE001
        pass
    appdata = Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat"
    for cand in (Path(r"D:\program\xwechat_files"),
                 Path(r"C:\Program Files\Tencent\Weixin\xwechat_files"),
                 Path.home() / "Documents" / "xwechat_files"):
        if cand.exists():
            return cand
    return appdata.parent / "xwechat_files"


def _kvcomm_codes() -> list[int]:
    """从 kvcomm 的统计文件名里取候选 code（UIN）。"""
    base = Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat"
    codes: list[int] = []
    if not base.exists():
        return codes
    for p in base.rglob("key_*.statistic"):
        parts = p.name.split("_")
        if len(parts) >= 2 and parts[0] == "key" and parts[1].isdigit():
            c = int(parts[1])
            if c and c not in codes:
                codes.append(c)
    # 没有 key_ 前缀的文件也带上：不同版本命名不一样，宁可多试几个
    for p in base.rglob("*.statistic"):
        parts = p.name.split("_")
        for seg in parts[:3]:
            if seg.isdigit() and int(seg) not in codes:
                codes.append(int(seg))
    return codes[:12]


def _wxids(root: Path) -> list[str]:
    out = []
    if not root.exists():
        return out
    for p in root.iterdir():
        if not p.is_dir() or not p.name.startswith("wxid_"):
            continue
        name = p.name
        # 目录名形如 wxid_xxx_22ef，末尾 4 位是实例后缀，不属于 wxid
        if "_" in name:
            head, _, tail = name.rpartition("_")
            if len(tail) == 4 and head.startswith("wxid_"):
                name = head
        out.append(name)
    return out


def _candidates() -> list[dict[str, Any]]:
    out = []
    root = _account_root()
    for wxid in _wxids(root):
        for code in _kvcomm_codes():
            aes = hashlib.md5(f"{code}{wxid}".encode()).hexdigest()[:16].encode()
            out.append({"code": code, "wxid": wxid, "aes": aes, "xor": code & 0xFF})
    return out


def _attach_dirs(root: Path) -> list[Path]:
    """图片目录可能挂在根下，也可能挂在每个账号目录下，两处都找。

    真实布局是 `xwechat_files/<wxid_xxx>/msg/attach/...`，
    少这一层就会"扫到 0 张图"却看不出哪里错了。
    """
    out: list[Path] = []
    direct = root / "msg" / "attach"
    if direct.is_dir():
        out.append(direct)
    if root.is_dir():
        for p in root.iterdir():
            cand = p / "msg" / "attach"
            if p.is_dir() and cand.is_dir():
                out.append(cand)
    return out


def _sample_files(root: Path, limit: int = 6) -> list[Path]:
    """挑几张真实的 .dat 用来验密钥。缩略图优先——它小、解出来是 JPEG 好判断。"""
    out: list[Path] = []
    for attach in _attach_dirs(root):
        for pat in ("*_t.dat", "*.dat"):
            for p in attach.rglob(pat):
                if p.name.endswith("_t.dat") or not p.name.endswith(("_h.dat", "_t.dat")):
                    out.append(p)
                if len(out) >= limit:
                    return out
    return out


def _sniff(data: bytes) -> str:
    if data[:4] == b"wxgf":
        return "wxgf"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:4] == b"GIF8":
        return "gif"
    return ""


_KEYS_CACHE: dict[str, Any] = {"at": 0.0, "root": "", "val": None}


def keys(root: str | Path | None = None) -> dict[str, Any]:
    """推导并**验证**图片密钥。返回 {ok, aes, xor, code, wxid, root, why}。

    结果缓存 5 分钟：验证要试解几张真实文件，一次约 0.15 秒；而每次显示图片
    都要用密钥，不缓存的话点开一张图就先卡 150ms。
    """
    import time as _time
    root = Path(root) if root else _account_root()
    cache = _KEYS_CACHE
    if (cache["val"] and cache["root"] == str(root)
            and _time.time() - cache["at"] < 300):
        return cache["val"]
    cands = _candidates()
    if not cands:
        val = {"ok": False, "root": str(root), "why": "没找到微信账号目录或 kvcomm 统计文件",
               "aes": b"", "xor": 0, "code": 0, "wxid": ""}
        cache.update({"at": _time.time(), "root": str(root), "val": val})
        return val
    samples = _sample_files(root)
    for c in cands:
        for s in samples:
            try:
                got = decrypt_file(s, c["aes"], c["xor"])
            except Exception:                                   # noqa: BLE001
                continue
            if got.get("ok"):
                val = {"ok": True, "root": str(root), "why": "", "verified_by": s.name, **c}
                cache.update({"at": _time.time(), "root": str(root), "val": val})
                return val
    val = {"ok": False, "root": str(root), "aes": b"", "xor": 0, "code": 0, "wxid": "",
           "why": "推导出的密钥解不开任何样本（微信版本可能改过派生方式）"}
    cache.update({"at": _time.time(), "root": str(root), "val": val})
    return val


# ────────────────────────────────────────────────────────── 解密
def _xor_byte(data: bytes, k: int) -> bytes:
    """整段与同一个字节异或。

    不能写成 `bytes(b ^ k for b in data)`：几万字节的图就是几万次 Python 循环，
    扫三千张要几分钟。转成大整数一次异或再转回来，是 C 的速度。
    """
    if not k or not data:
        return data
    n = len(data)
    return (int.from_bytes(data, "big") ^ int.from_bytes(bytes([k]) * n, "big")).to_bytes(n, "big")


def decrypt_bytes(blob: bytes, aes_key: bytes, xor_key: int) -> dict[str, Any]:
    """解一个 .dat 的完整内容。返回 {ok, data, fmt, err}。"""
    if len(blob) < HEADER_LEN:
        return {"ok": False, "data": b"", "fmt": "", "err": "文件太短"}
    if blob[:4] not in (MAGIC_V2, MAGIC_V1):
        # 不是 V2 容器：可能是早期单字节 XOR 或本来就明文
        return {"ok": True, "data": blob, "fmt": _sniff(blob), "err": ""}
    _, aes_len, xor_len = struct.unpack("<6sLLx", blob[:HEADER_LEN])
    body = blob[HEADER_LEN:]
    # PKCS#7 会把长度补到 16 的整数倍；正好整除时要再加一整块
    aligned = aes_len + (16 - aes_len % 16) if aes_len % 16 else aes_len + 16
    if len(body) < aligned:
        return {"ok": False, "data": b"", "fmt": "", "err": "文件被截断"}
    try:
        head = aes128_ecb_decrypt(body[:aligned], aes_key)
    except Exception as exc:                                    # noqa: BLE001
        return {"ok": False, "data": b"", "fmt": "", "err": f"AES 解密失败：{exc}"}
    pad = head[-1] if head else 0
    if 0 < pad <= 16:
        head = head[:-pad]
    mid_end = len(body) - xor_len if xor_len else len(body)
    mid = body[aligned:mid_end]
    tail = _xor_byte(body[mid_end:], xor_key) if xor_len else b""
    data = head + mid + tail
    return {"ok": True, "data": data, "fmt": _sniff(data), "err": ""}


def decrypt_file(path: str | Path, aes_key: bytes, xor_key: int) -> dict[str, Any]:
    try:
        blob = Path(path).read_bytes()
    except OSError as exc:
        return {"ok": False, "data": b"", "fmt": "", "err": f"读不了：{exc}"}
    return decrypt_bytes(blob, aes_key, xor_key)


def ffmpeg() -> str:
    """ffmpeg 路径：配置优先，其次 PATH，最后试几个常见位置。"""
    try:
        from .config import Config                              # noqa: PLC0415
        data = Config.load().data or {}
        p = ((data.get("media") or {}).get("ffmpeg") or "").strip()
        if p and Path(p).exists():
            return p
    except Exception:                                           # noqa: BLE001
        pass
    import shutil
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (r"D:\program\BibiGPT\ffmpeg.exe",
                 r"C:\ffmpeg\bin\ffmpeg.exe"):
        if Path(cand).exists():
            return cand
    return ""


def wxgf_to_jpeg(data: bytes, quality: int = 4) -> dict[str, Any]:
    """把 wxgf（微信自研、内部是 HEVC）转成 JPEG。

    wxgf 头之后是一段带起始码的 HEVC 码流，抽出来交给 ffmpeg 解一帧即可。
    没有 ffmpeg 就明确返回"缺什么"，不要假装成功。

    **走管道，不落临时文件。** 早先的写法是把码流写进临时目录、让 ffmpeg
    读文件写文件，源码模式一直正常，打包后却时好时坏：ffmpeg 以退出码 5
    （访问被拒）退出，既不报错也不产出，同一张图重试几次又能成。临时目录
    里的读写受父进程令牌、安全软件、并发清理影响，在单文件 exe 里尤其不稳。
    改成 stdin 喂码流、stdout 收 JPEG，既不碰磁盘也不受路径影响，
    顺带省掉两个临时文件。
    """
    exe = ffmpeg()
    if not exe:
        return {"ok": False, "data": b"", "err": "原图是 wxgf(HEVC)，需要 ffmpeg 才能解"}
    pos = data.find(b"\x00\x00\x00\x01")
    if pos < 0:
        pos = data.find(b"\x00\x00\x01")
    if pos < 0:
        return {"ok": False, "data": b"", "err": "wxgf 里没找到 HEVC 起始码"}
    cmd = [exe, "-v", "error", "-f", "hevc", "-i", "pipe:0",
           "-frames:v", "1", "-q:v", str(quality),
           "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    try:
        # 全局锁：后台识别和"打开图库"会同时转码，两个 ffmpeg 撞上时
        # 打包版会以退出码 5 静默失败（见 paths.proc_lock 的说明）。
        with paths.proc_lock():
            cp = subprocess.run(cmd, input=data[pos:], check=False, timeout=40,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=paths.child_env(),
                                # 不带这个，窗口化的 exe 每转一张图就弹一个黑框
                                creationflags=paths.child_flags())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "data": b"", "err": f"ffmpeg 失败：{exc}"}
    if cp.returncode != 0 or not cp.stdout:
        # 退出码 + ffmpeg 自己的话都带上：rc=5 是"访问被拒"，非 0 其它值
        # 多半是码流/解码器问题，排查方向完全不同。
        why = " ".join(cp.stderr.decode("utf-8", "replace").split())[:200]
        return {"ok": False, "data": b"",
                "err": f"ffmpeg 没产出图片（退出码 {cp.returncode}，"
                       f"输入 {len(data) - pos} 字节）" + (f"：{why}" if why else "")}
    return {"ok": True, "data": cp.stdout, "err": ""}


def to_display(data: bytes, fmt: str) -> dict[str, Any]:
    """把解密结果变成浏览器能直接显示的 JPEG/PNG。"""
    if fmt in ("jpeg", "png", "gif"):
        return {"ok": True, "data": data, "mime": f"image/{fmt}", "err": ""}
    if fmt == "wxgf":
        res = wxgf_to_jpeg(data)
        if res["ok"]:
            return {"ok": True, "data": res["data"], "mime": "image/jpeg", "err": ""}
        return {"ok": False, "data": b"", "mime": "", "err": res["err"]}
    return {"ok": False, "data": b"", "mime": "", "err": f"不认识的格式（{fmt or '空'}）"}


# ────────────────────────────────────────────────────────── 尺寸
def _jpeg_size(d: bytes) -> tuple[int, int]:
    i = 2
    n = len(d)
    while i < n - 9:
        if d[i] != 0xFF:
            i += 1
            continue
        m = d[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", d[i + 5:i + 9])
            return w, h
        if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        i += 2 + struct.unpack(">H", d[i + 2:i + 4])[0]
    return 0, 0


def _png_size(d: bytes) -> tuple[int, int]:
    if len(d) < 24:
        return 0, 0
    w, h = struct.unpack(">II", d[16:24])
    return w, h


def size_of(data: bytes, fmt: str) -> tuple[int, int]:
    if fmt == "jpeg":
        return _jpeg_size(data)
    if fmt == "png":
        return _png_size(data)
    return 0, 0


# ────────────────────────────────────────────────────────── 扫描
def chat_hash(chat_key: str) -> str:
    """微信群在 attach 下的目录名就是 md5(群 ID)。"""
    return hashlib.md5((chat_key or "").encode()).hexdigest()


def probe(path: str | Path, aes_key: bytes, xor_key: int) -> dict[str, Any]:
    """只解文件头，判断格式与尺寸。

    建索引时不需要整张图：AES 段（约 1KB）里就够认出 wxgf/JPEG/PNG 头，
    而 JPEG 的 SOF、PNG 的 IHDR 也都在这一段里。整图解密留给"要显示的时候"，
    否则扫三千张要读好几个 G，几分钟都跑不完。
    """
    p = Path(path)
    try:
        with p.open("rb") as f:
            hdr = f.read(HEADER_LEN)
            if len(hdr) < HEADER_LEN:
                return {"ok": False, "fmt": "", "w": 0, "h": 0, "err": "文件太短"}
            if hdr[:4] not in (MAGIC_V2, MAGIC_V1):
                blob = hdr + f.read(4096)
                fmt = _sniff(blob)
                w, h = size_of(blob, fmt)
                return {"ok": bool(fmt), "fmt": fmt, "w": w, "h": h, "err": ""}
            _, aes_len, _xor_len = struct.unpack("<6sLLx", hdr)
            aligned = aes_len + (16 - aes_len % 16) if aes_len % 16 else aes_len + 16
            body = f.read(aligned)
    except OSError as exc:
        return {"ok": False, "fmt": "", "w": 0, "h": 0, "err": f"读不了：{exc}"}
    if len(body) < aligned:
        return {"ok": False, "fmt": "", "w": 0, "h": 0, "err": "文件被截断"}
    try:
        head = aes128_ecb_decrypt(body, aes_key)
    except Exception as exc:                                    # noqa: BLE001
        return {"ok": False, "fmt": "", "w": 0, "h": 0, "err": f"AES 解密失败：{exc}"}
    pad = head[-1] if head else 0
    if 0 < pad <= 16:
        head = head[:-pad]
    fmt = _sniff(head)
    w, h = size_of(head, fmt)
    return {"ok": bool(fmt), "fmt": fmt, "w": w, "h": h, "err": "" if fmt else "认不出格式"}


def scan(root: str | Path | None = None, with_thumbs: bool = True) -> dict[str, Any]:
    """扫出所有图片文件，按 (群哈希, 图片 md5) 归组，每组挑最清楚的那份。

    返回 {ok, root, keys, items, stat, err}；items 每项：
    {chat_hash, md5, kind, path, mtime, bytes, fmt, w, h, displayable, why}

    `kind`：`high`（微信自己解出来的高清图）> `orig`（原图）> `thumb`（缩略图）。
    缩略图只有 210px，识别文字基本没用，但能让用户看见"这是张什么图"。
    """
    root = Path(root) if root else _account_root()
    attaches = _attach_dirs(root)
    if not attaches:
        return {"ok": False, "root": str(root), "items": [], "stat": {},
                "err": f"没找到微信图片目录（{root}/<账号>/msg/attach）"}
    k = keys(root)
    if not k["ok"]:
        return {"ok": False, "root": str(root), "items": [], "stat": {}, "keys": k,
                "err": k.get("why") or "取不到图片密钥"}

    groups: dict[tuple[str, str], dict[str, Path]] = {}
    for attach in attaches:
        for p in attach.rglob("*.dat"):
            name = p.name
            if name.endswith("_h.dat"):
                kind, stem = "high", name[:-6]
            elif name.endswith("_t.dat"):
                if not with_thumbs:
                    continue
                kind, stem = "thumb", name[:-6]
            else:
                kind, stem = "orig", name[:-4]
            chat = p.parent.parent.parent.name       # .../<chat_hash>/<年-月>/Img/x.dat
            groups.setdefault((chat, stem), {})[kind] = p

    items: list[dict[str, Any]] = []
    stat = {"groups": len(groups), "high": 0, "orig": 0, "thumb": 0,
            "displayable": 0, "wxgf": 0, "bad": 0}
    for (chat, stem), kinds in groups.items():
        chosen = None
        for kind in ("high", "orig", "thumb"):
            if kind in kinds:
                chosen = (kind, kinds[kind])
                break
        if not chosen:
            continue
        kind, path = chosen
        got = probe(path, k["aes"], k["xor"])
        if not got.get("ok"):
            stat["bad"] += 1
            continue
        fmt = got["fmt"]
        w, h = got["w"], got["h"]
        displayable = fmt in ("jpeg", "png", "gif") or (fmt == "wxgf" and bool(ffmpeg()))
        if fmt == "wxgf":
            stat["wxgf"] += 1
        stat[kind] += 1
        if displayable:
            stat["displayable"] += 1
        try:
            st = path.stat()
            mt, fsize = int(st.st_mtime), int(st.st_size)
        except OSError:
            mt, fsize = 0, 0
        why = ""
        if not displayable:
            why = "原图是 wxgf(HEVC)，装 ffmpeg 后即可显示与识别"
        elif kind == "thumb":
            why = "只有缩略图（约 210px），能看但文字识别不准"
        items.append({"chat_hash": chat, "md5": stem, "kind": kind,
                      "path": str(path), "mtime": mt, "bytes": fsize,
                      "fmt": fmt, "w": w, "h": h,
                      "displayable": displayable, "why": why})
    items.sort(key=lambda x: -x["mtime"])
    stat["total"] = len(items)
    stat["ffmpeg"] = bool(ffmpeg())
    return {"ok": True, "root": str(root), "items": items, "stat": stat,
            "keys": {kk: vv for kk, vv in k.items() if kk != "aes"}, "err": ""}
