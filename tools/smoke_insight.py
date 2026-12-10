"""打包版四个新接口自检：今日 / 接龙 / 问答 / 交接包。

    python tools/smoke_insight.py

验证的重点不是"数据对不对"（那个有单元测试管），而是**exe 里这四个模块
真的被打进去了、路由真的挂上了**。PyInstaller 漏一个隐式导入（比如
`insight` 只在函数体里 `from . import`）在源码跑测试时完全看不出来，
只有起打包版才会炸。

**不改用户数据**：唯一的写操作是接龙状态"写回原值"和补录"加了立刻删"，
净效果为零；交接包生成后会自己删掉。学期起点只在用户已经手工校准过
的情况下才写回同一个日期——否则那一下会把"推算值"变成"手填值"，
用户界面上的校准提示会凭空消失。
"""

import json
import os
import shutil
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "群语.exe")
TOKEN = "smoke-insight"


def get(port, path, timeout=30):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers={"X-Qunyu-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def post(port, path, body=None, timeout=300):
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


def check_insight(port):
    d = get(port, "/api/insight")
    for k in ("briefing", "rhythm", "arrears", "guard", "now"):
        assert k in d, f"/api/insight 缺 {k}——模块没打进去或者路由没挂"
    b, r, a, g = d["briefing"], d["rhythm"], d["arrears"], d["guard"]

    # 简报：日期、周次、四类计数
    assert b["date"] and b["weekday"], "简报没有日期"
    assert isinstance(b["week_no"], int) and b["week_no"] >= 0
    c = b["counts"]
    assert c["today"] == len(b["today"]) and c["overdue"] == len(b["overdue"])
    assert c["deadlines"] == len(b["deadlines"]) and c["relays"] == len(b["relays"])
    print(f"今日：{b['date']} 周{b['weekday']} · 第 {b['week_no']} 周 · "
          f"日程 {c['today']} / 7天内截止 {c['deadlines']} / "
          f"逾期 {c['overdue']} / 新接龙 {c['relays']}")
    term = b["term"]
    print(f"  学期起点 {time.strftime('%Y-%m-%d', time.localtime(term['start_at']))}"
          f"，{term['weeks']} 周，{'手工校准' if term['manual'] else '推算值'}")

    # 节律：每周一个桶，桶里的 total 要等于 items 数
    assert r["weeks"], "节律一周都没铺出来"
    assert len(r["weeks"]) <= 30, "周次铺太多了"
    for w in r["weeks"]:
        assert w["total"] == len(w["items"]) if "items" in w else True
        assert w["no"] >= 1 and w["label"].startswith("第")
    assert len(r["pattern"]["weekday"]) == 7, "周内分布应该是 7 个格子"
    busiest = [w for w in r["weeks"] if w["is_now"]]
    assert len(busiest) <= 1, "同一周被标了两次 is_now"
    cur = busiest[0] if busiest else None
    print(f"节律：铺了 {len(r['weeks'])} 周，本学期共 {r['pattern']['total']} 条；"
          + (f"本周 {cur['total']} 条 {list(cur['counts'].items())}" if cur else "当前不在学期内"))

    # 欠账：三个口径分开给
    assert isinstance(a["mine"], list) and a["mine_count"] == len(a["mine"])
    assert isinstance(a["chats"], list) and isinstance(a["people"], list)
    assert isinstance(a["unrecorded"], list)
    print(f"欠账：我的 {a['mine_count']} · 涉及 {len(a['chats'])} 个群 · "
          f"{len(a['people'])} 个人 · 没记待办的截止 {len(a['unrecorded'])}")

    # 截止守卫：五档的 key 必须齐，items 总数等于各档之和
    assert set(g["buckets"]) == {"late", "critical", "soon", "watch", "far"}
    assert len(g["items"]) == sum(g["counts"].values()), "分档和总数对不上"
    for it in g["items"]:
        assert it["level"] in g["buckets"], f"level={it['level']} 不在五档里"
    print(f"守卫：{g['horizon']}h 内 {len(g['items'])} 个截止 {g['counts']}")
    return b, g


def check_term(port, term):
    """只有用户手工校准过才写回同一日期，避免把推算值变成手填值。"""
    if not term.get("manual"):
        print("学期：起点是推算的，跳过写回（写一下会把它变成手填值）")
        return
    day = time.strftime("%Y-%m-%d", time.localtime(term["start_at"]))
    out = post(port, "/api/insight/term", {"date": day, "weeks": term["weeks"],
                                           "name": term.get("name") or ""})
    assert out.get("ok"), f"改学期失败：{out.get('detail')}"
    t = out["term"]
    lt = time.localtime(t["start_at"])
    assert lt.tm_wday == 0, "起点没归一化到周一"
    assert (lt.tm_hour, lt.tm_min) == (0, 0), "起点没归一化到 00:00"
    assert abs(t["start_at"] - term["start_at"]) < 7 * 86400, "写回后起点漂了"
    print(f"学期：写回 {day} → 归一化到周一 00:00 OK")


def check_relay(port):
    d = get(port, "/api/relay?limit=10")
    assert isinstance(d.get("rows"), list), "/api/relay 没有 rows"
    assert isinstance(d.get("total"), int), "/api/relay 没有 total"
    assert isinstance(d.get("counts"), dict), "/api/relay 没有 counts"
    assert d.get("scan", {}).get("ok"), f"进页面顺手重扫失败：{d.get('scan')}"
    print(f"接龙：共 {d['total']} 条 {d['counts']}，本次扫描 "
          f"{d['scan']['found']} 命中 / 新增 {d['scan']['added']}")
    if not d["rows"]:
        print("  （库里没有接龙，详情接口跳过）")
        return None

    row = max(d["rows"], key=lambda r: r["count"])
    det = get(port, f"/api/relay/{row['id']}")
    assert det.get("ok"), f"详情打不开：{det.get('detail')}"
    assert det["count"] == len(det["entries"]), "名单条数和 entries 不一致"
    assert isinstance(det["trust"], bool)
    if det["trust"]:
        assert det["missing_count"] == len(det["missing"])
        # 只卡"没报的人不可能比群里的人还多"。反过来（报了的人 + 没报的人
        # > 群人数）是正常的：报名的经常有外班的、家长代报的。
        assert det["missing_count"] <= det["members"], "没报的人比群成员还多"
    print(f"  样本「{det['title'][:20]}」{det['chat_name']}：{det['count']}/{det['members']} 人，"
          f"{det['msgs']} 版快照，缺 {det['missing_count']}，可信={det['trust']}")

    # 写回原状态（净效果为零，但把路由和 SQL 都跑了一遍）
    assert post(port, "/api/relay/status",
                {"id": row["id"], "status": row["status"]}).get("ok"), "状态写回失败"
    # 补录一个人再删掉
    name = "自检占位-可删除"
    assert post(port, "/api/relay/extra", {"id": row["id"], "name": name}).get("ok"), "补录失败"
    after = get(port, f"/api/relay/{row['id']}")
    assert any(e["name"] == name and e.get("manual") for e in after["entries"]), \
        "补录的人没进名单"
    assert post(port, "/api/relay/extra",
                {"id": row["id"], "name": name, "remove": True}).get("ok"), "删除失败"
    back = get(port, f"/api/relay/{row['id']}")
    assert not any(e["name"] == name for e in back["entries"]), "补录的人没删掉"
    assert back["count"] == det["count"], "补录删掉后条数没复原"
    print("  状态写回 / 补录 + 删除 OK")
    return det


def check_kb(port, chat_key=None):
    d = post(port, "/api/kb/ask", {"q": "学生证", "limit": 5})
    assert d.get("ok"), f"检索失败：{d.get('detail')}"
    assert d["hits"], "「学生证」一条都没命中——FTS 索引或切词有问题"
    assert d["answer"], "有命中却没生成答案"
    assert d["terms"], "没切出任何词"
    for h in d["hits"]:
        assert h["text"] and h["chat_name"] and h["sender"], "命中缺字段"
        assert "score" in h and "cover" in h
    assert d.get("scanned", 0) > 0, "没报扫描范围"
    print(f"问答：词 {d['terms'][:4]} → {len(d['hits'])} 条命中，跨 {d['chats']} 个群，"
          f"扫了 {d['scanned']} 条")
    top = d["hits"][0]
    print(f"  首条 {time.strftime('%m-%d %H:%M', time.localtime(top['sent_at']))} "
          f"{top['chat_name']} / {top['sender']}：{top['text'][:40]}…")

    # 太短的词要给出人话，不能抛 500
    short = post(port, "/api/kb/ask", {"q": "a"})
    assert short.get("ok") is False and short.get("detail"), "短词没给提示"

    if chat_key:
        one = post(port, "/api/kb/ask", {"q": "学生证", "limit": 5, "chat": chat_key})
        assert one.get("ok"), f"限定群检索失败：{one.get('detail')}"
        assert all(h["chat_name"] for h in one["hits"])
        print(f"  限定一个群：{len(one['hits'])} 条")

    # AI 总结：这条路曾经因为 `agent.conf()`（property 当方法调）整条是坏的，
    # 界面上只显示"AI 归纳没成功"，看着像网络问题。所以必须在打包版里真跑一次。
    ai = post(port, "/api/kb/ask", {"q": "军训啥时候开始", "mode": "ai"}, timeout=120)
    got = ai.get("ai") or {}
    assert ai.get("ok") and ai.get("hits"), "AI 模式下检索没结果"
    if got.get("ok"):
        assert got.get("conclusion"), "AI 返回里没有结论"
        print(f"  AI 总结：{got['conclusion'][:60]}（读了 {got.get('used')} 条，"
              f"要点 {len(got.get('points') or [])} 条）")
    else:
        detail = str(got.get("detail") or "")
        # 模型没配/没网可以放过，代码层面的错必须报出来
        bad = ("callable" in detail or "module" in detail or "attribute" in detail
               or not detail)
        print(f"  AI 总结没成功：{detail}")
        assert not bad, f"AI 路径是坏的：{detail}"
    return d


def check_handover(port, chat_key=None):
    body = {"max_files": 3, "max_mb": 5}
    if chat_key:
        body["chats"] = [chat_key]
    t0 = time.time()
    out = post(port, "/api/handover", body)
    cost = time.time() - t0
    assert out.get("ok"), f"交接包生成失败：{out.get('detail')}"
    root = out["dir"]
    try:
        assert os.path.isdir(root), f"目录不存在：{root}"
        need = ["README.html", "成员.csv", "待办.csv", "日程.csv", "接龙.csv", "文件清单.csv"]
        have = os.listdir(root)
        missing = [n for n in need if n not in have]
        assert not missing, f"缺文件：{missing}（实际 {have}）"
        readme = open(os.path.join(root, "README.html"), encoding="utf-8").read()
        assert "<table" in readme and "交接" in readme, "README 不像交接说明"
        assert "&amp;lt;" not in readme, "README 双重转义了"
        for csv_name in need[1:]:
            head = open(os.path.join(root, csv_name), "rb").read(3)
            assert head == b"\xef\xbb\xbf", f"{csv_name} 没有 BOM，Excel 打开会乱码"
        assert out["zip"] and os.path.isfile(out["zip"]), f"zip 没生成：{out['zip']}"
        st = out["stats"]
        print(f"交接包 {cost:.1f}s：{st['chats']} 群 / {st['members']} 成员记录 / "
              f"{st['todos_open']} 未完成 / {st['events']} 日程 / {st['relays']} 接龙 / "
              f"{st['files']} 文件（复制 {st['copied']}，跳过 {st['skipped']}）/ {st['mb']} MB")
        print(f"  {os.path.basename(root)}  {len(have)} 项 · zip "
              f"{os.path.getsize(out['zip']) / 1048576:.1f} MB")
    finally:
        # 自检产物不留在用户的生成目录里
        shutil.rmtree(root, ignore_errors=True)
        if out.get("zip") and os.path.isfile(out["zip"]):
            try:
                os.remove(out["zip"])
            except OSError:
                pass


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

        briefing, _guard = check_insight(port)
        check_term(port, briefing["term"])

        chats = get(port, "/api/filters")["chats"]
        chat_key = chats[0]["chat_key"] if chats else None

        check_relay(port)
        check_kb(port, chat_key)
        check_handover(port, chat_key)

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
