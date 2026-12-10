"""群成员通讯录：把散落在消息里的「人」聚成一个实体。

**为什么这件事值得单独做。**
消息表里每条消息都挂着 participant_id，看起来"人"已经有了。但那只覆盖
说过话的人，而且名字只有一个字段——同一个人叫「张三」「3班-张三」
「🌸小张」，谁最后说话谁的名字留下，历史直接覆盖。于是：

- `todo.owner` 只能存自由文本「班长」，对不上具体是谁；
- 想知道「这个群里一共多少人、还有几个没交材料」根本算不出来；
- 搜「张三」搜不到，因为他现在的显示名是「🌸小张」。

通讯录要解决的就是这三件事：**认得出人、数得清人、找得到人。**

**三条设计原则。**

1. **一个 wxid 就是一个"人"**，不管他在几个群、改过几次名。
   名字是人的属性里最容易变的一项，所以名字存成"当前名 + 别名数组"，
   变一次追加一次，不覆盖。

2. **群昵称挂在「人 × 群」上，不挂在人身上。**
   同一个人在班级群叫「20计科3班-张三」、在社团群叫「张三」、
   在宿舍群叫「三哥」——这不是三个名字，是三个场合的身份。

3. **名册只增不删，除非确认成员真的退群。**
   微信的 ext_buffer 是内部格式，万一哪天改版解析少了几个人，
   一律删除会把通讯录打残。所以先更新、再判断要不要清理，
   而且清理有下限保护（见 `_prune`）。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

# 微信里的"假人"：系统消息、未知来源、自己
_PSEUDO = {"system", "unknown", "me"}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lower()


# ---------------------------------------------------------------- 写入

def _meaningful(s: str) -> bool:
    """名字里得有字，纯 emoji / 纯符号的不算。"""
    return any(ch.isalnum() for ch in (s or ""))


def _pick_name(slot: dict[str, Any]) -> str:
    """一个人该显示成什么：备注 > 群昵称 > 微信昵称 > 微信号。

    **备注优先**：那是你自己起的名字，认人最准。
    **群昵称排第二**（不是微信昵称）：班委看通讯录时，认的是群里那个
    「20计科3班-张三」，不是他改的「🌸小张」。实测有人的微信昵称是
    「红博堂红木（叶花）」，群昵称却是「宿管亚姨」——后者才有信息量。

    同一个人在多个群有多个群昵称时，取「有字且最长」的那个（长的通常带
    班级/身份前缀），再按字典序兜底。**必须是确定性规则**：早期按群逐个
    写 display_name，每轮来回翻，一次同步能报出 1600 多次"改名"。
    """
    if slot["remark"]:
        return slot["remark"]
    cands = [n for n in slot["nicks"] if _meaningful(n)]
    if cands:
        return sorted(cands, key=lambda s: (-len(s), s))[0]
    if slot["nick"]:
        return slot["nick"]
    if slot["nicks"]:
        return sorted(slot["nicks"])[0]
    return ""


def upsert_roster(store, rows: list[dict[str, Any]], log=None) -> dict[str, int]:
    """把采集器给的群名册写进库。

    **必须先汇总再写**。同一个人在不同群有不同群昵称，如果按群逐个写
    display_name，写第二个群时就把第一个群的名字盖了，下一轮又盖回来——
    实测每轮会报出 1600 多次"改名"，别名表里堆的全是噪声。

    所以分两步：先按 wxid 汇总出「人级名字」（备注 > 昵称 > 群昵称里排第一的），
    再一次性写库。群昵称只进 chat_member，不进人级名字。

    返回 {chats, members, added, renamed, pruned}。
    """
    c = store.conn()
    aid = store.ensure_account()
    now = _now_iso()
    total = 0

    # ---- 第一步：按人汇总
    agg: dict[str, dict[str, Any]] = {}
    chats: list[tuple[str, str, str, list[dict[str, Any]]]] = []
    for row in rows:
        chat_key = (row.get("chat_key") or "").strip()
        members = [m for m in (row.get("members") or [])
                   if (m.get("wxid") or "").strip() not in _PSEUDO
                   and (m.get("wxid") or "").strip()]
        if not chat_key or not members:
            continue
        chats.append((chat_key, row.get("chat_name") or chat_key,
                      row.get("owner_key") or "", members))
        for m in members:
            wxid = m["wxid"].strip()
            slot = agg.setdefault(wxid, {"nicks": [], "remark": "", "nick": ""})
            gnick = (m.get("group_nick") or "").strip()
            if gnick and gnick not in slot["nicks"]:
                slot["nicks"].append(gnick)
            # 备注/昵称是联系人级属性，任何群读到的都一样，取非空的
            slot["remark"] = slot["remark"] or (m.get("remark") or "").strip()
            slot["nick"] = slot["nick"] or (m.get("nick") or "").strip()

    # ---- 第二步：写人
    added = renamed = 0
    pid_of: dict[str, int] = {}
    for wxid, slot in agg.items():
        display = _pick_name(slot) or wxid
        cur = c.execute(
            "SELECT id, display_name, alias_json FROM participant"
            " WHERE account_id=? AND wxid_hash=?", (aid, wxid)).fetchone()
        if cur:
            pid = int(cur["id"])
            alias = _load_alias(cur["alias_json"])
            if display != (cur["display_name"] or ""):
                # 只在人级名字真的变了时才算改名
                alias = _push_alias(alias, cur["display_name"] or "")
                renamed += 1
            for nm in [slot["remark"], slot["nick"]] + slot["nicks"]:
                alias = _push_alias(alias, nm)
            c.execute(
                "UPDATE participant SET display_name=?, remark=?, nick_name=?, alias_json=?"
                " WHERE id=?",
                (display, slot["remark"], slot["nick"],
                 json.dumps(alias[-16:], ensure_ascii=False), pid),
            )
        else:
            alias: list[str] = []
            for nm in [slot["remark"], slot["nick"]] + slot["nicks"]:
                alias = _push_alias(alias, nm)
            cur = c.execute(
                "INSERT INTO participant(account_id, wxid_hash, display_name, remark,"
                " nick_name, alias_json, first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?)",
                (aid, wxid, display, slot["remark"], slot["nick"],
                 json.dumps(alias[-16:], ensure_ascii=False), 0, 0),
            )
            pid = int(cur.lastrowid)
            added += 1
        pid_of[wxid] = pid

    # ---- 第三步：写"人×群"，顺便清理已退群
    pruned = 0
    for chat_key, chat_name, owner, members in chats:
        chat_id = store.ensure_chat(chat_key, chat_name)
        seen: set[int] = set()
        for m in members:
            wxid = m["wxid"].strip()
            pid = pid_of.get(wxid)
            if not pid:
                continue
            seen.add(pid)
            c.execute(
                "INSERT INTO chat_member(chat_id, participant_id, group_nick, is_owner,"
                " last_seen, updated_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(chat_id, participant_id) DO UPDATE SET"
                " group_nick=excluded.group_nick, is_owner=excluded.is_owner,"
                " updated_at=excluded.updated_at",
                (chat_id, pid, (m.get("group_nick") or "").strip(),
                 1 if m.get("is_owner") else 0, 0, now),
            )
            total += 1
        pruned += _prune(c, chat_id, seen)
        if owner:
            c.execute("UPDATE chat SET owner_key=?, member_count=? WHERE id=?",
                      (owner, len(seen), chat_id))
        else:
            c.execute("UPDATE chat SET member_count=? WHERE id=?", (len(seen), chat_id))

    c.commit()
    out = {"chats": len(chats), "members": total, "added": added,
           "renamed": renamed, "pruned": pruned}
    if log and (added or renamed or pruned):
        log(f"通讯录：{out['chats']} 个群 / {total} 条成员关系，新认识 {added} 人，"
            f"改名 {renamed} 人，退群 {pruned} 人")
    return out


def _prune(c, chat_id: int, seen: set[int]) -> int:
    """清理已退群的人。

    只在"名册看起来没被截断"时才删：本次解析出的人数不能腰斩。
    ext_buffer 是微信内部格式，万一哪天改版只解出一小部分成员，
    按差集无脑删会把通讯录一夜清空——宁可多留几个"曾在群里"的人。

    阈值定在一半而不是八折：正常退群是零星几个（三个人走一个 = 67%），
    而解析退化通常是断崖式（五百人只剩几十）。八折会把正常退群也拦下来，
    留下永远退不掉的人；一半能分开这两种情况。
    """
    if not seen:
        return 0
    have = {int(r[0]) for r in c.execute(
        "SELECT participant_id FROM chat_member WHERE chat_id=?", (chat_id,))}
    stale = have - seen
    if not stale:
        return 0
    if len(seen) < len(have) * 0.5:
        return 0
    c.executemany("DELETE FROM chat_member WHERE chat_id=? AND participant_id=?",
                  [(chat_id, pid) for pid in stale])
    return len(stale)


def _load_alias(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw or "[]")
        return [str(x) for x in data if str(x).strip()]
    except (json.JSONDecodeError, TypeError):
        return []


def _push_alias(alias: list[str], name: str) -> list[str]:
    name = (name or "").strip()
    if name and name not in alias:
        alias.append(name)
    return alias


# ---------------------------------------------------------------- 查询

def listing(store, q: str = "", chat_id: int | None = None, role: str = "",
            sort: str = "recent", limit: int = 200, offset: int = 0) -> dict[str, Any]:
    """成员列表。q 同时匹配显示名、备注、昵称、别名、拼音、群昵称。"""
    c = store.conn()
    # 系统消息、未知来源不是"人"，混进来会让通讯录第一屏就是 2776 条的系统提示
    where = ["COALESCE(p.merged_into, 0) = 0",
             "p.wxid_hash NOT IN ('system', 'unknown', 'me')"]
    args: list[Any] = []

    if q:
        like = f"%{q}%"
        # 拼音只做前缀匹配：全拼太长，中间截一段匹配命中率反而低
        where.append(
            "(p.display_name LIKE ? OR p.remark LIKE ? OR p.nick_name LIKE ?"
            " OR p.alias_json LIKE ? OR p.wxid_hash LIKE ?"
            " OR (p.pinyin <> '' AND p.pinyin LIKE ?)"
            " OR EXISTS(SELECT 1 FROM chat_member cm WHERE cm.participant_id=p.id"
            "           AND cm.group_nick LIKE ?))"
        )
        args += [like] * 6 + [like]

    if role:
        where.append("p.role = ?")
        args.append(role)

    if chat_id:
        where.append("EXISTS(SELECT 1 FROM chat_member cm WHERE cm.participant_id=p.id AND cm.chat_id=?)")
        args.append(chat_id)

    w = " AND ".join(where)
    order = {
        "recent": "last_at DESC, msgs DESC",
        "msgs": "msgs DESC, last_at DESC",
        "name": "p.display_name COLLATE NOCASE ASC",
    }.get(sort, "last_at DESC, msgs DESC")

    rows = c.execute(
        "SELECT p.id, p.display_name, p.remark, p.nick_name, p.role, p.alias_json,"
        " p.pinyin, p.wxid_hash, p.first_seen, p.last_seen,"
        " (SELECT COUNT(*) FROM message m WHERE m.participant_id=p.id) AS msgs,"
        " (SELECT MAX(m.sent_at) FROM message m WHERE m.participant_id=p.id) AS last_at,"
        " (SELECT COUNT(*) FROM chat_member cm WHERE cm.participant_id=p.id) AS chats,"
        # 活跃群：成员列表拿它填中段空白。分隔符用 char(31)，群名里不会出现。
        " (SELECT group_concat(n, char(31)) FROM ("
        "    SELECT ch.name AS n FROM chat_member cm JOIN chat ch ON ch.id=cm.chat_id"
        "     WHERE cm.participant_id=p.id AND COALESCE(ch.name,'')<>''"
        "     ORDER BY cm.last_seen DESC, ch.id DESC LIMIT 2)) AS top_chats"
        f" FROM participant p WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?",
        args + [limit, offset],
    ).fetchall()

    total = c.execute(f"SELECT COUNT(*) FROM participant p WHERE {w}", args).fetchone()[0]

    out = []
    for r in rows:
        alias = _load_alias(r["alias_json"])
        # 列表里只展示和主名不同的别名，避免「张三 / 张三」这种重复
        others = [a for a in alias if a and a != r["display_name"]][:3]
        out.append({
            "id": r["id"],
            "name": r["display_name"] or r["wxid_hash"],
            "remark": r["remark"] or "",
            "nick": r["nick_name"] or "",
            "role": r["role"] or "",
            "alias": others,
            "msgs": r["msgs"] or 0,
            "chats": r["chats"] or 0,
            "last_at": r["last_at"] or 0,
            "top_chats": [x for x in (r["top_chats"] or "").split("\x1f") if x],
            "wxid": r["wxid_hash"],
        })
    return {"rows": out, "total": total}


def detail(store, pid: int) -> dict[str, Any] | None:
    """一个人的完整档案：别名历史、各群身份、发言统计。"""
    c = store.conn()
    p = c.execute(
        "SELECT id, display_name, remark, nick_name, role, alias_json, pinyin,"
        " wxid_hash, first_seen, last_seen FROM participant WHERE id=?", (pid,)
    ).fetchone()
    if not p:
        return None

    groups = []
    for r in c.execute(
        "SELECT cm.group_nick, cm.is_owner, cm.last_seen, ch.id AS chat_id,"
        " ch.name AS chat_name,"
        " (SELECT COUNT(*) FROM message m WHERE m.chat_id=ch.id AND m.participant_id=?) AS msgs"
        " FROM chat_member cm JOIN chat ch ON ch.id=cm.chat_id"
        " WHERE cm.participant_id=? ORDER BY msgs DESC, ch.name",
        (pid, pid),
    ):
        groups.append({
            "chat_id": r["chat_id"],
            "chat_name": r["chat_name"] or "",
            "group_nick": r["group_nick"] or "",
            "is_owner": bool(r["is_owner"]),
            "msgs": r["msgs"] or 0,
            "last_seen": r["last_seen"] or 0,
        })

    # 只在消息里出现过、名册里没有的群（比如早已退群）也要显示出来
    known = {g["chat_id"] for g in groups}
    for r in c.execute(
        "SELECT m.chat_id, ch.name AS chat_name, COUNT(*) AS msgs, MAX(m.sent_at) AS last_at"
        " FROM message m JOIN chat ch ON ch.id=m.chat_id WHERE m.participant_id=?"
        " GROUP BY m.chat_id", (pid,)
    ):
        if r["chat_id"] in known:
            continue
        groups.append({
            "chat_id": r["chat_id"], "chat_name": r["chat_name"] or "",
            "group_nick": "", "is_owner": False, "msgs": r["msgs"] or 0,
            "last_seen": r["last_at"] or 0, "left": True,
        })

    stat = c.execute(
        "SELECT COUNT(*) n, MAX(sent_at) last_at, MIN(sent_at) first_at"
        " FROM message WHERE participant_id=?", (pid,)
    ).fetchone()

    return {
        "id": p["id"],
        "name": p["display_name"] or p["wxid_hash"],
        "remark": p["remark"] or "",
        "nick": p["nick_name"] or "",
        "role": p["role"] or "",
        "wxid": p["wxid_hash"],
        "pinyin": p["pinyin"] or "",
        "alias": _load_alias(p["alias_json"]),
        "groups": groups,
        "msgs": stat["n"] or 0,
        "first_at": stat["first_at"] or p["first_seen"] or 0,
        "last_at": stat["last_at"] or p["last_seen"] or 0,
    }


def set_role(store, pid: int, role: str) -> bool:
    c = store.conn()
    cur = c.execute("UPDATE participant SET role=? WHERE id=?", ((role or "").strip(), pid))
    c.commit()
    return cur.rowcount > 0


def roles(store) -> list[dict[str, Any]]:
    """已经用过的角色 + 人数，给筛选栏用。"""
    c = store.conn()
    return [
        {"role": r["role"], "n": r["n"]}
        for r in c.execute(
            "SELECT role, COUNT(*) n FROM participant"
            " WHERE role<>'' AND COALESCE(merged_into,0)=0 GROUP BY role ORDER BY n DESC")
    ]


def merge(store, keep: int, drop: int) -> dict[str, Any]:
    """把两个 wxid 并成一个人。

    只在确认"这俩是同一人"时用（比如换了微信号）。被并的那行不删，
    记 merged_into 指过去——历史消息还挂着它，删了那些消息就变"未知"。
    """
    c = store.conn()
    if keep == drop:
        return {"ok": False, "detail": "不能并到自己"}
    a = c.execute("SELECT id, alias_json, display_name FROM participant WHERE id=?", (keep,)).fetchone()
    b = c.execute("SELECT id, alias_json, display_name FROM participant WHERE id=?", (drop,)).fetchone()
    if not a or not b:
        return {"ok": False, "detail": "找不到这个人"}

    alias = _load_alias(a["alias_json"])
    for name in [b["display_name"]] + _load_alias(b["alias_json"]):
        alias = _push_alias(alias, name or "")
    c.execute("UPDATE participant SET alias_json=? WHERE id=?",
              (json.dumps(alias[-16:], ensure_ascii=False), keep))
    # 群关系搬过去；同一个群两边都在就留群昵称更全的那条
    c.execute(
        "INSERT INTO chat_member(chat_id, participant_id, group_nick, is_owner, last_seen, updated_at)"
        " SELECT chat_id, ?, group_nick, is_owner, last_seen, updated_at FROM chat_member"
        " WHERE participant_id=?"
        " ON CONFLICT(chat_id, participant_id) DO UPDATE SET"
        " group_nick=CASE WHEN excluded.group_nick<>'' THEN excluded.group_nick ELSE group_nick END,"
        " is_owner=MAX(is_owner, excluded.is_owner)",
        (keep, drop))
    c.execute("DELETE FROM chat_member WHERE participant_id=?", (drop,))
    c.execute("UPDATE message SET participant_id=? WHERE participant_id=?", (keep, drop))
    c.execute("UPDATE participant SET merged_into=? WHERE id=?", (keep, drop))
    c.commit()
    return {"ok": True, "keep": keep, "drop": drop, "alias": alias[-16:]}


def stats(store) -> dict[str, Any]:
    c = store.conn()
    one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
    skip = "COALESCE(p.merged_into,0)=0 AND p.wxid_hash NOT IN ('system','unknown','me')"
    total = one(f"SELECT COUNT(*) FROM participant p WHERE {skip}")
    silent = one(
        f"SELECT COUNT(*) FROM participant p WHERE {skip}"
        " AND NOT EXISTS(SELECT 1 FROM message m WHERE m.participant_id=p.id)")
    return {
        "people": total,
        "silent": silent,
        "spoke": total - silent,
        "links": one("SELECT COUNT(*) FROM chat_member"),
        "chats": one("SELECT COUNT(DISTINCT chat_id) FROM chat_member"),
        "named": one(f"SELECT COUNT(*) FROM participant p WHERE {skip}"
                     " AND display_name<>''"),
    }
