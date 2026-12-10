"""截图：图库的「识别时间段」弹层。

    PYTHONPATH=. python tools/_shot_gal_range.py

走真实服务 + 真实页面，点按钮打开弹层再截——不手写 HTML，
否则截出来的是"我以为的样子"。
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
TOKEN = "shot"
CDP = 9346
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "ui-shots")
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
        return "ERR: " + str(r["exceptionDetails"].get("text"))
    return r.get("result", {}).get("value")


def main() -> None:
    cfg = Config.load()
    store = Store(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "dist", "data", "qunyu.db"))
    service = SyncService(store, cfg, interval=99999)
    httpd, _api = make_server(store, cfg, service, port=PORT, token=TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1280,860",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-range"),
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
            except Exception:                          # noqa: BLE001
                pass
            time.sleep(0.3)
        ws = websocket.create_connection(page[0]["webSocketDebuggerUrl"], timeout=60)
        for m in ("Page.enable", "Runtime.enable"):
            send(ws, m)
        send(ws, "Emulation.setDeviceMetricsOverride", width=1280, height=860,
             deviceScaleFactor=1, mobile=False)

        for theme, name in (("light", "11-识别时间段-浅色.png"),
                            ("dark", "12-识别时间段-深色.png")):
            send(ws, "Emulation.setEmulatedMedia",
                 features=[{"name": "prefers-color-scheme", "value": theme}])
            send(ws, "Page.navigate",
                 url=f"http://127.0.0.1:{PORT}/?t={TOKEN}&r={int(time.time())}")
            time.sleep(3.0)
            js(ws, "setView('gallery'); 'ok'")
            time.sleep(1.8)
            js(ws, "openGalRange(); 'ok'")
            time.sleep(0.7)
            print(theme, "· 弹层打开:", js(ws, "document.querySelector('#galRangeForm').classList.contains('on')"),
                  "· 起始日:", js(ws, "document.querySelector('#galRangeSince').value"),
                  "· 结束日:", js(ws, "document.querySelector('#galRangeUntil').value"))
            r = send(ws, "Page.captureScreenshot", format="png")
            with open(os.path.join(OUT, name), "wb") as f:
                f.write(base64.b64decode(r["data"]))
            print("saved", name)
    finally:
        if ws:
            ws.close()
        proc.terminate()
        httpd.shutdown()
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
