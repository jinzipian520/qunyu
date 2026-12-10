"""问答页升级后的截图：AI 总结 / 没有答案 / 只检索 / 深色 / 窄窗。

    python tools/_shot_qa.py

需要先跑起服务（默认 8799，无令牌）且配置里有可用的模型。
"""

import base64
import json
import os
import subprocess
import time
import urllib.request

import websocket

PORT = 8799
CDP = 9339
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "ui-shots", "qa")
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


def ask(ws, q, wait=9.0):
    """填问题、确保 AI 开着、点查询，等结果落下来。"""
    js(ws, f"""(()=>{{
        document.querySelectorAll('.view').forEach(v=>v.classList.remove('on'));
        document.getElementById('v-qa').classList.add('on');
        const q=$('#qaQ'); q.value={json.dumps(q, ensure_ascii=False)};
        document.getElementById('qaAI').checked=true;
        document.getElementById('btnQa').click();
    }})()""")
    for _ in range(int(wait / 0.4)):
        time.sleep(0.4)
        if js(ws, "!!document.querySelector('.qa-ai') || !!document.querySelector('.qa-ans')"):
            break
    time.sleep(0.8)


def main():
    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1360,940",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-qa"),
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
        ws = websocket.create_connection(page[0]["webSocketDebuggerUrl"], timeout=60)
        for m in ("Page.enable", "Runtime.enable", "Network.enable"):
            send(ws, m)
        send(ws, "Network.setCacheDisabled", cacheDisabled=True)
        send(ws, "Emulation.setDeviceMetricsOverride", width=1360, height=940,
             deviceScaleFactor=1, mobile=False)
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])

        send(ws, "Page.navigate", url=f"http://127.0.0.1:{PORT}/?r={int(time.time())}")
        time.sleep(3.4)

        ask(ws, "军训啥时候开始")
        shot(ws, "01-AI答案-浅色.png")
        print("结论:", js(ws, "(document.querySelector('.qa-ai .concl')||{}).innerText"))
        print("要点:", js(ws, "document.querySelectorAll('.qa-ai .pts li').length"),
              "· 角标", js(ws, "document.querySelectorAll('.qa-cite').length"),
              "· 依据", js(ws, "document.querySelectorAll('.qa-hit').length"),
              "· 随后", js(ws, "document.querySelectorAll('.qa-hit .nx').length"))

        ask(ws, "宿舍几点关门")
        shot(ws, "02-宿舍-浅色.png")
        print("宿舍结论:", js(ws, "(document.querySelector('.qa-ai .concl')||{}).innerText"))

        ask(ws, "学校发的奖学金什么时候到账")
        shot(ws, "03-没有答案.png")
        print("无答案结论:", js(ws, "(document.querySelector('.qa-ai .concl')||{}).innerText"))

        # 只检索
        js(ws, """(()=>{document.getElementById('qaAI').checked=false;
                 document.getElementById('btnQa').click();})()""")
        time.sleep(2.4)
        shot(ws, "04-只检索.png")

        # 深色
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "dark"}])
        time.sleep(0.6)
        ask(ws, "军训啥时候开始")
        shot(ws, "05-AI答案-深色.png")

        # 窄窗口
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])
        send(ws, "Emulation.setDeviceMetricsOverride", width=900, height=820,
             deviceScaleFactor=1, mobile=False)
        time.sleep(0.6)
        ask(ws, "军训啥时候开始")
        shot(ws, "06-窄窗口.png")
        print("横向溢出:", js(ws, "document.documentElement.scrollWidth - document.documentElement.clientWidth"))
        ws.close()
        print("done")
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
