"""截图：答案里的「群里的图片」块。

    PYTHONPATH=. python tools/_shot_pic.py

数据从**真实接口**取（`/api/kb/ask`），不手写 payload：手写的只能证明
"我以为的字段名"，证明不了"后端真的这么返回"。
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

PORT = 8799
CDP = 9343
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
    path = os.path.join(OUT, name)
    with open(path, "wb") as f:
        f.write(base64.b64decode(r["data"]))
    print("saved", path)


INJECT = """(()=>{
  setView('agent');
  AG.mode = 'kb';
  AG.busy = false;
  AG.log = [
    {r:'me', t:'昨天有没有补课', st:'done'},
    {r:'kb', d: __D__}
  ];
  renderAg(true);
  return AG.log.length;
})()"""


def main() -> None:
    # 故意直连 dist 那份库：假数据造在那里，走 data_base() 会连到源码库，
    # 截出来的就是"没有图片证据"的版本——白截。
    cfg = Config.load()
    store = Store(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "dist", "data", "qunyu.db"))
    service = SyncService(store, cfg, interval=900)
    httpd, _api = make_server(store, cfg, service, port=PORT, token=TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/api/kb/ask?t={TOKEN}",
        data=json.dumps({"q": "帮我加一个明天下午5点到6点的校园跑日程", "mode": "search"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        payload = json.loads(r.read().decode("utf-8"))
    print("接口返回：pics", len(payload.get("pics") or []),
          "| empty", (payload.get("time_scope") or {}).get("empty"))

    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1280,1100",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-pic"),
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
        send(ws, "Emulation.setDeviceMetricsOverride", width=1280, height=1100,
             deviceScaleFactor=1, mobile=False)

        expr = INJECT.replace("__D__", json.dumps(payload, ensure_ascii=False))
        for theme, name in (("light", "17-输入框-浅色.png"),
                            ("dark", "18-输入框-深色.png")):
            send(ws, "Emulation.setEmulatedMedia",
                 features=[{"name": "prefers-color-scheme", "value": theme}])
            send(ws, "Page.navigate",
                 url=f"http://127.0.0.1:{PORT}/?t={TOKEN}&r={int(time.time())}")
            time.sleep(3.0)
            js(ws, expr)
            time.sleep(0.8)
            print(theme, "· 图片块:", js(ws, "document.querySelectorAll('.ag-pics').length"),
                  "· 图:", js(ws, "document.querySelectorAll('.ag-pic').length"),
                  "· 缩略图宽:", js(ws, "(document.querySelector('.ag-pic img')||{}).naturalWidth"),
                  "· 角标:", js(ws, "(document.querySelector('.ag-who')||{}).innerText"))
            shot(ws, name)
    finally:
        if ws:
            ws.close()
        proc.terminate()
        httpd.shutdown()
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
