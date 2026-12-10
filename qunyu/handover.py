"""换届交接包：把一个班的"群里的东西"整理成一份能直接交给下一任的文件夹。

**为什么这件事不能用"导出全部数据"糊过去。** 交接真正的难点不是数据多，
而是**下一任不知道从哪看起**：88 个群、7 万条消息、一千多个文件，
打开就是绝望。所以这里做的不是备份，是**交接**——按"接手第一周要用到的东西"
组织：谁是谁（成员表）、还有什么没做完（待办）、什么时候有什么事（日程）、
材料在哪（文件清单）、哪些报名还没收尾（接龙）。

**三条边界：**

1. **只导出，不改任何原数据。** 全程读库 + 复制文件，不动消息、不动资料库。
2. **文件复制有上限。** 一个班的材料能有几个 G，全拷既慢又没人看。
   默认最多 60 个 / 60 MB，超出的只进清单不复制，并注明原因。
3. **README 里写清楚这是隐私数据。** 交接包里有全班的姓名和聊天记录摘要，
   发之前得知道自己在发什么。
"""

from __future__ import annotations

import csv
import io
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .fsops import safe_name

DAY = 86400
_TOPIC_ORDER = ("deadline", "exam", "class", "meeting", "activity", "other")


def _d(ts: int | None) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d") if ts else ""


def _dt(ts: int | None) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M") if ts else ""


def _mb(n: float) -> str:
    return f"{n / 1048576:.1f}"


def _csv(rows: list[list[Any]], header: list[str]) -> str:
    """UTF-8 BOM 的 CSV。不加 BOM，Excel 双击打开中文全是乱码。"""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    return "\ufeff" + buf.getvalue()


def _esc(s: Any) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _pick_chats(store, chat_keys: list[str] | None) -> list[dict[str, Any]]:
    c = store.conn()
    if chat_keys:
        marks = ",".join("?" * len(chat_keys))
        rows = c.execute(
            f"SELECT id, chat_key, name, member_count FROM chat WHERE chat_key IN ({marks})",
            list(chat_keys)).fetchall()
    else:
        # 没指定就取最有内容的那些群：消息数排前 15，且至少 30 条。
        # 88 个群里大半是"XX外卖群"这种，全塞进交接包只会淹没有用的部分。
        rows = c.execute(
            "SELECT c.id, c.chat_key, c.name, c.member_count"
            "  FROM chat c JOIN message m ON m.chat_id=c.id"
            " GROUP BY c.id HAVING COUNT(m.id)>=30"
            " ORDER BY COUNT(m.id) DESC LIMIT 15").fetchall()
        # 整个角色交接时，自己手工记的待办和日程也要交代——它们往往是
        # "还没落到群里"的事，恰恰最该交给下一任。单独导出某个群时不带，
        # 免得把"买牙膏"这种私人条目混进班务材料里。
        from .store import MANUAL_CHAT_KEY
        row = c.execute("SELECT id, chat_key, name, member_count FROM chat"
                        " WHERE chat_key=?", (MANUAL_CHAT_KEY,)).fetchone()
        if row:
            rows = list(rows) + [row]
    return [{"id": int(r["id"]), "chat_key": r["chat_key"],
             "name": r["name"] or r["chat_key"],
             "member_count": int(r["member_count"] or 0)} for r in rows]


def build(store, out_root: Path, chat_keys: list[str] | None = None,
          max_files: int = 60, max_mb: int = 60, now: int | None = None,
          zip_it: bool = True) -> dict[str, Any]:
    """生成一个交接包目录，返回清单。"""
    now = int(now or time.time())
    chats = _pick_chats(store, chat_keys)
    if not chats:
        return {"ok": False, "detail": "没有可导出的群（可能还没同步过消息）"}
    ids = [c["id"] for c in chats]
    marks = ",".join("?" * len(ids))
    c = store.conn()

    stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M")
    label = "全部群" if not chat_keys else (
        chats[0]["name"] if len(chats) == 1 else f"{len(chats)}个群")
    dirname = safe_name(f"交接包-{label}-{stamp}") or f"交接包-{stamp}"
    out = Path(out_root) / dirname
    out.mkdir(parents=True, exist_ok=True)

    # ---- 成员
    members = c.execute(
        "SELECT p.display_name, p.remark, p.role, cm.group_nick, ch.name AS chat_name,"
        "       (SELECT COUNT(*) FROM message m WHERE m.participant_id=p.id"
        "         AND m.chat_id=cm.chat_id) AS msgs,"
        "       (SELECT MAX(m.sent_at) FROM message m WHERE m.participant_id=p.id"
        "         AND m.chat_id=cm.chat_id) AS last_at"
        "  FROM chat_member cm JOIN participant p ON p.id=cm.participant_id"
        "  JOIN chat ch ON ch.id=cm.chat_id"
        f" WHERE cm.chat_id IN ({marks}) AND p.merged_into IS NULL"
        " ORDER BY cm.group_nick, p.display_name", ids).fetchall()
    m_rows = [[r["remark"] or r["display_name"] or "", r["display_name"] or "",
               r["role"] or "", r["group_nick"] or "", r["chat_name"] or "",
               int(r["msgs"] or 0), _d(r["last_at"])] for r in members]

    # ---- 待办
    todos = c.execute(
        "SELECT t.text, t.owner, t.due_at, t.status, ch.name AS chat_name"
        "  FROM todo t JOIN chat ch ON ch.id=t.chat_id"
        f" WHERE ch.id IN ({marks}) ORDER BY (t.due_at IS NULL), t.due_at", ids).fetchall()
    t_rows = [[r["text"], r["owner"] or "", _dt(r["due_at"]),
               "已完成" if r["status"] == "done" else "未完成",
               r["chat_name"] or ""] for r in todos]

    # ---- 日程（过去 60 天 + 未来全部）
    events = c.execute(
        "SELECT e.title, e.kind, e.start_at, e.all_day, e.place, ch.name AS chat_name"
        "  FROM event e JOIN chat ch ON ch.id=e.chat_id"
        f" WHERE ch.id IN ({marks}) AND e.start_at>? ORDER BY e.start_at",
        ids + [now - 60 * DAY]).fetchall()
    e_rows = [[_d(r["start_at"]),
               "" if r["all_day"] else datetime.fromtimestamp(int(r["start_at"])).strftime("%H:%M"),
               r["kind"] or "", r["title"], r["place"] or "", r["chat_name"] or ""]
              for r in events]

    # ---- 文件
    files = c.execute(
        "SELECT a.id, a.filename, a.size, a.md5, a.local_path, a.is_expired,"
        "       m.sent_at, ch.name AS chat_name, ft.topic"
        "  FROM attachment a JOIN message m ON m.id=a.message_id"
        "  JOIN chat ch ON ch.id=m.chat_id"
        "  LEFT JOIN file_topic ft ON ft.att_id=a.id"
        f" WHERE ch.id IN ({marks}) ORDER BY m.sent_at DESC LIMIT ?",
        ids + [max(1, int(max_files) * 4)]).fetchall()

    # ---- 接龙
    relays = c.execute(
        "SELECT r.title, r.status, r.last_at, r.entries, ch.name AS chat_name,"
        "       (SELECT COUNT(*) FROM chat_member cm WHERE cm.chat_id=ch.id) AS members"
        "  FROM relay r JOIN chat ch ON ch.id=r.chat_id"
        f" WHERE ch.id IN ({marks}) ORDER BY r.last_at DESC LIMIT 40", ids).fetchall()

    # ---- 写 CSV
    (out / "成员.csv").write_text(_csv(m_rows, [
        "姓名", "显示名", "角色", "群昵称", "所在群", "发言条数", "最近发言"]),
        encoding="utf-8")
    (out / "待办.csv").write_text(_csv(t_rows, [
        "内容", "负责人", "截止", "状态", "来源群"]), encoding="utf-8")
    (out / "日程.csv").write_text(_csv(e_rows, [
        "日期", "时间", "类型", "标题", "地点", "来源群"]), encoding="utf-8")
    (out / "接龙.csv").write_text(_csv([
        [r["title"], r["chat_name"] or "", _count(r["entries"]), int(r["members"] or 0),
         "已截止" if r["status"] == "closed" else "进行中", _dt(r["last_at"])]
        for r in relays], ["标题", "群", "已报人数", "群人数", "状态", "最近更新"]),
        encoding="utf-8")

    copied, skipped = _copy_files(files, out / "附件", max_mb, max_files)
    (out / "文件清单.csv").write_text(_csv(
        [[r["filename"] or "", _MB_LABEL.get(r["topic"] or "", r["topic"] or ""),
          _mb(int(r["size"] or 0)), _d(r["sent_at"]), r["chat_name"] or "",
          "已复制" if r["id"] in copied else
          ("已过期" if r["is_expired"] else ("不在资料库" if not r["local_path"] else "超出上限"))]
         for r in files], ["文件名", "分类", "大小MB", "时间", "来源群", "状态"]),
        encoding="utf-8")

    stats = {
        "chats": len(chats), "members": len(m_rows), "todos_open":
            sum(1 for r in t_rows if r[3] == "未完成"), "todos": len(t_rows),
        "events": len(e_rows), "relays": len(relays),
        "files": len(files), "copied": len(copied), "skipped": skipped,
        "mb": round(sum((r["size"] or 0) for r in files) / 1048576, 1),
    }
    (out / "README.html").write_text(
        _readme(chats, stats, m_rows, t_rows, e_rows, relays, now), encoding="utf-8")

    # 同时打一个 zip：交接大多靠微信发过去，几十个文件让人挨个点是不现实的。
    # 打包失败不影响目录本身（盘满、被杀软锁住都可能），所以只记一笔。
    zp = ""
    if zip_it:
        try:
            zp = shutil.make_archive(str(out), "zip", root_dir=str(out))
        except OSError:
            zp = ""

    return {"ok": True, "dir": str(out), "name": dirname, "zip": zp,
            "stats": stats,
            "files": sorted(p.name for p in out.iterdir())}


def _count(raw: str | None) -> int:
    import json
    try:
        return len(json.loads(raw or "[]"))
    except (json.JSONDecodeError, TypeError):
        return 0


_MB_LABEL = {
    "名单": "名单", "报名表": "报名表", "证明": "证明", "通知": "通知",
    "流程": "流程", "课程": "课程", "活动": "活动", "剧本": "剧本",
}


def _copy_files(rows, dest: Path, max_mb: int, max_files: int) -> tuple[set[int], int]:
    """复制材料文件。返回 (复制了的附件 id, 跳过的数量)。

    三条跳过理由，都要能在清单里看出来：文件已过期、记录里没有本地路径
    （还在微信缓存里）、总量超上限。悄悄少拷几个文件比报错更糟——
    交接完才发现少了一份名单，那才是真的坑。
    """
    dest.mkdir(parents=True, exist_ok=True)
    done: set[int] = set()
    total = 0
    budget = max(1, int(max_mb)) * 1048576
    skipped = 0
    for r in rows:
        if len(done) >= max_files:
            skipped += 1
            continue
        src = r["local_path"]
        if not src or r["is_expired"]:
            skipped += 1
            continue
        p = Path(src)
        try:
            size = p.stat().st_size
        except OSError:
            skipped += 1
            continue
        if total + size > budget:
            skipped += 1
            continue
        name = safe_name(p.name) or f"file-{r['id']}"
        target = dest / name
        if target.exists():                      # 同名的不同文件加序号，不覆盖
            target = dest / f"{p.stem}-{r['id']}{p.suffix}"
        try:
            shutil.copy2(p, target)
        except OSError:
            skipped += 1
            continue
        total += size
        done.add(int(r["id"]))
    return done, skipped


def _readme(chats, stats, m_rows, t_rows, e_rows, relays, now: int) -> str:
    """交接说明。写得像"前任给你留的纸条"，不像系统导出的报表。"""
    names = "、".join(str(c["name"]) for c in chats[:6])
    if len(chats) > 6:
        names += f" 等 {len(chats)} 个群"
    roles = [r for r in m_rows if r[2]]
    open_todos = [r for r in t_rows if r[3] == "未完成"]
    upcoming = [r for r in e_rows if r[0] >= _d(now)]

    def table(header: list[str], rows: list[list[Any]], limit: int = 30) -> str:
        head = "".join(f"<th>{_esc(h)}</th>" for h in header)
        body = "".join(
            "<tr>" + "".join(f"<td>{_esc(v)}</td>" for v in r) + "</tr>"
            for r in rows[:limit])
        more = (f"<p class='more'>另有 {len(rows) - limit} 行，见同名 CSV。</p>"
                if len(rows) > limit else "")
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{more}"

    roles_html = (table(["姓名", "角色", "群"], [[r[0], r[2], r[4]] for r in roles])
                  if roles else "<p class='empty'>还没有标记角色。在「成员」里给班委标上"
                                "角色，交接时下一任才知道该找谁。</p>")
    todos_html = (table(["内容", "负责人", "截止", "群"], [[r[0], r[1], r[2], r[4]]
                                                          for r in open_todos])
                  if open_todos else "<p class='empty'>没有未完成的待办。</p>")
    events_html = (table(["日期", "时间", "标题", "地点"], [[r[0], r[1], r[3], r[4]]
                                                            for r in upcoming])
                   if upcoming else "<p class='empty'>没有已知的未来日程。</p>")
    relay_html = (table(["标题", "群", "已报/群人数", "状态", "最近更新"],
                        [[r["title"], r["chat_name"], f"{_count(r['entries'])}/{int(r['members'] or 0)}",
                          "已截止" if r["status"] == "closed" else "进行中",
                          _dt(r["last_at"])] for r in relays])
                  if relays else "<p class='empty'>这个学期没有记录到接龙。</p>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>交接说明 · {_esc(names)}</title>
<style>
:root{{--ink:#1c1c1e;--ink2:#6b6b70;--line:#e6e6ea;--bg:#fbfbfd;--accent:#0a6cff}}
*{{box-sizing:border-box}}
body{{margin:0;padding:40px 24px 64px;background:var(--bg);color:var(--ink);
  font:15px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
main{{max-width:860px;margin:0 auto}}
h1{{font-size:26px;letter-spacing:-.02em;margin:0 0 6px}}
.sub{{color:var(--ink2);font-size:13px;margin-bottom:28px}}
h2{{font-size:17px;margin:34px 0 10px;letter-spacing:-.01em}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin:18px 0 4px}}
.card{{background:#fff;border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
.card b{{display:block;font-size:22px;letter-spacing:-.02em}}
.card span{{color:var(--ink2);font-size:12px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line);
  border-radius:12px;overflow:hidden;font-size:13px}}
th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{background:#f5f5f8;font-weight:600;color:var(--ink2);font-size:12px}}
tr:last-child td{{border-bottom:0}}
.empty{{color:var(--ink2);font-size:13px;background:#fff;border:1px dashed var(--line);
  border-radius:12px;padding:14px}}
.more{{color:var(--ink2);font-size:12px}}
.note{{background:#fff;border-left:3px solid var(--accent);border-radius:8px;
  padding:12px 14px;font-size:13px;color:var(--ink2);margin:14px 0}}
code{{background:#eeeef2;border-radius:5px;padding:1px 5px;font-size:12px}}
</style></head><body><main>
<h1>交接说明</h1>
<div class="sub">{_esc(names)} · 生成于 {_dt(now)}</div>

<div class="cards">
  <div class="card"><b>{stats['members']}</b><span>成员记录</span></div>
  <div class="card"><b>{stats['todos_open']}</b><span>未完成的事</span></div>
  <div class="card"><b>{stats['events']}</b><span>日程</span></div>
  <div class="card"><b>{stats['relays']}</b><span>接龙</span></div>
  <div class="card"><b>{stats['copied']}</b><span>已复制材料</span></div>
</div>

<div class="note">
建议的接手顺序：先看本页的「还没做完的事」，再翻「成员」认人，
最后按「文件清单」找材料。资料库里的原件仍在原电脑上，
这个文件夹是给下一任看的副本（共 {stats['mb']} MB 材料，
已复制 {stats['copied']} 个，另有 {stats['skipped']} 个只登记未复制）。
</div>

<h2>谁是谁</h2>
<p class="sub">按角色分工。没有标记角色的，说明还没人整理过。</p>
{roles_html}

<h2>还没做完的事</h2>
{todos_html}

<h2>接下来的日程</h2>
{events_html}

<h2>还没收尾的接龙</h2>
{relay_html}

<h2>文件在哪</h2>
<p class="sub">完整的清单在 <code>文件清单.csv</code>，能复制的材料都放在
<code>附件/</code> 里了。</p>

<h2>关于隐私</h2>
<p class="sub">这个文件夹里有全班的姓名、群昵称和聊天记录摘要。
交给下一任时请当面或用可撤回的方式发送，不要扔在公共网盘里长期挂着。
移交完成后，建议把本机上的副本也清理掉。</p>
</main></body></html>
"""
