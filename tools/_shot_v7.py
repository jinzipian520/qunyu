"""v7 全量自检：十个视图 + 新功能（命令面板/主题/备份/隐私/星标/分页）。

    python tools/_shot_v7.py [端口]

只读页面，唯一写操作是改 localStorage 的主题和星标（星标会 POST 一条，
测完会删掉）。前置：QUNYU_TOKEN=dev 的开发服务在跑。
"""

import base64
import json
import os
import subprocess
import sys
import time
import urllib.request

import websocket

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
CDP = 9361
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "ui-shots", "v7")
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
    r = send(ws, "Runtime.evaluate", expression=expr, awaitPromise=True,
             returnByValue=True)
    exc = r.get("exceptionDetails")
    if exc:
        return "EXC " + str(exc.get("exception", {}).get("description", ""))[:200]
    return r.get("result", {}).get("value")


def shot(ws, name):
    r = send(ws, "Page.captureScreenshot", format="png")
    open(os.path.join(OUT, name), "wb").write(base64.b64decode(r["data"]))
    print("  saved", name)


def open_ws(width=1600, height=1000, dark=False):
    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", f"--window-size={width},{height}",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."),
                                           "qy-v7-" + str(int(time.time()))),
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    page = None
    for _ in range(60):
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
    send(ws, "Emulation.setDeviceMetricsOverride", width=width, height=height,
         deviceScaleFactor=1, mobile=False)
    send(ws, "Emulation.setEmulatedMedia", features=[
        {"name": "prefers-color-scheme", "value": "dark" if dark else "light"}])
    return proc, ws


def main():
    proc, ws = open_ws()
    try:
        url = f"http://127.0.0.1:{PORT}/?t=dev&v7={int(time.time())}"
        send(ws, "Page.navigate", url=url)
        time.sleep(4.0)

        print("默认视图:", js(ws, "VIEW"))
        print("主题:", js(ws, "document.documentElement.className || '(浅)'"))
        shot(ws, "01-今日.png")

        # 一、十个视图逐个进，检查有没有异常、内容是否渲染
        views = ["todos", "schedule", "relay", "agent", "files", "outputs",
                 "people", "messages", "settings", "insight"]
        for i, v in enumerate(views, start=2):
            js(ws, f"setView('{v}')")
            time.sleep(1.3)
            body = js(ws, f"(()=>{{const el=document.querySelector('#v-{v} .scroll')"
                          f"||document.querySelector('#v-{v}');"
                          f"return el?el.innerText.trim().length:0;}})()")
            print(f"  {v}: 文本 {body} 字")
            shot(ws, f"{i:02d}-{v}.png")

        # 二、命令面板：真的按 Ctrl+K，而不是直接调 palOpen()
        # （直接调函数测不出"另一个监听器也接了这个快捷键"这类冲突）
        js(ws, "setView('insight')")
        time.sleep(0.8)
        for t in ("keyDown", "keyUp"):
            send(ws, "Input.dispatchKeyEvent", type=t, modifiers=2,
                 key="k", code="KeyK", windowsVirtualKeyCode=75)
        time.sleep(0.6)
        print("Ctrl+K 后面板:", js(ws, "PAL.open"),
              "· 焦点:", js(ws, "document.activeElement && document.activeElement.id"),
              "· 当前视图:", js(ws, "VIEW"))
        js(ws, "document.getElementById('palQ').value='军训'; palSearch()")
        time.sleep(1.2)
        print("面板分组:", js(ws, "document.querySelectorAll('#palOut .pal-g').length"),
              "· 行:", js(ws, "document.querySelectorAll('#palOut .pal-i').length"))
        shot(ws, "12-命令面板.png")
        js(ws, "palClose()")

        # 三、主题：设置页里切深色
        js(ws, "setView('settings')")
        time.sleep(2.0)
        print("设置卡:", js(ws, "document.querySelectorAll('#setBody .card').length"))
        js(ws, "document.querySelector('#setTheme button[data-th=\"dark\"]').click()")
        time.sleep(0.5)
        print("切深色后 html:", js(ws, "document.documentElement.className"))
        shot(ws, "13-设置-深色.png")
        js(ws, "setView('insight')")
        time.sleep(1.4)
        shot(ws, "14-今日-深色.png")
        js(ws, "document.querySelector('#setTheme button')")  # 重新进设置再切回
        js(ws, "setView('settings')")
        time.sleep(1.0)
        js(ws, "document.querySelector('#setTheme button[data-th=\"light\"]').click()")
        time.sleep(0.4)

        # 四、今日页四个数字能不能点
        js(ws, "setView('insight')")
        time.sleep(1.2)
        n = js(ws, "document.querySelectorAll('#insInner [data-jump]').length")
        print("可点计数:", n)
        js(ws, "document.querySelector('[data-jump=\"due7\"]').click()")
        time.sleep(1.0)
        print("跳到:", js(ws, "VIEW"), "· 筛选:", js(ws, "TODO_DUE"),
              "· 筛出:", js(ws, "document.querySelectorAll('#todoBody .todo').length"))
        shot(ws, "15-从今日跳到待办-7天内.png")

        # 五、星标：给第一条消息加星，再看今日置顶
        js(ws, "setView('messages')")
        time.sleep(1.6)
        first = js(ws, "(()=>{const b=document.querySelector('#list .msg .star');"
                       "if(!b) return 0;b.click();return 1;})()")
        time.sleep(0.9)
        print("星标:", js(ws, "STARS.msg.size"), "(点了" + str(first) + ")")
        js(ws, "setView('insight')")
        time.sleep(1.2)
        print("置顶卡:", js(ws, "document.querySelectorAll('.ins-card.pin .irow').length"))
        shot(ws, "16-今日-置顶.png")
        # 撤掉刚才那条
        js(ws, """(async()=>{const r=[...STARS.msg];for(const id of r){
                 await fetch('/api/star',{method:'POST',headers:{'Content-Type':'application/json',
                 'X-Qunyu-Token':TOKEN},body:JSON.stringify({kind:'message',ref_id:id,off:1})});}
                 await loadStars();})()""")
        time.sleep(0.8)

        # 六、分页：资料库滚动加载
        js(ws, "setView('files')")
        time.sleep(1.8)
        rowsel = "document.querySelectorAll('#fileBody [data-fs]').length"
        print("资料库首屏行:", js(ws, rowsel),
              "· 总数:", js(ws, "PG.files.total"),
              "· 底部提示:", js(ws, "(document.getElementById('fileMore')||{}).textContent"))
        js(ws, "(()=>{const b=document.getElementById('fileBody');b.scrollTop=b.scrollHeight;})()")
        time.sleep(1.6)
        print("滚到底后行:", js(ws, rowsel),
              "· 底部提示:", js(ws, "(document.getElementById('fileMore')||{}).textContent"))
        shot(ws, "17-资料库-分页.png")

        # 七、多宽度溢出
        for w, h in ((1440, 900), (1200, 860), (980, 820), (860, 780)):
            send(ws, "Emulation.setDeviceMetricsOverride", width=w, height=h,
                 deviceScaleFactor=1, mobile=False)
            time.sleep(0.6)
            for v in ("insight", "agent", "settings", "files"):
                js(ws, f"setView('{v}')")
                time.sleep(0.5)
                over = js(ws, "document.documentElement.scrollWidth"
                              " - document.documentElement.clientWidth")
                if over:
                    print(f"  !! {w}px {v} 横向溢出 {over}")
            print(f"  {w}px ok")
        send(ws, "Emulation.setDeviceMetricsOverride", width=1600, height=1000,
             deviceScaleFactor=1, mobile=False)
        time.sleep(0.5)

        # 八、深链与后退
        js(ws, "setView('todos')")
        time.sleep(0.5)
        js(ws, "setView('schedule')")
        time.sleep(0.5)
        print("hash:", js(ws, "location.hash"), "· 历史长度:", js(ws, "history.length"))
        js(ws, "history.back()")
        time.sleep(0.8)
        print("后退后:", js(ws, "VIEW"))

        print("\n控制台错误:", len(ERRORS))
        for e in ERRORS[:10]:
            print("  !", e[:220])
    finally:
        try:
            proc.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    main()
