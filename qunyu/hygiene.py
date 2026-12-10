"""巡检：把"静默坏掉"的东西翻出来。

这个软件最危险的故障不是崩溃，而是**悄悄少了一段**：微信滚掉了三天消息、
一条待办指向已被撤回的原话、附件路径指向已被清理的缓存。界面一切正常，
直到换届交接时才发现"那学期的通知怎么没有"。

所以这里全是只读检查，输出"哪一条、为什么、能做什么"，修复动作单独走
`fix()`，而且每个动作都可逆或只动标记：

- `gaps`      采集缺口：每个群最后一条消息距今多久、哪些群今天一条都没进
- `audit`     数据一致性：无源待办 / 指向撤回消息的待办 / 重复日程 / 过期未清
- `missing`   附件路径失效
- `cold`      半年没打开过的文件（给归档建议，不删）
- `size`      库体积构成与可回收空间
- `day_report` 今日页那一行"最后一条 09:12 / 缺口 3 小时 / 解析失败 2 条"
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

DAY = 86400


def gaps(store, now: int | None = None) -> dict[str, Any]:
    """采集缺口。按群看"最后一条消息"和"今天进了几条"。"""
    now = int(now or time.time())
    t0 = int(time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)))
    rows = store.conn().execute(
        "SELECT c.id, c.chat_key, c.name, c.last_sync_at,"
        "       MAX(m.sent_at) AS last_at,"
        "       SUM(CASE WHEN m.sent_at>=? THEN 1 ELSE 0 END) AS today_n,"
        "       COUNT(m.id) AS total"
        "  FROM chat c LEFT JOIN message m ON m.chat_id=c.id"
        " GROUP BY c.id ORDER BY last_at DESC", (t0,)).fetchall()
    chats = []
    for r in rows:
        last = int(r["last_at"] or 0)
        gap_h = round((now - last) / 3600, 1) if last else None
        chats.append({
            "chat_key": r["chat_key"], "name": r["name"] or "未命名",
            "last_at": last, "gap_hours": gap_h, "today": int(r["today_n"] or 0),
            "total": int(r["total"] or 0),
            # 只在"今天该有消息却没有"时告警：凌晨 3 点说"8 小时没进消息"是噪音
            "warn": bool(last and gap_h is not None and gap_h >= 6
                         and int(r["today_n"] or 0) == 0 and 8 <= time.localtime(now).tm_hour <= 23),
        })
    errs = store.conn().execute(
        "SELECT source, started_at, ended_at, error, inserted FROM ingest_log"
        " WHERE error IS NOT NULL AND error<>'' ORDER BY id DESC LIMIT 8").fetchall()
    last = store.conn().execute(
        "SELECT * FROM ingest_log ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "chats": chats,
        "warn": [c for c in chats if c["warn"]],
        "errors": [dict(r) for r in errs],
        "last_ingest": dict(last) if last else None,
        "now": now,
    }


def day_report(store, now: int | None = None) -> dict[str, Any]:
    """今日页顶部那一行。只给结论，不列明细。"""
    g = gaps(store, now)
    last_at = 0
    for c in g["chats"]:
        last_at = max(last_at, c["last_at"] or 0)
    return {
        "last_at": last_at,
        "gap_hours": round((int(now or time.time()) - last_at) / 3600, 1) if last_at else None,
        "chats_warn": len(g["warn"]),
        "errors": len(g["errors"]),
        "ok": not g["warn"] and not g["errors"],
    }


def audit(store, limit: int = 60) -> dict[str, Any]:
    """一致性检查。每一条都带"怎么修"。"""
    c = store.conn()
    nosrc = c.execute(
        "SELECT t.id, t.text, t.due_at, c.name AS chat_name FROM todo t"
        "  JOIN chat c ON c.id=t.chat_id"
        " WHERE t.message_id IS NULL AND t.manual=0 AND t.status='open'"
        " ORDER BY t.id DESC LIMIT ?", (limit,)).fetchall()
    revoked = c.execute(
        "SELECT t.id, t.text, m.status FROM todo t JOIN message m ON m.id=t.message_id"
        " WHERE m.status='revoked' AND t.status='open' LIMIT ?", (limit,)).fetchall()
    past_events = c.execute(
        "SELECT e.id, e.title, e.start_at FROM event e"
        " WHERE e.start_at < ? AND e.start_at > 0 AND e.kind='deadline'"
        "   AND e.manual=0 ORDER BY e.start_at DESC LIMIT ?",
        (int(time.time()) - 30 * DAY, limit)).fetchall()
    dup_events = c.execute(
        "SELECT title, start_at, COUNT(*) n FROM event GROUP BY title, start_at"
        " HAVING n>1 LIMIT ?", (limit,)).fetchall()
    no_chat = c.execute(
        "SELECT a.id, a.filename FROM attachment a"
        "  LEFT JOIN message m ON m.id=a.message_id WHERE m.id IS NULL LIMIT ?",
        (limit,)).fetchall()
    return {
        "no_source_todos": [dict(r) for r in nosrc],
        "revoked_todos": [dict(r) for r in revoked],
        "stale_deadlines": [dict(r) for r in past_events],
        "dup_events": [dict(r) for r in dup_events],
        "orphan_files": [dict(r) for r in no_chat],
        "total": len(nosrc) + len(revoked) + len(past_events) + len(dup_events) + len(no_chat),
    }


def fix(store, action: str) -> dict[str, Any]:
    """修一条。只动标记，不删数据——除了"清掉重复日程"会删自动抽的那条。"""
    c = store.conn()
    if action == "nosrc_todo":
        cur = c.execute("UPDATE todo SET status='dropped' WHERE message_id IS NULL"
                        " AND manual=0 AND status='open'")
    elif action == "revoked_todo":
        cur = c.execute("UPDATE todo SET status='dropped' WHERE status='open' AND message_id IN"
                        " (SELECT id FROM message WHERE status='revoked')")
    elif action == "stale_deadline":
        cur = c.execute("UPDATE event SET kind='other' WHERE kind='deadline'"
                        " AND start_at < ? AND manual=0", (int(time.time()) - 30 * DAY,))
    elif action == "orphan_file":
        cur = c.execute("UPDATE attachment SET is_expired=1 WHERE message_id NOT IN"
                        " (SELECT id FROM message)")
    else:
        return {"ok": False, "detail": "不认识的动作"}
    c.commit()
    return {"ok": True, "changed": cur.rowcount}


def missing(store, limit: int = 400) -> dict[str, Any]:
    """附件路径失效检查。只 stat，不动文件。"""
    rows = store.conn().execute(
        "SELECT id, filename, local_path, size FROM attachment"
        " WHERE is_expired=0 AND local_path<>'' ORDER BY id DESC LIMIT ?",
        (max(1, min(2000, limit)),)).fetchall()
    gone = []
    for r in rows:
        p = Path(r["local_path"])
        if not p.exists():
            gone.append({"id": r["id"], "filename": r["filename"],
                         "local_path": r["local_path"], "size": r["size"]})
    return {"checked": len(rows), "missing": gone, "count": len(gone)}


def cold(store, days: int = 180) -> dict[str, Any]:
    """半年没打开过的文件。`last_open_at` 为 0 表示从记录以来没打开过。"""
    cutoff = int(time.time()) - max(7, days) * DAY
    rows = store.conn().execute(
        "SELECT a.id, a.filename, a.size, a.last_open_at, m.sent_at, c.name AS chat_name"
        "  FROM attachment a JOIN message m ON m.id=a.message_id"
        "  JOIN chat c ON c.id=m.chat_id"
        " WHERE a.is_expired=0 AND COALESCE(a.last_open_at,0) < ?"
        " ORDER BY COALESCE(a.last_open_at,0) ASC, m.sent_at ASC LIMIT 120",
        (cutoff,)).fetchall()
    total = sum(int(r["size"] or 0) for r in rows)
    return {"days": days, "rows": [dict(r) for r in rows],
            "count": len(rows), "bytes": total}


def size(store, cfg=None) -> dict[str, Any]:
    """库体积构成。给"库越来越大"一个可解释的分解。"""
    c = store.conn()
    one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
    db = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(store.db_path) + suffix)
        if p.exists():
            db += p.stat().st_size
    data_dir = Path(store.db_path).parent
    attach_bytes = 0
    files = 0
    root = data_dir / "资料库"
    if root.is_dir():
        for p in root.rglob("*"):
            try:
                if p.is_file():
                    files += 1
                    attach_bytes += p.stat().st_size
            except OSError:
                pass
    return {
        "db_bytes": db,
        "messages": one("SELECT COUNT(*) FROM message"),
        "attachments": one("SELECT COUNT(*) FROM attachment"),
        "file_bytes": attach_bytes,
        "file_count": files,
        "oldest": one("SELECT MIN(sent_at) FROM message WHERE sent_at>0") or 0,
        "by_year": [dict(r) for r in c.execute(
            "SELECT strftime('%Y', sent_at, 'unixepoch', 'localtime') AS y,"
            " COUNT(*) AS n FROM message WHERE sent_at>0 GROUP BY y ORDER BY y")],
    }


def vacuum(store) -> dict[str, Any]:
    """压缩库。WAL 下要先 checkpoint 再 VACUUM，否则磁盘不会变小。"""
    before = Path(str(store.db_path)).stat().st_size if Path(store.db_path).exists() else 0
    c = store.conn()
    try:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.execute("VACUUM")
        c.execute("PRAGMA optimize")
    except Exception as exc:                                  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"[:160]}
    after = Path(str(store.db_path)).stat().st_size if Path(store.db_path).exists() else 0
    return {"ok": True, "before": before, "after": after, "freed": max(0, before - after)}


def rename_suggest(filename: str, chat_name: str = "", sent_at: int = 0,
                   keep_ext: bool = True) -> str:
    """智能命名：`关于做好2024-2025学年…` → `2024-11-05_班群_关于做好…_v1.pdf`。

    只给建议，不自动改——文件名是用户在自己的资源管理器里认文件的凭据，
    擅自改会让人找不到。设置页里可以一键应用。
    """
    import re
    name = (filename or "").strip()
    if not name:
        return ""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    date = time.strftime("%Y-%m-%d", time.localtime(sent_at or time.time()))
    host = re.sub(r"[\s@]+", "", chat_name or "")[:12] or "群文件"
    stem = re.sub(r"[\\/:*?\"<>|]", "_", stem).strip()
    # 微信截断的名字常以"…"或"..."结尾，去掉再补主题
    stem = re.sub(r"(…|\.{3,})$", "", stem).strip()
    if len(stem) > 40:
        stem = stem[:40]
    out = f"{date}_{host}_{stem}"
    if keep_ext and ext:
        out += "." + ext[:8]
    return out


def version_family(store) -> list[dict[str, Any]]:
    """同名不同哈希的文件归族，按时间排。给 E05 用。"""
    from . import dedup                                        # noqa: PLC0415
    hints = dedup.version_hints(store)
    families = []
    for h in hints:
        items = h.get("rows") or h.get("items") or []
        if len(items) < 2:
            continue
        items = sorted(items, key=lambda r: r.get("sent_at") or 0)
        families.append({"key": h.get("key") or "", "count": len(items),
                         "rows": items})
    return families
