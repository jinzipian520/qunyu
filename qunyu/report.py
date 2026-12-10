"""导出与"能发出去的东西"：周报、早报长图、分享卡、多表 Excel、vCard。

**共同的约束：不引入新依赖。** 本机没有 openpyxl / Pillow，也不该为了
"导一张图"把它们塞进 exe。所以：

- **xlsx** 手写：它本质是一个 zip 加几段 XML，400 行代码能覆盖"四张表 +
  表头加粗 + 冻结首行 + 自动筛选"，比装一个 10MB 的库划算。
- **图片** 用系统自带的 Edge 无头截图：先写一份自包含 HTML（样式全内联），
  再 `msedge --headless --screenshot`。渲染质量比任何手写绘图都好，
  而且 HTML 本身也能直接发给人看。
- **周报** 先出 Markdown（可复制、可再编辑），需要 Word 时交给已有的
  create_docx 流程，不在这里重复实现排版。

所有产物都落到 `数据目录/AI生成/`，与现有产出物视图共用。
"""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from . import paths

DAY = 86400


# ────────────────────────────────────────────────────────── 周报
def weekly_markdown(store, days: int = 7, now: int | None = None) -> str:
    """按「本周完成 / 下周安排 / 需要协调」三段生成。数据全部来自库，模型只写过渡句。"""
    now = int(now or time.time())
    since = now - days * DAY
    c = store.conn()
    done = c.execute(
        "SELECT t.text, t.done_at, c.name AS chat_name FROM todo t"
        "  JOIN chat c ON c.id=t.chat_id"
        " WHERE t.status='done' AND t.done_at IS NOT NULL"
        "   AND CAST(strftime('%s', t.done_at) AS INTEGER) >= ?"
        " ORDER BY t.done_at DESC LIMIT 40", (since,)).fetchall()
    opened = c.execute(
        "SELECT t.text, t.due_at, t.assignee, c.name AS chat_name FROM todo t"
        "  JOIN chat c ON c.id=t.chat_id"
        " WHERE t.status='open' AND (t.due_at IS NULL OR t.due_at >= ?)"
        " ORDER BY (t.due_at IS NULL), t.due_at LIMIT 40", (now,)).fetchall()
    late = c.execute(
        "SELECT t.text, t.due_at FROM todo t WHERE t.status='open'"
        " AND t.due_at IS NOT NULL AND t.due_at < ? ORDER BY t.due_at LIMIT 20",
        (now,)).fetchall()
    nfile = c.execute("SELECT COUNT(*) FROM attachment a JOIN message m ON m.id=a.message_id"
                      " WHERE m.sent_at>=?", (since,)).fetchone()[0]
    nmsg = c.execute("SELECT COUNT(*) FROM message WHERE sent_at>=?", (since,)).fetchone()[0]

    def line(row, with_chat=True):
        due = row["due_at"]
        when = time.strftime("%m-%d %H:%M", time.localtime(due)) if due else "未定"
        chat = f"（{row['chat_name']}）" if with_chat and row["chat_name"] else ""
        who = f" · {row['assignee']}" if row["assignee"] else ""
        return f"- {row['text']}{chat}{who} — {when}"

    md = [f"# 本周周报（{time.strftime('%Y-%m-%d', time.localtime(since))} ~ "
          f"{time.strftime('%Y-%m-%d', time.localtime(now))}）", ""]
    md += ["## 本周完成", ""]
    md += [f"- {r['text']}（{r['chat_name']}）" for r in done] or ["- 暂无记录"]
    md += ["", "## 下周安排", ""]
    md += [line(r) for r in opened] or ["- 暂无安排"]
    md += ["", "## 需要协调", ""]
    md += [f"- {r['text']} — 已逾期 {max(1, (now - r['due_at']) // DAY)} 天" for r in late] or ["- 没有逾期"]
    md += ["", f"> 本周 {nmsg} 条消息、{nfile} 个文件；以上由群语自动汇总，"
               f"数字可在软件里逐条核对。", ""]
    return "\n".join(md)


# ────────────────────────────────────────────────────────── 早报 / 分享卡 HTML
_CARD_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font:16px/1.65 "PingFang SC","Microsoft YaHei",system-ui,sans-serif;
     background:#f6f6f4;color:#1b1c1e;-webkit-font-smoothing:antialiased}
.card{width:750px;min-height:1334px;padding:56px 52px 64px;background:#fff;
      display:flex;flex-direction:column;gap:22px}
.brand{display:flex;align-items:center;justify-content:space-between;
       font-size:15px;color:#8b8f96;letter-spacing:.02em}
.brand b{color:#c0392b;font-weight:600;letter-spacing:0}
h1{font-size:38px;line-height:1.25;letter-spacing:-.02em;font-weight:700}
.date{font-size:15px;color:#8b8f96;margin-top:-10px}
.sec{margin-top:8px}
.sec h2{font-size:16px;color:#8b8f96;font-weight:600;letter-spacing:.08em;
        text-transform:uppercase;margin-bottom:10px}
.row{display:flex;gap:14px;padding:14px 0;border-bottom:1px solid #eeece8}
.row:last-child{border-bottom:0}
.time{width:74px;flex:0 0 74px;font-variant-numeric:tabular-nums;color:#5a5d63;font-size:15px}
.t{font-weight:600}
.s{color:#5a5d63;font-size:14px;margin-top:2px}
.num{display:flex;gap:14px;margin:6px 0 2px}
.num div{flex:1;background:#fbfbf9;border:1px solid #eeece8;border-radius:12px;padding:14px 16px}
.num b{display:block;font-size:28px;line-height:1.2;font-variant-numeric:tabular-nums}
.num span{font-size:13px;color:#8b8f96}
.foot{margin-top:auto;padding-top:22px;border-top:1px solid #eeece8;
      color:#8b8f96;font-size:13px;display:flex;justify-content:space-between}
.empty{color:#8b8f96;font-size:15px;padding:8px 0}
"""


def _fmt(ts: int | None) -> str:
    if not ts:
        return "全天"
    lt = time.localtime(ts)
    if lt.tm_hour == 0 and lt.tm_min == 0:
        return "全天"
    return time.strftime("%H:%M", lt)


def _tidy(text: str) -> str:
    """去掉标题前的装饰符号（❗🔴【】），长图里它们比正文还抢眼。"""
    import re
    s = (text or "").strip()
    s = re.sub(r"^[\s❗❗️🔴🟡🟢🔵⚠️★☆·•\-—【\[（(]+", "", s)
    s = re.sub(r"[】\]）)]+$", "", s)
    return s.strip()


def morning_html(store, now: int | None = None) -> str:
    """今日三件事，750×1334，手机上能直接转发。

    版面是固定的，所以内容必须**先裁到能放下**：今天最多 5 条、截止 2 条、
    逾期 2 条。裁不是丢信息——长图是用来"提醒"的，细则在软件里。
    """
    from . import insight                                        # noqa: PLC0415
    now = int(now or time.time())
    b = insight.briefing(store, now)
    counts = b.get("counts") or {}
    today = b.get("today") or []
    due = (b.get("deadlines") or [])
    late = (b.get("overdue") or [])
    week = b.get("week_no") or 0

    rows: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    def add(when: str, title: str, sub: str) -> None:
        key = _tidy(title)[:18]
        if not key or key in seen:
            return
        seen.add(key)
        rows.append((when, _tidy(title)[:40], sub[:28]))

    for e in today:
        add(_fmt(e.get("start_at")), str(e.get("title") or ""),
            str(e.get("place") or e.get("chat_name") or ""))
        if len(rows) >= 5:
            break
    for t in due:
        if len(rows) >= 7:
            break
        when = time.strftime("%m-%d", time.localtime(t.get("due_at") or now))
        add(when, str(t.get("text") or t.get("title") or ""), "截止")
    body = "".join(
        f'<div class="row"><div class="time">{html.escape(w)}</div>'
        f'<div><div class="t">{html.escape(t)}</div>'
        f'<div class="s">{html.escape(s)}</div></div></div>'
        for w, t, s in rows) or '<div class="empty">今天没有排进日程的事。</div>'

    late_items = []
    for x in late[:2]:
        late_items.append(
            f'<div class="row"><div class="time">{time.strftime("%m-%d", time.localtime(x.get("due_at") or now))}</div>'
            f'<div><div class="t">{html.escape(_tidy(str(x.get("text") or ""))[:40])}</div>'
            f'<div class="s">已逾期</div></div></div>')
    late_html = (f'<div class="sec"><h2>已经晚了</h2>{"".join(late_items)}</div>'
                 if late_items else "")
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>今日三件事</title><style>{_CARD_CSS}</style></head><body><div class="card">
<div class="brand"><b>群语</b><span>第 {week} 周</span></div>
<h1>今天要做的<br>{len(rows)} 件事</h1>
<div class="date">{time.strftime("%Y 年 %m 月 %d 日", time.localtime(now))}</div>
<div class="num">
  <div><b>{counts.get("due7", len(due))}</b><span>7 天内截止</span></div>
  <div><b>{counts.get("overdue", len(late))}</b><span>已逾期</span></div>
  <div><b>{counts.get("relays", 0)}</b><span>进行中接龙</span></div>
</div>
<div class="sec"><h2>今天</h2>{body}</div>
{late_html}
<div class="foot"><span>群语 · 本机生成</span><span>{time.strftime("%m-%d %H:%M", time.localtime(now))}</span></div>
</div></body></html>"""


def share_html(store, message_id: int, redact: bool = True) -> str:
    """单条消息的分享卡。默认脱敏：手机号、学号、身份证。"""
    import re
    row = store.conn().execute(
        "SELECT m.text, m.sent_at, m.kind, c.name AS chat_name,"
        "       p.display_name AS sender FROM message m JOIN chat c ON c.id=m.chat_id"
        " LEFT JOIN participant p ON p.id=m.participant_id WHERE m.id=?",
        (int(message_id),)).fetchone()
    if not row:
        return ""
    text = row["text"] or ""
    if redact:
        text = re.sub(r"1[3-9]\d{9}", "1**********", text)
        text = re.sub(r"\b\d{15,18}[\dXx]\b", "******************", text)
        text = re.sub(r"\b(20\d{2})\d{6,10}\b", r"\1********", text)
    body = "<br>".join(html.escape(x) for x in text.splitlines()) or "（无正文）"
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>群语 · 分享</title><style>{_CARD_CSS}
.card{{min-height:auto;width:680px}}
.quote{{font-size:24px;line-height:1.7;margin:10px 0 18px}}
.who{{color:#5a5d63;font-size:15px}}</style></head><body><div class="card">
<div class="brand"><b>群语</b><span>{html.escape(row["chat_name"] or "")}</span></div>
<div class="quote">{body}</div>
<div class="who">{html.escape(row["sender"] or "未知")} · {_fmt(row["sent_at"])}</div>
<div class="foot"><span>来自群聊记录</span><span>{time.strftime("%Y-%m-%d", time.localtime(row["sent_at"] or time.time()))}</span></div>
</div></body></html>"""


def edge_binary() -> str:
    for cand in (
        os.environ.get("QUNYU_EDGE", ""),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("msedge") or "",
        shutil.which("chrome") or "",
        shutil.which("google-chrome") or "",
    ):
        if cand and Path(cand).exists():
            return cand
    return ""


def render_png(html_text: str, out: Path, width: int = 750, height: int = 1334) -> dict[str, Any]:
    """Edge 无头截图。失败时把 HTML 留在原地——用户仍能打开它截图。"""
    exe = edge_binary()
    if not exe:
        return {"ok": False, "err": "没找到 Edge/Chrome，只能打开 HTML 自己截图"}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="qy-png-") as td:
        src = Path(td) / "card.html"
        src.write_text(html_text, encoding="utf-8")
        cmd = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars",
               "--force-device-scale-factor=2", f"--window-size={width},{height}",
               f"--screenshot={out}", src.as_uri()]
        try:
            subprocess.run(cmd, check=False, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           # 无头浏览器也是控制台程序，不挡住会闪一个黑框
                           creationflags=paths.child_flags())
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"ok": False, "err": f"渲染失败：{type(exc).__name__}"}
    if out.exists() and out.stat().st_size > 2000:
        return {"ok": True, "path": str(out), "bytes": out.stat().st_size}
    return {"ok": False, "err": "Edge 没产出图片"}


# ────────────────────────────────────────────────────────── xlsx（手写）
_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
{sheets}
</Types>"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="2"><font><sz val="11"/><name val="Microsoft YaHei"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/></font></fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill>
<fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFC0392B"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _col(n: int) -> str:
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref: str, value: Any, bold: bool = False) -> str:
    style = ' s="1"' if bold else ""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{ref}"{style}><v>{value}</v></c>'
    text = escape(str(value))[:32000]
    return (f'<c r="{ref}"{style} t="inlineStr"><is>'
            f'<t xml:space="preserve">{text}</t></is></c>')


def _sheet_xml(rows: list[list[Any]], widths: list[int] | None = None) -> str:
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
    if widths:
        out.append("<cols>" + "".join(
            f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths)) + "</cols>")
    out.append('<sheetViews><sheetView workbookViewId="0">'
               '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
               '</sheetView></sheetViews>')
    out.append("<sheetData>")
    for ri, row in enumerate(rows, start=1):
        cells = "".join(_cell(f"{_col(ci)}{ri}", v, bold=(ri == 1))
                        for ci, v in enumerate(row, start=1))
        out.append(f'<row r="{ri}">{cells}</row>')
    out.append("</sheetData>")
    if rows:
        out.append(f'<autoFilter ref="A1:{_col(len(rows[0]))}{len(rows)}"/>')
    out.append("</worksheet>")
    return "".join(out)


def write_xlsx(path: str | Path, sheets: list[tuple[str, list[list[Any]], list[int] | None]]) -> dict[str, Any]:
    """把 [(表名, 行, 列宽)] 写成 xlsx。表名里的非法字符会被替换。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    names = []
    for name, _rows, _w in sheets:
        clean = "".join(ch for ch in name if ch not in r"[]:*?/\\")[:28] or "Sheet"
        base, i = clean, 2
        while clean in names:
            clean = f"{base[:26]}{i}"
            i += 1
        names.append(clean)
    overrides = "\n".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets) + 1))
    wb = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
          ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          "<sheets>"]
    for i, name in enumerate(names, start=1):
        wb.append(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>')
    wb.append("</sheets></workbook>")
    wb_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    for i in range(1, len(sheets) + 1):
        wb_rels.append(f'<Relationship Id="rId{i}" '
                       f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                       f'Target="worksheets/sheet{i}.xml"/>')
    wb_rels.append(f'<Relationship Id="rId{len(sheets)+1}" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
                   'Target="styles.xml"/>')
    wb_rels.append("</Relationships>")
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES.format(sheets=overrides))
        z.writestr("_rels/.rels", _RELS)
        z.writestr("xl/workbook.xml", "".join(wb))
        z.writestr("xl/_rels/workbook.xml.rels", "".join(wb_rels))
        z.writestr("xl/styles.xml", _STYLES)
        for i, (_name, rows, widths) in enumerate(sheets, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(rows, widths))
    return {"ok": True, "path": str(p), "bytes": p.stat().st_size}


def export_workbook(store, out_dir: str | Path, now: int | None = None) -> dict[str, Any]:
    """交接用的一本账：文件 / 待办 / 成员 / 日程，四张表。"""
    now = int(now or time.time())
    c = store.conn()
    files = [["文件名", "群", "时间", "大小KB", "分类", "路径"]]
    for r in c.execute(
            "SELECT a.filename, a.size, a.local_path, m.sent_at, ch.name AS chat_name,"
            "       COALESCE(NULLIF(a.cat_override,''), t.topic, 'other') AS topic"
            "  FROM attachment a JOIN message m ON m.id=a.message_id"
            "  JOIN chat ch ON ch.id=m.chat_id LEFT JOIN file_topic t ON t.att_id=a.id"
            " ORDER BY m.sent_at DESC LIMIT 2000").fetchall():
        files.append([r["filename"], r["chat_name"] or "",
                      time.strftime("%Y-%m-%d %H:%M", time.localtime(r["sent_at"] or 0)),
                      round((r["size"] or 0) / 1024), r["topic"], r["local_path"] or ""])
    todos = [["内容", "状态", "负责人", "截止", "来源群", "添加方式"]]
    for r in c.execute(
            "SELECT t.text, t.status, COALESCE(NULLIF(t.assignee,''), t.owner) AS who,"
            "       t.due_at, ch.name AS chat_name, t.manual FROM todo t"
            "  JOIN chat ch ON ch.id=t.chat_id ORDER BY t.status, t.due_at").fetchall():
        todos.append([r["text"], {"open": "未完成", "done": "已完成", "dropped": "已放弃"}.get(r["status"], r["status"]),
                      r["who"] or "",
                      time.strftime("%Y-%m-%d %H:%M", time.localtime(r["due_at"])) if r["due_at"] else "",
                      r["chat_name"] or "", "手填" if r["manual"] else "自动抽取"])
    people = [["姓名", "备注", "角色", "首次出现", "最近发言", "发言数"]]
    for r in c.execute(
            "SELECT p.display_name, p.remark, p.role, p.first_seen, p.last_seen,"
            "       COUNT(m.id) AS n FROM participant p"
            " LEFT JOIN message m ON m.participant_id=p.id"
            " WHERE p.merged_into IS NULL GROUP BY p.id ORDER BY n DESC").fetchall():
        people.append([r["display_name"] or "", r["remark"] or "", r["role"] or "",
                       time.strftime("%Y-%m-%d", time.localtime(r["first_seen"])) if r["first_seen"] else "",
                       time.strftime("%Y-%m-%d", time.localtime(r["last_seen"])) if r["last_seen"] else "",
                       r["n"]])
    events = [["标题", "类型", "开始", "结束", "地点", "来源群"]]
    for r in c.execute(
            "SELECT e.title, e.kind, e.start_at, e.end_at, e.place, ch.name AS chat_name"
            "  FROM event e JOIN chat ch ON ch.id=e.chat_id"
            "  WHERE e.start_at >= ? ORDER BY e.start_at LIMIT 1000",
            (now - 30 * DAY,)).fetchall():
        events.append([r["title"], r["kind"],
                       time.strftime("%Y-%m-%d %H:%M", time.localtime(r["start_at"])),
                       time.strftime("%Y-%m-%d %H:%M", time.localtime(r["end_at"])) if r["end_at"] else "",
                       r["place"] or "", r["chat_name"] or ""])
    name = f"班级台账-{time.strftime('%Y%m%d-%H%M', time.localtime(now))}.xlsx"
    return write_xlsx(Path(out_dir) / name, [
        ("文件", files, [42, 18, 17, 10, 12, 50]),
        ("待办", todos, [50, 10, 12, 17, 18, 10]),
        ("成员", people, [18, 16, 10, 13, 13, 9]),
        ("日程", events, [36, 10, 17, 17, 20, 18]),
    ])


# ────────────────────────────────────────────────────────── vCard
def vcard(store, limit: int = 5000) -> str:
    """通讯录导出。只导姓名、备注和群名，不导微信号——那属于隐私。"""
    rows = store.conn().execute(
        "SELECT p.display_name, p.remark, p.role,"
        "       GROUP_CONCAT(DISTINCT ch.name) AS chats"
        "  FROM participant p"
        "  LEFT JOIN chat_member cm ON cm.participant_id=p.id"
        "  LEFT JOIN chat ch ON ch.id=cm.chat_id"
        " WHERE p.merged_into IS NULL GROUP BY p.id"
        " ORDER BY p.last_seen DESC LIMIT ?", (max(1, min(20000, limit)),)).fetchall()
    lines = []
    for r in rows:
        name = (r["remark"] or r["display_name"] or "").strip()
        if not name:
            continue
        chats = (r["chats"] or "").replace(",", " / ")[:120]
        note = "；".join(x for x in (r["role"] or "", chats) if x)
        lines += ["BEGIN:VCARD", "VERSION:3.0", f"N:{name}", f"FN:{name}",
                  "ORG:群语通讯录"]
        if note:
            lines.append(f"NOTE:{note}")
        lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


def save_text(path: str | Path, text: str) -> dict[str, Any]:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return {"ok": True, "path": str(p), "bytes": p.stat().st_size}


def open_path(path: str | Path) -> None:
    try:
        os.startfile(str(path))                                  # noqa: S606
    except Exception:                                            # noqa: BLE001
        pass


def write_json(path: str | Path, data: Any) -> dict[str, Any]:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "path": str(p), "bytes": p.stat().st_size}
