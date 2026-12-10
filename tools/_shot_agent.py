"""助手工作台/设置页的截图与自检。

    python tools/_shot_agent.py [端口]

前置：开发服务已跑起来（QUNYU_TOKEN=dev）。脚本只读页面，不发写操作。
"""

import base64
import json
import os
import subprocess
import sys
import time
import urllib.request

import websocket

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8766
CDP = 9341
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "ui-shots", "agent")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
os.makedirs(OUT, exist_ok=True)

_id = 0
ERRORS = []


def send(ws, method, **params):
    global _id
    _id += 1
    ws.send(json.dumps({"id": _id, "method": method, "params": params}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("method") == "Runtime.consoleAPICalled":
            args = msg["params"].get("args") or []
            txt = " ".join(str(a.get("value", "")) for a in args)
            if msg["params"].get("type") == "error":
                ERRORS.append(txt)
        if msg.get("method") == "Runtime.exceptionThrown":
            d = msg["params"]["exceptionDetails"]
            ERRORS.append(d.get("text", "") + " " + str(
                (d.get("exception") or {}).get("description", ""))[:300])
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


def open_ws():
    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1600,1000",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."),
                                           "qy-shot-agent-" + str(int(time.time()))),
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    page = None
    for _ in range(50):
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
    return proc, ws


def main():
    proc, ws = open_ws()
    try:
        send(ws, "Emulation.setDeviceMetricsOverride", width=1600, height=1000,
             deviceScaleFactor=1, mobile=False)
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])
        url = f"http://127.0.0.1:{PORT}/?t=dev&r={int(time.time())}"
        send(ws, "Page.navigate", url=url)
        time.sleep(3.6)

        print("默认页:", js(ws, "VIEW"))
        shot(ws, "01-默认页-今日.png")

        # 助手页：先放两条"问过的"，左栏才看得出两个区块的关系
        js(ws, "localStorage.setItem('qy.qa.hist', JSON.stringify("
               "['军训什么时候开始','宿舍几点关门']))")
        js(ws, "setView('agent')")
        time.sleep(0.8)
        shot(ws, "02-助手-空态.png")
        print("空态标题:", js(ws, "document.querySelector('.ag-hello .hi').innerText"))

        # 问一句（只检索，不花钱）
        js(ws, """(()=>{document.getElementById('agSum').checked=false;
                 document.getElementById('agQ').value='军训什么时候开始';
                 document.getElementById('agSend').click();})()""")
        for _ in range(30):
            time.sleep(0.4)
            if js(ws, "!!document.querySelector('.ag-fold') || !!document.querySelector('.ag-none')"):
                break
        time.sleep(0.6)
        shot(ws, "03-提问-结论.png")
        print("结论:", js(ws, "(document.querySelector('.qa-ai .concl')||{}).innerText"))
        print("依据折叠:", js(ws, "document.querySelectorAll('.ag-fold').length"),
              "· 命中:", js(ws, "document.querySelectorAll('.qa-hit').length"))

        # 展开依据
        js(ws, "(()=>{const d=document.querySelector('.ag-fold'); if(d) d.open=true;})()")
        time.sleep(0.5)
        shot(ws, "04-展开依据.png")

        # AI 归纳开
        js(ws, """(()=>{document.getElementById('agSum').checked=true;
                 document.getElementById('agQ').value='宿舍几点关门';
                 document.getElementById('agSend').click();})()""")
        for _ in range(60):
            time.sleep(0.5)
            if js(ws, "document.querySelectorAll('.ag-m.ai').length >= 4 && "
                     "!document.querySelector('.ag-wait')"):
                break
        time.sleep(0.8)
        shot(ws, "05-AI归纳.png")
        print("AI 结论:", js(ws, """(()=>{const c=document.querySelectorAll('.qa-ai .concl');
                 return c.length? c[c.length-1].innerText : '';})()"""))

        # 长对话滚动到底 + 深色
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "dark"}])
        time.sleep(0.7)
        shot(ws, "06-助手-深色.png")

        # 窄窗口
        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "light"}])
        send(ws, "Emulation.setDeviceMetricsOverride", width=1000, height=900,
             deviceScaleFactor=1, mobile=False)
        time.sleep(0.7)
        shot(ws, "07-助手-窄窗.png")
        print("窄窗横向溢出:", js(ws,
              "document.documentElement.scrollWidth - document.documentElement.clientWidth"))

        # 设置页
        send(ws, "Emulation.setDeviceMetricsOverride", width=1600, height=1000,
             deviceScaleFactor=1, mobile=False)
        js(ws, "setView('settings')")
        time.sleep(1.6)
        shot(ws, "08-设置.png")
        print("设置卡数:", js(ws, "document.querySelectorAll('#setBody .card').length"))
        print("学期起点:", js(ws, "document.getElementById('setTermDate').value"))
        print("设置横向溢出:", js(ws,
              "document.documentElement.scrollWidth - document.documentElement.clientWidth"))

        send(ws, "Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": "dark"}])
        time.sleep(0.7)
        shot(ws, "09-设置-深色.png")

        # 顶栏顺序
        print("页签:", js(ws, "[...document.querySelectorAll('.tab')].map(b=>b.textContent.trim()).join(' | ')"))

        # 几个常见宽度下都不许横向溢出
        for w, hh in ((1360, 900), (900, 820), (760, 800)):
            send(ws, "Emulation.setDeviceMetricsOverride", width=w, height=hh,
                 deviceScaleFactor=1, mobile=False)
            time.sleep(0.7)
            for view in ("agent", "settings"):
                js(ws, f"setView('{view}')")
                time.sleep(0.5)
                print(f"  {w}px {view} 溢出:",
                      js(ws, "document.documentElement.scrollWidth"
                            " - document.documentElement.clientWidth"))

        if ERRORS:
            print("!! 页面报错:", ERRORS[:6])
        else:
            print("页面无 JS 报错")
        ws.close()
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
