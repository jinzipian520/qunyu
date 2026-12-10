"""文件系统小动作：删除走回收站、重命名收敛成合法名字。

删除一律进回收站，不做不可恢复的 unlink——用户点错一次还能从回收站捞回来。
Windows 下用 SHFileOperationW + FOF_ALLOWUNDO，等价于资源管理器里按 Delete。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# Windows 文件名里不许出现的字符
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows 保留设备名，叫 CON.txt 之类会直接失败
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(name: str, limit: int = 120) -> str:
    """把用户输入的名字收敛成一个能落盘的名字。不合法就返回空串。"""
    s = _BAD.sub("_", str(name or "")).strip()
    # 结尾的点和空格在 Windows 上会被静默吃掉，容易造成"改了但没变"
    s = s.strip(" .")
    if not s:
        return ""
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return s[:limit]


def recycle(path: str | os.PathLike) -> tuple[bool, str]:
    """把文件/目录丢进回收站。返回 (成功, 说明)。"""
    p = Path(path)
    if not p.exists():
        return False, "文件不在了"
    if os.name != "nt":
        # 非 Windows 没有统一回收站，直接拒绝，别偷偷 rm
        return False, "只有 Windows 支持回收站删除"

    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False, "系统接口不可用"

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040        # 关键：有它才是"进回收站"而不是"删掉"
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    # pFrom 必须是双 NUL 结尾的绝对路径，少一个 NUL 就会去删奇怪的路径
    op.pFrom = str(p.resolve()) + "\x00\x00"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))  # type: ignore[attr-defined]
    except OSError as exc:
        return False, str(exc)
    if rc != 0:
        return False, f"回收站操作失败（代码 {rc}）"
    if op.fAnyOperationsAborted:
        return False, "操作被取消"
    return True, ""
