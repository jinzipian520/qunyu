"""自检脚本共用的收尾工具：把打包版 exe 连同子进程一起停掉。

为什么需要这个：PyInstaller onefile 的 exe 是"引导进程 + 真正应用子进程"两段。
`Popen` 拿到的是引导进程，`proc.kill()` 只杀掉它，子进程会被 Windows 重新挂到
别的父进程下继续跑——表现为"自检跑完了，但 8765 端口还被占着、任务管理器里
还有一个群语.exe"。所以收尾必须按进程树杀。
"""

from __future__ import annotations

import time


def stop(proc, grace: float = 3.0) -> bool:
    """停掉 proc 及其所有子孙进程。返回是否彻底清干净。

    先礼后兵：给 grace 秒让进程自己退，超时再整棵树 kill。
    """
    if proc is None:
        return True
    try:
        proc.wait(timeout=grace)
        return True
    except Exception:
        pass

    killed = []
    try:
        import psutil

        parent = psutil.Process(proc.pid)
        # children() 要递归，引导进程的子进程才是真正监听端口的那个
        killed = parent.children(recursive=True)
        for child in killed:
            try:
                child.kill()
            except Exception:
                pass
        try:
            parent.kill()
        except Exception:
            pass
        psutil.wait_procs(killed + [parent], timeout=5)
    except ImportError:
        # 没装 psutil 时退回单进程 kill，聊胜于无
        try:
            proc.kill()
        except Exception:
            pass

    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    time.sleep(0.3)
    return proc.poll() is not None


def port_free(port: int) -> bool:
    """端口上是否已经没有监听者（用来断言收尾真的干净了）。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0
