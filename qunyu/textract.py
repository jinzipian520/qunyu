"""文件正文抽取。

**为什么值得做。** 资料库现在只能按文件名找，「奖学金评定办法」写在正文里
就永远搜不到。498 个文件里真正被打开过的不到十分之一，剩下的价值全在正文。

**三条边界：**

1. **不引入新依赖。** PDF 用已经装了的 pymupdf；docx/xlsx/pptx 本质是 zip
   加 XML，用标准库解就够了。为了"能看清字"再装三个库，exe 会大 20MB。
2. **抽不出就说抽不出。** 扫描件 PDF 没有文字层，硬抽出来是空字符串，
   标 `err='扫描件无文字层'` 比假装成功有用——界面据此提示"可试 OCR"。
3. **单文件封顶。** 一份 300 页的 PDF 抽出来几百万字，全文塞进 FTS 会让
   检索变慢、库变大。截到 40 万字，切片仍然按页走。

**切片是给长文档问答用的。** 40 页的评定办法，用户想问"第二条说什么"，
整篇塞不进提示词；按页 800 字、重叠 100 切，回答带页码，点回原页。
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any

# 单文件入库上限。超过就截断，并在 err 里留一句说明。
MAX_CHARS = 400_000
# 切片大小与重叠。800 字大约是一页通知的 1/2，再大就超出"引用一段"的粒度。
CHUNK_CHARS = 800
CHUNK_OVERLAP = 100

# 这些扩展名不值得抽：图片走 OCR、音视频走转写、压缩包里有自己的世界。
_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log",
             ".html", ".htm", ".xml", ".yml", ".yaml", ".ini", ".srt", ".lrc"}
_OFFICE_EXT = {".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm"}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u00a0]+")
_NL_RE = re.compile(r"\n{3,}")


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n\n", text)
    return text.strip()


def _decode(raw: bytes) -> str:
    """按常见顺序试编码。微信里 GB18030 的 txt 很常见，直接 utf-8 会炸。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16", "big5"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


# ────────────────────────────────────────────────────────── 各格式
def _pdf_pages(path: Path) -> tuple[list[dict[str, Any]], str]:
    try:
        import pymupdf  # noqa: PLC0415
    except ImportError:
        try:
            import fitz as pymupdf  # noqa: PLC0415
        except ImportError:
            return [], "没有 pymupdf，PDF 正文抽不出来"
    pages: list[dict[str, Any]] = []
    empty = 0
    try:
        doc = pymupdf.open(path)
    except Exception as exc:                        # noqa: BLE001
        return [], f"PDF 打不开：{type(exc).__name__}"
    try:
        for i, page in enumerate(doc, start=1):
            if i > 600:                             # 600 页以上的部分不抽
                break
            try:
                t = page.get_text("text") or ""
            except Exception:                       # noqa: BLE001
                t = ""
            t = _clean(t)
            if not t:
                empty += 1
            pages.append({"page": i, "text": t})
    finally:
        try:
            doc.close()
        except Exception:                           # noqa: BLE001
            pass
    note = ""
    if pages and empty == len(pages):
        note = "扫描件无文字层"
    elif pages and empty > len(pages) * 0.8:
        note = f"{empty}/{len(pages)} 页无文字层"
    return pages, note


def _zip_pages(path: Path) -> tuple[list[dict[str, Any]], str]:
    """docx / pptx：把 XML 里的文字节点取出来，按段落切行。"""
    suffix = path.suffix.lower()
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        return [], f"文件损坏：{type(exc).__name__}"
    pages: list[dict[str, Any]] = []
    with zf:
        names = zf.namelist()
        if suffix in (".docx", ".docm"):
            targets = [n for n in names if n == "word/document.xml"]
            targets += sorted(n for n in names if n.startswith("word/header")
                              or n.startswith("word/footer"))
            for idx, name in enumerate(targets, start=1):
                xml = zf.read(name).decode("utf-8", "replace")
                # 段落结束换行，制表符保留——否则一整篇挤成一行
                xml = xml.replace("</w:p>", "\n").replace("<w:tab/>", "\t")
                text = _clean(_TAG_RE.sub("", xml.replace("<w:br/>", "\n")))
                if text:
                    label = "正文" if name == "word/document.xml" else name.rsplit("/", 1)[-1]
                    pages.append({"page": idx, "text": f"[{label}]\n{text}"})
        elif suffix in (".pptx", ".pptm"):
            slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                            key=lambda n: int(re.findall(r"\d+", n)[-1]))
            for idx, name in enumerate(slides, start=1):
                xml = zf.read(name).decode("utf-8", "replace")
                xml = xml.replace("</a:p>", "\n")
                text = _clean(_TAG_RE.sub("", xml))
                pages.append({"page": idx, "text": text})
        elif suffix in (".xlsx", ".xlsm"):
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                sx = zf.read("xl/sharedStrings.xml").decode("utf-8", "replace")
                # <si> 里可能有多段 <t>，拼起来才是完整单元格
                for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                    shared.append(_TAG_RE.sub("", si))
            sheet_names: dict[str, str] = {}
            try:
                wb = zf.read("xl/workbook.xml").decode("utf-8", "replace")
                for i, m in enumerate(re.finditer(r'<sheet[^>]*name="([^"]+)"', wb), start=1):
                    sheet_names[f"xl/worksheets/sheet{i}.xml"] = m.group(1)
            except KeyError:
                pass
            sheets = sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                            key=lambda n: int(re.findall(r"\d+", n)[-1]))
            for idx, name in enumerate(sheets, start=1):
                xml = zf.read(name).decode("utf-8", "replace")
                lines: list[str] = []
                for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
                    cells: list[str] = []
                    for c in re.findall(r"<c\b([^>]*)>(.*?)</c>", row, re.S):
                        attrs, body = c
                        v = re.search(r"<v>(.*?)</v>", body, re.S)
                        val = v.group(1) if v else ""
                        if 't="s"' in attrs:
                            try:
                                val = shared[int(val)]
                            except (ValueError, IndexError):
                                val = ""
                        elif 't="inlineStr"' in attrs:
                            val = _TAG_RE.sub("", body)
                        cells.append(_TAG_RE.sub("", val).strip())
                    if any(cells):
                        lines.append("\t".join(cells))
                label = sheet_names.get(name, f"sheet{idx}")
                pages.append({"page": idx, "text": f"[{label}]\n" + "\n".join(lines)})
    if not pages:
        return [], "没有可读内容"
    return pages, ""


def _text_pages(path: Path) -> tuple[list[dict[str, Any]], str]:
    raw = path.read_bytes()[: MAX_CHARS * 4]
    text = _decode(raw)
    if path.suffix.lower() in (".csv", ".tsv"):
        try:
            dialect = csv.Sniffer().sniff(text[:4000], delimiters=",\t;")
            rows = list(csv.reader(io.StringIO(text), dialect))[:5000]
            text = "\n".join("\t".join(r) for r in rows)
        except Exception:                            # noqa: BLE001
            pass
    elif path.suffix.lower() in (".html", ".htm"):
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
        text = _TAG_RE.sub("\n", text)
    else:
        text = _TAG_RE.sub("", text) if path.suffix.lower() == ".xml" else text
    return [{"page": 1, "text": _clean(text)}], ""


def extract(path: str | Path) -> dict[str, Any]:
    """抽一份文件的正文。永远返回结构，不抛异常。

    返回 `{ok, pages:[{page,text}], chars, engine, err}`。
    `err` 非空但 `pages` 有内容，表示"抽到了但可能不全"（如扫描件）。
    """
    p = Path(path)
    if not p.exists():
        return {"ok": False, "pages": [], "chars": 0, "engine": "", "err": "源文件已不在"}
    suffix = p.suffix.lower()
    t0 = time.time()
    if suffix == ".pdf":
        pages, err = _pdf_pages(p)
        engine = "pymupdf"
    elif suffix in _OFFICE_EXT:
        pages, err = _zip_pages(p)
        engine = "ooxml"
    elif suffix in _TEXT_EXT:
        pages, err = _text_pages(p)
        engine = "text"
    else:
        pages, err = [], "这类文件不抽正文"
        engine = ""
    total = 0
    clipped = False
    for pg in pages:
        t = pg.get("text") or ""
        if total + len(t) > MAX_CHARS:
            pg["text"] = t[: max(0, MAX_CHARS - total)]
            clipped = True
        total += len(pg.get("text") or "")
    if clipped:
        err = (err + "；" if err else "") + f"正文超过 {MAX_CHARS} 字，已截断"
    chars = sum(len(pg.get("text") or "") for pg in pages)
    return {"ok": bool(chars), "pages": pages, "chars": chars, "engine": engine,
            "err": err, "ms": int((time.time() - t0) * 1000)}


def chunks(pages: list[dict[str, Any]], size: int = CHUNK_CHARS,
           overlap: int = CHUNK_OVERLAP) -> list[dict[str, Any]]:
    """按页切片。不跨页——跨页的片段没法给准确页码。"""
    out: list[dict[str, Any]] = []
    for pg in pages:
        text = (pg.get("text") or "").strip()
        if not text:
            continue
        page = int(pg.get("page") or 1)
        if len(text) <= size:
            out.append({"page": page, "ord": 0, "text": text})
            continue
        step = max(1, size - overlap)
        for i, start in enumerate(range(0, len(text), step)):
            piece = text[start:start + size]
            if len(piece) < 40 and i:
                break
            out.append({"page": page, "ord": i, "text": piece})
            if start + size >= len(text):
                break
    return out


# ────────────────────────────────────────────────────────── 入库
def index_attachment(store, att_id: int, force: bool = False) -> dict[str, Any]:
    """抽一遍并落库。已抽过且不是强制，直接返回旧结果。"""
    c = store.conn()
    row = c.execute(
        "SELECT a.id, a.filename, a.local_path, a.is_expired,"
        "       t.chars AS have_chars, t.engine AS have_engine"
        "  FROM attachment a LEFT JOIN file_text t ON t.att_id=a.id WHERE a.id=?",
        (int(att_id),)).fetchone()
    if not row:
        return {"ok": False, "err": "没有这个文件"}
    if row["have_engine"] and not force:
        return {"ok": True, "chars": row["have_chars"] or 0, "cached": True,
                "engine": row["have_engine"], "err": ""}
    path = (row["local_path"] or "").strip()
    if not path:
        return {"ok": False, "err": "没有本地文件"}
    res = extract(path)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    text = "\n".join(pg.get("text") or "" for pg in res["pages"])
    c.execute(
        "INSERT INTO file_text(att_id, text, pages, chars, engine, err, at)"
        " VALUES(?,?,?,?,?,?,?)"
        " ON CONFLICT(att_id) DO UPDATE SET text=excluded.text, pages=excluded.pages,"
        " chars=excluded.chars, engine=excluded.engine, err=excluded.err, at=excluded.at",
        (int(att_id), text, json.dumps(res["pages"], ensure_ascii=False),
         res["chars"], res["engine"], res["err"], now))
    c.execute("DELETE FROM file_chunk WHERE att_id=?", (int(att_id),))
    for ch in chunks(res["pages"]):
        c.execute("INSERT OR REPLACE INTO file_chunk(att_id, page, ord, text) VALUES(?,?,?,?)",
                  (int(att_id), ch["page"], ch["ord"], ch["text"]))
    c.commit()
    return {"ok": res["ok"], "chars": res["chars"], "engine": res["engine"],
            "err": res["err"], "ms": res.get("ms", 0), "pages": len(res["pages"])}


def index_pending(store, limit: int = 40) -> dict[str, Any]:
    """给还没抽过正文的附件补抽。同步一轮顺便跑，不阻塞采集。"""
    rows = store.conn().execute(
        "SELECT a.id FROM attachment a LEFT JOIN file_text t ON t.att_id=a.id"
        " WHERE t.att_id IS NULL AND a.is_expired=0 AND a.local_path<>''"
        " ORDER BY a.id DESC LIMIT ?", (max(1, min(500, limit)),)).fetchall()
    ok = fail = chars = 0
    for r in rows:
        res = index_attachment(store, int(r["id"]))
        if res.get("ok"):
            ok += 1
            chars += int(res.get("chars") or 0)
        else:
            fail += 1
    return {"tried": len(rows), "ok": ok, "fail": fail, "chars": chars}


def status(store) -> dict[str, Any]:
    c = store.conn()
    one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
    total = one("SELECT COUNT(*) FROM attachment WHERE is_expired=0")
    done = one("SELECT COUNT(*) FROM file_text WHERE chars>0")
    return {"total": total, "indexed": done,
            "pending": max(0, total - done),
            "chars": one("SELECT COALESCE(SUM(chars),0) FROM file_text"),
            "fail": one("SELECT COUNT(*) FROM file_text WHERE chars=0 AND err<>''")}


def search(store, q: str, limit: int = 200) -> dict[int, str]:
    """正文检索，返回 {att_id: 片段}。命中不到就返回空字典（不抛）。"""
    q = (q or "").strip()
    if not q:
        return {}
    c = store.conn()
    out: dict[int, str] = {}
    try:
        rows = c.execute(
            "SELECT rowid, snippet(file_fts, 0, '<<', '>>', '…', 18) AS sn"
            "  FROM file_fts WHERE file_fts MATCH ? LIMIT ?",
            ('"%s"' % q.replace('"', ''), limit)).fetchall()
        for r in rows:
            out[int(r["rowid"])] = r["sn"] or ""
    except Exception:                                # noqa: BLE001
        pass
    if not out:
        rows = c.execute(
            "SELECT att_id, substr(text, max(1, instr(text, ?) - 40), 160) AS sn"
            "  FROM file_text WHERE text LIKE ? LIMIT ?",
            (q, "%" + q.replace("%", "\\%") + "%", limit)).fetchall()
        for r in rows:
            out[int(r["att_id"])] = r["sn"] or ""
    return out


def chunks_of(store, att_id: int) -> list[dict[str, Any]]:
    rows = store.conn().execute(
        "SELECT page, ord, text FROM file_chunk WHERE att_id=? ORDER BY page, ord",
        (int(att_id),)).fetchall()
    return [dict(r) for r in rows]


def best_chunks(store, att_ids: list[int], q: str, k: int = 6) -> list[dict[str, Any]]:
    """从指定文件里挑出与问题最相关的切片。给长文档问答与"引用第几页"用。

    打分只看词命中数加上位置加权，不引入向量——这一步的目的是"挑几段给模型看"，
    不是排序展示；挑错一两段模型也能自己排除。
    """
    if not att_ids:
        return []
    terms = [t for t in re.split(r"[\s,，。？?、]+", q or "") if len(t) >= 2]
    rows = store.conn().execute(
        "SELECT att_id, page, ord, text FROM file_chunk WHERE att_id IN (%s)"
        % ",".join("?" * len(att_ids)), [int(a) for a in att_ids]).fetchall()
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        t = r["text"] or ""
        score = sum(t.count(term) for term in terms) * 2.0
        if r["ord"] == 0:
            score += 0.5                              # 每页开头通常是结论
        if score > 0:
            scored.append((score, dict(r)))
    scored.sort(key=lambda x: (-x[0], x[1]["att_id"], x[1]["page"]))
    return [d for _s, d in scored[:k]]
