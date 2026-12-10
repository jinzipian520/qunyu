"""打包版通讯录自检：exe 里能不能读到群名册、成员接口是否正常。

    python tools/smoke_people.py

**只读**：除了把名册写进 dist/data（这是正常同步会做的事，且幂等），
不改任何东西。重点验证「沉默成员」这类只有名册才有的人确实进了库。
"""

import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "群语.exe")
TOKEN = "smoke-people"


def get(port, path, timeout=20):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def post(port, path, body=None, timeout=180):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST",
                                 headers={"X-Qunyu-Token": TOKEN,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def find_port():
    for port in range(8765, 8800):
        try:
            get(port, "/api/stats", timeout=1.5)
            return port
        except Exception:
            continue
    return None


def main():
    import subprocess

    env = dict(os.environ, QUNYU_TOKEN=TOKEN)
    proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env)
    port = None
    try:
        for _ in range(60):
            port = find_port()
            if port:
                break
            time.sleep(0.5)
        assert port, "服务没起来"
        print("端口", port)

        # 名册同步（强制，绕过 5 分钟限频）
        t0 = time.time()
        sync = post(port, "/api/people/sync")
        print(f"名册同步 {time.time() - t0:.1f}s",
              {k: v for k, v in sync.items() if k != "stats"})
        assert sync.get("ok"), f"名册读不到：{sync.get('detail')}"
        assert sync["chats"] > 0, "一个群都没读到"
        assert sync["members"] > 0, "一个成员都没读到"

        st = get(port, "/api/people?limit=1")["stats"]
        print("统计", st)
        assert st["people"] > 0
        assert st["links"] > 0, "chat_member 没写进去"
        # 通讯录必须比"发过言的人"多，否则说明只读了消息没读名册
        assert st["people"] >= st["spoke"], "人数少于发言人数，数据不对"
        assert st["silent"] > 0, "没有沉默成员，名册很可能没生效"
        print(f"  · 共 {st['people']} 人，发言过 {st['spoke']}，从没发言 {st['silent']}")

        # 搜一个真实存在的群昵称（宿管是实测有的）
        d = get(port, "/api/people?q=%E5%AE%BF%E7%AE%A1&limit=5")
        print("搜「宿管」命中", d["total"])
        if d["total"]:
            pid = d["rows"][0]["id"]
            det = get(port, f"/api/people/{pid}")
            assert det.get("name"), "详情没有名字"
            assert det.get("groups"), "详情里没有群关系"
            print("  样本：", det["name"], "| 别名", det["alias"][:3],
                  "| 群数", len(det["groups"]), "| 发言", det["msgs"])
            # 群昵称必须挂在"人×群"上
            assert any(g.get("group_nick") for g in det["groups"]), "群昵称没读到"

        # 角色设置与清除
        pid = d["rows"][0]["id"] if d["total"] else get(port, "/api/people?limit=1")["rows"][0]["id"]
        assert post(port, "/api/people/role", {"id": pid, "role": "自检角色"}).get("ok")
        assert get(port, "/api/people?role=%E8%87%AA%E6%A3%80%E8%A7%92%E8%89%B2")["total"] == 1
        assert post(port, "/api/people/role", {"id": pid, "role": ""}).get("ok")
        assert get(port, "/api/people?role=%E8%87%AA%E6%A3%80%E8%A7%92%E8%89%B2")["total"] == 0
        print("角色设置/清除 OK")

        print("OK")
        return 0
    finally:
        if port:
            try:
                post(port, "/api/shutdown", timeout=5)
            except Exception:
                pass
        from _prockill import stop
        if not stop(proc):
            print("警告：exe 没停干净")


if __name__ == "__main__":
    sys.exit(main())
