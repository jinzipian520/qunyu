"""今日 / 接龙 / 问答 三个新页面的截图。

    python tools/_shot_insight.py

需要先跑起服务（默认 8799，无令牌）。截图落到 ui-shots/insight/。
"""

import base64
import json
import os
import subprocess
import time
import urllib.request

import websocket

PORT = 8799
CDP = 9338
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "ui-shots", "insight")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

os.makedirs(OUT, exist_ok=True)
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
    r = send(ws, "Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
    return r.get("result", {}).get("value")


def shot(ws, name):
    r = send(ws, "Page.captureScreenshot", format="png")
    open(os.path.join(OUT, name), "wb").write(base64.b64decode(r["data"]))
    print("saved", name)


def main():
    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1360,940",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-ins"),
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        page = None
        for _ in range(40):
            try:
                lst = json.loads(urllib.request.urlopen(
                    f"http://127.0.0.1:{CDP}/json/list", timeout=2).read())
                page = [t for t in lst if t["type"] == "page"]
                if page:
                    break
            except Exception:
                pass
            time.sleep(0.3)
        assert page, "浏览器没起来"
        ws = websocket.create_connection(page[0]["webSocketDebuggerUrl"], timeout=40)
        for m in ("Page.enable", "Runtime.enable", "Network.enable"):
            send(ws, m)
        send(ws, "Network.setCacheDisabled", cacheDisabled=True)
        send(ws, "Emulation.setDeviceMetricsOverride", width=1360, height=940,
             deviceScaleFactor=1, mobile=False)
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])

        send(ws, "Page.navigate", url=f"http://127.0.0.1:{PORT}/?r={int(time.time())}")
        time.sleep(3.2)

        js(ws, "setView('insight')")
        time.sleep(2.6)
        shot(ws, "01-今日.png")
        print("KPIs", js(ws, "document.querySelectorAll('.kpi').length"))
        print("weeks", js(ws, "document.querySelectorAll('.wkb').length"))
        print("tabs clipped", js(ws, """(()=>{const t=document.getElementById('tabs');
            return t.scrollWidth > t.clientWidth;})()"""))

        js(ws, "setView('relay')")
        time.sleep(2.4)
        shot(ws, "02-接龙列表.png")
        print("relay rows", js(ws, "document.querySelectorAll('.rl').length"))

        js(ws, "document.querySelector('.rl').click()")
        time.sleep(1.6)
        shot(ws, "03-接龙详情.png")
        print("names", js(ws, "document.querySelectorAll('#rlDetail .nm').length"))
        print("missing", js(ws, "document.querySelectorAll('#rlDetail .nm.miss').length"))
        js(ws, "document.getElementById('rlX').click()")
        time.sleep(0.4)

        js(ws, "setView('qa')")
        time.sleep(0.8)
        js(ws, """(()=>{const q=document.getElementById('qaQ');
                 q.value='学生证怎么确认'; document.getElementById('btnQa').click();})()""")
        time.sleep(2.6)
        shot(ws, "04-问答.png")
        print("hits", js(ws, "document.querySelectorAll('.qa-hit').length"))

        # 学期起点弹窗
        js(ws, "setView('insight')")
        time.sleep(1.2)
        js(ws, "document.getElementById('btnTerm').click()")
        time.sleep(0.8)
        shot(ws, "05-学期设置.png")
        js(ws, "document.getElementById('termCancel').click()")
        time.sleep(0.3)

        # 深色
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "dark"}])
        time.sleep(1.0)
        shot(ws, "06-今日-深色.png")
        js(ws, "setView('relay')")
        time.sleep(1.8)
        shot(ws, "07-接龙-深色.png")

        # 窄窗口
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])
        send(ws, "Emulation.setDeviceMetricsOverride", width=900, height=800,
             deviceScaleFactor=1, mobile=False)
        js(ws, "setView('insight')")
        time.sleep(2.0)
        shot(ws, "08-窄窗口.png")
        print("tabs clipped @900", js(ws, """(()=>{const t=document.getElementById('tabs');
            return t.scrollWidth + '/' + t.clientWidth;})()"""))
        ws.close()
        print("done")
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
