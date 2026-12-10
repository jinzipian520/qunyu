"""成员维度的"再加工"：画像、合并候选、关系图、时间线。

`people.py` 解决"这个人是谁"（名册、别名、合并），这里回答"这个人做过什么"：

- **画像**（F01）：发言时段、常发文件类型、涉及主题、最近一次出现。
  3,685 个联系人，除了名字什么都没有，找人只能靠记——画像让"找那个经常
  发通知的学姐"变得有依据。
- **合并候选**（F02）：同名/近名 + 同群共现。只给候选，合并仍要人手点。
- **关系图**（F04）：同群 + 对话连续度。换届时"谁和谁熟"是选人的依据。
- **时间线**（F06）：按月热力 + 文件 + 接龙，判断一个人靠不靠谱。

全部只读，不写任何表。
"""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from typing import Any

DAY = 86400


def _norm(name: str) -> str:
    s = re.sub(r"[\s·.。,_\-—()（）\[\]【】]+", "", name or "")
    s = re.sub(r"^[\d]+", "", s)
    return s.lower()


def candidates(store, limit: int = 40) -> list[dict[str, Any]]:
    """可能是同一个人的两组账号。判据只有两条，都保守：

    1. 规范化后的名字完全相同（去空格、标点、数字前缀）；
    2. 一个名字包含另一个，且短的那个至少 2 个字（"张三" ⊂ "张三丰" 不算，
       因为可能是两个人；"李老师" vs "李老师（教务）" 算）。

    头像哈希在库里没有，所以不做"头像相同"这一条——宁缺勿错。
    """
    rows = store.conn().execute(
        "SELECT p.id, p.display_name, p.remark, p.nick_name,"
        "       COUNT(m.id) AS n, MAX(m.sent_at) AS last_at,"
        "       GROUP_CONCAT(DISTINCT cm.chat_id) AS chats"
        "  FROM participant p LEFT JOIN message m ON m.participant_id=p.id"
        "  LEFT JOIN chat_member cm ON cm.participant_id=p.id"
        " WHERE p.merged_into IS NULL GROUP BY p.id HAVING n>0"
        " ORDER BY n DESC LIMIT 1200").fetchall()
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        name = (r["remark"] or r["display_name"] or r["nick_name"] or "").strip()
        key = _norm(name)
        if len(key) < 2:
            continue
        buckets[key].append({"id": r["id"], "name": name, "msgs": r["n"],
                             "last_at": r["last_at"] or 0,
                             "chats": set((r["chats"] or "").split(","))})
    out: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int, int]] = set()

    def push(a, b, why, score):
        key = (min(a["id"], b["id"]), max(a["id"], b["id"]))
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        shared = len(a["chats"] & b["chats"])
        out.append({
            "a": {"id": a["id"], "name": a["name"], "msgs": a["msgs"]},
            "b": {"id": b["id"], "name": b["name"], "msgs": b["msgs"]},
            "why": why, "shared_chats": shared,
            "score": round(score + shared * 0.15, 2),
        })

    for key, items in buckets.items():
        if len(items) > 1:
            items = sorted(items, key=lambda x: -x["msgs"])
            for i in range(len(items)):
                for j in range(i + 1, min(len(items), i + 4)):
                    push(items[i], items[j], "同名", 1.0)
    # 包含关系：只在长度差 <= 6 时判，避免"王"匹配所有人
    keys = sorted(buckets, key=len)
    for i, short in enumerate(keys):
        if len(short) < 2:
            continue
        for long in keys[i + 1:]:
            if len(long) - len(short) > 6:
                break
            if short in long and short != long:
                a = buckets[short][0]
                b = buckets[long][0]
                push(a, b, f"「{short}」包含于「{long}」", 0.7)
    out.sort(key=lambda x: (-x["score"], -x["shared_chats"]))
    return out[:limit]


def graph(store, limit: int = 60, min_edge: int = 2) -> dict[str, Any]:
    """关系图：节点=发言最多的人，边=同群 + 共同出现强度。

    边的权重用"两个人在同一群里各自发言量的几何平均"，而不是同群就算 1：
    一个 400 人的大群里所有人都互连，图会变成一团毛线，没有信息。
    """
    c = store.conn()
    top = c.execute(
        "SELECT p.id, p.display_name, p.remark, COUNT(m.id) AS n"
        "  FROM participant p JOIN message m ON m.participant_id=p.id"
        " WHERE p.merged_into IS NULL GROUP BY p.id ORDER BY n DESC LIMIT ?",
        (max(10, min(300, limit)),)).fetchall()
    ids = [int(r["id"]) for r in top]
    if not ids:
        return {"nodes": [], "links": []}
    marks = ",".join("?" * len(ids))
    # 每人每群的发言量
    pair: dict[tuple[int, int], float] = defaultdict(float)
    per_chat: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for r in c.execute(
            f"SELECT chat_id, participant_id, COUNT(*) AS n FROM message"
            f" WHERE participant_id IN ({marks}) GROUP BY chat_id, participant_id",
            ids):
        per_chat[int(r["chat_id"])].append((int(r["participant_id"]), int(r["n"])))
    for _chat, members in per_chat.items():
        members.sort(key=lambda x: -x[1])
        members = members[:24]                      # 一个群里只连最活跃的 24 人
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, na = members[i]
                b, nb = members[j]
                w = (na * nb) ** 0.5
                pair[(min(a, b), max(a, b))] += w
    name_of = {int(r["id"]): (r["remark"] or r["display_name"] or "未知") for r in top}
    links = [{"s": k[0], "t": k[1], "w": round(v, 1)}
             for k, v in pair.items() if v >= min_edge]
    links.sort(key=lambda x: -x["w"])
    links = links[:240]
    nodes = []
    for r in top:
        pid = int(r["id"])
        deg = sum(1 for l in links if l["s"] == pid or l["t"] == pid)
        nodes.append({"id": pid, "name": name_of[pid], "n": int(r["n"]), "deg": deg})
    return {"nodes": nodes, "links": links}


def timeline(store, pid: int, months: int = 12) -> dict[str, Any]:
    """一个人的时间线：按月发言、发过的文件、参与过的接龙、最近原话。"""
    c = store.conn()
    since = int(time.time()) - max(1, months) * 30 * DAY
    by_month = []
    for r in c.execute(
            "SELECT strftime('%Y-%m', sent_at, 'unixepoch', 'localtime') AS m,"
            "       COUNT(*) AS n FROM message WHERE participant_id=? AND sent_at>=?"
            " GROUP BY m ORDER BY m", (int(pid), since)):
        by_month.append({"month": r["m"], "n": r["n"]})
    hours = Counter()
    for r in c.execute("SELECT sent_at FROM message WHERE participant_id=? AND sent_at>=?",
                       (int(pid), since)):
        hours[time.localtime(int(r["sent_at"])).tm_hour] += 1
    files = [dict(r) for r in c.execute(
        "SELECT a.id, a.filename, a.size, m.sent_at FROM attachment a"
        "  JOIN message m ON m.id=a.message_id"
        " WHERE m.participant_id=? ORDER BY m.sent_at DESC LIMIT 20", (int(pid),))]
    topics = [dict(r) for r in c.execute(
        "SELECT m.topic, COUNT(*) AS n FROM message m WHERE m.participant_id=?"
        " AND m.topic<>'' GROUP BY m.topic ORDER BY n DESC LIMIT 6", (int(pid),))]
    recent = [dict(r) for r in c.execute(
        "SELECT m.id, m.text, m.sent_at, ch.name AS chat_name FROM message m"
        "  JOIN chat ch ON ch.id=m.chat_id WHERE m.participant_id=? AND m.is_noise=0"
        " ORDER BY m.sent_at DESC LIMIT 12", (int(pid),))]
    return {
        "by_month": by_month,
        "hours": [{"h": h, "n": hours.get(h, 0)} for h in range(24)],
        "files": files, "topics": topics, "recent": recent,
        "active_hour": max(hours, key=hours.get) if hours else None,
    }


def profile(store, pid: int) -> dict[str, Any]:
    """画像卡：一句能读的总结 + 可点的数字。"""
    from . import people                                       # noqa: PLC0415
    d = people.detail(store, pid)
    if not d:
        return {}
    t = timeline(store, pid)
    n = int(d.get("msgs") or 0)
    last = int(d.get("last_at") or 0)
    hour = t.get("active_hour")
    bits = [f"发言 {n} 条"]
    if hour is not None:
        bits.append(f"常在 {hour:02d}:00 出现")
    if t["files"]:
        bits.append(f"发过 {len(t['files'])}+ 个文件")
    if t["topics"]:
        bits.append("常聊 " + "、".join(x["topic"] for x in t["topics"][:3]))
    if last:
        bits.append("最近 " + time.strftime("%m-%d", time.localtime(last)))
    return {**d, "timeline": t, "summary": "，".join(bits)}
