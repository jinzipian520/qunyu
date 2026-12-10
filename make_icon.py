"""生成 exe 图标（纯标准库，不依赖 Pillow）。

画一个深色圆角方块 + 三条消息横线，和界面风格一致。
输出 assets/qunyu.ico（内含 256/128/64/48/32/16 多个尺寸，Windows 才会缩放得正常）。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

SIZES = (256, 128, 64, 48, 32, 16)
BG = (0x1A, 0x1C, 0x20)
ACCENT = (0x5B, 0x8E, 0xF5)
LINE = (0xE8, 0xEA, 0xEE)


def _rounded(x: float, y: float, r: float, w: float, h: float) -> bool:
    """点 (x,y) 是否在圆角矩形内。"""
    if x < 0 or y < 0 or x > w or y > h:
        return False
    cx = min(max(x, r), w - r)
    cy = min(max(y, r), h - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _pixels(size: int) -> list[list[tuple[int, int, int, int]]]:
    s = float(size)
    pad = s * 0.06
    radius = s * 0.22
    rows: list[list[tuple[int, int, int, int]]] = []
    # 三条横线的位置与宽度（相对尺寸），最后一条短一些，像对话在收尾
    bars = ((0.26, 0.24, 0.72), (0.42, 0.36, 0.60), (0.58, 0.20, 0.42))
    for py in range(size):
        row: list[tuple[int, int, int, int]] = []
        for px in range(size):
            x, y = px + 0.5, py + 0.5
            if not _rounded(x - pad, y - pad, radius, s - 2 * pad, s - 2 * pad):
                row.append((0, 0, 0, 0))
                continue
            color = BG
            # 左侧竖条做成强调色，暗示"消息流"
            if x < pad + s * 0.10 and pad + s * 0.14 < y < s - pad - s * 0.14:
                color = ACCENT
            for cy_rel, x0, x1 in bars:
                top = pad + (s - 2 * pad) * cy_rel
                if top <= y <= top + max(1.5, s * 0.055):
                    if pad + (s - 2 * pad) * x0 <= x <= pad + (s - 2 * pad) * x1:
                        color = LINE
                        break
            row.append((*color, 255))
        rows.append(row)
    return rows


def _png(size: int) -> bytes:
    raw = bytearray()
    for row in _pixels(size):
        raw.append(0)  # filter: none
        for r, g, b, a in row:
            raw += bytes((r, g, b, a))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8bit RGBA
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def build(out: Path) -> Path:
    pngs = [(s, _png(s)) for s in SIZES]
    header = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries, blobs = b"", b""
    for size, data in pngs:
        w = 0 if size >= 256 else size     # 256 用 0 表示
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(header + entries + blobs)
    return out


if __name__ == "__main__":
    p = build(Path(__file__).resolve().parent / "assets" / "qunyu.ico")
    print(f"已生成 {p}  ({p.stat().st_size} bytes)")
