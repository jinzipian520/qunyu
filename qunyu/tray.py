"""右下角托盘图标（Windows 原生，纯 ctypes，不引第三方库）。

为什么不用 pystray：它要带 Pillow，打包进 exe 白白多几 MB，而这里只需要
"一个图标 + 一个右键菜单 + 双击还原"，用 Shell_NotifyIcon 直接做更干净，
也不怕第三方库跟 PyInstaller 打架。

做法：开一个隐藏窗口（style=0，不占任务栏），把图标挂在它的消息上，
再跑一个标准 Win32 消息循环。窗口必须在自己的线程里创建并循环——
Win32 窗口是线程亲和的，跨线程收消息会直接失联。

回调（on_open / on_library / on_quit）都在托盘线程里触发，
调用方自己负责切到 UI 线程（pywebview 的 show() 内部已做 Invoke）。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_NULL = 0x0000
WM_CONTEXTMENU = 0x007B
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAY = WM_APP + 20

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x01, 0x02, 0x04, 0x10
NIIF_INFO = 0x01

# 气泡被点了一下。Windows 用 WM_USER+5 通知宿主窗口，
# 借此把"点提醒 → 打开群语"接起来。
NIN_BALLOONUSERCLICK = 0x0405

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
IDI_APPLICATION = 32512

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

_ID_OPEN, _ID_LIBRARY, _ID_QUIT = 1, 2, 3


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATA(ctypes.Structure):
    """Shell_NotifyIcon 的结构体。字段顺序不能动，Windows 按 ABI 直接读。"""
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


def _prototypes() -> tuple:
    """声明参数类型。64 位下不声明会被截成 32 位，句柄一截就崩。"""
    u = ctypes.WinDLL("user32", use_last_error=True)
    s = ctypes.WinDLL("shell32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
    u.RegisterClassW.restype = wintypes.ATOM
    u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                  wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                  wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    u.CreateWindowExW.restype = wintypes.HWND
    u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM]
    u.DefWindowProcW.restype = wintypes.LPARAM
    u.DestroyWindow.argtypes = [wintypes.HWND]
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                              wintypes.UINT, wintypes.UINT]
    u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    u.RegisterWindowMessageW.restype = wintypes.UINT
    u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                             ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.LoadImageW.restype = wintypes.HANDLE
    u.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    u.LoadIconW.restype = wintypes.HICON
    u.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    u.LoadCursorW.restype = wintypes.HANDLE
    u.CreatePopupMenu.restype = wintypes.HMENU
    u.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    u.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
    u.TrackPopupMenu.restype = ctypes.c_int
    u.DestroyMenu.argtypes = [wintypes.HMENU]
    u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    u.SetForegroundWindow.argtypes = [wintypes.HWND]

    s.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATA)]
    s.Shell_NotifyIconW.restype = wintypes.BOOL
    s.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                 ctypes.POINTER(wintypes.HICON),
                                 ctypes.POINTER(wintypes.HICON), wintypes.UINT]
    s.ExtractIconExW.restype = wintypes.UINT

    k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k.GetModuleHandleW.restype = wintypes.HMODULE
    return u, s, k


class Tray:
    """一个托盘图标。start() 返回 False 表示这台机器上用不了（非 Windows 等）。"""

    def __init__(self, tooltip: str = "群语",
                 on_open: Callable[[], None] | None = None,
                 on_library: Callable[[], None] | None = None,
                 on_quit: Callable[[], None] | None = None,
                 icon_path: str | Path | None = None):
        self.tooltip = (tooltip or "群语")[:127]
        self.on_open = on_open
        self.on_library = on_library
        self.on_quit = on_quit
        self.icon_path = Path(icon_path) if icon_path else None

        self._u = self._s = self._k = None
        self._hwnd: int | None = None
        self._icon = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._ok = False
        self._wndproc = None       # 必须留引用：被 GC 掉就成了野回调，一点就崩
        self._taskbar_created = 0

    # ------------------------------------------------------------ 生命周期
    def start(self, timeout: float = 4.0) -> bool:
        if os.name != "nt":
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._thread = threading.Thread(target=self._run, name="qunyu-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._ok

    def stop(self) -> None:
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
            self._hwnd = None

    @property
    def alive(self) -> bool:
        return bool(self._ok and self._hwnd)

    # ------------------------------------------------------------ 内部
    def _run(self) -> None:
        try:
            self._u, self._s, self._k = _prototypes()
            self._create()
        except Exception:
            self._ok = False
            self._ready.set()
            return
        self._ok = True
        self._ready.set()

        msg = wintypes.MSG()
        while True:
            got = self._u.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if got in (0, -1):        # WM_QUIT / 出错
                break
            self._u.TranslateMessage(ctypes.byref(msg))
            self._u.DispatchMessageW(ctypes.byref(msg))

    def _create(self) -> None:
        hinst = self._k.GetModuleHandleW(None)
        self._wndproc = WNDPROC(self._on_message)
        cls_name = "QunyuTrayWnd"
        wc = WNDCLASS()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        wc.hCursor = self._u.LoadCursorW(None, ctypes.c_void_p(32512))   # IDC_ARROW
        if not self._u.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:        # ERROR_CLASS_ALREADY_EXISTS：同进程重复注册，忽略
                raise OSError(f"RegisterClassW failed: {err}")

        hwnd = self._u.CreateWindowExW(0, cls_name, "群语", 0, 0, 0, 0, 0,
                                       None, None, hinst, None)
        if not hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        self._hwnd = hwnd
        self._taskbar_created = self._u.RegisterWindowMessageW("TaskbarCreated")
        self._icon = self._load_icon(hinst)
        self._add_icon()

    def _load_icon(self, hinst):
        """优先用项目里的 ico；打包后从 exe 自己的图标资源里取。"""
        cand = self.icon_path
        if cand is None:
            here = Path(__file__).resolve().parent.parent
            cand = here / "assets" / "qunyu.ico"
        try:
            if cand and Path(cand).is_file():
                h = self._u.LoadImageW(None, str(cand), IMAGE_ICON, 0, 0,
                                       LR_LOADFROMFILE | LR_DEFAULTSIZE)
                if h:
                    return h
        except OSError:
            pass
        # 冻结后 exe 的图标在资源里，ExtractIconEx 比猜资源 id 靠谱
        try:
            big, small = wintypes.HICON(), wintypes.HICON()
            if self._s.ExtractIconExW(sys.executable, 0, ctypes.byref(big),
                                      ctypes.byref(small), 1):
                return small or big
        except OSError:
            pass
        return self._u.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _add_icon(self) -> None:
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._icon
        nid.szTip = self.tooltip
        self._s.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def notify(self, title: str, message: str, info_flags: int = NIIF_INFO) -> None:
        """弹一个右下角气泡。

        除了"窗口刚收进托盘"的解释，日程提醒也走这里：气泡是 Windows
        自带的，不需要另开窗口，也不会被浏览器拦。
        """
        if not self._hwnd:
            return
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_INFO | NIF_ICON | NIF_TIP
        nid.hIcon = self._icon
        nid.szTip = self.tooltip
        nid.szInfoTitle = (title or "")[:63]
        nid.szInfo = (message or "")[:255]
        nid.dwInfoFlags = info_flags
        self._s.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def set_tooltip(self, text: str) -> None:
        """改悬停提示。提醒线程每隔一会儿写一次"下一项 …"。"""
        text = (text or "群语")[:127]
        if not self._hwnd or text == self.tooltip:
            return
        self.tooltip = text
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        nid.szTip = text
        self._s.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _on_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_BALLOONUSERCLICK):
                    self._fire(self.on_open)
                elif ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._menu()
                return 0
            if self._taskbar_created and msg == self._taskbar_created:
                # 资源管理器重启后托盘会被清空，得把图标加回去
                self._add_icon()
                return 0
            if msg == WM_CLOSE:
                self._remove()
                self._u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._u.PostQuitMessage(0)
                return 0
        except Exception:
            return 0
        return self._u.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _remove(self) -> None:
        if not self._hwnd:
            return
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self._hwnd
        nid.uID = 1
        self._s.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def _menu(self) -> None:
        hmenu = self._u.CreatePopupMenu()
        if not hmenu:
            return
        cmd = 0
        try:
            self._u.AppendMenuW(hmenu, MF_STRING, _ID_OPEN, "打开群语")
            self._u.AppendMenuW(hmenu, MF_STRING, _ID_LIBRARY, "打开资料库文件夹")
            self._u.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            self._u.AppendMenuW(hmenu, MF_STRING, _ID_QUIT, "退出")
            pt = wintypes.POINT()
            self._u.GetCursorPos(ctypes.byref(pt))
            # 不先把窗口抢到前台，菜单点空白处不会消失（Win32 的老毛病）
            self._u.SetForegroundWindow(self._hwnd)
            cmd = self._u.TrackPopupMenu(
                hmenu, TPM_LEFTALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x, pt.y, 0, self._hwnd, None)
            self._u.PostMessageW(self._hwnd, WM_NULL, 0, 0)
        finally:
            self._u.DestroyMenu(hmenu)
        if cmd == _ID_OPEN:
            self._fire(self.on_open)
        elif cmd == _ID_LIBRARY:
            self._fire(self.on_library)
        elif cmd == _ID_QUIT:
            self._fire(self.on_quit)

    @staticmethod
    def _fire(cb) -> None:
        """回调扔到独立线程：里面可能要等 GUI 线程，别把消息循环堵死。"""
        if cb is None:
            return
        threading.Thread(target=_safe, args=(cb,), daemon=True).start()


def _safe(cb) -> None:
    try:
        cb()
    except Exception:
        pass
