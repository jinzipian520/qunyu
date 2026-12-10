"""端到端自检：叉号进托盘 → 再点一次不重复开 → 托盘还原 → 退出。

    python tools/smoke_tray.py

会真的弹出窗口（约 15 秒），跑完自己关掉。改完托盘或窗口逻辑后跑一遍，
比手点可靠——这几件事都没法用单元测试覆盖。
"""

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "群语.exe")
TITLE = "群语 · 本地群消息仓库"
TOKEN = "smoketoken-8f2a"

u = ctypes.WinDLL("user32", use_last_error=True)
u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
u.FindWindowW.restype = wintypes.HWND
u.IsWindowVisible.argtypes = [wintypes.HWND]
u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

WM_CLOSE = 0x0010


def port_of():
    for port in range(8765, 8800):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4) as s:
                s.sendall(b"GET /api/stats HTTP/1.1\r\nHost: x\r\n"
                          b"X-Qunyu-Token: " + TOKEN.encode() + b"\r\n\r\n")
                data = s.recv(400)
            if b"200" in data.split(b"\r\n")[0]:
                return port
        except OSError:
            continue
    return None


env = dict(os.environ, QUNYU_TOKEN=TOKEN)
proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env)

try:
    hwnd = None
    for _ in range(90):
        hwnd = u.FindWindowW(None, TITLE)
        if hwnd:
            break
        time.sleep(0.5)
    print("窗口句柄", hwnd, "可见", bool(hwnd and u.IsWindowVisible(hwnd)))
    assert hwnd, "窗口没起来"

    port = None
    for _ in range(40):
        port = port_of()
        if port:
            break
        time.sleep(0.5)
    print("服务端口", port)
    assert port, "服务没起来"

    u.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    time.sleep(2.0)
    print("点叉后：进程存活", proc.poll() is None, "窗口可见", bool(u.IsWindowVisible(hwnd)))
    assert proc.poll() is None, "点叉把进程退掉了，应该收进托盘"
    assert not u.IsWindowVisible(hwnd), "窗口没藏起来"

    # 再双击一次 exe：应该只把窗口叫出来，不起第二个进程
    before = len(subprocess.run(["tasklist", "/FI", "IMAGENAME eq 群语.exe"],
                                capture_output=True, text=True,
                                encoding="gbk", errors="replace").stdout.split("群语.exe")) - 1
    second = subprocess.run([EXE], cwd=os.path.dirname(EXE), env=env,
                            timeout=30).returncode
    time.sleep(2.0)
    after = len(subprocess.run(["tasklist", "/FI", "IMAGENAME eq 群语.exe"],
                               capture_output=True, text=True,
                               encoding="gbk", errors="replace").stdout.split("群语.exe")) - 1
    print(f"再点一次：退出码 {second}，进程数 {before} -> {after}，窗口可见",
          bool(u.IsWindowVisible(hwnd)))
    assert second == 0 and after == before, "重复启动没被拦住"
    assert u.IsWindowVisible(hwnd), "第二次启动没把窗口叫出来"

    # 托盘双击还原
    u.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    time.sleep(1.8)
    assert not u.IsWindowVisible(hwnd), "第二次没藏起来"
    tray_hwnd = u.FindWindowW("QunyuTrayWnd", "群语")
    print("托盘窗口", tray_hwnd)
    assert tray_hwnd, "托盘窗口没建起来"
    u.PostMessageW(tray_hwnd, 0x8000 + 20, 0, 0x0202)
    time.sleep(1.8)
    print("双击托盘后：窗口可见", bool(u.IsWindowVisible(hwnd)))
    assert u.IsWindowVisible(hwnd), "托盘点开没把窗口叫回来"

    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/files?limit=2&topic=list",
                                headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        files = json.loads(r.read().decode())
    print("内容分类：名单前两条", [f["filename"][:16] for f in files["rows"]])
    print("           分类统计", files["summary"]["topics"])
    assert all(f["topic"] == "list" for f in files["rows"]), "按内容筛没生效"

    # 课表要的两样东西：作息表 + 学期起点
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/schedule?days=7",
                                headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        sch = json.loads(r.read().decode())
    print("课表：作息", len(sch["periods"]), "节，第", sch["week_no"], "周，",
          len(sch["rows"]), "项")
    assert len(sch["periods"]) >= 8 and sch["term_start"] > 0, "课表缺少作息/学期起点"

    # 提醒开关：桌面模式下必须可用，且能落库
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/remind",
                                headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        rem = json.loads(r.read().decode())
    print("提醒：", {k: rem.get(k) for k in ("available", "enabled", "lead")},
          "下一项", (rem.get("next") or {}).get("title", "—")[:14])
    assert rem["available"] and rem["enabled"] and rem["lead"] == 1800, "提醒没起来"

    def set_remind(on):
        body = json.dumps({"enabled": on}).encode()
        rq = urllib.request.Request(f"http://127.0.0.1:{port}/api/remind", method="POST",
                                    headers={"X-Qunyu-Token": TOKEN,
                                             "Content-Type": "application/json"}, data=body)
        with urllib.request.urlopen(rq, timeout=5) as resp:
            return json.loads(resp.read().decode())

    assert set_remind(False)["enabled"] is False, "关提醒没生效"
    assert set_remind(True)["enabled"] is True, "开提醒没生效"
    print("提醒开关：关 → 开 正常")

    # 手工加一条日程，确认能存能删（自动抽的和手工的走同一条查询路径）
    def post(path, payload):
        rq = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST",
                                    headers={"X-Qunyu-Token": TOKEN,
                                             "Content-Type": "application/json"},
                                    data=json.dumps(payload).encode())
        with urllib.request.urlopen(rq, timeout=8) as resp:
            return json.loads(resp.read().decode())

    added = post("/api/schedule", {"title": "自检：手工日程", "date": "2026-12-11",
                                   "time": "14:30", "kind": "meeting"})
    assert added.get("ok"), f"加日程失败：{added}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/schedule?days=30",
                                headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        sch = json.loads(r.read().decode())
    mine = [x for x in sch["rows"] if x.get("manual") and x["title"] == "自检：手工日程"]
    assert mine, "手工日程没出现在列表里"
    assert post("/api/schedule/delete", {"event_id": mine[0]["event_id"]})["ok"], "删不掉"
    print("手工日程：新增 → 查到 → 删除 正常")

    # AI 助手：没配密钥时必须老实说没配，不能假装能跑
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/agent",
                                headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        ag = json.loads(r.read().decode())
    print("助手：配置", ag["configured"], "处理方式", len(ag["modes"]), "种")
    assert len(ag["modes"]) == 4, "处理方式没给全"
    assert "api_key" not in json.dumps(ag), "密钥被回传到了前端"
    if not ag["configured"]:
        assert post("/api/agent/run", {"ids": [1]})["ok"] is False, "没配也让它跑了"
        print("           未配置时拒绝执行 正常")

    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", method="POST",
                                headers={"X-Qunyu-Token": TOKEN,
                                         "Content-Type": "application/json"},
                                data=b"{}")
    urllib.request.urlopen(req, timeout=5).read()
    for _ in range(60):
        if proc.poll() is not None:
            break
        time.sleep(0.25)
    print("退出后进程退出码", proc.poll())
    assert proc.poll() is not None, "退出接口没能结束进程"
    print("OK")
finally:
    # 按进程树收尾：onefile 的引导进程退出后，应用子进程仍可能活着占住端口
    from _prockill import stop
    stop(proc)
