"""布局改动前后对比截图：宽屏（1800）与常规（1360）各拍一遍关键页面。

用法：python tools/_shot_layout.py [输出目录]
前置：开发服务已跑在 8799。
"""
import base64
import json
import os
import subprocess
import sys
import time
import urllib.request

import websocket

CDP = 9361
PORT = 8799
OUT = sys.argv[1] if len(sys.argv) > 1 else "ui-shots/layout"

PAGES = [
    ("todos", "待办"),
    ("insight", "今日"),
    ("files", "文件"),
    ("people", "成员"),
    ("qa", "问答"),
]


def send(ws, method, **params):
    global _id
    _id += 1
    ws.send(json.dumps({"id": _id, "method": method, "params": params}))
    while True:
        r = json.loads(ws.recv())
        if r.get("id") == _id:
            return r.get("result", {})


_id = 0


def js(ws, expr):
    return send(ws, "Runtime.evaluate", expression=expr, awaitPromise=True,
                returnByValue=True).get("result", {}).get("value")


def main():
    os.makedirs(OUT, exist_ok=True)
    chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    proc = subprocess.Popen(
        [chrome, f"--remote-debugging-port={CDP}", "--headless=new", "--disable-gpu",
         "--hide-scrollbars", "--window-size=1800,1000",
         "--user-data-dir=" + os.environ.get("TEMP", ".") + "\\qy-layout", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    page = None
    for _ in range(40):
        try:
            lst = json.loads(urllib.request.urlopen(
                f"http://127.0.0.1:{CDP}/json/list", timeout=2).read())
            page = [t for t in lst if t["type"] == "page"]
            if page:
                break
        except Exception:                                   # noqa: BLE001
            pass
        time.sleep(0.3)
    ws = websocket.create_connection(page[0]["webSocketDebuggerUrl"], timeout=40)
    for m in ("Page.enable", "Runtime.enable"):
        send(ws, m)
    try:
        for width, tag in ((1800, "宽屏1800"), (1360, "常规1360")):
            send(ws, "Emulation.setDeviceMetricsOverride", width=width, height=980,
                 deviceScaleFactor=1, mobile=False)
            send(ws, "Page.navigate", url=f"http://127.0.0.1:{PORT}/?r={int(time.time())}")
            time.sleep(3.2)
            for view, label in PAGES:
                js(ws, f"setView('{view}')")
                time.sleep(1.4)
                if view == "qa":
                    # 空状态和"有答案"是两种完全不同的版式，各留一张
                    shot = send(ws, "Page.captureScreenshot", format="png")
                    open(os.path.join(OUT, f"{tag}-{label}-空.png"), "wb").write(
                        base64.b64decode(shot["data"]))
                    js(ws, "(()=>{document.getElementById('qaAI').checked=false;"
                           "document.getElementById('qaQ').value='军训什么时候开始';"
                           "askKB();})()")
                    time.sleep(6.0)
                    shot = send(ws, "Page.captureScreenshot", format="png")
                    open(os.path.join(OUT, f"{tag}-{label}-答案.png"), "wb").write(
                        base64.b64decode(shot["data"]))
                    print(f"{tag}-{label}-答案.png      两栏已渲染")
                    continue
                info = js(ws, """(()=>{
                  const w=document.querySelector('.view.on');
                  const inner=w&&w.querySelector('.inner');
                  const r=inner?inner.getBoundingClientRect():null;
                  return r?{w:Math.round(r.width),l:Math.round(r.left),
                            rr:Math.round(window.innerWidth-r.right),win:window.innerWidth}:null;
                })()""")
                shot = send(ws, "Page.captureScreenshot", format="png")
                name = f"{tag}-{label}.png"
                open(os.path.join(OUT, name), "wb").write(base64.b64decode(shot["data"]))
                print(f"{name:22s} {info}")
    finally:
        ws.close()
        proc.terminate()


if __name__ == "__main__":
    main()
