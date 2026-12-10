"""截图：答案区的「库里其他记录」块。

    PYTHONPATH=. python tools/_shot_facts.py

不起模型、不真提问：直接把一条构造好的答案塞进 `AG.log` 再渲染，
这样截图只看版式，不受"这台机器配没配 Key""库里有几条命中"影响。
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

from qunyu.app import _prepare_config, data_base
from qunyu.config import Config
from qunyu.server import make_server
from qunyu.service import SyncService
from qunyu.store import Store

PORT = 8799
CDP = 9341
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
    return r.get("result", {}).get("value")


def shot(ws, name):
    r = send(ws, "Page.captureScreenshot", format="png", captureBeyondViewport=True)
    path = os.path.join(OUT, name)
    with open(path, "wb") as f:
        f.write(base64.b64decode(r["data"]))
    print("saved", path)


# 一条典型的答案：8 条群消息 + 1 份文件 + 5 类库记录。
# 数据取自真实库，文案也是真实会出现的形状（接龙那条带 28 人）。
PAYLOAD = {
    "ok": True,
    "hits": [
        {"n": 1, "chat_name": "26广电2班信息群", "sender": "辅导员",
         "sent_at": 1796882253, "text": "军训动员大会通知：12月9日上午11:00 在大讲堂开展"},
        {"n": 2, "chat_name": "范正栓", "sender": "范正栓",
         "sent_at": 1796881000, "text": "明天军训[捂脸]"},
    ],
    "scanned": 13117,
    "confidence": 0.62,
    "docs": [{"att_id": 1, "filename": "军训安排表.pdf", "page": 2,
              "snippet": "12月9日 11:00 大讲堂 202 教室", "chat_name": "26广电2班信息群",
              "sent_at": 1796882000}],
    "imgs": [],
    "facts": {"groups": [
        {"kind": "todo", "label": "待办", "count": 2, "items": [
            {"id": 1, "title": "各班统计参加军训动员大会的人数",
             "body": "标签：请、参加", "when": "2026-12-09 11:00",
             "chat_name": "26广电2班信息群", "hint": "未完成"},
            {"id": 2, "title": "把大讲堂 202 的钥匙交给辅导员",
             "body": "", "when": "2026-12-09 10:30",
             "chat_name": "26广电2班信息群", "hint": "已完成"}]},
        {"kind": "event", "label": "事件", "count": 1, "items": [
            {"id": 3, "title": "军训动员大会", "body": "大讲堂 202",
             "when": "2026-12-09 11:00", "chat_name": "26广电2班信息群",
             "hint": "会议"}]},
        {"kind": "relay", "label": "接龙", "count": 1, "items": [
            {"id": 4, "title": "军训服装尺码接龙",
             "body": "赵雪鸥、盘明珠、董钊麟、温逸轩、卓紫炫、范正栓 等 28 人",
             "when": "2026-12-08 21:40", "chat_name": "26广电2班信息群",
             "hint": "进行中"}]},
        {"kind": "people", "label": "成员", "count": 1, "items": [
            {"id": 5, "title": "盘明珠", "body": "", "when": "2026-12-08 22:10",
             "chat_name": "", "hint": "班长"}]},
        {"kind": "file", "label": "文件", "count": 1, "items": [
            {"id": 6, "title": "军训安排表.pdf", "body": "",
             "when": "2026-12-08 20:02", "chat_name": "26广电2班信息群",
             "hint": "184 KB"}]},
    ]},
}

INJECT = """(()=>{
  // 必须先切页：initAg() 会把 AG 整个重建，先塞进去的 log 会被清掉
  setView('agent');
  AG.mode = 'kb';
  AG.busy = false;
  AG.log = [
    {r:'me', t:'接龙还差谁、军训动员大会几点', st:'done'},
    {r:'kb', d: __D__}
  ];
  renderAg(true);
  return AG.log.length;
})()"""


def main() -> None:
    base = data_base()
    cfg = _prepare_config(base) or Config.load()
    store = Store(cfg.db_path)
    service = SyncService(store, cfg, interval=900)
    httpd, _api = make_server(store, cfg, service, port=PORT, token=None)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    proc = subprocess.Popen(
        [CHROME, f"--remote-debugging-port={CDP}", "--headless=new",
         "--disable-gpu", "--hide-scrollbars", "--window-size=1280,1000",
         "--user-data-dir=" + os.path.join(os.environ.get("TEMP", "."), "qy-shot-facts"),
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
        send(ws, "Emulation.setDeviceMetricsOverride", width=1280, height=1000,
             deviceScaleFactor=1, mobile=False)

        expr = INJECT.replace("__D__", json.dumps(PAYLOAD, ensure_ascii=False))
        for theme, name in (("light", "06-库记录-浅色.png"),
                            ("dark", "07-库记录-深色.png")):
            send(ws, "Emulation.setEmulatedMedia",
                 features=[{"name": "prefers-color-scheme", "value": theme}])
            send(ws, "Page.navigate",
                 url=f"http://127.0.0.1:{PORT}/?r={int(time.time())}")
            time.sleep(3.0)
            n = js(ws, expr)
            time.sleep(0.6)
            print(theme, "注入消息数:", n,
                  "· 库记录块:", js(ws, "document.querySelectorAll('.ag-facts').length"),
                  "· 条目:", js(ws, "document.querySelectorAll('.ag-fact .fi').length"),
                  "· 来源角标:", js(ws,
                      "(document.querySelector('.ag-m.ai .ag-who, .ag-m.ai .who')||{}).innerText"))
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
