"""接龙 / 报名聚合。

**这个功能必须理解微信接龙的一个事实：** 每有人加一行，接龙就整份重发一遍。
群里看到的是：

    1. 张三
    ──────────
    1. 张三
    2. 李四
    ──────────
    1. 张三
    2. 李四
    3. 王五

所以"把消息里的条目加起来"会得到 6 个人，而实际只有 3 个。正确做法是
**取所有快照的并集**——这也是为什么不能只取最后一条：并发发送时，
后一条可能反而漏了人（实测同一分钟的两版快照，一版有林子涵、一版有曾冠杰）。

**为什么存表而不是每次现算。** 报名结束、某人线下补报、把重复的名字并掉——
这些是用户的判断，下次重扫不能覆盖。所以库里的自扫结果和用户改动分开存
（`entries` 来自消息，`extra` 来自手工）。

**不只回答"谁报了"，还要回答"谁没报"。** 接龙的真正痛点从来不是统计已报名的，
而是找出没报的那几个人——这需要通讯录（`chat_member`），所以这个模块
依赖 v2 的成员名册；没有名册时它只给已报名名单，`missing` 为空。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import OrderedDict
from typing import Any

DAY = 86400
GAP = 12 * 3600          # 同一标题的接龙中断超过 12 小时，算新的一轮
SYNC_EVERY = 600         # 自扫限频：10 分钟内重复进页面不必重扫

_HEAD = re.compile(r"^\s*[#＃]?\s*(?:接龙|群接龙|报名接龙)\s*[：:（(]?\s*")
_ENTRY = re.compile(r"^\s*[（(]?\s*(\d{1,3})\s*[)）.、．:：]\s*(.+?)\s*$")
# 没有"接龙"两个字时，至少要以"报名："/"#报名"/"登记："开头，才可能是接龙名单。
_SIGNUP_HEAD = re.compile(r"^\s*[#＃]?\s*(?:报名|登记|统计|参与)\s*[：:]\s*")
_TAIL_LONG = re.compile(r"(接龙|报名)了?$")
_SPACES = re.compile(r"[\s\u3000]+")
_NON = re.compile(r"[^\w\u4e00-\u9fff]+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")

# 模板行。真实数据里第一行常是"1. xxx"，那是群主写的例子，不是报名的人。
_PLACEHOLDER = {"xxx", "xx", "x", "示例", "例子", "例", "姓名", "名字", "昵称", "填这里"}
_PHONE = re.compile(r"^1[3-9]\d{9}$")
# 条目不像人名的开头：编号条款常以"注""说明""要求"起头，
# 或者本身就是一整句话（带句号）。这类混进来会让"谁没报"多出一堆假名字。
_NOT_NAME = re.compile(r"^(?:注|说明|要求|注意|活动|时间|地点|请|本次)")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _nkey(s: str) -> str:
    """名字比对用的键：去空白、标点、emoji，转小写。

    "张三（已交）"和"张三"必须是同一个人——不去掉括号里的备注，
    补交的人就会被算成两个。
    """
    s = unicodedata.normalize("NFKC", s or "")
    return _NON.sub("", _EMOJI.sub("", s)).lower()


def parse(text: str) -> dict[str, Any] | None:
    """把一条消息解析成接龙快照。不是接龙返回 None。

    判据三条，缺一不可：
      1. 提到"接龙"，或者第一行是"报名："/"#报名"；
      2. 至少两行是"1. 名字"这种编号条目；
      3. 这些条目**像人名**，不像编号条款。

    第 3 条是踩出来的：一条「【讲座通知】…1. 23—25级学生入场须携带听讲证
    2. 名额共10个」的通知，前两条判据全中，于是"接龙"里出现三个人、
    "没报名"的名单是全班 31 人。接龙名单和编号条款的区别不在格式，在内容——
    前者是一串短名字，后者是一串带句号的句子。
    """
    body = unicodedata.normalize("NFKC", text or "")
    if len(body) < 6:
        return None
    head = body[:80]
    if "接龙" not in body and not _SIGNUP_HEAD.match(body.lstrip()):
        return None

    lines = [ln.strip() for ln in body.replace("\r", "\n").split("\n")]
    entries: list[dict[str, Any]] = []
    title = ""
    for ln in lines:
        if not ln:
            continue
        m = _ENTRY.match(ln)
        if m:
            raw = m.group(2).strip()
            name, note = _split_name(raw)
            if not name or name.lower() in _PLACEHOLDER or not _like_name(name, raw):
                continue
            entries.append({"idx": int(m.group(1)), "name": name,
                            "note": note, "raw": raw})
            continue
        if not title and not m:
            t = _HEAD.sub("", ln).strip(" ：:，,。")
            t = _TAIL_LONG.sub("", t).strip()
            if len(t) >= 2:
                title = t
    if not entries:
        return None
    # 条数门槛：**带显式标记的只要一条就算**——"#接龙"后面跟一个名字，
    # 就是接龙的第一版（真实数据里第一版常常只有群主自己）。没有标记的
    # 要求两条以上，否则"报名：1. 见附件"这种通知也会被当成名单。
    strong = bool(re.match(r"^\s*[#＃]\s*(?:接龙|群接龙|报名接龙|报名)",
                           unicodedata.normalize("NFKC", body).lstrip()))
    if len(entries) < (1 if strong else 2):
        return None
    return {
        "title": title or "接龙",
        "kind": "signup" if ("报名" in head and "接龙" not in head) else "relay",
        "entries": entries,
    }


def _like_name(name: str, raw: str) -> bool:
    """这一行像不像一个报名的人。

    放宽到 16 字：群昵称「20计科3班-张三」加上备注也可能有十几字。
    但带句号感叹号的一定是条款不是名字——报名的人不会在名字后面写句话。
    """
    if not name or len(name) > 16 or len(raw) > 40:
        return False
    if re.search(r"[。！？!?]", name):
        return False
    if _NOT_NAME.match(name):
        return False
    return True


def _split_name(raw: str) -> tuple[str, str]:
    """拆成「名字 + 备注」。

    只按第一处分隔符切：`李四 13800138000`、`王五，已交`。
    不按长度猜——"欧阳娜娜"和"娜娜"都是真名，切错了就认不出人。
    """
    raw = raw.strip(" 　,，;；")
    if "(" in raw or "（" in raw:
        i = min([p for p in (raw.find("("), raw.find("（")) if p > 0] or [-1])
        if i > 0:
            return raw[:i].strip(), raw[i:].strip(" ()（）")
    parts = _SPACES.split(raw, maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    for sep in ("，", ",", "、", "；", ";"):
        if sep in raw:
            a, b = raw.split(sep, 1)
            if a.strip() and b.strip():
                return a.strip(), b.strip()
    return raw.strip(), ""


# ────────────────────────────────────────────────────────── 扫消息
def threads(store, since_days: int = 90, now: int | None = None) -> list[dict[str, Any]]:
    """从消息里重建所有接龙线程（纯函数式，不写库）。"""
    now = int(now or time.time())
    since = now - max(1, min(int(since_days), 365)) * DAY
    rows = store.conn().execute(
        "SELECT m.id, m.chat_id, m.sent_at, m.text, c.name AS chat_name"
        "  FROM message m JOIN chat c ON c.id=m.chat_id"
        " WHERE m.sent_at>=? AND (m.text LIKE '%接龙%' OR m.text LIKE '%报名%')"
        " ORDER BY m.chat_id, m.sent_at", (since,)).fetchall()

    out: list[dict[str, Any]] = []
    # 当前打开的线程：key = (chat_id, title_norm)
    open_by: dict[tuple[int, str], dict[str, Any]] = {}

    for r in rows:
        snap = parse(r["text"])
        if snap is None:
            continue
        tk = _nkey(snap["title"])[:40]
        key = (int(r["chat_id"]), tk)
        at = int(r["sent_at"])
        cur = open_by.get(key)
        if cur is None or at - cur["last_at"] > GAP:
            cur = {
                "chat_id": int(r["chat_id"]), "chat_name": r["chat_name"] or "",
                "title": snap["title"], "kind": snap["kind"],
                "first_at": at, "last_at": at, "msgs": 0,
                "entries": OrderedDict(),
            }
            out.append(cur)
            open_by[key] = cur
        cur["last_at"] = at
        cur["msgs"] += 1
        for e in snap["entries"]:
            k = _nkey(e["name"])
            if not k:
                continue
            # 并集：后来的快照只补人，不删人。某人这版没出现可能是并发漏发，
            # 真正退报得用户自己删——数据没有"撤回接龙"这种信号。
            if k not in cur["entries"]:
                cur["entries"][k] = {"name": e["name"], "note": e["note"],
                                     "at": at}

    for t in out:
        t["entries"] = list(t["entries"].values())
        t["count"] = len(t["entries"])
        t["dedupe"] = _dedupe_of(t["chat_id"], t["title"], t["first_at"])
    return out


def _dedupe_of(chat_id: int, title: str, first_at: int) -> str:
    """线程的稳定键。

    用"群 + 标题 + 线程起点（按小时取整）"，不用条目内容：
    条目会一直变，键跟着变就等于每轮都新建一条接龙。
    """
    raw = f"{chat_id}|{_nkey(title)[:40]}|{int(first_at) // 3600}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def sync(store, since_days: int = 90, force: bool = False,
         now: int | None = None) -> dict[str, Any]:
    """把重建结果写进库。用户的判断（状态、手工补录）不会被覆盖。"""
    now = int(now or time.time())
    last = store.meta_get("relay_sync_at", "")
    if not force and last.isdigit() and now - int(last) < SYNC_EVERY:
        return {"ok": True, "skipped": True, "found": 0, "added": 0,
                "updated": 0, "total": _count(store)}

    got = threads(store, since_days=since_days, now=now)
    c = store.conn()
    added = updated = 0
    keep: set[tuple[int, str]] = set()
    for t in got:
        keep.add((t["chat_id"], t["dedupe"]))
        row = c.execute("SELECT id, entries FROM relay WHERE chat_id=? AND dedupe=?",
                        (t["chat_id"], t["dedupe"])).fetchone()
        payload = json.dumps(t["entries"], ensure_ascii=False)
        if row:
            old = _load(row["entries"])
            # 条目没变就不写，免得 updated_at 天天变、界面以为有新动静
            if len(old) == len(t["entries"]):
                c.execute("UPDATE relay SET last_at=?, msgs=? WHERE id=?",
                          (t["last_at"], t["msgs"], row["id"]))
            else:
                c.execute("UPDATE relay SET last_at=?, msgs=?, entries=?, updated_at=?"
                          " WHERE id=?",
                          (t["last_at"], t["msgs"], payload, _now_iso(), row["id"]))
                updated += 1
        else:
            c.execute(
                "INSERT INTO relay(chat_id, dedupe, title, kind, first_at, last_at,"
                " msgs, entries, extra, status, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,'[]','open',?,?)",
                (t["chat_id"], t["dedupe"], t["title"], t["kind"], t["first_at"],
                 t["last_at"], t["msgs"], payload, _now_iso(), _now_iso()))
            added += 1

    # 重扫是"内容"的权威：识别规则改进后，上一版误判出来的接龙要能消失。
    # 但只删**没被动过**的（还开着、没有手工补录）——用户关掉的、补过人的，
    # 那是他的判断，规则再怎么变也不能覆盖。
    dropped = 0
    for r in c.execute("SELECT id, chat_id, dedupe FROM relay").fetchall():
        if (int(r["chat_id"]), r["dedupe"]) in keep:
            continue
        cur = c.execute("DELETE FROM relay WHERE id=? AND status='open' AND extra='[]'",
                        (r["id"],))
        dropped += cur.rowcount or 0
    c.commit()
    store.meta_set("relay_sync_at", str(now))
    return {"ok": True, "skipped": False, "found": len(got),
            "added": added, "updated": updated, "dropped": dropped,
            "total": _count(store)}


def _count(store) -> int:
    return int(store.conn().execute("SELECT COUNT(*) FROM relay").fetchone()[0])


def _load(raw: str | None) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw or "[]")
        return [x for x in data if isinstance(x, dict)]
    except (json.JSONDecodeError, TypeError):
        return []


# ────────────────────────────────────────────────────────── 查询
def recent(store, now: int | None = None, hours: int = 48,
           limit: int = 6) -> list[dict[str, Any]]:
    """最近还在动的接龙。简报里用，所以只给必要字段。"""
    now = int(now or time.time())
    rows = store.conn().execute(
        "SELECT r.id, r.title, r.kind, r.last_at, r.entries, r.status,"
        "       c.name AS chat_name"
        "  FROM relay r JOIN chat c ON c.id=r.chat_id"
        " WHERE r.status='open' AND r.last_at>=?"
        " ORDER BY r.last_at DESC LIMIT ?", (now - hours * 3600, limit)).fetchall()
    return [{
        "id": r["id"], "title": r["title"], "kind": r["kind"],
        "chat_name": r["chat_name"] or "", "last_at": int(r["last_at"]),
        "count": len(_load(r["entries"])), "status": r["status"],
    } for r in rows]


def listing(store, status: str = "", q: str = "", limit: int = 100,
            offset: int = 0) -> dict[str, Any]:
    where, args = [], []
    if status and status != "all":
        where.append("r.status=?")
        args.append(status)
    if q:
        where.append("(r.title LIKE ? OR c.name LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    w = (" WHERE " + " AND ".join(where)) if where else ""
    rows = store.conn().execute(
        "SELECT r.id, r.title, r.kind, r.first_at, r.last_at, r.msgs, r.entries,"
        "       r.extra, r.status, c.name AS chat_name, c.id AS chat_id,"
        "       (SELECT COUNT(*) FROM chat_member cm WHERE cm.chat_id=c.id) AS members"
        f"  FROM relay r JOIN chat c ON c.id=r.chat_id{w}"
        " ORDER BY r.last_at DESC LIMIT ? OFFSET ?",
        args + [limit, offset]).fetchall()
    total = store.conn().execute(
        f"SELECT COUNT(*) FROM relay r JOIN chat c ON c.id=r.chat_id{w}",
        args).fetchone()[0]
    return {
        "rows": [{
            "id": r["id"], "title": r["title"], "kind": r["kind"],
            "chat_name": r["chat_name"] or "", "chat_id": r["chat_id"],
            "first_at": int(r["first_at"]), "last_at": int(r["last_at"]),
            "msgs": int(r["msgs"]), "status": r["status"],
            "count": len(_load(r["entries"])) + len(_load(r["extra"])),
            "members": int(r["members"] or 0),
        } for r in rows],
        "total": int(total),
        "counts": _counts(store),
    }


def _counts(store) -> dict[str, int]:
    rows = store.conn().execute(
        "SELECT status, COUNT(*) n FROM relay GROUP BY status").fetchall()
    out = {r["status"]: int(r["n"]) for r in rows}
    out["all"] = sum(out.values())
    return out


def detail(store, rid: int) -> dict[str, Any]:
    """一条接龙的完整情况：谁报了、谁没报、报了的人都对应通讯录里的谁。"""
    r = store.conn().execute(
        "SELECT r.*, c.name AS chat_name, c.member_count AS member_count,"
        "       (SELECT COUNT(*) FROM chat_member cm WHERE cm.chat_id=c.id) AS members"
        "  FROM relay r JOIN chat c ON c.id=r.chat_id WHERE r.id=?", (rid,)).fetchone()
    if not r:
        return {"ok": False, "detail": "找不到这条接龙"}

    entries = _load(r["entries"])
    extra = _load(r["extra"])
    members = _members(store, int(r["chat_id"]))

    def enrich(e: dict[str, Any], manual: bool) -> dict[str, Any]:
        key = _nkey(e.get("name") or "")
        hit = _match_member(members, key)
        return {
            "name": e.get("name") or "", "note": e.get("note") or "",
            "at": int(e.get("at") or 0), "manual": manual,
            "person_id": hit["person_id"] if hit else None,
            "person_name": hit["name"] if hit else "",
            "group_nick": hit["group_nick"] if hit else "",
        }

    rows = [enrich(e, False) for e in entries] + [enrich(e, True) for e in extra]

    # 谁没报：名册里认不出名字的那些。只给前 60 个——一个 300 人的群
    # 全列出来对"去催谁"没有帮助，前 60 已经足够挨个点名。
    #
    # 只在"名单确实长过"时才算：一条消息里的三行编号，可能只是通知里的
    # 三条要求；把它当接龙去报"全班 31 人没报名"，比不给这个功能更糟。
    # 收到过两版以上快照、且条目不少于 3 条，才说明这是一份真的在长名单。
    taken = {_nkey(x["name"]) for x in rows}
    missing: list[dict[str, Any]] = []
    trust = int(r["msgs"]) >= 2 and len(rows) >= 3 and len(members) > 0
    if trust:
        for m in members:
            if any(_similar(t, m) for t in taken if t):
                continue
            missing.append({"person_id": m["person_id"], "name": m["name"],
                            "group_nick": m["group_nick"]})

    return {
        "ok": True,
        "id": int(r["id"]),
        "title": r["title"], "kind": r["kind"], "status": r["status"],
        "chat_name": r["chat_name"] or "", "chat_id": int(r["chat_id"]),
        "first_at": int(r["first_at"]), "last_at": int(r["last_at"]),
        "msgs": int(r["msgs"]),
        "entries": rows,
        "count": len(rows),
        "members": len(members),
        "missing": missing[:60],
        "missing_count": len(missing),
        # 前端要能解释"为什么这次没有'谁没报'"：不是功能坏了，是证据不足
        "trust": trust,
    }


def _members(store, chat_id: int) -> list[dict[str, Any]]:
    rows = store.conn().execute(
        "SELECT p.id, p.display_name, p.remark, cm.group_nick"
        "  FROM chat_member cm JOIN participant p ON p.id=cm.participant_id"
        " WHERE cm.chat_id=? AND p.merged_into IS NULL", (chat_id,)).fetchall()
    return [{
        "person_id": int(r["id"]),
        "name": r["remark"] or r["display_name"] or "",
        "display": r["display_name"] or "",
        "group_nick": r["group_nick"] or "",
    } for r in rows]


def _match_member(members: list[dict[str, Any]], key: str | None
                  ) -> dict[str, Any] | None:
    """把一个名字对到群里的人。

    三种情况都算同一个人：显示名相同、备注相同、群昵称里带着这个名字
    （「20计科3班-张三」包含「张三」）。**只做包含判断，不做编辑距离**——
    「李雷」和「韩梅梅」的编辑距离也不远，猜错就是把没报名的人标成已报名。
    """
    if not key:
        return None
    for m in members:
        for cand in (m["name"], m["display"], m["group_nick"]):
            k = _nkey(cand)
            if k and (k == key or (len(key) >= 2 and key in k)):
                return m
    return None


def _similar(a: str, m: dict[str, Any]) -> bool:
    if not a:
        return False
    for cand in (m["name"], m["display"], m["group_nick"]):
        k = _nkey(cand)
        if k and (k == a or (len(a) >= 2 and a in k)):
            return True
    return False


# ────────────────────────────────────────────────────────── 用户改动
def set_status(store, rid: int, status: str) -> dict[str, Any]:
    if status not in ("open", "closed"):
        return {"ok": False, "detail": "状态只能是 open 或 closed"}
    c = store.conn()
    cur = c.execute("UPDATE relay SET status=?, updated_at=? WHERE id=?",
                    (status, _now_iso(), int(rid)))
    c.commit()
    return {"ok": bool(cur.rowcount), "detail": "" if cur.rowcount else "找不到这条接龙"}


def add_extra(store, rid: int, name: str, note: str = "") -> dict[str, Any]:
    """手工补一条（代报、线下报的、长辈不会用微信的）。"""
    name = (name or "").strip()
    if not name:
        return {"ok": False, "detail": "名字不能为空"}
    c = store.conn()
    row = c.execute("SELECT extra FROM relay WHERE id=?", (int(rid),)).fetchone()
    if not row:
        return {"ok": False, "detail": "找不到这条接龙"}
    extra = _load(row["extra"])
    if any(_nkey(e.get("name", "")) == _nkey(name) for e in extra):
        return {"ok": False, "detail": "这个人已经在名单里了"}
    extra.append({"name": name, "note": (note or "").strip(),
                  "at": int(time.time())})
    c.execute("UPDATE relay SET extra=?, updated_at=? WHERE id=?",
              (json.dumps(extra, ensure_ascii=False), _now_iso(), int(rid)))
    c.commit()
    return {"ok": True, "extra": extra}


def remove_extra(store, rid: int, name: str) -> dict[str, Any]:
    c = store.conn()
    row = c.execute("SELECT extra FROM relay WHERE id=?", (int(rid),)).fetchone()
    if not row:
        return {"ok": False, "detail": "找不到这条接龙"}
    key = _nkey(name)
    extra = [e for e in _load(row["extra"]) if _nkey(e.get("name", "")) != key]
    c.execute("UPDATE relay SET extra=?, updated_at=? WHERE id=?",
              (json.dumps(extra, ensure_ascii=False), _now_iso(), int(rid)))
    c.commit()
    return {"ok": True, "extra": extra}


def reminder_text(store, rid: int, at_most: int = 12) -> dict[str, Any]:
    """催办文案（D07）：一段能直接粘到微信里的纯文本。

    为什么不让模型写：点名催人是"事实 + 语气"的组合，事实不能错（漏掉一个
    人就等于没催），语气也不能太硬。模板固定，用户自己改两个字最稳。
    """
    d = detail(store, rid)
    if not d.get("ok"):
        return d
    missing = [x["name"] for x in (d.get("missing") or []) if x.get("name")]
    head = (d.get("title") or "接龙").strip()
    if missing:
        names = "、".join(missing[:at_most])
        more = f" 等 {len(missing)} 人" if len(missing) > at_most else ""
        body = (f"【{head}】还差 {len(missing)} 位：{names}{more}。\n"
                f"麻烦尽快补上，谢谢！")
    else:
        body = (f"【{head}】目前 {d.get('count', 0)} 人已报，名单齐了，谢谢大家！")
    if not d.get("trust"):
        body += "\n（提示：这份名单的成员对照不足，可能漏人，请在群里再核一眼。）"
    return {"ok": True, "text": body, "missing": missing[:at_most],
            "count": d.get("count", 0), "members": d.get("members", 0)}


def board(store, status: str = "open", limit: int = 40) -> dict[str, Any]:
    """接龙看板（D08）：按"还差谁"排，而不是按时间排。"""
    rows = listing(store, status=status, limit=limit)
    items = []
    for r in rows.get("rows") or []:
        d = detail(store, int(r["id"]))
        if not d.get("ok"):
            continue
        items.append({
            "id": d["id"], "title": d["title"], "chat_name": d["chat_name"],
            "status": d["status"], "last_at": d["last_at"],
            "count": d["count"], "members": d["members"],
            "missing": [x["name"] for x in (d.get("missing") or [])][:8],
            "missing_count": d["missing_count"], "trust": d["trust"],
        })
    items.sort(key=lambda x: (-x["missing_count"], -x["last_at"]))
    return {"rows": items, "total": len(items),
            "counts": rows.get("counts") or {}}
