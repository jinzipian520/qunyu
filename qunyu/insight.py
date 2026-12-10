"""察觉层：把"库里的数据"变成"今天该注意什么"。

**为什么单独做一层。** 日程、待办、成员、接龙各自都能查，但用户早上打开软件
要回答的其实是四个问题：今天有什么事、这周是第几周该干什么、哪些活已经拖了、
谁的截止快到了。这四个问题每一个都要跨三张表，让前端自己 JOIN 等于把
业务判断散到界面里——换个皮肤就错。

所以这里是**只读的汇总层**：不算新数据、不改任何表（唯一例外是提醒去重
用的 meta 键），只是把已有数据按"人关心的口径"重新过一遍。

**三条原则：**

1. **算不出来就说算不出来。** 没有学期起点就标 `manual=False` 并说明是推算的，
   不要假装周次是准的——周次错一位，整个"第几周该交什么"全错。
2. **逾期和欠账要分开。** 逾期是"有明确截止且过了"，欠账是"有活但没人认领"。
   混成一个列表，用户会以为"所有人"也是一个人。
3. **提醒只报"还来得及"的。** 三个月前就该交的东西现在弹窗，除了制造焦虑
   没有任何作用；它进欠账清单，不进弹窗。
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

DAY = 86400
WEEK = 7 * DAY

# 这些"负责人"不是人，是群发话术。把它们当人名去匹配通讯录，
# 会把 45 条待办全算到某个叫"所有人"的倒霉蛋头上。
_UNCLAIMED = {
    "", "所有人", "全体", "全体成员", "全体同学", "全员", "大家", "各位",
    "各位同学", "各班", "各个", "all", "everyone", "所有人。", "全体人员",
}

_KIND_ORDER = ("deadline", "exam", "class", "meeting", "activity", "other")


def day0(ts: float | int | None = None) -> int:
    """当天 00:00 的时间戳（本地时区）。"""
    t = time.localtime(int(ts or time.time()))
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def week_no(term_start: int, ts: int | None = None) -> int:
    """第几周。开学前算 0，不返回负数——"-3 周"没有意义。"""
    ts = int(ts or time.time())
    if not term_start:
        return 0
    return max(0, (ts - int(term_start)) // WEEK + 1)


def _hm(ts: int) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%H:%M")


def _md(ts: int) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%m-%d")


# ────────────────────────────────────────────────────────── 晨间简报
def briefing(store, now: int | None = None) -> dict[str, Any]:
    """今天一屏能看完的东西：日程、临近截止、逾期、新接龙。

    日程走 store.schedule()，因为它已经合并了"事件"和"待办截止"并做了
    跨群去重——同一份通知转到三个班群，这里只出现一次。
    """
    now = int(now or time.time())
    t0 = day0(now)
    term = store.term()
    wno = week_no(term["start_at"], now)

    today = store.schedule(t0, t0 + DAY - 1, limit=80)
    # 已经开始的不再算"今天要做的事"：8 点的课 9 点还挂在待办里，
    # 只会让人觉得这个列表不准。给 15 分钟宽限，正在进行的还能看见。
    today = [r for r in today if int(r["start_at"]) >= now - 900]
    # 明天单独给一份：傍晚之后"今天"常常已经空了，此时这一屏能回答的
    # 下一个问题就是"明天第一件事是什么"。没有它，卡片只能靠空着撑高度。
    # 只要日程，不要截止——截止已经在「截止守卫」里按紧迫度排过一遍了，
    # 在这里再列一次只是同一件事说两遍。
    tomorrow = [r for r in store.schedule(t0 + DAY, t0 + 2 * DAY - 1, limit=30)
                if r["kind"] != "deadline"]

    week = store.schedule(now, now + 7 * DAY, limit=200)
    deadlines = [r for r in week if r["kind"] == "deadline"][:12]

    overdue = _overdue_todos(store, now, limit=40)
    # 顶部「7 天内截止」这个数字要跟着它点开的东西走：点开是待办页的
    # 「只看 7 天内截止」筛选，那么数字就得是同一个集合（未完成 + 截止在
    # 未来 7 天）。以前用的是日程事件数，两边口径不同，会出现"数字 7、
    # 点进去筛出 5"这种一看就不可信的落差。
    due7 = store.conn().execute(
        "SELECT COUNT(*) FROM todo WHERE status='open'"
        "   AND due_at IS NOT NULL AND due_at>=? AND due_at<=?",
        (now, now + 7 * DAY)).fetchone()[0]
    relays = []
    try:
        from . import relay as relay_mod
        relays = relay_mod.recent(store, now=now, hours=48, limit=6)
    except Exception:                       # 接龙模块坏了不能拖垮简报
        relays = []

    def pack(rows):
        """日程行出来就这一个形状，今天和明天共用，免得两边字段漂移。"""
        return [{
            "id": r["id"], "kind": r["kind"], "label": r["label"],
            "title": r["title"], "at": int(r["start_at"]),
            "end_at": int(r["end_at"]) if r.get("end_at") else None,
            "all_day": int(r.get("all_day") or 0),
            "place": r.get("place") or "", "chat_name": r.get("chat_name") or "",
            "message_id": r.get("message_id"),
            "clock": "" if r.get("all_day") else _hm(r["start_at"]),
        } for r in rows]

    return {
        "now": now,
        "today0": t0,
        "date": datetime.fromtimestamp(now).strftime("%Y年%m月%d日"),
        "weekday": "一二三四五六日"[datetime.fromtimestamp(now).weekday()],
        "term": term,
        "week_no": wno,
        "today": pack(today),
        "tomorrow": pack(tomorrow),
        "deadlines": [{
            "id": r["id"], "title": r["title"], "at": int(r["start_at"]),
            "in_hours": round((int(r["start_at"]) - now) / 3600, 1),
            "chat_name": r.get("chat_name") or "",
            "owner": r.get("owner") or "",
            "message_id": r.get("message_id"),
            "day": _md(r["start_at"]),
        } for r in deadlines],
        "overdue": overdue,
        "relays": relays,
        "counts": {
            "today": len(today),
            "tomorrow": len(tomorrow),
            "deadlines": len(deadlines),
            "due7": int(due7),
            "overdue": len(overdue),
            "relays": len(relays),
        },
    }


def _overdue_todos(store, now: int, limit: int = 40) -> list[dict[str, Any]]:
    """已过截止、还没做完的待办。越久越靠前——欠得最久的最该处理。"""
    rows = store.conn().execute(
        "SELECT t.id, t.text, t.owner, t.due_at, t.priority, t.message_id,"
        "       c.name AS chat_name"
        "  FROM todo t JOIN chat c ON c.id=t.chat_id"
        " WHERE t.status='open' AND t.due_at IS NOT NULL AND t.due_at<?"
        " ORDER BY t.due_at ASC LIMIT ?", (now, limit)).fetchall()
    return [{
        "id": r["id"], "text": r["text"], "owner": r["owner"] or "",
        "due_at": int(r["due_at"]), "day": _md(r["due_at"]),
        "days": max(0, int((now - int(r["due_at"])) // DAY)),
        "chat_name": r["chat_name"] or "", "message_id": r["message_id"],
        "priority": r["priority"] or "normal",
    } for r in rows]


# ────────────────────────────────────────────────────────── 学期节律
def rhythm(store, now: int | None = None, weeks: int | None = None) -> dict[str, Any]:
    """按周次铺开的学期历 + 这学期的节奏规律。

    "第几周该干什么"不能靠校历模板猜——每所学校、每个学院都不一样。
    这里用的是自己库里的证据：把已经抽出来的日程按周次分桶，用户就能看到
    "第 8 周三个截止、第 12 周期末考"这种只属于自己学校的规律。
    """
    now = int(now or time.time())
    term = store.term()
    start = int(term["start_at"])
    total = int(weeks or term["weeks"])
    total = max(1, min(total, 30))
    wno = week_no(start, now)

    end = start + total * WEEK
    rows = store.conn().execute(
        "SELECT e.kind, e.title, e.start_at, c.name AS chat_name"
        "  FROM event e JOIN chat c ON c.id=e.chat_id"
        " WHERE e.start_at>=? AND e.start_at<? ORDER BY e.start_at",
        (start, end)).fetchall()

    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        w = week_no(start, int(r["start_at"]))
        if 1 <= w <= total:
            buckets[w].append({"kind": r["kind"], "title": r["title"],
                               "at": int(r["start_at"]),
                               "day": _md(r["start_at"]),
                               "chat_name": r["chat_name"] or ""})

    out_weeks = []
    for w in range(1, total + 1):
        items = buckets.get(w, [])
        cnt = Counter(i["kind"] for i in items)
        # 每周最多列 6 条：一屏要能扫完，剩下的看日程页
        top = sorted(items, key=lambda i: i["at"])[:6]
        out_weeks.append({
            "no": w,
            "start": start + (w - 1) * WEEK,
            "end": start + w * WEEK - 1,
            "label": f"第 {w} 周",
            "is_now": w == wno,
            "past": w < wno,
            "counts": {k: cnt.get(k, 0) for k in _KIND_ORDER if cnt.get(k)},
            "total": len(items),
            "top": top,
            "more": max(0, len(items) - len(top)),
        })

    # 规律：一学期里截止集中在周几、哪几周最忙。
    # 只看 deadline/exam：上课是每周固定，混进来会把规律冲淡。
    wd = Counter()
    for r in rows:
        if r["kind"] in ("deadline", "exam"):
            wd[datetime.fromtimestamp(int(r["start_at"])).weekday()] += 1
    busiest = sorted((w for w in out_weeks if w["total"]),
                     key=lambda w: -w["total"])[:3]

    return {
        "term": term,
        "now": now,
        "week_no": wno,
        "weeks": out_weeks,
        "pattern": {
            # 周一=0。前端按"周一…周日"画柱状
            "weekday": [wd.get(i, 0) for i in range(7)],
            "busiest": [{"no": w["no"], "total": w["total"]} for w in busiest],
            "total": len(rows),
        },
    }


# ────────────────────────────────────────────────────────── 欠账扫描
def arrears(store, now: int | None = None, days: int = 90) -> dict[str, Any]:
    """谁欠了什么。

    只算**有截止日且已经过了**的待办。没有截止日的是"有空再做"，不是欠账——
    把它们也算进来，清单第一天就是七十条，没人会看第二眼。

    同一批欠账按两种口径各列一遍，因为该找的人不一样：

    - **按群**：负责人写的是"所有人/大家"或者压根没写。这类活最容易烂尾，
      每个人都以为别人会做。
    - **按人**：负责人能对上通讯录里的真人时才算，对不上就只留一个名字，
      绝不硬猜——猜错就是把账记到了无辜的人头上。
    """
    now = int(now or time.time())
    since = now - days * DAY
    rows = store.conn().execute(
        "SELECT t.id, t.text, t.owner, t.due_at, t.status, t.message_id,"
        "       c.id AS chat_id, c.name AS chat_name"
        "  FROM todo t JOIN chat c ON c.id=t.chat_id"
        " WHERE t.status='open' AND t.due_at IS NOT NULL"
        "   AND t.due_at<? AND t.due_at>?"
        " ORDER BY t.due_at ASC", (now, since)).fetchall()

    mine: list[dict[str, Any]] = []
    by_chat: dict[int, dict[str, Any]] = {}
    named: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in rows:
        item = {
            "id": r["id"], "text": r["text"], "due_at": int(r["due_at"]),
            "day": _md(r["due_at"]),
            "days": max(0, int((now - int(r["due_at"])) // DAY)),
            "chat_id": r["chat_id"], "chat_name": r["chat_name"] or "",
            "owner": (r["owner"] or "").strip(), "message_id": r["message_id"],
        }
        mine.append(item)
        owner = item["owner"]
        if owner.lower() in _UNCLAIMED or owner in _UNCLAIMED:
            slot = by_chat.setdefault(int(r["chat_id"]), {
                "chat_id": int(r["chat_id"]), "chat_name": r["chat_name"] or "",
                "count": 0, "oldest": None,
            })
            slot["count"] += 1
            slot["oldest"] = max(slot["oldest"] or 0, item["days"])
        else:
            named[owner].append(item)

    # 有名字的负责人：能对上人才给 id，对不上就只显示名字。
    # "对不上"本身也是信息——说明这个人不在任何群里，或者早就退群了。
    people = []
    for owner, items in sorted(named.items(), key=lambda kv: -len(kv[1])):
        p = _person_of(store, owner)
        people.append({
            "owner": owner,
            "person_id": p["id"] if p else None,
            "person_name": p["display_name"] if p else "",
            "count": len(items),
            "oldest": max(i["days"] for i in items),
            "items": items[:8],
        })

    # 群里的截止已经过期、但一条待办都没留下的：不是"没人做"，
    # 是"没人记下来"。这类最危险——到期前谁都不觉得是自己的事。
    lost = store.conn().execute(
        "SELECT e.title, e.start_at, c.name AS chat_name"
        "  FROM event e JOIN chat c ON c.id=e.chat_id"
        " WHERE e.kind='deadline' AND e.start_at<? AND e.start_at>?"
        "   AND NOT EXISTS(SELECT 1 FROM todo t WHERE t.message_id=e.message_id"
        "                   AND t.message_id IS NOT NULL)"
        " ORDER BY e.start_at DESC LIMIT 20",
        (now, since)).fetchall()

    return {
        "now": now,
        "mine": mine[:60],
        "mine_count": len(mine),
        "chats": sorted(by_chat.values(), key=lambda c: -c["count"]),
        "people": people,
        "unrecorded": [{
            "title": r["title"], "day": _md(r["start_at"]),
            "chat_name": r["chat_name"] or "",
            "days": max(0, int((now - int(r["start_at"])) // DAY)),
        } for r in lost],
    }


def _person_of(store, name: str) -> dict[str, Any] | None:
    """把自由文本的负责人对到通讯录里的一个人。

    只认四种名字：显示名、备注、别名、群昵称。**不做模糊匹配**——
    "小张"对上"张伟"看起来很聪明，但一旦对错，欠账就记到了无辜的人头上，
    比不知道是谁更糟。
    """
    name = (name or "").strip()
    if not name or len(name) > 20:
        return None
    c = store.conn()
    r = c.execute(
        "SELECT id, display_name FROM participant"
        " WHERE merged_into IS NULL AND (display_name=? OR remark=?)"
        " LIMIT 1", (name, name)).fetchone()
    if r:
        return {"id": int(r["id"]), "display_name": r["display_name"] or name}
    r = c.execute(
        "SELECT p.id, p.display_name FROM participant p"
        " WHERE p.merged_into IS NULL AND p.alias_json LIKE ?"
        " LIMIT 1", (f'%"{name}"%',)).fetchone()
    if r:
        return {"id": int(r["id"]), "display_name": r["display_name"] or name}
    r = c.execute(
        "SELECT p.id, p.display_name FROM chat_member cm"
        "  JOIN participant p ON p.id=cm.participant_id"
        " WHERE cm.group_nick=? AND p.merged_into IS NULL LIMIT 1", (name,)).fetchone()
    if r:
        return {"id": int(r["id"]), "display_name": r["display_name"] or name}
    return None


# ────────────────────────────────────────────────────────── 截止守卫
def guard(store, now: int | None = None, horizon_hours: int = 72) -> dict[str, Any]:
    """未来 N 小时内的截止，按"还剩多少时间"分档。

    数据源用 store.schedule()：它已经把"事件里的截止"和"待办的截止日"合并、
    并对跨群转发的同一条通知去重。自己再查一遍事件表，就会得到
    "同一件事出现两次、一个 23:59 一个 21:00"的结果。
    """
    now = int(now or time.time())
    horizon = max(1, min(int(horizon_hours), 24 * 30))
    start = now - 14 * DAY
    rows = store.schedule(start, now + horizon * 3600, limit=600)
    items = []
    for r in rows:
        if r["kind"] != "deadline":
            continue
        at = int(r["start_at"])
        left = (at - now) / 3600.0
        items.append({
            "key": f"{r['source']}:{r['id']}",
            "id": r["id"], "source": r["source"],
            "title": r["title"], "at": at,
            "day": _md(at), "clock": "" if r.get("all_day") else _hm(at),
            "hours_left": round(left, 1),
            "level": _level(left),
            "chat_name": r.get("chat_name") or "",
            "owner": r.get("owner") or "",
            "message_id": r.get("message_id"),
        })
    order = {"late": 0, "critical": 1, "soon": 2, "watch": 3, "far": 4}
    items.sort(key=lambda i: (order[i["level"]], i["at"]))

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for i in items:
        buckets[i["level"]].append(i)
    return {
        "now": now,
        "horizon": horizon,
        "items": items,
        "buckets": {k: buckets.get(k, []) for k in ("late", "critical", "soon", "watch", "far")},
        "counts": {k: len(v) for k, v in buckets.items()},
    }


def _level(hours_left: float) -> str:
    if hours_left < 0:
        return "late"
    if hours_left <= 6:
        return "critical"
    if hours_left <= 24:
        return "soon"
    if hours_left <= 72:
        return "watch"
    return "far"


GUARD_MAX_AGE = 6 * 3600      # 逾期超过 6 小时就不再弹窗，进欠账清单


def alerts(store, now: int | None = None) -> list[dict[str, Any]]:
    """该弹出来的（还没弹过的）截止提醒。

    只报两类：**6 小时内到期**和**刚刚逾期**。三个月前就该交的东西现在弹窗，
    除了制造焦虑没有任何作用——它已经在欠账清单里躺着了。

    只看 `source='todo'` 的那些：日程里的截止（kind=deadline 的 event）本来
    就有 Reminder 按开始时间提醒，这里再来一次就是同一件事弹两遍。

    去重键带截止时刻：同一条待办改过截止日之后应该重新提醒一次，
    而 `guard:todo:t12@1639000000` 天然把"改了时间"变成一个新键。
    """
    now = int(now or time.time())
    out: list[dict[str, Any]] = []
    for item in guard(store, now, horizon_hours=6)["items"]:
        if item["source"] != "todo":
            continue
        left = item["hours_left"]
        if not (0 <= left <= 6 or -GUARD_MAX_AGE / 3600 <= left < 0):
            continue
        key = f"guard:{item['key']}@{item['at']}"
        if store.meta_get(key):
            continue
        store.meta_set(key, str(now))
        out.append(item)
    return out
