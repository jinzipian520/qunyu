"""把「帮我做件事」和「帮我查一下」分开。

助手早先只会检索：用户说「帮我加一个明天下午5点到6点的校园跑日程」，
它去翻聊天记录，回一句「没有找到相关记录」。用户要的是**这件事被做掉**，
不是被告知群里没人提过它。

这一层在检索**之前**拦一道：认出动作 → 解析参数 → 落库 → 回报做了什么。
认不出来就返回 None，原样交给检索——宁可答"没找到"，也不能把问句当成写操作。

**只在明确要求时动手。** 判据是"祈使 + 对象"两个都齐：
「加/记/安排/导出」这类动词，配上「日程/待办/提醒/日历」这类对象。
"明天有什么日程"是问句，一个动词都没有，绝不会被写进库。
"""
from __future__ import annotations

import datetime as _dt
import re
import time
from typing import Any

from . import schedule, todo

# 动作定义。顺序就是优先级：越具体的排越前。
# 「把这张图里的安排加到日程」同时含"加"和"日程"，会被 add_event 抢走——
# 所以带来源指的（图/这条消息/刚才那条）必须先判。
#
# **「代办」必须和「待办」并列**：这两个词大量用户分不清，实测有人输入
# 「帮我加个代办」——只认"待办"的话匹配不上，直接掉进检索，
# 回一句"没有找到相关记录"，看着就是"助手不会加待办"。
_ACTIONS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    # (动作名, 触发动词, 触发对象)
    ("extract_schedule", ("加", "存", "导入", "记", "整理"),
     ("日程", "课表", "日历")),
    ("export_ics", ("导出", "下载", "生成", "发我"), ("日历", "日程", "ics", "课表")),
    ("free_time", (), ("有空", "空档", "空闲", "没课", "哪段时间")),
    ("add_todo", ("加", "记", "建", "写", "添"), ("待办", "代办", "任务", "清单", "todo")),
    ("add_event", ("加", "记", "安排", "建", "排", "写", "添"),
     ("日程", "课表", "行程", "日历")),
)

# 来源指代：这些词出现，说明"素材在别处"，走提取而不是凭空建。
_SOURCE = re.compile(r"(这张|那张|这条|那条|刚才|上面|图里|图中|截图|消息里|聊天里)")

# 问句标志。带这些且没有"帮我/给我"的，一律不当作写操作。
_QUESTION = re.compile(r"(吗|么|呢|什么|哪些|哪个|多少|几时|有没有|是不是)\s*[？?]?\s*$")


def _norm(q: str) -> str:
    return re.sub(r"\s+", "", q or "")


def _is_question(s: str) -> bool:
    if "帮我" in s or "给我" in s or "麻烦" in s:
        return False
    return bool(_QUESTION.search(s)) or s.endswith("?")


def detect(q: str) -> str | None:
    """认出这是哪个动作。认不出返回 None（交给检索）。"""
    s = _norm(q)
    if len(s) < 4:
        return None
    question = _is_question(s)
    for name, verbs, objs in _ACTIONS:
        if not any(o in s for o in objs):
            continue
        if name == "free_time":
            # "我明天下午有空吗"本身就是问句，但它问的是**日程空档**，
            # 是读操作，问句也该答。其余动作是写，问句一律不碰。
            return name
        if question:
            continue
        if not any(v in s for v in verbs):
            continue
        # 提取类必须有来源指代，否则"加个日程"是凭空建，不是提取
        if name == "extract_schedule" and not _SOURCE.search(s):
            continue
        return name
    return None


# ── 时间解析 ───────────────────────────────────────────────

def _day_start(q: str, now: int) -> _dt.datetime | None:
    """这句话说的是哪一天（当天 00:00）。认不出返回 None。"""
    from . import qa
    win = qa.time_window(q, now)
    if win:
        return _dt.datetime.fromtimestamp(int(win["since"]))
    # 没写日期但写了时刻：当作今天（"下午5点开会"）
    if schedule._clock_range(q):
        return _dt.datetime.fromtimestamp(now).replace(
            hour=0, minute=0, second=0, microsecond=0)
    return None


def _strip_filler(q: str, words: tuple[str, ...]) -> str:
    s = q
    for w in words:
        s = s.replace(w, " ")
    # 用户常写「待办：周五前交表」，冒号会留在标题开头
    return re.sub(r"\s+", " ", s).strip(" ，,。；;、的：:")


# ── 五个动作 ───────────────────────────────────────────────

def _add_event(store, q: str, now: int, **_kw) -> dict[str, Any]:
    day = _day_start(q, now)
    rng = schedule._clock_range(q)
    if not day:
        return {"ok": False, "action": "add_event",
                "message": "这句话里没看出是哪一天。加上日期再说一次，"
                           "比如「帮我加一个明天下午5点的校园跑日程」。"}
    if not rng:
        return {"ok": False, "action": "add_event",
                "message": "看漏了时间点。加上具体时刻，比如「明天下午5点到6点」。"}
    start = int(day.replace(hour=rng[0][0], minute=rng[0][1]).timestamp())
    end = int(day.replace(hour=rng[1][0], minute=rng[1][1]).timestamp())
    if end <= start:                       # 22:00–01:00 这种跨夜
        end += 86400
    title = schedule._title(q, "新日程", schedule._place(q))
    title = _strip_filler(title, ("帮我", "给我", "麻烦", "加一个", "加个", "添加", "日程"))
    if not title:
        return {"ok": False, "action": "add_event", "message": "没看出这件事叫什么。"}
    eid = store.add_event("other", title, start, end, place=schedule._place(q))
    return {"ok": True, "action": "add_event", "id": eid,
            "message": f"已加日程：{title}\n{_fmt(start)} – {_fmt(end, only_time=True)}"
                       + (f"　@{schedule._place(q)}" if schedule._place(q) else ""),
            "event": {"id": eid, "title": title, "start_at": start, "end_at": end}}


def _add_todo(store, q: str, now: int, **_kw) -> dict[str, Any]:
    due = todo.parse_due(q, now)
    text = _strip_filler(q, ("帮我", "给我", "麻烦", "加一个", "加个", "添加",
                             "待办", "任务", "记一下", "记下", "记成"))
    if not text:
        return {"ok": False, "action": "add_todo", "message": "没看出这条待办是什么事。"}
    tid = store.add_todo(text, due_at=due)
    tail = f"，截止 {_fmt(due)}" if due else "（没写截止时间，先放着）"
    return {"ok": True, "action": "add_todo", "id": tid,
            "message": f"已加待办：{text}{tail}",
            "todo": {"id": tid, "text": text, "due_at": due}}


def _extract_schedule(store, q: str, now: int, chat_key: str = "",
                      recent: list[dict] | None = None, **_kw) -> dict[str, Any]:
    """从最近一条消息 / 一张图里把安排抠出来，逐条建日程。

    素材从哪来：调用方（server）把"当前上下文"传进来。没有就退化成
    在最近 200 条消息里找带日期的句子。
    """
    texts: list[str] = []
    for item in (recent or []):
        t = str(item.get("text") or "").strip()
        if t:
            texts.append(t)
    if not texts:
        return {"ok": False, "action": "extract_schedule",
                "message": "没找到要提取的内容。先把那张图或那条消息点开，再让我整理。"}
    made: list[str] = []
    for t in texts[:20]:
        for cand in schedule.extract_events(t, sent_at=now):
            try:
                eid = store.add_event(cand.kind or "other", cand.title,
                                      int(cand.start_at), cand.end_at,
                                      place=getattr(cand, "place", "") or "")
                made.append(f"{cand.title}（{_fmt(int(cand.start_at))}）")
            except Exception:                       # noqa: BLE001
                continue
    if not made:
        return {"ok": False, "action": "extract_schedule",
                "message": "这段内容里没抠出能当日程的东西（要有明确的时间）。"}
    return {"ok": True, "action": "extract_schedule", "count": len(made),
            "message": f"已从这段内容加了 {len(made)} 条日程：\n" + "\n".join(
                "· " + m for m in made)}


def _free_time(store, q: str, now: int, **_kw) -> dict[str, Any]:
    """某一天的空档。只算有明确起止的日程，全天事件按占满算。"""
    day = _day_start(q, now)
    if not day:
        return {"ok": False, "action": "free_time",
                "message": "要查哪天？说个日期，比如「明天下午我有空吗」。"}
    d0 = int(day.timestamp())
    d1 = d0 + 86400
    c = store.conn()
    rows = c.execute(
        "SELECT title, start_at, end_at, all_day FROM event"
        " WHERE start_at < ? AND (end_at IS NULL OR end_at > ?)"
        " ORDER BY start_at", (d1, d0)).fetchall()
    busy = []
    for r in rows:
        s = max(int(r["start_at"]), d0)
        e = min(int(r["end_at"] or (int(r["start_at"]) + 3600)), d1)
        if int(r["all_day"] or 0):
            s, e = d0, d1
        busy.append((s, e, r["title"]))
    busy.sort()
    gaps, cur = [], d0
    for s, e, _t in busy:
        if s > cur:
            gaps.append((cur, s))
        cur = max(cur, e)
    if cur < d1:
        gaps.append((cur, d1))
    # 只看 08:00–22:00 这段"正常活动时间"，半夜的空档没有意义
    n0 = int(day.replace(hour=8).timestamp())
    n1 = int(day.replace(hour=22).timestamp())
    usable = [(max(a, n0), min(b, n1)) for a, b in gaps if min(b, n1) > max(a, n0)]
    if not usable:
        return {"ok": True, "action": "free_time", "gaps": [],
                "message": f"{_fmt(d0, only_date=True)} 从早 8 点到晚 10 点都排满了。"}
    lines = [f"· {_fmt(a, only_time=True)} – {_fmt(b, only_time=True)}" for a, b in usable]
    return {"ok": True, "action": "free_time",
            "gaps": [{"from": a, "to": b} for a, b in usable],
            "message": f"{_fmt(d0, only_date=True)} 的空档（早 8 点–晚 10 点内）：\n"
                       + "\n".join(lines)}


def _export_ics(store, q: str, now: int, **_kw) -> dict[str, Any]:
    from . import ics
    day = _day_start(q, now) or _dt.datetime.fromtimestamp(now)
    d0 = int(day.replace(hour=0).timestamp())
    d1 = d0 + 86400 * 31
    c = store.conn()
    rows = [dict(r) for r in c.execute(
        "SELECT id, kind, title, start_at, end_at, all_day, place FROM event"
        " WHERE start_at >= ? AND start_at < ? ORDER BY start_at", (d0, d1))]
    if not rows:
        return {"ok": False, "action": "export_ics",
                "message": f"{_fmt(d0, only_date=True)} 起一个月内没有日程可导出。"}
    text = ics.build(rows, now=now)
    path = store.export_ics(text) if hasattr(store, "export_ics") else ""
    return {"ok": True, "action": "export_ics", "count": len(rows),
            "ics": text, "path": path,
            "message": f"已生成日历文件，共 {len(rows)} 条日程（未来 30 天）。"
                       + (f"\n存到：{path}" if path else "")}


_RUN = {
    "add_event": _add_event,
    "add_todo": _add_todo,
    "extract_schedule": _extract_schedule,
    "free_time": _free_time,
    "export_ics": _export_ics,
}


def _fmt(ts: int, only_time: bool = False, only_date: bool = False) -> str:
    d = _dt.datetime.fromtimestamp(int(ts))
    if only_time:
        return d.strftime("%H:%M")
    if only_date:
        return d.strftime("%m-%d")
    return d.strftime("%m-%d %H:%M")


def run(store, q: str, now: int | None = None, **kw) -> dict[str, Any]:
    """执行动作。返回的 dict 和 `kb.ask` 同构，前端不用改。"""
    now = int(now or time.time())
    name = detect(q)
    if not name:
        return {"ok": False, "action": "", "message": "", "handled": False}
    try:
        got = _RUN[name](store, q, now, **kw)
    except Exception as exc:                     # noqa: BLE001
        return {"ok": False, "action": name, "handled": True,
                "message": f"这个动作没做成：{exc}"}
    got["handled"] = True
    return got
