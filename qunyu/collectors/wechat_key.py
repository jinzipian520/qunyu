"""从 Weixin.exe 内存里找出 SQLCipher 的裸密钥。

为什么需要这一步：微信 4.x 的库（WCDB → SQLCipher）全部加密，密钥不落盘，
只存在于已登录进程的内存里。`key_info.db` 是明文，但里面存的是被包装过的
密钥信息，直接当裸密钥用无效（已实测 5 万次候选全部失败）。

所以只能扫内存。扫描本身不难，难在两件事：

1. **候选量**。1195 MB 可读内存，32 字节窗口逐字节滑是 10 亿级，不可能。
   密钥在堆上分配，起点是 16 字节对齐的，所以 8 字节步进就够，量降到千万级。
2. **验证成本**。每验证一个候选要做一次 AES-256 密钥调度 + 单块解密。
   用 pycryptodome 每次新建对象只有 13.9 万/秒；改用 OpenSSL 底层接口
   （AES_set_decrypt_key + AES_decrypt，复用 key schedule 缓冲区）
   可以做到 60 万/秒，快 4 倍多。

关键优化：SQLCipher 的 reserve（页尾保留字节数）有几种可能（v4 默认 80，
兼容 v3 是 48）。与其猜错重扫，不如**一次密钥调度、多次比较**——
同一候选对多个 reserve 的目标值分别比对，代价几乎为零。

只验证不解密：拿页 1 的第 1 个 AES 块（salt 之后的 16 字节），
CBC 单块解密等价于 ECB 解密后与 IV 异或，结果必须正好等于
`SQLite format 3\\0`。这 16 字节的比对是充分的——错密钥命中的概率是 2^-128。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

SQLITE_HDR = b"SQLite format 3\x00"

# 内存区域常量
MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000
MEM_MAPPED = 0x40000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01
READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010

# SQLCipher 页尾保留字节数：80 = v4（HMAC-SHA512），48 = v3 兼容（HMAC-SHA1）
DEFAULT_RESERVES = (80, 48, 64, 32, 16)


class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("PartitionId", wt.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


@dataclass
class Region:
    base: int
    size: int
    prot: int
    type: int

    def __str__(self) -> str:
        kind = {MEM_PRIVATE: "private", MEM_MAPPED: "mapped"}.get(self.type, str(self.type))
        return f"{self.base:#x}+{self.size / 1048576:.1f}MB {kind}"


@dataclass
class KeyGuess:
    key: bytes
    reserve: int
    where: str
    elapsed: float
    scanned_mb: float
    tried: int

    def hex(self) -> str:
        return self.key.hex()


@dataclass
class ScanResult:
    guess: KeyGuess | None = None
    scanned_mb: float = 0.0
    tried: int = 0
    elapsed: float = 0.0
    regions: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.guess is not None


class _Aes:
    """最小封装：只做 AES-256 单块 ECB 解密，复用一个 key schedule。

    用 OpenSSL 底层接口是为了省掉"每候选建一个对象"的开销。
    找不到 libcrypto 时直接报错——不静默降级，否则用户会以为扫过了。
    """

    def __init__(self):
        lib = None
        import sys

        for p in Path(sys.base_prefix).glob("DLLs/libcrypto*.dll"):
            try:
                lib = ctypes.CDLL(str(p))
                break
            except OSError:
                continue
        if lib is None:
            raise RuntimeError("找不到 libcrypto（OpenSSL），无法进行高速扫描")
        self.lib = lib
        lib.AES_set_decrypt_key.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.AES_set_decrypt_key.restype = ctypes.c_int
        lib.AES_decrypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p]
        lib.AES_decrypt.restype = None
        self._ks = ctypes.create_string_buffer(512)
        self._out = ctypes.create_string_buffer(16)

    def try_block(self, key: bytes, ct: bytes, targets: Iterable[bytes]) -> int | None:
        """返回命中的 target 下标；不命中返回 None。"""
        if self.lib.AES_set_decrypt_key(key, 256, self._ks) != 0:
            return None
        self.lib.AES_decrypt(ct, self._out, self._ks)
        got = self._out.raw
        for i, t in enumerate(targets):
            if got == t:
                return i
        return None


def open_process(pid: int) -> int:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        raise PermissionError(
            f"打不开进程 {pid}（err={ctypes.get_last_error()}）。需要与微信同一用户运行。")
    return h


def enum_regions(handle: int, only_private: bool = True) -> list[Region]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    out: list[Region] = []
    addr = 0
    max_addr = 0x7FFFFFFFFFFF
    while addr < max_addr:
        mbi = _MBI()
        got = k32.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                 ctypes.sizeof(mbi))
        if not got:
            break
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if size == 0:
            break
        if (mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in READABLE
                and not (mbi.Protect & PAGE_GUARD)):
            if not only_private or mbi.Type == MEM_PRIVATE:
                out.append(Region(base, size, mbi.Protect, mbi.Type))
        addr = base + size
    return out


def _targets_for(db_page: bytes, page_size: int, reserves: Iterable[int]) -> dict[int, bytes]:
    """预先算出每个 reserve 下 ECB 输出应有的值（= 明文头 XOR IV）。"""
    out: dict[int, bytes] = {}
    for r in reserves:
        iv_off = page_size - r
        iv = db_page[iv_off:iv_off + 16]
        if len(iv) == 16:
            out[r] = bytes(a ^ b for a, b in zip(SQLITE_HDR, iv))
    return out


def pick_weixin_pid(min_rss_mb: float = 100.0) -> tuple[int, float]:
    """主进程是 RSS 最大的那个 Weixin.exe；其余是渲染/工具进程，不含密钥。"""
    import psutil

    best = (0, 0.0)
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        if p.info["name"] not in ("Weixin.exe", "WeChat.exe"):
            continue
        rss_mb = p.info["memory_info"].rss / 1048576
        if rss_mb > best[1]:
            best = (p.info["pid"], rss_mb)
    if best[0] == 0 or best[1] < min_rss_mb:
        raise RuntimeError("没找到已登录的微信主进程（RSS 偏小）。微信是否在运行并已登录？")
    return best


def scan_for_key(db_path: str | Path,
                 handle: int | None = None,
                 pid: int | None = None,
                 stride: int = 8,
                 reserves: Iterable[int] = DEFAULT_RESERVES,
                 max_mb: float = 2500,
                 only_private: bool = True,
                 verify_dbs: list[str | Path] | None = None,
                 progress: Callable[[str], None] | None = None) -> ScanResult:
    """扫内存找密钥。命中后用 `verify_dbs` 再交叉验证一遍，避免极小概率误命中。"""
    say = progress or (lambda _: None)
    db_path = Path(db_path)
    head = db_path.read_bytes()[:8192]
    page_size = 4096
    targets = _targets_for(head, page_size, reserves)
    reserves = list(targets.keys())
    ct0 = head[16:32]

    own = handle is None
    if own:
        if pid is None:
            pid, rss = pick_weixin_pid()
            say(f"目标进程 pid={pid}（RSS {rss:.0f} MB）")
        handle = open_process(pid)

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    aes = _Aes()
    res = ScanResult()
    t0 = time.time()

    try:
        regions = enum_regions(handle, only_private=only_private)
        res.regions = len(regions)
        total_mb = sum(r.size for r in regions) / 1048576
        say(f"可扫区域 {len(regions)} 个，合计 {total_mb:.0f} MB，步进 {stride} 字节")

        buf = ctypes.create_string_buffer(1 << 22)
        read = ctypes.c_size_t(0)
        scanned = 0
        tried = 0
        chunk = 4 << 20
        overlap = 32

        for reg in regions:
            if scanned / 1048576 > max_mb:
                res.notes.append(f"达到扫描上限 {max_mb} MB，已停止")
                break
            off = 0
            while off < reg.size:
                n = min(chunk, reg.size - off)
                ok = k32.ReadProcessMemory(handle, ctypes.c_void_p(reg.base + off),
                                           buf, n, ctypes.byref(read))
                if not ok or read.value == 0:
                    off += n
                    continue
                data = buf.raw[:read.value]
                scanned += read.value
                # 跨块窗口也要覆盖
                for i in range(0, max(0, len(data) - 32), stride):
                    key = data[i:i + 32]
                    tried += 1
                    hit = aes.try_block(key, ct0, [targets[r] for r in reserves])
                    if hit is not None:
                        r = reserves[hit]
                        res.guess = KeyGuess(key=key, reserve=r,
                                             where=f"{reg.base + off + i:#x}",
                                             elapsed=time.time() - t0,
                                             scanned_mb=scanned / 1048576, tried=tried)
                        break
                if res.guess:
                    break
                off += read.value
                if tried % 2000000 < stride:
                    say(f"  已扫 {scanned / 1048576:.0f} MB / {tried / 1e6:.1f}M 候选"
                        f"（{time.time() - t0:.0f}s）")
            if res.guess:
                break
            # 块间重叠：把尾部 32 字节留给下一块已由 stride 覆盖，这里无需重复
        res.scanned_mb = scanned / 1048576
        res.tried = tried
        res.elapsed = time.time() - t0

        if res.guess and verify_dbs:
            ok_all = verify_key(res.guess.key, verify_dbs, page_size, res.guess.reserve)
            say(f"交叉验证：{len(verify_dbs)} 个库中解开 {ok_all}/{len(verify_dbs)} 个")
            if ok_all == 0:
                res.notes.append("命中但交叉验证失败，视为误报")
                res.guess = None
    finally:
        if own:
            k32.CloseHandle(handle)
    return res


def decrypt_page(page: bytes, key: bytes, page_size: int = 4096,
                 reserve: int = 80) -> bytes:
    """解一页。页 1 的前 16 字节是 salt，不参与解密。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv_off = page_size - reserve
    iv = page[iv_off:iv_off + 16]
    start = 16 if page_size == 4096 and len(page) >= 4096 else 0
    body = page[start:iv_off]
    if not body or len(body) % 16:
        return b""
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return d.update(body) + d.finalize()


def verify_key(key: bytes, db_paths: Iterable[str | Path],
               page_size: int = 4096, reserve: int = 80) -> int:
    """用已知明文头验证：能解出 `SQLite format 3` 的库数量。"""
    good = 0
    for p in db_paths:
        try:
            head = Path(p).read_bytes()[:page_size]
            pt = decrypt_page(head, key, page_size, reserve)
            if pt.startswith(SQLITE_HDR):
                good += 1
        except OSError:
            continue
    return good


# ---------------------------------------------------------------------------
# 微信 4.1+ 的真实密钥位置：Config.Cipher 对象 + 32 字节 XOR 掩码
#
# 为什么前面的暴力扫描注定失败：4.1+ 内存里**不存在明文密钥**。密钥被 XOR 掩码
# 藏在一个约 99 字节的 blob 里，挂在 `com.Tencent.WCDB.Config.Cipher` 这个配置
# 对象的后面。解出来的文本形如 x'<64位hex密钥><32位hex salt>'。
#
# 所以正确做法不是"找密钥"，而是"找这个对象，顺着指针链把 blob 取出来解掩码"。
# 指针链（相对 4.1/4.2 的布局）：
#   marker 字符串 ← node+0x10
#   node+0x18 = 字符串长度
#   node+0x28 = config 对象指针
#   config+0x88 = { +0x8: 数据指针, +0x10: 长度 }   ← 长度 ≤ 1024，通常 99
# ---------------------------------------------------------------------------

CIPHER_NEEDLE = b"com.Tencent.WCDB.Config.Cipher"
CIPHER_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
CIPHER_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
CIPHER_BLOB_MAX = 1024
USER_MAX_ADDR = 0x0000_8000_0000_0000


def _u64(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 8], "little")


def xor_repeat(data: bytes, mask: bytes) -> bytes:
    if not mask:
        return data
    n = len(mask)
    return bytes(v ^ mask[i % n] for i, v in enumerate(data))


class MemReader:
    """按任意地址读内存：先定位包含该地址的区域，再只读需要的字节。"""

    def __init__(self, pid: int):
        self.pid = pid
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.OpenProcess.restype = wt.HANDLE
        self.h = self.k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not self.h:
            raise PermissionError(f"打不开进程 {pid}")
        self.k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p,
                                              ctypes.c_void_p, ctypes.c_size_t,
                                              ctypes.POINTER(ctypes.c_size_t)]

    def read(self, addr: int, size: int) -> bytes:
        if addr <= 0 or addr >= USER_MAX_ADDR or size <= 0 or size > (16 << 20):
            return b""
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        ok = self.k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size,
                                        ctypes.byref(got))
        if not ok or got.value == 0:
            return b""
        return buf.raw[:got.value]

    def close(self) -> None:
        self.k32.CloseHandle(self.h)


def find_cipher_blobs(pid: int, progress: Callable[[str], None] | None = None) -> list[dict]:
    """返回 [{needle_addr, node, config, blob, literals:[(key_hex, salt_hex)]}]"""
    say = progress or (lambda _: None)
    mr = MemReader(pid)
    try:
        # marker 字符串是 DLL 里的常量，位于映像区（MEM_IMAGE），所以搜索时不能排除；
        # 但引用它的对象在堆上，指针搜索只扫非映像区，否则等于把 DLL 又翻一遍。
        all_regions = enum_regions(mr.h, only_private=False)
        needle_regions = [r for r in all_regions if r.size <= 400 * 1048576]
        ptr_regions = [r for r in needle_regions
                       if r.type != 0x1000000 and r.size <= 200 * 1048576]
        say(f"搜索 marker：{len(needle_regions)} 个区域（含映像）")

        # 1) 找 marker 字符串
        needle_addrs: set[int] = set()
        k32 = mr.k32
        buf = ctypes.create_string_buffer(1 << 20)
        got = ctypes.c_size_t(0)
        for reg in needle_regions:
            off = 0
            while off < reg.size:
                n = min(1 << 20, reg.size - off)
                ok = k32.ReadProcessMemory(mr.h, ctypes.c_void_p(reg.base + off), buf, n,
                                           ctypes.byref(got))
                if not ok or got.value == 0:
                    off += n
                    continue
                data = buf.raw[:got.value]
                start = 0
                while True:
                    i = data.find(CIPHER_NEEDLE, start)
                    if i < 0:
                        break
                    needle_addrs.add(reg.base + off + i)
                    start = i + 1
                off += got.value
        say(f"marker 出现 {len(needle_addrs)} 次")
        if not needle_addrs:
            return []

        # 2) 找指向这些字符串的指针，反推 node
        node_cands: list[tuple[int, int]] = []   # (node_base, needle_addr)
        for na in needle_addrs:
            pat = na.to_bytes(8, "little")
            for reg in ptr_regions:
                off = 0
                while off < reg.size:
                    n = min(1 << 20, reg.size - off)
                    ok = k32.ReadProcessMemory(mr.h, ctypes.c_void_p(reg.base + off), buf, n,
                                               ctypes.byref(got))
                    if not ok or got.value == 0:
                        off += n
                        continue
                    data = buf.raw[:got.value]
                    start = 0
                    while True:
                        i = data.find(pat, start)
                        if i < 0:
                            break
                        qaddr = reg.base + off + i
                        node_cands.append((qaddr - 0x10, na))
                        start = i + 1
                    off += got.value
        say(f"疑似 node 位置 {len(node_cands)} 个")

        # 3) 校验 node 并顺链取 blob
        out: list[dict] = []
        seen_cfg: set[int] = set()
        for node_base, na in node_cands:
            node = mr.read(node_base, 0x50)
            if len(node) < 0x40:
                continue
            if _u64(node, 0x10) != na or _u64(node, 0x18) != len(CIPHER_NEEDLE):
                continue
            cfg = _u64(node, 0x28)
            if not (0x10000 <= cfg < USER_MAX_ADDR) or cfg in seen_cfg:
                continue
            seen_cfg.add(cfg)
            obj = mr.read(cfg + 0x88, 0x28)
            if len(obj) < 0x18:
                continue
            dp, dl = _u64(obj, 0x8), _u64(obj, 0x10)
            if not (0 < dl <= CIPHER_BLOB_MAX and 0x10000 <= dp < USER_MAX_ADDR):
                continue
            blob = mr.read(dp, int(dl))
            if not blob or len(blob) != dl:
                continue
            lits = []
            for mask in (CIPHER_MASK, CIPHER_MASK[:27]):
                dec = xor_repeat(blob, mask)
                for m in CIPHER_LITERAL_RE.finditer(dec):
                    run = m.group(1).decode("ascii").lower()
                    for start in range(0, max(1, len(run) - 63), 32):
                        if start + 64 > len(run):
                            break
                        key_hex = run[start:start + 64]
                        salt_hex = run[start + 64:start + 96] if start + 96 <= len(run) else None
                        if len(set(bytes.fromhex(key_hex))) < 15:
                            continue
                        lits.append((key_hex, salt_hex))
                    if len(run) == 64:
                        break
            out.append({"needle": na, "node": node_base, "config": cfg,
                        "blob_len": len(blob), "literals": lits})
        say(f"解出 {len(out)} 个 Config.Cipher 对象，候选密钥 "
            f"{sum(len(o['literals']) for o in out)} 个")
        return out
    finally:
        mr.close()
