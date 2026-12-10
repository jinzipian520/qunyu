"""全局搜索：一个框，消息/文件/成员/待办一起找。

现在想找一样东西要判断"它属于哪个页面"——是聊天里的一句话、资料库里
的一个附件、通讯录里的一个人，还是一件待办。判断错了就得再搜一次。
这里不判断，四路一起搜，每一路只给前几条，剩下的是计数。
"""

from __future__ import annotations

import re
from typing import Any

MAX_EACH = 5


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(store, q: str, limit_each: int = MAX_EACH) -> dict[str, Any]:
    q = (q or "").strip()
    out: dict[str, Any] = {"q": q, "groups": []}
    if len(q) < 1:
        return out
    n = max(1, min(limit_each, 10))
    c = store.conn()
    like = _like(q)

    # ---- 消息（走 FTS，跟消息页同一套口径）
    try:
        rows, total = store.search(q, limit=n)
    except Exception:                                  # noqa: BLE001
        rows, total = [], 0
    out["groups"].append({
        "kind": "message", "label": "消息", "view": "messages", "total": int(total),
        "items": [{
            "id": r["id"], "title": (r.get("text") or "").strip().replace("\n", " ")[:70],
            "sub": f"{r.get('chat_name') or ''} · {r.get('sender_name') or ''}",
            "at": r.get("sent_at") or 0,
        } for r in rows],
    })

    # ---- 资料库（按文件名）
    rows = c.execute(
        "SELECT a.id, a.filename, a.size, m.sent_at, ch.name AS chat_name"
        "  FROM attachment a JOIN message m ON m.id=a.message_id"
        "  JOIN chat ch ON ch.id=m.chat_id"
        " WHERE a.filename LIKE ? ESCAPE '\\'"
        " ORDER BY m.sent_at DESC LIMIT ?", (like, n)).fetchall()
    total = c.execute(
        "SELECT COUNT(*) FROM attachment WHERE filename LIKE ? ESCAPE '\\'",
        (like,)).fetchone()[0]
    out["groups"].append({
        "kind": "file", "label": "资料库", "view": "files", "total": int(total),
        "items": [{
            "id": r["id"], "title": r["filename"], "sub": r["chat_name"],
            "at": r["sent_at"] or 0,
        } for r in rows],
    })

    # ---- 成员（姓名/备注/昵称/拼音）
    from . import people as ppl
    try:
        got = ppl.listing(store, q=q, limit=n)
        prows, ptotal = got["rows"], got.get("total", len(got["rows"]))
    except Exception:                                  # noqa: BLE001
        prows, ptotal = [], 0
    out["groups"].append({
        "kind": "people", "label": "成员", "view": "people", "total": int(ptotal),
        "items": [{"id": r["id"], "title": r["name"],
                   "sub": " · ".join(x for x in (r.get("remark"), r.get("nick")) if x)
                          or f"{r.get('msgs', 0)} 条发言",
                   "at": r.get("last_at") or 0} for r in prows],
    })

    # ---- 待办
    rows = c.execute(
        "SELECT t.id, t.text, t.due_at, t.status, ch.name AS chat_name"
        "  FROM todo t LEFT JOIN chat ch ON ch.id=t.chat_id"
        " WHERE t.text LIKE ? ESCAPE '\\'"
        " ORDER BY (t.status='open') DESC, t.due_at IS NULL, t.due_at LIMIT ?",
        (like, n)).fetchall()
    total = c.execute("SELECT COUNT(*) FROM todo WHERE text LIKE ? ESCAPE '\\'",
                      (like,)).fetchone()[0]
    out["groups"].append({
        "kind": "todo", "label": "待办", "view": "todos", "total": int(total),
        "items": [{
            "id": r["id"],
            "title": (r["text"] or "")[:70],
            "sub": (r["chat_name"] or "") + ("（已办）" if r["status"] != "open" else ""),
            "at": r["due_at"] or 0,
        } for r in rows],
    })

    out["total"] = sum(g["total"] for g in out["groups"])
    out["groups"] = [g for g in out["groups"] if g["items"]]
    return out


def highlight(s: str, q: str) -> str:
    """给命中词加个包裹标记。转义在前、切片在后，避免 `&` 命中 `&amp;` 内部。"""
    if not q:
        return s
    return re.sub(re.escape(q), lambda m: "\x02" + m.group(0) + "\x03", s, flags=re.I)
