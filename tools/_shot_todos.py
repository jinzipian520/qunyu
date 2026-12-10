"""截图：待办页（看板/分派统计那一排 + 加一条按钮）。

    PYTHONPATH=. python tools/_shot_todos.py
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
import urllib.request

import websocket

from qunyu.config import Config
from qunyu.server import make_server
from qunyu.service import SyncService
from qunyu.store import Store

PORT = 8798
CDP = 9344
TOKEN = "shot"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "ui-shots")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
_id = 0


def send(ws, method, **params):
    global _id
    _id += 1
    ws.send(json.dumps({"id": _id, "method": method, "params": params}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == _id:
            if "error" in msg:
                raise RuntimeError(f"{method}: {msg['error']}")
            return msg.get("result", {})


def js(ws, expr):
    r = send(ws, "Runtime.evaluate", expression=expr, awaitPromise=True,
             returnByValue=True)
    if r.get("exceptionDetails"):
        raise RuntimeError(r["exceptionDetails"].get("text"))
    return r.get("result", {}).get("value")


def shot(ws, name):
    r = send(ws, "Page.captureScreenshot", format="png", captureBeyondViewport=True)
    with open(os.path.join(OUT, name), "wb") as f:
        f.write(base64.b64decode(r["data"]))
    print("saved", name)


def main() -> None:
    cfg = Config.load()
    store = Store(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "dist", "data", "qunyu.db"))
    service = SyncService(store, cfg, interval=900)
    httpd, _api = make_server(store, cfg, service, port=PORT, token=TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1280,900",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-td"),
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        page = None
        for _ in range(40):
            try:
                lst = json.loads(urllib.request.urlopen(
                    f"http://127.0.0.1:{CDP}/json/list", timeout=2).read())
                page = [t for t in lst if t["type"] == "page"]
                if page:
                    break
            except Exception:                       # noqa: BLE001
                pass
            time.sleep(0.3)
        assert page, "浏览器没起来"
        ws = websocket.create_connection(page[0]["webSocketDebuggerUrl"], timeout=60)
        for m in ("Page.enable", "Runtime.enable"):
            send(ws, m)
        send(ws, "Emulation.setDeviceMetricsOverride", width=1280, height=900,
             deviceScaleFactor=1, mobile=False)

        for theme, name in (("light", "19-待办页-浅色.png"),
                            ("dark", "20-待办页-深色.png")):
            send(ws, "Emulation.setEmulatedMedia",
                 features=[{"name": "prefers-color-scheme", "value": theme}])
            send(ws, "Page.navigate",
                 url=f"http://127.0.0.1:{PORT}/?t={TOKEN}&r={int(time.time())}")
            time.sleep(3.0)
            js(ws, "document.querySelector('[data-view=\"todos\"]').click()")
            time.sleep(3.0)
            # 量一下左边距：两个按钮的左边缘到内容区左边缘的距离
            gap = js(ws, """(() => {
              const b = document.querySelector('#qxTodoBar');
              const bar = document.querySelector('#v-todos .bar');
              if(!b || !bar) return 'missing';
              const r1 = b.getBoundingClientRect(), r0 = bar.getBoundingClientRect();
              const btn = b.querySelector('.qx-btn').getBoundingClientRect();
              return JSON.stringify({barLeft: Math.round(r0.left),
                btnLeft: Math.round(btn.left), gap: Math.round(btn.left - r0.left),
                labels: [...b.querySelectorAll('.qx-btn')].map(x => x.innerText)});
            })()""")
            print(theme, "·", gap)
            shot(ws, name)
            # 「+ 加一条」点了要真的能开表单：openTodoForm 不在作用域的话，
            # 按钮看着在、点下去没反应，比没有按钮更糟。
            ok = js(ws, """(() => {
              const b = document.querySelector('#qxTodoBar [data-a=add]');
              if(!b) return 'no-button';
              b.click();
              const f = document.querySelector('#tdForm');
              return JSON.stringify({opened: !!(f && f.classList.contains('on')),
                title: (document.querySelector('#tdTitle') || {}).textContent || ''});
            })()""")
            print(theme, "· 点加一条:", ok)
            shot(ws, name.replace("待办页", "加一条弹窗"))
            js(ws, "document.querySelector('#tdForm')&&document.querySelector('#tdForm').classList.remove('on')")
            # 切到看板视图，确认那排按钮在列视图下也不贴边
            js(ws, "document.querySelector('#qxTodoBar [data-a=board]').click()")
            time.sleep(2.0)
            kb = js(ws, """(() => {
              const b = document.querySelector('#qxTodoBar');
              const col = document.querySelector('.kcol');
              const r1 = b && b.getBoundingClientRect();
              const r2 = col && col.getBoundingClientRect();
              return JSON.stringify({barInDom: !!b, barLeft: r1 ? Math.round(r1.left) : null,
                firstColLeft: r2 ? Math.round(r2.left) : null});
            })()""")
            print(theme, "· 看板:", kb)
            shot(ws, name.replace("待办页", "看板"))
    finally:
        if ws:
            ws.close()
        proc.terminate()
        httpd.shutdown()
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
