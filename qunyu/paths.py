"""打包与源码两种运行方式下的资源定位。

PyInstaller 单文件运行时，代码与数据被解到 sys._MEIPASS；源码运行时就在包目录。
所有"读自带文件"的地方都必须走这里，否则打包后一定找不到文件。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path


def pkg_root() -> Path:
    """返回包含 schema.sql / web/ 的目录。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        return base / "qunyu"
    return Path(__file__).resolve().parent


def resource(*parts: str) -> Path:
    return pkg_root().joinpath(*parts)


def child_flags() -> int:
    """起子进程用的创建标志：Windows 上禁止弹控制台窗口。

    **打包后才会暴露的问题。** exe 是窗口程序（没有控制台），这时启动
    `ffmpeg` / `powershell` / `msedge` 这类控制台程序，Windows 会给它们
    各开一个黑色 cmd 窗口。图库一屏几十张图，每张都要解密 + 转码，
    用户看到的就是"一打开图库就不停弹 cmd"。源码用 python 跑时父进程
    本来就有控制台，子进程复用它，所以本地完全看不出来。

    所有 `subprocess.run/Popen` 都要带上它；非 Windows 返回 0。
    """
    if sys.platform != "win32":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


_PROC_LOCK = threading.Lock()


def proc_lock() -> threading.Lock:
    """外部进程调用的全局锁：同一时刻只允许一个 ffmpeg / PowerShell 在跑。

    **为什么必须串行。** 打包后有两处在起子进程，而且是并发的：
    用户点开图库（HTTP 线程逐张转码 wxgf），后台同步循环每轮又认 4 张图
    （同样要转码）。两边撞上时，`subprocess.run` 会以**退出码 5
    （拒绝访问）**失败，stderr 还是空的——只在 exe 里复现，源码模式永远正常，
    极难查。加锁后两个请求排队，谁也不抢谁。

    代价很小：ffmpeg 转一张图几十毫秒，PowerShell 一次几百毫秒，
    排队远好过随机失败。**所有 `subprocess.run/Popen` 都要包在它里面。**
    """
    return _PROC_LOCK


def child_env() -> dict[str, str] | None:
    """给子进程用的环境变量：把打包解包目录从 PATH 里摘掉。

    打包后 PyInstaller 会把 `_MEIPASS` 插到 PATH 最前面（好让主程序找到自带的
    DLL）。子进程会连这份一起继承，于是 `powershell.exe` / `ffmpeg.exe` 启动时
    优先加载包里的 `VCRUNTIME140.dll`、`MSVCP140.dll`、`api-ms-win-*.dll`，
    .NET 宿主初始化失败——进程直接退出，**既不写 stderr 也不产出文件**。
    现象就是"识别进程没有产出结果（退出码 5）"，而同样的代码在源码模式下
    一切正常，极难定位。

    返回 None 表示"不用改"（源码模式），subprocess 会照常继承父进程环境。
    """
    if not getattr(sys, "frozen", False):
        return None
    mei = str(getattr(sys, "_MEIPASS", "") or "")
    if not mei:
        return None
    env = dict(os.environ)
    skip = os.path.normcase(os.path.abspath(mei))
    parts = [p for p in env.get("PATH", "").split(os.pathsep)
             if p and os.path.normcase(os.path.abspath(p)) != skip]
    env["PATH"] = os.pathsep.join(parts)
    # 这几个也会被 PyInstaller 塞进来，子进程用不上，留着反而干扰
    for k in ("PYTHONHOME", "PYTHONPATH"):
        env.pop(k, None)
    return env


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))
