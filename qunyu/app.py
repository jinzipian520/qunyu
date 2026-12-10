"""桌面入口：双击 exe 直接开窗口，不出现命令行。

三件事必须在这里做对，否则 exe 版本会很难用：
  1. 数据目录要可写。exe 可能被放在 Program Files，那里写不了，
     所以先试"便携模式"（数据跟 exe 同目录），不行再退到 LOCALAPPDATA。
  2. 端口被占要自动换。用户机器上 8765 被别的程序占用是常事。
  3. 要有本地访问令牌。服务绑在 127.0.0.1 上不代表安全——同一台机器上的
     任何程序都能访问它。令牌让"只有这个窗口"能读这个库。

另外：点右上角的叉不等于退出。窗口收进右下角托盘，后台继续同步、
继续抽待办和日程；要真正退出得走托盘菜单或界面里的「退出」。
"""

from __future__ import annotations

import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from .config import Config, ensure_dirs
from .paths import is_frozen, resource
from .server import make_server
from .service import SyncService
from .store import Store

APP_NAME = "群语"
WINDOW_TITLE = "群语 · 本地群消息仓库"
INBOX_NAME = "导入"

# 后台模式：不开窗口，只跑服务。给采集脚本和没有图形会话的环境用。
def headless_requested(argv: list[str] | None = None,
                       env: dict[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if str(env.get("QUNYU_NO_WINDOW", "")).lower() in ("1", "true", "yes", "on"):
        return True
    argv = sys.argv[1:] if argv is None else argv
    return any(a in ("--no-window", "--serve") for a in argv)


def app_dir() -> Path:
    """exe 所在目录；源码运行时是项目根目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_test"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def data_base() -> Path:
    """优先便携式，写不了才退到用户目录。"""
    here = app_dir()
    if _writable(here):
        return here
    fallback = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Qunyu"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _note_window_failure(base: Path, exc: BaseException) -> None:
    """窗口起不来时把原因落到 base/启动日志.txt。

    窗口化 exe 没有控制台，print 和 traceback 都是黑洞。上一版就是因为
    "缺 pywebview"被 except 吞掉，表现成"程序突然改用浏览器打开了"，
    查了半天才发现是打包环境的依赖没了。写一行，下次直接看文件。
    """
    try:
        with (base / "启动日志.txt").open("a", encoding="utf-8") as f:
            f.write("[%s] 窗口打开失败，已退回浏览器：%s: %s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"),
                       type(exc).__name__, exc))
    except OSError:
        pass


def free_port(start: int = 8765, tries: int = 30) -> int:
    for port in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def focus_running_window() -> bool:
    """已经有一个群语在跑（窗口可能收在托盘里），把它叫出来，别再起一份。

    窗口进托盘之后，"再点一次桌面图标"是用户的自然反应。不拦的话会起第二个
    服务、第二个托盘图标，两个进程同时写一个 SQLite 库——这种问题查起来很费劲。
    直接按标题找窗口：隐藏的窗口也能 ShowWindow 出来，不需要进程间通信。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.WinDLL("user32")
        u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u.FindWindowW.restype = wintypes.HWND
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        hwnd = u.FindWindowW(None, WINDOW_TITLE)
        if not hwnd:
            return False
        u.ShowWindow(hwnd, 9)          # SW_RESTORE：最小化的还原，隐藏的显示
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _prepare_config(base: Path) -> Config:
    cfg_path = base / "config.json"
    first_run = not cfg_path.exists()
    cfg = Config.load(cfg_path, base=base)

    if first_run:
        # 桌面版不预置演示数据：用户看到 767 条来路不明的消息会以为我们读了他的微信
        for c in cfg.data.get("collectors", []):
            if c.get("type") == "fsdrop":
                c["path"] = INBOX_NAME
            if c.get("type") == "wechat_local":
                c["enabled"] = False
        cfg.save(cfg_path)

    # 相对路径统一按 base 解析，避免"从快捷方式启动导致工作目录不同"
    for c in cfg.data.get("collectors", []):
        p = c.get("path")
        if c.get("type") == "fsdrop" and p and not Path(p).is_absolute():
            c["path"] = str((base / p).resolve())

    ensure_dirs(cfg)
    for c in cfg.data.get("collectors", []):
        if c.get("type") == "fsdrop" and c.get("path"):
            Path(c["path"]).mkdir(parents=True, exist_ok=True)
    return cfg


def main() -> int:
    headless = headless_requested()
    # 已经有一份在跑（窗口可能正收在托盘里）：把它叫出来就收工，
    # 不要另起一个服务去抢同一个库。
    if not headless and focus_running_window():
        return 0

    base = data_base()
    cfg = _prepare_config(base)
    store = Store(cfg.db_path)
    # 上次点了"恢复"但进程是直接退掉的（os._exit 不跑清理），
    # 这里把待恢复的副本换上来。必须在任何查询之前做。
    try:
        from . import backup as _bk
        note = _bk.apply_pending(store)
        if note:
            print(note)
    except Exception:                        # noqa: BLE001
        pass
    service = SyncService(store, cfg, interval=15)

    port = free_port()
    # 令牌必须一并在页面 URL 里带上：页面本身也受令牌保护，
    # 否则"页面要令牌、令牌在页面里"会变成死锁。
    # 也容忍环境变量注入，便于自动化测试与嵌入使用；默认每次随机。
    token = os.environ.get("QUNYU_TOKEN") or secrets.token_urlsafe(24)
    httpd, api = make_server(store, cfg, service, port=port, token=token)

    threading.Thread(target=httpd.serve_forever, name="qunyu-http", daemon=True).start()
    service.start()      # 顺带在后台把资料库的内容分类补齐
    url = f"http://127.0.0.1:{port}/?t={token}"

    # 后台模式：只要服务不要窗口。给采集脚本/开机自启用，
    # 也让 exe 能在没有图形会话的环境里跑（远程、计划任务、CI）。
    if headless:
        print(f"群语已启动（后台模式）")
        print(f"  地址  http://127.0.0.1:{port}/")
        print(f"  令牌  {token}")
        print(f"  推送  POST http://127.0.0.1:{port}/api/ingest")
        print("  Ctrl+C 停止。")
        try:
            while not api.stopping:
                time.sleep(0.4)
        except KeyboardInterrupt:
            pass
        service.stop()
        _exit_backup(store, cfg)
        return 0

    try:
        import webview  # type: ignore

        # 窗口图标：任务栏和 Alt-Tab 里默认是个白板，认不出是哪个程序。
        # 打包后 ico 在 _MEIPASS 里，源码跑时在项目根，resource() 两种都找得到。
        icon = resource("assets/qunyu.ico")
        window = webview.create_window(
            WINDOW_TITLE, url,
            width=1180, height=800, min_size=(880, 560),
            background_color="#141518",
            **({"icon": str(icon)} if icon.exists() else {}),
        )

        # allow_close 只在"真要退出"时置真；否则叉号只把窗口藏起来。
        flags = {"allow_close": False, "hinted": False}

        def show_window() -> None:
            """托盘里点「打开群语」。窗口只是 hide() 了，show 回来即可。"""
            try:
                window.show()
                window.restore()
            except Exception:
                pass

        tray = _start_tray(show_window, lambda: api.open_library(),
                           lambda: setattr(api, "stopping", True))

        # 日程提醒：提前半小时在右下角弹气泡。挂在这里而不是服务里，
        # 因为气泡要托盘图标，只有窗口模式才有；后台模式弹不出来，
        # 装了也没用，不如干脆不跑。
        reminder = _start_reminder(store, tray, cfg)
        api.reminder = reminder

        def on_closing():
            """返回 False 取消关闭。没有托盘可用时老实关掉，别变成关不掉的窗口。"""
            if flags["allow_close"] or tray is None:
                return True
            try:
                window.hide()
            except Exception:
                return True
            if not flags["hinted"]:
                flags["hinted"] = True
                try:
                    tray.notify("群语还在后台运行",
                                "窗口已收进右下角托盘。双击图标可重新打开，"
                                "右键菜单里可以真正退出。")
                except Exception:
                    pass
            return False

        window.events.closing += on_closing

        def watch_stop() -> None:
            """界面里点"退出"后，把窗口也关掉，别留个白屏。"""
            while not api.stopping:
                time.sleep(0.3)
            flags["allow_close"] = True      # 这一关不能再被 on_closing 拦下
            try:
                window.destroy()
            except Exception:
                pass

        threading.Thread(target=watch_stop, daemon=True).start()
        try:
            webview.start()      # 阻塞直到窗口关闭
        finally:
            reminder.stop()
            if tray is not None:
                tray.stop()
        service.stop()
        _exit_backup(store, cfg)
        return 0
    except Exception as exc:                                  # noqa: BLE001
        # 没有 WebView2 运行时的机器：退回默认浏览器，靠界面上的"退出"结束进程。
        # 但"窗口打不开"的原因很多——缺 pywebview、缺 WebView2、控件初始化失败——
        # 而窗口化 exe 没有控制台，异常不落盘就等于没发生。留一行日志，下次能查。
        _note_window_failure(base, exc)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        while not api.stopping:
            time.sleep(0.4)
        return 0


def _exit_backup(store, cfg) -> None:
    """退出前补一次备份。两小时内已经备过就跳过——来回开关窗口不该刷出一堆副本。"""
    try:
        from . import backup
        last = backup.status(store, cfg)["last_at"] or 0
        if time.time() - last > 2 * 3600:
            backup.run(store, cfg, reason="exit")
    except Exception:                        # noqa: BLE001
        pass


def _start_reminder(store, tray, cfg):
    """起日程提醒线程。没有托盘也起，只是弹不出来（日志里能看到）。"""
    from .remind import LEAD_DEFAULT, Reminder

    lead = LEAD_DEFAULT
    try:
        opts = (cfg.data.get("enrich") or {}).get("schedule") or {}
        lead = int(float(opts.get("remind_lead_minutes", 30)) * 60)
    except (TypeError, ValueError):
        pass
    # 上次在界面上改过就以库里的为准：meta 比配置文件更接近用户此刻的选择
    try:
        lead = int(store.meta_get("remind_lead", "") or lead)
    except (TypeError, ValueError):
        pass

    reminder = Reminder(store, tray=tray, lead=lead)
    reminder.start()
    return reminder


def _start_tray(on_open, on_library, on_quit):
    """Windows 上挂一个托盘图标。拿不到就返回 None，程序照常能跑。"""
    if os.name != "nt":
        return None
    try:
        from .tray import Tray

        tray = Tray(tooltip=WINDOW_TITLE, on_open=on_open,
                    on_library=on_library, on_quit=on_quit)
        return tray if tray.start() else None
    except Exception:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
