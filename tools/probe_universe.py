"""端到端探针：起一个真服务，按界面的实际调用顺序打一遍。

不用 `run_qunyu.py --serve`：`main()` 自己挑空闲端口、自己随机令牌，
探针拿不到；这里直接 `make_server`，端口和令牌都固定。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request

from qunyu.app import _prepare_config, data_base
from qunyu.config import Config
from qunyu.server import make_server
from qunyu.service import SyncService
from qunyu.store import Store

PORT = 8799
TOKEN = "probe"
BASE = f"http://127.0.0.1:{PORT}"


def call(path: str, body: dict | None = None, timeout: float = 180) -> dict:
    url = f"{BASE}{path}{'&' if '?' in path else '?'}t={TOKEN}"
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def main() -> None:
    base = data_base()
    cfg = _prepare_config(base) or Config.load()
    store = Store(cfg.db_path)
    service = SyncService(store, cfg, interval=15)
    httpd, _api = make_server(store, cfg, service, port=PORT, token=TOKEN)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(0.5)
    try:
        print("== /api/universe ==")
        u = call("/api/universe")
        print(json.dumps(u, ensure_ascii=False)[:400])

        print("\n== /api/gallery ==")
        g = call("/api/gallery")
        print(json.dumps(g, ensure_ascii=False)[:600])

        print("\n== 问答（应带 facts） ==")
        for q in ("军训动员大会是什么时候", "接龙还差谁"):
            r = call("/api/kb/ask", {"q": q})
            facts = r.get("facts") or {}
            groups = facts.get("groups") or []
            print(f"[{q}] ok={r.get('ok')} hits={len(r.get('hits') or [])} "
                  f"docs={len(r.get('docs') or [])} "
                  f"facts={[ (x['kind'], x['count']) for x in groups ]}")
            ans = (r.get("answer") or "").replace("\n", " ")
            print("   答案:", ans[:220])
            p = r.get("prompt") or []
            if p:
                has = any("库里其他记录" in (m.get("content") or "") for m in p)
                print("   提示词含『库里其他记录』:", has)

        print("\n== /api/gallery/ocr（3 张） ==")
        o = call("/api/gallery/ocr", {"limit": 3})
        print(json.dumps(o, ensure_ascii=False)[:600])
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
