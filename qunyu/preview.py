"""把资料库里的文件读成"能在窗口里直接看"的内容。

只读、不写、不改原文件。Office 文档用 zipfile + 正则解，不引入 python-docx /
openpyxl / python-pptx——exe 已经 18MB，再加三个库换来的只是"能看清字"，
不值当。排版还原不了，但群文件 99% 的用途是"看看里面写了啥"，纯文本够了。

图片/PDF/音视频不在这里处理，直接由 HTTP 端点带 Range 流出去，交给浏览器渲染。
"""

from __future__ import annotations

import csv
import html
import io
import re
import struct
import zipfile
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif"}
VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".flv", ".wmv"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".amr", ".wma", ".opus"}
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".log", ".json", ".xml", ".yml", ".yaml", ".ini",
    ".conf", ".cfg", ".sql", ".sh", ".bat", ".ps1", ".py", ".js", ".ts", ".css",
    ".html", ".htm", ".java", ".c", ".cpp", ".h", ".hpp", ".go", ".rs", ".php",
    ".rb", ".toml", ".srt", ".ass", ".lrc", ".tex",
}
SHEET_EXTS = {".xlsx", ".xlsm", ".csv", ".tsv"}
DOC_EXTS = {".docx", ".docm"}
SLIDE_EXTS = {".pptx", ".pptm"}
LEGACY_OFFICE = {".doc", ".xls", ".ppt", ".wps", ".et", ".dps"}

MAX_READ = 8 * 1024 * 1024      # 单个文件最多读 8MB 进内存
MAX_CHARS = 300_000             # 纯文本最多显示 30 万字符
MAX_ROWS = 300
MAX_COLS = 16
MAX_SLIDES = 80


def _ole_stream(raw: bytes, stream_name: str) -> bytes | None:
    """从 OLE 复合文档（.doc/.xls/.ppt 都是）里读出指定流。

    不引 olefile：那个库对打包不友好，而读一个流用标准库几十行就够。
    只读长流（>= 4096 字节走常规扇区）；正文都在长流里，短流（目录/属性）
    用不上，直接略过。
    """
    if len(raw) < 512 or raw[:8] != bytes.fromhex("d0cf11e0a1b11ae1"):
        return None
    sec_shift = struct.unpack_from("<H", raw, 30)[0]
    sec_size = 1 << sec_shift
    num_sat = struct.unpack_from("<I", raw, 44)[0]
    first_dir = struct.unpack_from("<I", raw, 48)[0]
    first_msat = struct.unpack_from("<I", raw, 60)[0]

    def sector(i: int) -> bytes:
        return raw[512 + i * sec_size:512 + (i + 1) * sec_size]

    sat: list[int] = []
    msat = list(struct.unpack_from("<109I", raw, 76))
    n = first_msat
    for _ in range(4096):
        if n >= 0xFFFFFFFE:
            break
        sec = sector(n)
        ids = struct.unpack("<" + "I" * (sec_size // 4), sec)
        msat.extend(ids)
        n = ids[-1]
    for sid in msat[:num_sat]:
        if sid >= 0xFFFFFFFE:
            continue
        sat.extend(struct.unpack("<" + "I" * (sec_size // 4), sector(sid)))

    def chain(start: int) -> list[int]:
        out: list[int] = []
        s = start
        for _ in range(100000):
            if s >= len(sat) or s >= 0xFFFFFFFC:
                break
            out.append(s)
            s = sat[s]
            if s == 0xFFFFFFFD:
                break
        return out

    dir_data = b"".join(sector(i) for i in chain(first_dir))
    for off in range(0, len(dir_data), 128):
        e = dir_data[off:off + 128]
        name_len = struct.unpack_from("<H", e, 64)[0]
        if name_len < 2:
            continue
        ename = e[:name_len - 2].decode("utf-16-le", "ignore")
        if ename != stream_name:
            continue
        start = struct.unpack_from("<I", e, 116)[0]
        size = struct.unpack_from("<I", e, 120)[0]
        if size < 4096 or start >= 0xFFFFFFFC:
            return None
        return b"".join(sector(i) for i in chain(start))[:size]
    return None


def _doc_text(path: Path) -> str:
    """抽出旧版 .doc 的正文文字。

    .doc 是 OLE 复合文档，正文文字在 WordDocument 流里。对中文文档，
    文字以 UTF-16LE 存储，FIB 里的 fcMin/fcMac 标出正文起止（单段、无复杂
    分页的文档基本都落在这个区间）。表格单元格、域之间用 \\x07 分隔。
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    wd = _ole_stream(raw, "WordDocument")
    if not wd or len(wd) < 0x20:
        return ""
    fc_min = struct.unpack_from("<I", wd, 0x18)[0]
    fc_mac = struct.unpack_from("<I", wd, 0x1C)[0]
    if not (0 < fc_min < fc_mac <= len(wd)):
        return ""
    seg = wd[fc_min:fc_mac]
    # 优先按 UTF-16LE 解（中文 doc）；如果解出来几乎全是乱码，退回 CP1252。
    text = seg.decode("utf-16-le", "ignore")
    han = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    if han == 0 and len(text) > 40:
        text = seg.decode("cp1252", "ignore")
    # Word 里的单元格/域分隔符，拍成换行和制表，肉眼更接近原表。
    text = text.replace("\x07", "\t").replace("\x0b", "\n")
    text = text.replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    # 去掉纯控制字符，只留可见字符和常用标点
    text = re.sub(r"[\x00-\x08\x0c\x0e-\x1f]", "", text)
    return text.strip()


def _xls_text(path: Path) -> str:
    """抽出旧版 .xls 的单元格文字。

    正路是解析 BIFF8 的 SST（共享字符串表）——所有单元格文字都集中在那里，
    一次性读完就是整张表的正文，不用去追每个 Cell 记录。SST 里每条是
    XLUnicodeRichExtendedString：2 字节字符数 + 1 字节标志 + 可选 rich/ext
    扩展 + 定长 UTF-16LE 字符。抓不到 SST 就返回空串，调用方如实说读不了。
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    wb = _ole_stream(raw, "Workbook") or _ole_stream(raw, "Book")
    if not wb:
        return ""
    # 扫记录，找 SST (0x00FC)
    strings: list[str] = []
    pos, n = 0, len(wb)
    while pos + 4 <= n:
        rec_type = struct.unpack_from("<H", wb, pos)[0]
        rec_len = struct.unpack_from("<H", wb, pos + 2)[0]
        body = wb[pos + 4:pos + 4 + rec_len]
        if rec_type == 0x00FC and rec_len >= 8:
            # cstTotal(4) + cstUnique(4)，后面跟字符串
            total = struct.unpack_from("<I", body, 0)[0]
            p = 8
            for _ in range(min(total, 5000)):
                if p + 3 > len(body):
                    break
                cch = struct.unpack_from("<H", body, p)[0]
                flags = body[p + 2]
                p += 3
                # 高位 rich(1) / ext(1) 各占 2/4 字节，跟着跳过
                if flags & 0x08:
                    p += 2
                if flags & 0x04:
                    p += 4
                if cch == 0:
                    strings.append("")
                    continue
                nbytes = cch * (2 if flags & 0x01 else 1)
                if p + nbytes > len(body):
                    break
                seg = body[p:p + nbytes]
                s = seg.decode("utf-16-le" if flags & 0x01 else "cp1252", "ignore")
                strings.append(s)
                p += nbytes
            break
        pos += 4 + rec_len
    if not strings:
        return ""
    # 去重（SST 里同一串只存一次，但单元格可能重复引用；这里只是展示正文，
    # 保留顺序、去紧邻重复的"样式占位"串）
    out: list[str] = []
    for s in strings:
        s = s.replace("\x00", "").strip()
        if not s:
            continue
        if out and out[-1] == s:
            continue
        out.append(s)
    return " ".join(out)[:MAX_CHARS].strip()


def _pdf_doc(path: Path):
    """打开 PDF。没装 PyMuPDF 就返回 None，让前端退回 iframe。"""
    try:
        import pymupdf                                    # noqa: PLC0415
    except ImportError:
        try:
            import fitz as pymupdf                        # noqa: PLC0415
        except ImportError:
            return None
    try:
        doc = pymupdf.open(str(path))
    except Exception:                                     # noqa: BLE001
        return None
    if getattr(doc, "needs_pass", False):
        doc.close()
        return None
    return doc


def pdf_pages(path: Path) -> int:
    doc = _pdf_doc(path)
    if doc is None:
        return 0
    try:
        return doc.page_count
    finally:
        doc.close()


def render_pdf(path: Path, page: int = 1, width: int = 1200) -> tuple[bytes, int]:
    """把第 page 页（1 起）渲染成 PNG。返回 (png 字节, 总页数)。

    不用 <iframe> 直接塞 PDF：某些内嵌内核（含部分 WebView2 配置）在子框架里
    不加载 PDF 插件，只留一块黑。自己渲染成图就一定能看见。
    """
    doc = _pdf_doc(path)
    if doc is None:
        raise RuntimeError("这个 PDF 打不开（可能加密，或没有可用的渲染器）")
    try:
        total = doc.page_count
        idx = min(max(int(page) - 1, 0), total - 1)
        p = doc.load_page(idx)
        zoom = min(max(width, 200), 2400) / max(p.rect.width, 1.0)
        pix = p.get_pixmap(matrix=_matrix(zoom))
        return pix.tobytes("png"), total
    finally:
        doc.close()


def _matrix(zoom: float):
    import pymupdf
    return pymupdf.Matrix(zoom, zoom)


def kind_of(path: Path) -> str:
    """粗略判断这个文件能不能在窗口里渲染。"""
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in SHEET_EXTS or ext in DOC_EXTS or ext in SLIDE_EXTS:
        return "office"
    if ext in TEXT_EXTS:
        return "text"
    return "binary"


def _unescape(s: str) -> str:
    return html.unescape(s or "")


def _plain(xml: str) -> str:
    """去掉所有标签，保留文字。段落/换行/制表先转成可见字符。"""
    xml = xml.replace("</w:tc>", "\t")
    xml = xml.replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return _unescape(xml)


def _attr(attrs: str, name: str) -> str:
    m = re.search(rf'\b{name}="([^"]*)"', attrs or "")
    return m.group(1) if m else ""


def _col_index(ref: str) -> int:
    """A1 → 0，AB12 → 27。"""
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return max(n - 1, 0)


def _trim_row(cells: list[str]) -> list[str]:
    while cells and not cells[-1].strip():
        cells.pop()
    return cells


def _head(path: Path, limit: int = MAX_READ) -> bytes:
    """只读前 limit 字节。别用 read_bytes()——一个 200MB 的日志会直接把内存吃掉。"""
    with path.open("rb") as f:
        return f.read(limit)


def read_text(path: Path) -> dict[str, Any]:
    """纯文本：优先 utf-8，再退 GB18030（群里转发的表格常是 GBK）。"""
    raw = _head(path)
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    cut = len(text) > MAX_CHARS
    return {
        "kind": "text",
        "format": path.suffix.lower().lstrip("."),
        "text": text[:MAX_CHARS],
        "truncated": cut,
        "note": "" if not cut else f"文件较大，只显示前 {MAX_CHARS} 个字符",
    }


def _docx(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if "word/document.xml" not in names:
            return {"kind": "binary", "note": "这个 docx 里没找到正文，可能不是标准 Word 文档。"}
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    text = _plain(xml)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    cut = len(text) > MAX_CHARS
    return {
        "kind": "text",
        "format": "docx",
        "text": text[:MAX_CHARS],
        "truncated": cut,
        "note": "Word 正文（纯文本预览，图片和排版不还原）",
    }


def _sheet_names(z: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/workbook.xml" not in names:
        return []
    try:
        xml = z.read("xl/workbook.xml").decode("utf-8", "replace")
    except OSError:
        return []
    return [_unescape(_attr(a, "name")) for a in re.findall(r"<sheet\b([^>]*)>", xml)]


_CELL = re.compile(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", re.S)
_ROW = re.compile(r"<row\b([^>]*?)>(.*?)</row>", re.S)
_VAL = re.compile(r"<v>(.*?)</v>", re.S)
_INLINE = re.compile(r"<t[^>]*>(.*?)</t>", re.S)


def _xlsx_rows(xml: str, shared: list[str]) -> list[list[str]]:
    rows: list[list[str]] = []
    for rm in _ROW.finditer(xml):
        body = rm.group(2)
        if not body:
            continue
        cells: dict[int, str] = {}
        for cm in _CELL.finditer(body):
            attrs, inner = cm.group(1), cm.group(2) or ""
            t = _attr(attrs, "t")
            if t == "inlineStr":
                val = "".join(_INLINE.findall(inner))
            else:
                vm = _VAL.search(inner)
                val = vm.group(1) if vm else ""
                if t == "s":
                    try:
                        val = shared[int(val)]
                    except (ValueError, IndexError):
                        val = ""
            cells[_col_index(_attr(attrs, "r"))] = _unescape(val)
        if cells:
            width = max(cells) + 1
            rows.append(_trim_row([cells.get(i, "") for i in range(min(width, MAX_COLS))]))
        else:
            rows.append([])
        if len(rows) >= MAX_ROWS:
            break
    return rows


def _xlsx(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            s = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            for si in re.findall(r"<si>(.*?)</si>", s, re.S):
                shared.append("".join(_INLINE.findall(si)) if "<t" in si else "")
        files = sorted(
            (n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)),
        )
        titles = _sheet_names(z, names)
        sheets = []
        for i, f in enumerate(files[:6]):
            xml = z.read(f).decode("utf-8", "replace")
            sheets.append({
                "name": titles[i] if i < len(titles) else f"Sheet{i + 1}",
                "rows": _xlsx_rows(xml, shared),
            })
    if not sheets:
        return {"kind": "binary", "note": "这个表格里没找到工作表。"}
    return {"kind": "sheet", "format": "xlsx", "sheets": sheets,
            "note": "表格预览（公式显示为缓存值，样式不还原）"}


def _csv(path: Path) -> dict[str, Any]:
    raw = _head(path)
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel_tab if path.suffix.lower() == ".tsv" else csv.excel
    rows = []
    for i, row in enumerate(csv.reader(io.StringIO(text), dialect)):
        if i >= MAX_ROWS:
            break
        rows.append(_trim_row([c[:400] for c in row[:MAX_COLS]]))
    return {"kind": "sheet", "format": path.suffix.lower().lstrip("."),
            "sheets": [{"name": path.name, "rows": rows}], "note": ""}


def _pptx(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        slides = sorted(
            (n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)),
        )
        out = []
        for i, n in enumerate(slides[:MAX_SLIDES]):
            xml = z.read(n).decode("utf-8", "replace")
            texts = [_unescape(re.sub(r"<[^>]+>", "", t))
                     for t in re.findall(r"<a:t>(.*?)</a:t>", xml, re.S)]
            out.append({"index": i + 1,
                        "text": "\n".join(t for t in texts if t.strip())})
    body = "\n\n".join(f"—— 第 {s['index']} 页 ——\n{s['text']}" for s in out)
    cut = len(body) > MAX_CHARS
    return {
        "kind": "text",
        "format": "pptx",
        "text": body[:MAX_CHARS],
        "truncated": cut,
        "note": f"幻灯片文字（共 {len(slides)} 页，图形和版式不还原）",
    }


def pdf_text(path: Path, max_chars: int = 6000) -> str:
    """抽出 PDF 的文字，给 AI 读。

    和渲染不同：渲染是为了让人看见版式，这里只要能读到字。扫图版 PDF
    抽不出文字（没有 OCR），返回空串，调用方据此告诉模型"这个读不了"。
    """
    doc = _pdf_doc(path)
    if doc is None:
        return ""
    try:
        parts: list[str] = []
        total = 0
        for page in doc:
            try:
                t = page.get_text("text") or ""
            except Exception:                             # noqa: BLE001
                continue
            if not t.strip():
                continue
            parts.append(t)
            total += len(t)
            if total >= max_chars:
                break
        return "".join(parts)[:max_chars]
    finally:
        doc.close()


def describe(path: Path) -> dict[str, Any]:
    """返回前端能直接渲染的结构。出错也返回结构，不抛异常。"""
    ext = path.suffix.lower()
    kind = kind_of(path)
    if kind in ("image", "pdf", "video", "audio"):
        out: dict[str, Any] = {"kind": kind, "format": ext.lstrip(".")}
        if kind == "pdf":
            n = pdf_pages(path)
            out["pages"] = n
            # 有渲染器就逐页出图，没有就让前端用 iframe 试一把
            out["render"] = "image" if n else "iframe"
            if not n:
                out["note"] = "没装 PDF 渲染器，尝试用内置查看器打开；空白的话请用系统程序。"
        return out
    try:
        if ext in LEGACY_OFFICE:
            if ext == ".doc":
                text = _doc_text(path)
                if text:
                    return {"kind": "text", "format": "doc", "text": text[:MAX_CHARS],
                            "truncated": len(text) > MAX_CHARS,
                            "note": "旧版 Word 正文（纯文本，版式不还原）"}
                return {"kind": "binary", "format": "doc",
                        "note": "这个 .doc 读不出文字，请用系统程序打开。"}
            if ext == ".xls":
                text = _xls_text(path)
                if text:
                    return {"kind": "text", "format": "xls", "text": text[:MAX_CHARS],
                            "note": "旧版 Excel 文字（尽力提取，版式不还原）"}
                return {"kind": "binary", "format": "xls",
                        "note": "这个 .xls 读不出文字，请用系统程序打开。"}
            return {"kind": "binary", "format": ext.lstrip("."),
                    "note": "旧版 Office 格式（二进制），窗口里解不开，请用系统程序打开。"}
        if ext in DOC_EXTS:
            return _docx(path)
        if ext in SHEET_EXTS:
            return _csv(path) if ext in (".csv", ".tsv") else _xlsx(path)
        if ext in SLIDE_EXTS:
            return _pptx(path)
        if kind == "text":
            return read_text(path)
        size = path.stat().st_size
        return {"kind": "binary", "format": ext.lstrip("."),
                "note": f"这个格式（{ext or '无扩展名'}，{size} 字节）没法在窗口里预览。"}
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        return {"kind": "binary", "note": f"读取失败：{exc}"}
