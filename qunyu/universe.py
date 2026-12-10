"""全库检索：问答不只翻聊天记录和资料库，而是把整个库都翻一遍。

**为什么需要单独一层。** 问答原本只看两类东西：群消息正文、附件正文。
可"这个月有哪些待办""上次那个接龙还差谁""张三是什么角色"这些问题的答案
根本不在消息里——它们在 `todo`、`event`、`relay`、`participant` 这些表里。
只翻消息，用户就会得到"没有找到相关记录"，而记录明明就在旁边一张表。

**做法：声明式来源表。** 每类来源只声明四件事——从哪查、查哪几列、
按哪列排序、怎么展示。`search()` 统一拼 SQL、统一限条数、统一排序。
加一类来源就是加一条字典，不用动检索逻辑。

**三条口径：**

1. **词块 AND。** 和资料库一样用 2 字词块做子串匹配（`instr`），不用 FTS：
   unicode61 把整段中文当一个 token，搜"缴费"永远不中。多个词块必须全中，
   宁可少召回，也不要把"随便沾一个词"的东西堆给用户。
2. **每类限量、按时间倒序。** 待办 182 条、成员 3,686 条，不限量的话
   一类就能把结果占满。每类最多 `per` 条，谁新谁靠前。
3. **必须带出处。** 每条结果都标清楚"这是待办 / 事件 / 接龙 / 成员"，
   以及属于哪个群。模型写答案时要能说"待办里有这么一条"，
   而不是把表里的东西和聊天记录混成一句没有出处的话。
"""

from __future__ import annotations

import time
from typing import Any

from .library import _terms

# 每类来源一条声明。
#   match  参与匹配的列（会拼成 lower(a||' '||b) 再 instr）
#   select 统一投影：id / title / body / at / chat_name
#   order  排序用的时间列
#   hint   界面上跟在标题后面的补充说明（状态、角色、数量）
SOURCES: list[dict[str, Any]] = [
    {
        "kind": "todo", "label": "待办",
        "select": ("t.id AS id, t.text AS title, coalesce(t.evidence,'') AS body,"
                   " coalesce(t.due_at,0) AS at, coalesce(c.name,'') AS chat_name,"
                   " coalesce(t.status,'') AS hint"),
        "from": "FROM todo t LEFT JOIN chat c ON c.id = t.chat_id",
        "match": ["t.text", "t.evidence", "t.owner"],
        "order": "coalesce(t.due_at, 0)",
    },
    {
        "kind": "event", "label": "事件",
        "select": ("t.id AS id, t.title AS title,"
                   " coalesce(t.place,'') AS body,"
                   " coalesce(t.start_at,0) AS at, coalesce(c.name,'') AS chat_name,"
                   " coalesce(t.kind,'') AS hint"),
        "from": "FROM event t LEFT JOIN chat c ON c.id = t.chat_id",
        "match": ["t.title", "t.place", "t.kind"],
        "order": "coalesce(t.start_at, 0)",
    },
    {
        "kind": "relay", "label": "接龙",
        "select": ("t.id AS id, t.title AS title, coalesce(t.entries,'') AS body,"
                   " coalesce(t.last_at,0) AS at, coalesce(c.name,'') AS chat_name,"
                   " coalesce(t.status,'') AS hint"),
        "from": "FROM relay t LEFT JOIN chat c ON c.id = t.chat_id",
        "match": ["t.title", "t.entries"],
        "order": "coalesce(t.last_at, 0)",
    },
    {
        "kind": "term", "label": "术语",
        "select": ("t.id AS id, t.name AS title, '' AS body,"
                   " coalesce(t.start_at,0) AS at, '' AS chat_name,"
                   " (t.weeks || ' 周') AS hint"),
        "from": "FROM term t",
        "match": ["t.name"],
        "order": "coalesce(t.start_at, 0)",
    },
    {
        "kind": "digest", "label": "摘要",
        "select": ("t.id AS id, substr(t.content,1,60) AS title, t.content AS body,"
                   " coalesce(t.range_end,0) AS at, coalesce(t.scope,'') AS chat_name,"
                   " '已生成' AS hint"),
        "from": "FROM digest t",
        "match": ["t.content"],
        "order": "coalesce(t.range_end, 0)",
    },
    {
        "kind": "chat", "label": "群",
        "select": ("t.id AS id, t.name AS title, coalesce(t.chat_key,'') AS body,"
                   " coalesce(t.last_sync_at,0) AS at, t.name AS chat_name,"
                   " (coalesce(t.member_count,0) || ' 人') AS hint"),
        "from": "FROM chat t",
        "match": ["t.name", "t.chat_key"],
        "order": "coalesce(t.last_sync_at, 0)",
    },
    {
        "kind": "people", "label": "成员",
        "select": ("t.id AS id, coalesce(t.display_name,'') AS title,"
                   " coalesce(t.remark,'') || ' ' || coalesce(t.nick_name,'') AS body,"
                   " coalesce(t.last_seen,0) AS at, '' AS chat_name,"
                   " coalesce(t.role,'') AS hint"),
        "from": "FROM participant t",
        "match": ["t.display_name", "t.remark", "t.nick_name", "t.pinyin"],
        "order": "coalesce(t.last_seen, 0)",
    },
    {
        "kind": "file", "label": "文件",
        "select": ("t.id AS id, t.filename AS title,"
                   " coalesce(ft.topic,'') AS body, coalesce(m.sent_at,0) AS at,"
                   " coalesce(c.name,'') AS chat_name,"
                   " (coalesce(t.size,0)/1024 || ' KB') AS hint"),
        "from": ("FROM attachment t"
                 " LEFT JOIN message m ON m.id = t.message_id"
                 " LEFT JOIN chat c ON c.id = m.chat_id"
                 " LEFT JOIN file_topic ft ON ft.att_id = t.id"),
        "match": ["t.filename", "ft.topic"],
        "order": "coalesce(m.sent_at, 0)",
    },
    {
        "kind": "image", "label": "图片",
        "select": ("t.id AS id,"
                   " CASE WHEN t.note<>'' THEN t.note ELSE '一张图片' END AS title,"
                   " coalesce(t.ocr_text,'') AS body, coalesce(t.sent_at,0) AS at,"
                   " coalesce(t.chat_name,'') AS chat_name,"
                   " CASE WHEN t.ocr_text<>'' THEN '有识别文字' ELSE '' END AS hint"),
        "from": "FROM gallery_img t",
        "match": ["t.ocr_text", "t.note", "t.filename", "t.chat_name", "t.sender"],
        "order": "coalesce(t.sent_at, 0)",
    },
    {
        "kind": "agent", "label": "对话",
        "select": ("t.id AS id, substr(t.content,1,60) AS title, t.content AS body,"
                   " coalesce(t.created_at,0) AS at, coalesce(a.title,'') AS chat_name,"
                   " coalesce(t.role,'') AS hint"),
        "from": ("FROM agent_chat_msg t"
                 " LEFT JOIN agent_chat a ON a.id = t.chat_id"),
        "match": ["t.content"],
        "order": "coalesce(t.created_at, 0)",
    },
]

PER_SOURCE = 4          # 每类最多给几条
BODY_CAP = 220          # 正文截断长度，避免一条摘要把上下文占满

# 库里存的是英文枚举，直接进提示词/界面就是"open""meeting"这种半截话。
_STATUS = {"open": "未完成", "done": "已完成", "closed": "已结束",
           "open ": "未完成", "pending": "待处理"}
_KIND = {"meeting": "会议", "exam": "考试", "deadline": "截止",
         "other": "其他", "activity": "活动", "class": "课程"}
_RELAY = {"open": "进行中", "closed": "已结束", "done": "已结束"}


def _json_list(raw: str) -> list[Any] | None:
    s = (raw or "").strip()
    if not s or s[0] not in "[{":
        return None
    import json
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return None
    return obj if isinstance(obj, list) else None


def _clean_body(kind: str, raw: str) -> str:
    """把库里的结构化字段说成人话。

    接龙的 `entries` 是一串 JSON（每个人一条），待办的 `evidence` 是一串标签。
    原样塞进提示词，模型会照着抄一大段花括号——那不是"读懂了"，是"搬运了"。
    """
    s = _s(raw)
    if not s:
        return ""
    if kind == "relay":
        arr = _json_list(s)
        if arr:
            names = [str((x or {}).get("name") or "").strip() for x in arr if isinstance(x, dict)]
            names = [n for n in names if n]
            if names:
                head = "、".join(names[:6])
                more = f" 等 {len(names)} 人" if len(names) > 6 else f"（{len(names)} 人）"
                return head + more
    if kind in ("todo", "event"):
        arr = _json_list(s)
        if arr:
            tags = [str(x).strip() for x in arr if isinstance(x, str) and str(x).strip()]
            if tags:
                return "标签：" + "、".join(tags[:6])
    return s


def _clean_hint(kind: str, raw: str) -> str:
    s = _s(raw)
    if kind == "todo":
        return _STATUS.get(s, s)
    if kind == "event":
        return _KIND.get(s, s)
    if kind == "relay":
        return _RELAY.get(s, s)
    return s


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _match(src: dict[str, Any], terms: list[str]) -> tuple[str, str, list[Any]]:
    """把词块拼成「命中任意一个」的条件，并给出命中数量表达式。

    这里和消息检索的口径不同：消息那边要求所有词块都中（问什么就得有什么），
    而这一路是"顺带看看库里还有没有别的记录"。用户问「接龙还差谁」，
    待办里只有"接龙"两个字、没有"还差"——AND 就一条都搜不到，
    可那条待办恰恰是答案。所以改成 OR 召回 + 命中数排序：
    中的词越多越靠前，只沾一个词的垫底，但不会被一刀切掉。
    """
    if not terms:
        return "", "", []
    cols = src["match"]
    expr = "lower(" + " || ' ' || ".join(f"coalesce({c},'')" for c in cols) + ")"
    parts, args = [], []
    for t in terms:
        parts.append(f"(instr({expr}, ?) > 0)")
        args.append(t.lower())
    score = " + ".join(parts)
    return f" WHERE ({score}) > 0", score, args


def search(store, q: str, terms: list[str] | None = None, per: int = PER_SOURCE,
           kinds: list[str] | None = None) -> dict[str, Any]:
    """全库检索。返回 {ok, groups, total, terms}。

    `groups` 每项：{kind, label, count, items:[{id,title,body,at,when,chat_name,hint}]}
    只返回**有命中**的类，空的类不占地方。
    """
    words = _terms(q, terms)
    if not words:
        return {"ok": False, "groups": [], "total": 0, "terms": [],
                "detail": "没有可检索的词"}
    c = store.conn()
    groups: list[dict[str, Any]] = []
    total = 0
    want = set(kinds or [])
    for src in SOURCES:
        if want and src["kind"] not in want:
            continue
        where, score, args = _match(src, words)
        if not where:
            continue
        sql = (f"SELECT {src['select']}, ({score}) AS cov {src['from']}{where}"
               f" ORDER BY cov DESC, {src['order']} DESC LIMIT ?")
        try:
            # score 在 SELECT 和 WHERE 各出现一次，占位符参数也要各给一遍
            rows = c.execute(sql, args + args + [max(1, per)]).fetchall()
        except Exception:                              # noqa: BLE001
            # 某张表结构对不上（老库、还没建）不该让整次检索失败
            continue
        if not rows:
            continue
        items = []
        for r in rows:
            at = int(r["at"] or 0)
            items.append({
                "id": int(r["id"]),
                # 有的列是数字（状态码、成员数），统一转成字符串再截断，
                # 否则上层 .strip() 会直接崩。
                "title": _s(r["title"])[:120],
                "body": _clean_body(src["kind"], r["body"])[:BODY_CAP],
                "at": at,
                "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "",
                "chat_name": _s(r["chat_name"]),
                "hint": _clean_hint(src["kind"], r["hint"]),
            })
        groups.append({"kind": src["kind"], "label": src["label"],
                       "count": len(items), "items": items})
        total += len(items)
    return {"ok": bool(groups), "groups": groups, "total": total, "terms": words}


def lines(result: dict[str, Any], per_group: int = 2) -> list[str]:
    """把检索结果压成给提示词用的几行。

    只给"哪一类、有什么、属于哪个群、什么时候"——不替模型下结论。
    每类最多 `per_group` 条，否则十来类一起铺开，聊天原文就被挤没了。
    """
    out: list[str] = []
    for g in (result or {}).get("groups") or []:
        bits = []
        for it in g["items"][:per_group]:
            seg = it["title"] or it["body"]
            if it["body"] and it["body"] != seg:
                seg += f"（{it['body'][:80]}）"
            extra = "，".join(x for x in (it["chat_name"], it["hint"], it["when"]) if x)
            bits.append(f"{seg}" + (f"｜{extra}" if extra else ""))
        if bits:
            out.append(f"[{g['label']}] " + "；".join(bits))
    return out


def text_of(result: dict[str, Any]) -> str:
    """全部命中的文字，给答案体检当语料（判"这条待办是不是编的"）。"""
    parts: list[str] = []
    for g in (result or {}).get("groups") or []:
        parts.append(g["label"])
        for it in g["items"]:
            parts.extend([it["title"], it["body"], it["chat_name"], it["hint"], it["when"]])
    return " ".join(p for p in parts if p)


def stats(store) -> dict[str, Any]:
    """各类来源现在有多少条。给界面显示"覆盖了哪些东西"。"""
    c = store.conn()
    out: list[dict[str, Any]] = []
    for src in SOURCES:
        try:
            n = c.execute(f"SELECT count(*) FROM {src['from'].split('FROM ')[1].split(' ')[0]}").fetchone()[0]
        except Exception:                              # noqa: BLE001
            n = 0
        out.append({"kind": src["kind"], "label": src["label"], "n": n})
    total = sum(x["n"] for x in out)
    return {"items": out, "total": total, "kinds": len(out)}
