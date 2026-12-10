"""检索增强：高级语法、同义词、保存的检索、跨群近似去重、"我是谁"。

**为什么单独一个模块。** `store.search()` 只认"关键词 + 几个等值筛选"，
而这些能力都发生在"把用户输入翻译成筛选条件"这一步：`from:张三 after:11-01`
不该塞进 SQL 字符串拼接，也不该让前端解析。翻译完仍然调同一个
`store.search()`，检索口径只有一处。

**三条原则：**

1. **语法解析失败就退回普通关键词。** 用户输入 `from:张`（没有这个人）时，
   不要报错、也不要搜出全库，而是把 `from:张` 当普通文本搜——至少能搜到
   提到"张"的消息。
2. **同义词只扩展、不替换。** 「教务处」扩成「教务处 OR 教务 OR jwc」，
   原词永远保留；扩展只影响召回，不改变排序权重。
3. **"我是谁"是很多功能的前置。** 没有它，"我发的""@我的""我的承诺"
   全都算不出来。所以放在设置页显式配置，而不是猜昵称。
"""

from __future__ import annotations

import re
import time
from typing import Any

# 内置同义词。配置里 `search.synonyms` 可以覆盖/追加。
DEFAULT_SYNONYMS: dict[str, list[str]] = {
    "教务处": ["教务", "jwc", "教务办"],
    "辅导员": ["导员", "班主任"],
    "奖学金": ["评奖", "奖助", "助学金"],
    "四六级": ["cet", "四级", "六级", "英语等级"],
    "体测": ["体育测试", "体质测试"],
    "晚自习": ["晚自修", "自习"],
    "挂科": ["不及格", "补考", "重修"],
    "选课": ["抢课", "退课", "补选"],
    "实习": ["见习", "实训"],
    "志愿": ["志愿服务", "义工", "志愿时长"],
    "请假": ["请假条", "事假", "病假"],
    "宿舍": ["寝室", "公寓"],
    "班长": ["班委", "团支书"],
}

_TIME_RE = re.compile(r"^(?:(\d{4})[-/.])?(\d{1,2})(?:[-/.](\d{1,2}))?$")
_PREFIX_RE = re.compile(r"(\w+):(\"[^\"]*\"|\S+)")
_HAS_MAP = {
    "file": "file", "文件": "file", "附件": "file",
    "image": "image", "图片": "image", "截图": "image",
    "link": "link", "链接": "link",
    "voice": "voice", "语音": "voice",
    "video": "video", "视频": "video",
}


def _parse_time(raw: str, end: bool = False) -> int | None:
    """`2026-11-01` / `11-01` / `2026-11` → 时间戳。

    只给月份时，end=True 取月末最后一秒——`before:2026-11` 的直觉是
    "11 月之前"，不是"11 月 1 日之前"。
    """
    m = _TIME_RE.match(raw.strip())
    if not m:
        return None
    y, mo, d = m.group(1), int(m.group(2)), m.group(3)
    if not (1 <= mo <= 12):
        return None
    # 只写 11-01 时按今年算：搜"上个月的通知"是高频动作，不该要求补年份。
    year = int(y) if y else time.localtime().tm_year
    day = int(d) if d else (1 if not end else 0)
    try:
        if d:
            t = time.mktime((year, mo, day, 0 if not end else 23,
                             0 if not end else 59, 0 if not end else 59, 0, 0, -1))
        elif end:
            # 月末：下个月 1 号减 1 秒
            ny, nm = (year + 1, 1) if mo == 12 else (year, mo + 1)
            t = time.mktime((ny, nm, 1, 0, 0, 0, 0, 0, -1)) - 1
        else:
            t = time.mktime((year, mo, 1, 0, 0, 0, 0, 0, -1))
    except (OverflowError, ValueError):
        return None
    return int(t)


def parse_query(q: str) -> dict[str, Any]:
    """把 `催交表 from:张三 after:11-01 has:file` 拆成结构化条件。

    返回 `{text, from_, in_, after, before, has, raw}`；`text` 是去掉语法后的
    剩余关键词。解析不出来的前缀原样留在 `text` 里。
    """
    raw = (q or "").strip()
    out: dict[str, Any] = {"text": raw, "from_": "", "in_": "", "after": None,
                           "before": None, "has": "", "raw": raw}
    if not raw:
        return out
    leftover = raw
    for m in _PREFIX_RE.finditer(raw):
        key, val = m.group(1).lower(), m.group(2).strip('"')
        used = False
        if key in ("from", "发件人", "来自"):
            out["from_"] = val
            used = True
        elif key in ("in", "群", "chat"):
            out["in_"] = val
            used = True
        elif key in ("after", "since", "之后"):
            t = _parse_time(val)
            if t:
                out["after"] = t
                used = True
        elif key in ("before", "until", "之前"):
            t = _parse_time(val, end=True)
            if t:
                out["before"] = t
                used = True
        elif key in ("has", "有"):
            k = _HAS_MAP.get(val.lower())
            if k:
                out["has"] = k
                used = True
        if used:
            leftover = leftover.replace(m.group(0), " ")
    out["text"] = re.sub(r"\s+", " ", leftover).strip()
    return out


def expand(q: str, synonyms: dict[str, list[str]] | None = None) -> list[str]:
    """把查询扩成若干等价说法（含原词）。给 `_where` 做 OR 召回用。"""
    q = (q or "").strip()
    if not q:
        return []
    table = dict(DEFAULT_SYNONYMS)
    for k, v in (synonyms or {}).items():
        if isinstance(v, list) and v:
            table[str(k)] = [str(x) for x in v]
    variants = [q]
    for word, alts in table.items():
        if word and word in q:
            for alt in alts:
                cand = q.replace(word, alt)
                if cand not in variants:
                    variants.append(cand)
    # 术语本身也能被别名召回：搜「jwc」时也要能搜到「教务处」
    low = q.lower()
    for word, alts in table.items():
        for alt in alts:
            if alt.lower() == low and word not in variants:
                variants.append(word)
    return variants[:6]


def resolve(store, parsed: dict[str, Any]) -> dict[str, Any]:
    """把 from:/in: 解析成真实的 key。解析不到就丢掉该条件（不报错）。"""
    c = store.conn()
    out = dict(parsed)
    name = (parsed.get("from_") or "").strip()
    if name:
        row = c.execute(
            "SELECT wxid_hash FROM participant WHERE display_name=? OR nick_name=?"
            " OR remark=? ORDER BY last_seen DESC LIMIT 1",
            (name, name, name)).fetchone()
        if not row:
            row = c.execute(
                "SELECT wxid_hash FROM participant WHERE display_name LIKE ?"
                " ORDER BY last_seen DESC LIMIT 1", ("%" + name + "%",)).fetchone()
        out["sender_key"] = row["wxid_hash"] if row else ""
    chat = (parsed.get("in_") or "").strip()
    if chat:
        row = c.execute("SELECT chat_key FROM chat WHERE name=? OR chat_key=? LIMIT 1",
                        (chat, chat)).fetchone()
        if not row:
            row = c.execute("SELECT chat_key FROM chat WHERE name LIKE ? LIMIT 1",
                            ("%" + chat + "%",)).fetchone()
        out["chat_key"] = row["chat_key"] if row else ""
    return out


# ────────────────────────────────────────────────────────── 保存的检索
def saved_list(store) -> list[dict[str, Any]]:
    rows = store.conn().execute(
        "SELECT id, name, query, filters, pinned, created_at FROM saved_search"
        " ORDER BY pinned DESC, id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            import json
            d["filters"] = json.loads(d["filters"] or "{}")
        except Exception:                              # noqa: BLE001
            d["filters"] = {}
        out.append(d)
    return out


def saved_add(store, name: str, query: str = "", filters: dict | None = None,
              pinned: bool = False) -> dict[str, Any]:
    import json
    name = (name or "").strip()[:60]
    if not name:
        return {"ok": False, "detail": "起个名字"}
    c = store.conn()
    cur = c.execute(
        "INSERT INTO saved_search(name, query, filters, pinned, created_at) VALUES(?,?,?,?,?)",
        (name, (query or "")[:300], json.dumps(filters or {}, ensure_ascii=False),
         1 if pinned else 0, time.strftime("%Y-%m-%d %H:%M:%S")))
    c.commit()
    return {"ok": True, "id": cur.lastrowid}


def saved_delete(store, sid: int) -> dict[str, Any]:
    store.conn().execute("DELETE FROM saved_search WHERE id=?", (int(sid),))
    store.conn().commit()
    return {"ok": True}


def saved_pin(store, sid: int, pinned: bool) -> dict[str, Any]:
    store.conn().execute("UPDATE saved_search SET pinned=? WHERE id=?",
                         (1 if pinned else 0, int(sid)))
    store.conn().commit()
    return {"ok": True}


# ────────────────────────────────────────────────────────── 近似去重
_PUNCT_RE = re.compile(r"[\s，。！？、,.!?：:；;（）()\[\]【】\"'“”‘’-]+")


def simhash(text: str, bits: int = 64) -> int:
    """64 位 simhash。对"同一份通知抄送 5 个群"这类近似文本够用。

    用字符 2-gram 而不是分词：中文不分词也能抓到"缴费截止"这种固定搭配，
    而且不引入 jieba。
    """
    s = _PUNCT_RE.sub("", text or "")
    if len(s) < 4:
        return 0
    vec = [0] * bits
    grams = [s[i:i + 2] for i in range(len(s) - 1)]
    for g in grams:
        h = hash(g) & ((1 << bits) - 1)
        for i in range(bits):
            vec[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i, v in enumerate(vec):
        if v > 0:
            out |= (1 << i)
    return out


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def near_groups(store, days: int = 30, min_len: int = 24,
                limit: int = 4000) -> list[dict[str, Any]]:
    """近 30 天里跨群重复的通知，按相似度聚类。

    只做"提示"：不合并、不删任何消息。检索时前端可以把一组折叠成一条，
    点开仍能看到每个群的原话。
    """
    since = int(time.time()) - max(1, days) * 86400
    rows = store.conn().execute(
        "SELECT m.id, m.text, m.sent_at, c.name AS chat_name, c.chat_key"
        "  FROM message m JOIN chat c ON c.id=m.chat_id"
        " WHERE m.sent_at>=? AND m.is_noise=0 AND length(m.text)>=?"
        " ORDER BY m.sent_at DESC LIMIT ?",
        (since, min_len, max(1, min(20000, limit)))).fetchall()
    items = []
    for r in rows:
        h = simhash(r["text"])
        if h:
            items.append({"id": r["id"], "text": r["text"], "sent_at": r["sent_at"],
                          "chat_name": r["chat_name"], "h": h})
    groups: list[list[dict[str, Any]]] = []
    used: set[int] = set()
    for i, it in enumerate(items):
        if it["id"] in used:
            continue
        group = [it]
        used.add(it["id"])
        for other in items[i + 1:]:
            if other["id"] in used:
                continue
            if _hamming(it["h"], other["h"]) <= 3:
                group.append(other)
                used.add(other["id"])
                if len(group) >= 12:
                    break
        if len(group) > 1:
            groups.append(group)
    out = []
    for g in groups[:40]:
        chats = sorted({x["chat_name"] for x in g})
        out.append({
            "count": len(g),
            "chats": chats,
            "text": g[0]["text"][:120],
            "ids": [x["id"] for x in g],
            "last_at": max(x["sent_at"] for x in g),
        })
    out.sort(key=lambda x: (-x["count"], -x["last_at"]))
    return out


# ────────────────────────────────────────────────────────── 我是谁
def me(cfg) -> dict[str, Any]:
    data = getattr(cfg, "data", None) or {}
    m = data.get("me") or {}
    names = [str(x).strip() for x in (m.get("names") or []) if str(x).strip()]
    return {"names": names, "wxid": str(m.get("wxid") or "").strip()}


def set_me(cfg, names: list[str], wxid: str = "") -> dict[str, Any]:
    data = getattr(cfg, "data", None)
    if data is None:
        return {"ok": False, "detail": "没有配置"}
    clean = []
    for n in names or []:
        n = str(n).strip()
        if n and n not in clean:
            clean.append(n[:40])
    data["me"] = {"names": clean[:8], "wxid": (wxid or "").strip()[:64]}
    cfg.save()
    return {"ok": True, "me": me(cfg)}


# ────────────────────────────────────────────────────────── 同义词
DEFAULT_SYNONYM_GROUPS = 13


def synonyms_get(cfg) -> dict[str, Any]:
    """同义词组：用户自己加的 + 代码里的默认组，分开放，界面上能看出来哪些是自带的。"""
    data = getattr(cfg, "data", None) or {}
    own = ((data.get("search") or {}).get("synonyms") or {})
    return {"own": {str(k): [str(x) for x in (v or [])] for k, v in own.items()},
            "builtin": dict(DEFAULT_SYNONYMS)}


def synonyms_set(cfg, groups: dict[str, list[str]]) -> dict[str, Any]:
    data = getattr(cfg, "data", None)
    if data is None:
        return {"ok": False, "detail": "没有配置"}
    clean: dict[str, list[str]] = {}
    for k, vs in (groups or {}).items():
        key = str(k).strip()[:20]
        if not key:
            continue
        vals: list[str] = []
        for v in vs or []:
            v = str(v).strip()[:20]
            if v and v != key and v not in vals:
                vals.append(v)
        if vals:
            clean[key] = vals[:8]
    data.setdefault("search", {})["synonyms"] = clean
    cfg.save()
    return {"ok": True, "own": clean}


def my_keys(store, cfg) -> dict[str, Any]:
    """把"我是谁"翻译成 wxid 集合，给"我发的/我参与的"筛选用。"""
    info = me(cfg)
    keys: set[str] = set()
    c = store.conn()
    if info["wxid"]:
        keys.add(info["wxid"])
    for name in info["names"]:
        for r in c.execute(
                "SELECT wxid_hash FROM participant WHERE display_name=? OR nick_name=?"
                " OR remark=? LIMIT 20", (name, name, name)).fetchall():
            keys.add(r["wxid_hash"])
    return {"names": info["names"], "keys": sorted(keys)}


def mentions(text: str, names: list[str]) -> bool:
    if not text or not names:
        return False
    for n in names:
        if n and (n in text or ("@" + n) in text):
            return True
    return False
