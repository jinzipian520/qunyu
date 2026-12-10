"""资料库工具：读资料库、写 AI生成 目录。

读工具（search_files / read_file / list_library）：让助手自己决定查什么、
看哪份。为什么不把文件内容直接拼进提示词？因为资料库有 400 多个文件，
全塞进去上下文直接爆，而且模型会被无关内容带偏。

写工具（write_file / create_docx / edit_file / list_generated）：助手可以
生成新文件、写草稿、产出 Word 文档。安全边界是**只能写 AI生成/ 这一个
目录**，碰不到资料库和任意路径——写坏了顶多毁掉自己生成的草稿。

三条边界照旧：
  1. **读不改、写有限**。读工具只读；写工具只能写到 AI生成/。
  2. **返回有上限**。一次最多几份、每份几千字。
  3. **查不到就说查不到**。工具返回空结果时明确写"没有匹配"。
"""

from __future__ import annotations

import html as _html
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from . import preview
from .filetopic import LABELS as TOPIC_LABELS

# 一次搜索最多回给模型几条。太多它反而不看，只会挑第一条。
SEARCH_LIMIT = 8
MAX_CHARS_PER_FILE = 4000
# 单个文件超过这个大小就不读了：读进来也是截断，不如直接说"太大了"。
MAX_READ_BYTES = 30 * 1024 * 1024


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": (
                "在资料库里按关键词搜文件。可以搜文件名，也可以搜文件所在消息的正文。"
                "返回文件编号、文件名、内容分类、时间和来源群。"
                "拿到编号后可以用 read_file 读正文。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "关键词，比如「助学金」「报名表」「讲座」"},
                    "topic": {
                        "type": "string",
                        "description": "可选。按内容分类筛：名单/报名表/证明/通知/流程/课程/活动/剧本",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_messages",
            "description": (
                "在本地群聊天记录里按关键词搜消息。资料库只有附件，"
                "口头通知、临时改时间、谁答应了什么只在聊天记录里。"
                "返回消息编号、发送时间、所在群和正文，引用时写「群名 · 日期」。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "关键词，比如「调课」「奖学金 截止」"},
                    "days": {
                        "type": "integer",
                        "description": "可选。只看最近几天（默认不限，最多 3650）",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "读某个文件的正文（只读，不改文件）。支持 PDF、Word、Excel、PPT、"
                "纯文本。图片和音视频读不了，会返回提示。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "search_files 返回的文件编号"},
                },
                "required": ["file_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_library",
            "description": "看资料库的总体情况：一共多少文件、各内容分类各有多少。用户问「资料库里都有什么」时用。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    # ── 写入工具（只能写 AI生成/ 目录）──────────────────────
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "创建一个文本文件（.txt / .md / .csv），保存到「AI生成」目录。"
                "用户可以在消息里点文件名打开。适合写草稿、笔记、清单、表格数据。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "文件名，比如「思政小论文初稿.txt」"},
                    "content": {"type": "string", "description": "文件的全部内容"},
                    "format": {
                        "type": "string",
                        "enum": ["txt", "md", "csv"],
                        "description": "格式：txt=纯文本、md=Markdown、csv=表格。默认 txt",
                    },
                },
                "required": ["name", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_docx",
            "description": (
                "生成一个 Word 文档（.docx），保存到「AI生成」目录。"
                "可以逐段指定文字、字体、字号、加粗、对齐、行距。"
                "适合写论文、通知、报告等需要格式的文档。"
                "常用的中文格式：标题=黑体小二居中加粗、正文=宋体小四、行距1.25倍。"
                "字号用磅值：小二=18、三号=16、四号=14、小四=12、五号=10.5。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "文件名（自动加 .docx），比如「思政小论文-张三」"},
                    "paragraphs": {
                        "type": "array",
                        "description": "段落列表，按从上到下的顺序排",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string", "description": "这段文字"},
                                "style": {
                                    "type": "string",
                                    "enum": ["title", "heading", "body"],
                                    "description": "预设样式：title=标题（黑体18磅居中加粗）、heading=小标题（黑体14磅加粗）、body=正文（宋体12磅）。不填默认 body",
                                },
                                "font": {"type": "string", "description": "字体名，覆盖预设。如「黑体」「宋体」「楷体」「仿宋」"},
                                "size": {"type": "number", "description": "字号（磅），覆盖预设。小二=18、小四=12"},
                                "bold": {"type": "boolean", "description": "是否加粗"},
                                "align": {
                                    "type": "string",
                                    "enum": ["left", "center", "right"],
                                    "description": "对齐：left=左对齐、center=居中、right=右对齐",
                                },
                                "spacing": {"type": "number", "description": "行距倍数，如 1.25、1.5、2"},
                            },
                            "required": ["text"],
                        },
                    },
                },
                "required": ["name", "paragraphs"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "修改「AI生成」目录里的文本文件：把 old_text 替换成 new_text。"
                "只能改自己生成的 .txt/.md/.csv 文件，不能改资料库里的文件。"
                "一次只改一处，多处不同就多调几次。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "文件名（不含路径），比如「思政小论文初稿.txt」"},
                    "old_text": {"type": "string", "description": "要被替换掉的原文（必须一字不差）"},
                    "new_text": {"type": "string", "description": "替换成的新文字。删掉就传空字符串"},
                },
                "required": ["name", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_generated",
            "description": "列出「AI生成」目录里已有的文件（名称、大小、时间）。想知道自己生成过什么时用。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

TOPIC_LABELS = {
    "list": "名单", "form": "报名表", "proof": "证明", "notice": "通知",
    "guide": "流程", "study": "课程", "event": "活动", "script": "剧本",
    "other": "其他",
}


def _fmt_time(ts) -> str:
    from datetime import datetime
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def _size(n) -> str:
    n = int(n or 0)
    if n >= 1048576:
        return f"{n / 1048576:.1f}MB"
    if n >= 1024:
        return f"{n / 1024:.0f}KB"
    return f"{n}B"


def _clean(s: str, limit: int = 120) -> str:
    """消息正文常常带一堆换行和空白，压成一行才好放进提示词。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:limit]


# ================================================================ .docx 生成
# .docx 就是个 zip 包，里面装几段 XML。手写 XML 而不用 python-docx，
# 是为了不给打包加依赖、不增大体积——preview.py 也是这么读 .docx 的。

# 中文字号 → 磅值
FONT_SIZES = {"初号": 42, "小初": 36, "一号": 26, "小一": 24, "二号": 22,
              "小二": 18, "三号": 16, "小三": 15, "四号": 14, "小四": 12,
              "五号": 10.5, "小五": 9}


def _para_xml(p: dict[str, Any]) -> str:
    """把一个段落规格转成 OOXML 的 <w:p>。"""
    text = str(p.get("text") or "")
    style = str(p.get("style") or "body")

    # 预设样式
    if style == "title":
        font, size, bold, align = "黑体", 18, True, "center"
    elif style == "heading":
        font, size, bold, align = "黑体", 14, True, "left"
    else:
        font, size, bold, align = "宋体", 12, False, "left"

    # 显式参数覆盖预设
    font = str(p.get("font") or font)
    raw_size = p.get("size")
    if raw_size is not None:
        try:
            size = float(raw_size)
        except (TypeError, ValueError):
            pass
    bold = bool(p.get("bold", bold))
    align = str(p.get("align") or align)
    spacing = float(p.get("spacing") or 1.25)

    # OOXML 字号单位是半点；行距 240 = 单倍
    sz_half = int(size * 2)
    line_val = int(240 * spacing)
    jc = {"center": "center", "right": "right"}.get(align, "left")

    rpr = (f'<w:rFonts w:ascii="{_html.escape(font)}" w:eastAsia="{_html.escape(font)}"/>'
           f'<w:sz w:val="{sz_half}"/><w:szCs w:val="{sz_half}"/>')
    if bold:
        rpr += "<w:b/><w:bCs/>"

    # 段落空行也要留着（用户可能用空行分段）
    if not text:
        return "<w:p/>"

    return (f'<w:p><w:pPr>'
            f'<w:spacing w:line="{line_val}" w:lineRule="auto"/>'
            f'<w:jc w:val="{jc}"/>'
            f'</w:pPr>'
            f'<w:r><w:rPr>{rpr}</w:rPr>'
            f'<w:t xml:space="preserve">{_html.escape(text)}</w:t>'
            f'</w:r></w:p>')


def _make_docx(paragraphs: list[dict[str, Any]], out_path: Path) -> None:
    """生成最小可用的 .docx。paragraphs 是段落规格列表。"""
    body = "".join(_para_xml(p) for p in paragraphs)

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{body}</w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml"'
        ' ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1"'
        ' Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"'
        ' Target="word/document.xml"/></Relationships>'
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '</Relationships>'
    )

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", doc_xml)
        z.writestr("word/_rels/document.xml.rels", doc_rels)


def _sheet_text(info: dict[str, Any], max_chars: int) -> str:
    """把表格结构拍平成文字。

    模型看的是"第几行第几列有什么"，不是版式；用制表符隔开就够了，
    比 JSON 省一半字符，也更容易被当成表格读。
    """
    out: list[str] = []
    for sheet in info.get("sheets") or []:
        rows = sheet.get("rows") or []
        if not rows:
            continue
        out.append(f"—— 工作表：{sheet.get('name') or ''} ——")
        for row in rows[:200]:
            cells = [str(c or "").strip() for c in row]
            if any(cells):
                out.append(" | ".join(cells))
        if len(rows) > 200:
            out.append(f"（还有 {len(rows) - 200} 行没列出来）")
    return "\n".join(out)[:max_chars]


class LibraryTools:
    """执行模型发来的工具调用。

    每次都重新收集 refs（这一轮读过哪些文件），交给界面显示——
    用户能看见"它到底翻了什么"，而不是只看到一段像模像样的答案。
    """

    def __init__(self, store, files):
        self.store = store
        self.files = files

    # ------------------------------------------------------------ 分发
    def run(self, name: str, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        """返回 (给模型看的文本, 这一轮引用到的文件)。异常一律转成文字，不抛。"""
        try:
            if name == "search_files":
                return self._search(args)
            if name == "search_messages":
                return self._search_messages(args)
            if name == "read_file":
                return self._read(args)
            if name == "list_library":
                return self._library()
            if name == "write_file":
                return self._write_file(args)
            if name == "create_docx":
                return self._create_docx(args)
            if name == "edit_file":
                return self._edit_file(args)
            if name == "list_generated":
                return self._list_generated()
        except Exception as exc:                          # noqa: BLE001
            return f"工具执行出错：{type(exc).__name__}: {exc}", []
        return f"没有这个工具：{name}", []

    # ------------------------------------------------------------ 搜索
    def _query(self, words: list[str], topic: str = "") -> list[dict[str, Any]]:
        """每个词都要在文件名或消息正文里出现。"""
        sql = ("SELECT a.id, a.filename, a.size, a.local_path, a.is_expired,"
               "       m.sent_at, m.text AS msg_text, c.name AS chat_name,"
               "       COALESCE(t.topic, '') AS topic"
               "  FROM attachment a"
               "  JOIN message m ON m.id = a.message_id"
               "  JOIN chat c ON c.id = m.chat_id"
               "  LEFT JOIN file_topic t ON t.att_id = a.id WHERE 1=1")
        params: list[Any] = []
        for w in words:
            sql += " AND (a.filename LIKE ? OR m.text LIKE ?)"
            like = f"%{w}%"
            params += [like, like]
        if topic:
            sql += " AND COALESCE(t.topic, 'other') = ?"
            params.append(topic)
        sql += " ORDER BY m.sent_at DESC LIMIT 60"
        return [dict(r) for r in self.store.conn().execute(sql, params)]

    def _search(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        query = str(args.get("query") or "").strip()
        topic = str(args.get("topic") or "").strip()
        if not query:
            return "关键词是空的，没法搜。", []

        # 模型（和人）都爱写「国家助学金 名单」这种多词查询。当成一个整串去
        # LIKE 必然搜不到，白烧一轮，所以拆词后按"每个词都要出现"来匹配。
        words = [w for w in re.split(r"[\s,，、/]+", query) if w][:4]
        rows = self._query(words, topic)
        if not rows and len(words) > 1:
            # 多个词同时命中太苛刻，退回最长的那个词再试一次。
            rows = self._query([max(words, key=len)], topic)

        if not rows:
            return f"资料库里没有和「{query}」匹配的文件。", []

        # 文件名命中的词越多越相关，排前面；同名文件只留最新的那份。
        def score(r: dict[str, Any]) -> tuple[int, int]:
            name = r["filename"] or ""
            hit = sum(1 for w in words if w in name)
            return (-hit, -(r["sent_at"] or 0))

        rows.sort(key=score)
        picked: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            key = (r["filename"] or "").strip()
            if key in seen:
                continue
            seen.add(key)
            picked.append(r)
            if len(picked) >= SEARCH_LIMIT:
                break

        lines = [f"找到 {len(picked)} 个文件（按相关度排）："]
        refs: list[dict[str, Any]] = []
        for r in picked:
            topic_label = TOPIC_LABELS.get(r["topic"] or "other", r["topic"] or "其他")
            alive = "正文可读" if (not r["is_expired"] and r["local_path"]) else "源文件已被清理"
            lines.append(
                f"#{r['id']} {r['filename']} ｜ {topic_label} ｜ "
                f"{_fmt_time(r['sent_at'])} ｜ {_size(r['size'])} ｜ "
                f"来自「{r['chat_name'] or '未知群'}」 ｜ {alive}"
            )
            snippet = _clean(r["msg_text"], 80)
            if snippet:
                lines.append(f"    消息原文：{snippet}")
            refs.append({"id": int(r["id"]), "filename": r["filename"] or "",
                         "topic": topic_label})
        return "\n".join(lines), refs

    def _search_messages(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        """在聊天记录里搜消息。

        资料库模式以前只能翻文件，于是"老师口头说改到周三"这类只在聊天里
        出现的信息，助手完全看不到——用户以为它"记得群里的每一句话"。
        这个工具补上另一半：文件 + 聊天，两种来源都能查。

        只返回消息本身，不返回附件引用：用户要的是"谁在哪天说了什么"，
        把附件编号混进来会让它去读一堆无关文件。
        """
        query = str(args.get("query") or "").strip()
        if not query:
            return "关键词是空的，没法搜。", []
        try:
            days = int(args.get("days") or 0)
        except (TypeError, ValueError):
            days = 0
        words = [w for w in re.split(r"[\s,，、/]+", query) if len(w) >= 2][:4]
        if not words:
            return f"「{query}」里没有能检索的词（至少两个字）。", []
        since = int(time.time()) - min(3650, days) * 86400 if days > 0 else 0

        sql = ("SELECT m.id, m.text, m.sent_at, c.name AS chat_name"
               "  FROM message m JOIN chat c ON c.id = m.chat_id"
               " WHERE m.is_noise = 0 AND m.text NOT LIKE '[文件]%'")
        params: list[Any] = []
        # 被拉黑的群不参与：屏蔽是"连助手都不许提"，不是只把界面藏起来。
        blocked = getattr(self.store, "blocked", None) or set()
        if blocked:
            sql += " AND c.chat_key NOT IN (%s)" % ",".join("?" * len(blocked))
            params.extend(sorted(blocked))
        for w in words:
            sql += " AND m.text LIKE ?"
            params.append(f"%{w}%")
        if since:
            sql += " AND m.sent_at >= ?"
            params.append(since)
        sql += " ORDER BY m.sent_at DESC LIMIT ?"
        params.append(SEARCH_LIMIT * 3)
        try:
            rows = [dict(r) for r in self.store.conn().execute(sql, params)]
        except Exception as exc:                             # noqa: BLE001
            return f"聊天记录检索出错：{type(exc).__name__}: {exc}", []

        if not rows and len(words) > 1:
            # 每个词都要出现太苛刻，退回最长的那个词再试一次
            return self._search_messages({"query": max(words, key=len), "days": days})

        if not rows:
            return f"聊天记录里没有和「{query}」匹配的消息。", []
        lines = [f"找到 {len(rows)} 条消息（新的在前，最多列 {SEARCH_LIMIT} 条）："]
        for r in rows[:SEARCH_LIMIT]:
            body = _clean(r["text"], 200)
            lines.append(f"[{r['id']}] {_fmt_time(r['sent_at'])} "
                         f"《{r['chat_name'] or '未知群'}》：{body}")
        return "\n".join(lines), []

    # ------------------------------------------------------------ 读正文
    def _read(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        try:
            att_id = int(args.get("file_id") or 0)
        except (TypeError, ValueError):
            return "file_id 得是数字。", []
        row = self.files.get(att_id)
        if not row:
            return f"没有编号为 {att_id} 的文件。", []
        name = row["filename"] or ""
        refs = [{"id": att_id, "filename": name, "topic": ""}]
        path = self.files.path_of(att_id)
        if path is None:
            if row.get("is_expired"):
                return f"《{name}》的源文件已经被微信清理了，只剩记录，读不到正文。", refs
            return f"《{name}》不在资料库目录里，读不了。", refs
        try:
            if path.stat().st_size > MAX_READ_BYTES:
                return f"《{name}》太大了（{_size(path.stat().st_size)}），不读。", refs
        except OSError as exc:
            return f"《{name}》读不了：{exc}", refs

        info = preview.describe(path)
        kind = info.get("kind")
        if kind == "pdf":
            text = preview.pdf_text(path, MAX_CHARS_PER_FILE)
            if not text.strip():
                return (f"《{name}》是扫描版 PDF，里面没有文字层，读不出内容。"
                        f"（{info.get('pages') or 0} 页）"), refs
            return f"《{name}》正文：\n{text}", refs
        if kind in ("image", "video", "audio"):
            label = {"image": "图片", "video": "视频", "audio": "音频"}[kind]
            return f"《{name}》是{label}，读不出文字内容。", refs
        if kind == "binary":
            return f"《{name}》是旧版 Office 或压缩包，解不开：{info.get('note') or ''}", refs

        if kind == "sheet":
            body = _sheet_text(info, MAX_CHARS_PER_FILE)
            if not body.strip():
                return f"《{name}》里没读到内容。", refs
            return f"《{name}》表格内容：\n{body}", refs

        text = info.get("text") or ""
        if not text.strip():
            return f"《{name}》里没读到文字。", refs
        cut = len(text) > MAX_CHARS_PER_FILE
        body = text[:MAX_CHARS_PER_FILE]
        head = f"《{name}》正文" + ("（较长，只给前 %d 字）" % MAX_CHARS_PER_FILE if cut else "") + "："
        return f"{head}\n{body}", refs

    # ------------------------------------------------------------ 概况
    def _library(self) -> tuple[str, list[dict[str, Any]]]:
        s = self.files.summary()
        c = self.store.conn()
        rows = c.execute(
            "SELECT COALESCE(t.topic, 'other') AS topic, COUNT(*) n"
            "  FROM attachment a LEFT JOIN file_topic t ON t.att_id = a.id"
            " GROUP BY 1 ORDER BY n DESC").fetchall()
        parts = [f"资料库共 {s['files']} 个文件，占用 {_size(s['bytes'])}。"]
        if s["missing"]:
            parts.append(f"其中 {s['missing']} 个源文件已被清理，只剩记录。")
        by_topic = "，".join(
            f"{TOPIC_LABELS.get(r['topic'], r['topic'] or '其他')} {r['n']}" for r in rows)
        if by_topic:
            parts.append("按用途分：" + by_topic + "。")
        return "\n".join(parts), []

    # ============================================================ 写入工具
    # 安全边界：只能写 self.out_dir（AI生成/），不能碰资料库和任意路径。

    @property
    def out_dir(self) -> Path:
        return Path(self.files.root).parent / "AI生成"

    def _safe_name(self, name: str, ext: str = "") -> str:
        """文件名只留安全字符，防路径穿越。自动补扩展名。"""
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip(". ")
        name = name[:80] or "未命名"
        if ext and not name.lower().endswith(ext):
            name += ext
        return name

    def _write_file(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        content = str(args.get("content") or "")
        if not content.strip():
            return "内容是空的，没写。", []
        fmt = str(args.get("format") or "txt").lower().strip(".")
        if fmt not in ("txt", "md", "csv"):
            fmt = "txt"
        name = self._safe_name(args.get("name") or "", f".{fmt}")
        out = self.out_dir / name
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            out.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"写入失败：{exc}", []
        ref = {"filename": name, "generated": True, "path": f"AI生成/{name}"}
        return f"已写入「{name}」（{len(content)} 字）。文件在 AI生成 目录里，用户可点开。", [ref]

    def _create_docx(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        raw = args.get("paragraphs") or []
        if not isinstance(raw, list) or not raw:
            return "paragraphs 是空的，生成不了文档。", []
        name = self._safe_name(args.get("name") or "", ".docx")
        out = self.out_dir / name
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            _make_docx(raw, out)
        except Exception as exc:                          # noqa: BLE001
            return f"生成 Word 文档失败：{type(exc).__name__}: {exc}", []
        ref = {"filename": name, "generated": True, "path": f"AI生成/{name}"}
        n = len(raw)
        return f"已生成 Word 文档「{name}」（{n} 个段落）。文件在 AI生成 目录里，用户可点开编辑。", [ref]

    def _edit_file(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        name = self._safe_name(args.get("name") or "")
        old = str(args.get("old_text") or "")
        new = str(args.get("new_text") or "")
        if not old:
            return "old_text 是空的，不知道要改什么。", []
        out = self.out_dir / name
        if not out.exists():
            return f"「{name}」不在 AI生成 目录里。只能改自己生成的文件。", []
        try:
            text = out.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return f"读不了「{name}」：{exc}", []
        if old not in text:
            return f"「{name}」里没找到要替换的原文。请一字不差地给出 old_text。", []
        text = text.replace(old, new, 1)
        try:
            out.write_text(text, encoding="utf-8")
        except OSError as exc:
            return f"写入失败：{exc}", []
        ref = {"filename": name, "generated": True, "path": f"AI生成/{name}"}
        return f"已修改「{name}」：把一处原文替换成功。", [ref]

    def _list_generated(self) -> tuple[str, list[dict[str, Any]]]:
        d = self.out_dir
        if not d.exists():
            return "AI生成 目录还没有文件。", []
        entries = sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        files = [p for p in entries if p.is_file()][:30]
        if not files:
            return "AI生成 目录还没有文件。", []
        from datetime import datetime
        lines = [f"AI生成 目录有 {len(files)} 个文件："]
        refs: list[dict[str, Any]] = []
        for p in files:
            ts = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
            lines.append(f"  {p.name} ｜ {_size(p.stat().st_size)} ｜ {ts}")
            refs.append({"filename": p.name, "generated": True, "path": f"AI生成/{p.name}"})
        return "\n".join(lines), refs
