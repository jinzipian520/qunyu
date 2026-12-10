"""并行版密钥扫描：把内存在多个进程间分片，单进程用 OpenSSL 底层 AES。

单进程实测只有 24 万候选/秒（Python 循环开销占大头），几百 MB 按 4 字节步进
就要几分钟。这里做两件事提速：

1. 换 OpenSSL 的 AES_set_decrypt_key / AES_decrypt（复用 key schedule 缓冲），
   单进程约 60 万/秒。
2. 按内存区域切片分发到多进程，8 核并行 → 合计约 480 万/秒。

这样 500 MB 按 4 字节步进（1.25 亿候选）从 8 分钟降到 25 秒左右。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import multiprocessing as mp
import sys
import time
from pathlib import Path

SQLITE_HDR = b"SQLite format 3\x00"
MEM_COMMIT, MEM_IMAGE, MEM_PRIVATE = 0x1000, 0x1000000, 0x20000
PAGE_GUARD, PAGE_NOACCESS = 0x100, 0x01
READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
PROCESS_QUERY_INFORMATION, PROCESS_VM_READ = 0x0400, 0x0010


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD), ("PartitionId", wt.WORD),
                ("RegionSize", ctypes.c_size_t), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD)]


def list_regions(pid: int, max_region_mb: float = 200.0,
                 skip_image: bool = True) -> list[tuple[int, int, int]]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return []
    out: list[tuple[int, int, int]] = []
    addr, limit = 0, 0x7FFFFFFFFFFF
    try:
        while addr < limit:
            mbi = _MBI()
            if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                      ctypes.sizeof(mbi)):
                break
            base, size = mbi.BaseAddress or 0, mbi.RegionSize
            if size == 0:
                break
            prot = mbi.Protect & 0xFF
            if (mbi.State == MEM_COMMIT and prot in READABLE
                    and not (mbi.Protect & PAGE_GUARD)
                    and size <= max_region_mb * 1048576
                    and not (skip_image and mbi.Type == MEM_IMAGE)):
                out.append((base, size, mbi.Type))
            addr = base + size
    finally:
        k32.CloseHandle(h)
    return out


def _worker(args):
    """在子进程里扫一段区域。返回命中的 key 或 None。"""
    pid, base, size, stride, ct0, targets = args
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return None, 0, 0

    lib = None
    for p in Path(sys.base_prefix).glob("DLLs/libcrypto*.dll"):
        try:
            lib = ctypes.CDLL(str(p))
            break
        except OSError:
            continue
    if lib is None:
        k32.CloseHandle(h)
        raise RuntimeError("no libcrypto")
    lib.AES_set_decrypt_key.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    lib.AES_decrypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p]
    ks = ctypes.create_string_buffer(512)
    out = ctypes.create_string_buffer(16)

    tlist = list(targets.items())          # [(reserve, target_bytes), ...]
    buf = ctypes.create_string_buffer(1 << 20)
    got = ctypes.c_size_t(0)
    tried = 0
    off = 0
    chunk = 1 << 20
    carry = b""                            # 跨块残留，保证窗口连续
    while off < size:
        n = min(chunk, size - off)
        ok = k32.ReadProcessMemory(h, ctypes.c_void_p(base + off), buf, n, ctypes.byref(got))
        if not ok or got.value == 0:
            off += n
            carry = b""
            continue
        data = carry + buf.raw[:got.value]
        off += got.value
        last = max(0, len(data) - 32)
        for i in range(0, last, stride):
            key = data[i:i + 32]
            tried += 1
            if lib.AES_set_decrypt_key(key, 256, ks) != 0:
                continue
            lib.AES_decrypt(ct0, out, ks)
            v = out.raw
            for reserve, target in tlist:
                if v == target:
                    k32.CloseHandle(h)
                    return (key, reserve, base + off - len(data) + i), tried, 0
        carry = data[last:] if last < len(data) else data[-32:]
    k32.CloseHandle(h)
    return None, tried, 0


def parallel_scan(pid: int, db_path: str, stride: int = 4,
                  reserves=(80, 48, 64, 32, 16), skip_image: bool = True,
                  max_region_mb: float = 200.0, workers: int | None = None,
                  skip_private: bool = False):
    head = Path(db_path).read_bytes()[:4096]
    ct0 = head[16:32]
    targets = {}
    for r in reserves:
        iv = head[4096 - r:4096 - r + 16]
        if len(iv) == 16:
            targets[r] = bytes(a ^ b for a, b in zip(SQLITE_HDR, iv))

    regions = list_regions(pid, max_region_mb, skip_image)
    if skip_private:
        regions = [r for r in regions if r[2] != MEM_PRIVATE]
    total = sum(r[1] for r in regions) / 1048576
    jobs = [(pid, b, s, stride, ct0, targets) for b, s, _ in regions]

    t0 = time.time()
    tried = 0
    hit = None
    nw = workers or max(1, (mp.cpu_count() or 4))
    if jobs:
        with mp.Pool(nw) as pool:
            for res, t, _ in pool.imap_unordered(_worker, jobs, chunksize=1):
                tried += t
                if res:
                    hit = res
                    pool.terminate()
                    break
    return {
        "pid": pid, "regions": len(regions), "total_mb": total,
        "tried": tried, "elapsed": time.time() - t0,
        "hit": hit, "workers": nw, "stride": stride,
    }


if __name__ == "__main__":
    import json
    import psutil

    args = sys.argv[1:]
    db = args[0] if args else ("D:/program/xwechat_files/wxid_oumtx0xpaj0t22_22ef"
                               "/db_storage/message/message_0.db")
    stride = int(args[1]) if len(args) > 1 else 4

    procs = [p for p in psutil.process_iter(["pid", "name", "memory_info"])
             if p.info["name"] in ("Weixin.exe", "WeChat.exe")]
    procs.sort(key=lambda p: -p.info["memory_info"].rss)
    print(f"进程 {[p.info['pid'] for p in procs]}，步进 {stride} 字节")

    for idx, p in enumerate(procs):
        pid = p.info["pid"]
        r = parallel_scan(pid, db, stride=stride, skip_private=(idx == 0))
        print(f"pid {pid:>7} {r['total_mb']:>7.0f}MB {r['regions']:>4} 区域 "
              f"{r['tried']/1e6:>7.2f}M 候选 {r['elapsed']:>5.1f}s → "
              + (f"★ {r['hit'][0].hex()} reserve={r['hit'][1]}" if r["hit"] else "未命中"),
              flush=True)
        if r["hit"]:
            Path("found_key.txt").write_text(
                json.dumps({"key_hex": r["hit"][0].hex(), "reserve": r["hit"][1],
                            "pid": pid, "page_size": 4096}), encoding="utf-8")
            print("已写入 found_key.txt")
            break
