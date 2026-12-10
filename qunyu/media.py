"""图片 / 语音 / 视频的内容提取（可选能力）。

群里大量通知是截图、语音、屏幕录制。它们在库里只是 `[图片]`、`[语音 12″]`，
等于永远搜不到"缴费截止"这几个字。

**这里做的是"能接上就接"，不是"自己实现识别"。** OCR 与语音转写都要模型，
本项目不打包模型（exe 会从 37MB 涨到几百 MB）。所以：

- 检测本机有什么引擎，有就用，没有就在界面上说清楚"缺什么、怎么装"；
- 抽取结果与正文走同一条入库路径（file_text / file_chunk / file_fts），
  检索、长文档问答、图片查看器里的"文字层"都直接复用；
- 失败不阻塞任何主流程，只在 `file_text.err` 里留一句人话。

支持的引擎（按优先级）：

| 能力 | 引擎 | 说明 |
|---|---|---|
| OCR | `winsdk`（Windows.Media.Ocr） | Win10+ 自带，中文包在系统语言里 |
| OCR | `pytesseract` | 需要另装 Tesseract 与 chi_sim |
| 语音 | `faster_whisper` | 本地 small 模型，1 分钟语音约 2 秒 |
| 语音 | `vosk` | 更轻，中文模型 40MB |
| 视频 | `ffmpeg` + 上面任一 OCR | 抽 3 帧，取文字最多的一帧 |
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import paths

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff", ".gif"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".amr", ".wma", ".opus"}
VIDEO_EXT = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".flv", ".wmv"}


# ────────────────────────────────────────────────────────── 能力探测
def _has(mod: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


def ocr_engine() -> str:
    if _has("winsdk.windows.media.ocr"):
        return "winsdk"
    if _has("pytesseract"):
        return "pytesseract"
    return ""


def asr_engine() -> str:
    if _has("faster_whisper"):
        return "faster_whisper"
    if _has("vosk"):
        return "vosk"
    return ""


def ffmpeg() -> str:
    return shutil.which("ffmpeg") or ""


def available() -> dict[str, Any]:
    """给界面用：哪几项能用、不能用时缺什么。"""
    ocr, asr, ff = ocr_engine(), asr_engine(), ffmpeg()
    return {
        "ocr": {"ok": bool(ocr), "engine": ocr,
                "hint": "" if ocr else "装 pytesseract + Tesseract（含 chi_sim）后重启即可"},
        "asr": {"ok": bool(asr), "engine": asr,
                "hint": "" if asr else "装 faster-whisper 或 vosk 后重启即可"},
        "video": {"ok": bool(ff and ocr), "engine": "ffmpeg" if ff else "",
                  "hint": "" if ff and ocr else ("缺 ffmpeg" if not ff else "缺 OCR 引擎")},
    }


# ────────────────────────────────────────────────────────── OCR
def _ocr_winsdk(path: Path) -> str:
    """Windows 自带 OCR。异步 API 要自己转同步，winsdk 的 await 不能直接调。"""
    import asyncio

    from winsdk.windows.graphics.imaging import BitmapDecoder, SoftwareBitmap  # noqa: PLC0415
    from winsdk.windows.media.ocr import OcrEngine                        # noqa: PLC0415
    from winsdk.windows.storage import FileAccessMode, StorageFile         # noqa: PLC0415
    from winsdk.windows.globalization import Language                     # noqa: PLC0415

    async def run() -> str:
        f = await StorageFile.get_file_from_path_async(str(path))
        stream = await f.open_async(FileAccessMode.READ)
        decoder = await BitmapDecoder.create_async(stream)
        bmp = await decoder.get_software_bitmap_async()
        engine = OcrEngine.try_create_from_language(Language("zh-Hans"))
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return ""
        result = await engine.recognize_async(bmp)
        return "\n".join(line.text for line in result.lines)

    return asyncio.run(run())


def _ocr_tesseract(path: Path) -> str:
    import pytesseract                                        # noqa: PLC0415
    from PIL import Image                                     # noqa: PLC0415

    with Image.open(path) as im:
        # 通知截图常是深色模式，反色后识别率明显更高
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        return pytesseract.image_to_string(im, lang="chi_sim+eng")


def ocr_image(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {"ok": False, "text": "", "engine": "", "err": "文件不在"}
    engine = ocr_engine()
    if not engine:
        return {"ok": False, "text": "", "engine": "",
                "err": "本机没有 OCR 引擎（装 pytesseract 或 winsdk）"}
    t0 = time.time()
    try:
        text = (_ocr_winsdk if engine == "winsdk" else _ocr_tesseract)(p)
    except Exception as exc:                                  # noqa: BLE001
        return {"ok": False, "text": "", "engine": engine,
                "err": f"OCR 失败：{type(exc).__name__}: {exc}"[:200]}
    text = (text or "").strip()
    return {"ok": bool(text), "text": text, "engine": engine,
            "err": "" if text else "没识别出文字",
            "ms": int((time.time() - t0) * 1000)}


def ocr_pdf(path: str | Path, max_pages: int = 8) -> dict[str, Any]:
    """扫描件 PDF：渲染成图再 OCR。只做前几页——整本扫太慢，也没必要。"""
    p = Path(path)
    if not ocr_engine():
        return {"ok": False, "pages": [], "err": "本机没有 OCR 引擎"}
    try:
        import pymupdf                                          # noqa: PLC0415
    except ImportError:
        return {"ok": False, "pages": [], "err": "缺 pymupdf"}
    out: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="qy-ocr-") as td:
        try:
            doc = pymupdf.open(p)
        except Exception as exc:                                # noqa: BLE001
            return {"ok": False, "pages": [], "err": f"PDF 打不开：{exc}"[:120]}
        try:
            for i, page in enumerate(doc, start=1):
                if i > max_pages:
                    break
                pix = page.get_pixmap(dpi=180)
                img = Path(td) / f"p{i}.png"
                pix.save(img)
                res = ocr_image(img)
                if res.get("text"):
                    out.append({"page": i, "text": res["text"]})
        finally:
            doc.close()
    chars = sum(len(x["text"]) for x in out)
    return {"ok": bool(chars), "pages": out, "err": "" if chars else "没识别出文字"}


# ────────────────────────────────────────────────────────── 语音 / 视频
def transcribe(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {"ok": False, "text": "", "engine": "", "err": "文件不在"}
    engine = asr_engine()
    if not engine:
        return {"ok": False, "text": "", "engine": "",
                "err": "本机没有语音识别引擎（装 faster-whisper 或 vosk）"}
    t0 = time.time()
    try:
        if engine == "faster_whisper":
            from faster_whisper import WhisperModel               # noqa: PLC0415
            model = _FW_MODEL.get("m")
            if model is None:
                model = WhisperModel("small", device="cpu", compute_type="int8")
                _FW_MODEL["m"] = model
            segs, _info = model.transcribe(str(p), language="zh", vad_filter=True)
            text = "".join(s.text for s in segs).strip()
        else:
            import json as _json                                   # noqa: PLC0415
            import vosk                                            # noqa: PLC0415
            import wave                                            # noqa: PLC0415
            model = _VOSK_MODEL.get("m")
            if model is None:
                from .config import Config                          # noqa: PLC0415
                model_dir = (Config.load().data.get("media") or {}).get("vosk_dir") or "model"
                model = vosk.Model(model_dir)
                _VOSK_MODEL["m"] = model
            wf = wave.open(str(p), "rb")
            rec = vosk.KaldiRecognizer(model, wf.getframerate())
            parts = []
            while True:
                data = wf.readframes(4000)
                if not data:
                    break
                if rec.AcceptWaveform(data):
                    parts.append(_json.loads(rec.Result()).get("text", ""))
            parts.append(_json.loads(rec.FinalResult()).get("text", ""))
            text = " ".join(x for x in parts if x).strip()
    except Exception as exc:                                      # noqa: BLE001
        return {"ok": False, "text": "", "engine": engine,
                "err": f"转写失败：{type(exc).__name__}: {exc}"[:200]}
    return {"ok": bool(text), "text": text, "engine": engine,
            "err": "" if text else "没识别出内容",
            "ms": int((time.time() - t0) * 1000)}


_FW_MODEL: dict[str, Any] = {}
_VOSK_MODEL: dict[str, Any] = {}


def video_frames(path: str | Path, n: int = 3) -> dict[str, Any]:
    """抽 3 帧做 OCR，取文字最多的一张。返回 {ok, text, at, err}。"""
    p = Path(path)
    exe = ffmpeg()
    if not exe:
        return {"ok": False, "text": "", "at": 0, "err": "缺 ffmpeg"}
    if not ocr_engine():
        return {"ok": False, "text": "", "at": 0, "err": "缺 OCR 引擎"}
    dur = _duration(p)
    if not dur:
        return {"ok": False, "text": "", "at": 0, "err": "读不出时长"}
    best = {"ok": False, "text": "", "at": 0, "err": ""}
    with tempfile.TemporaryDirectory(prefix="qy-frame-") as td:
        for i, frac in enumerate((0.15, 0.5, 0.85)):             # noqa: B007
            at = max(1.0, dur * frac)
            img = Path(td) / f"f{i}.png"
            try:
                subprocess.run(
                    [exe, "-v", "error", "-ss", f"{at:.1f}", "-i", str(p),
                     "-frames:v", "1", "-y", str(img)],
                    check=False, timeout=25,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    # 窗口化 exe 里不带这个会弹黑框，抽三帧就弹三次
                    creationflags=paths.child_flags())
            except (subprocess.TimeoutExpired, OSError):
                continue
            if not img.exists():
                continue
            res = ocr_image(img)
            if len(res.get("text") or "") > len(best["text"]):
                best = {"ok": True, "text": res["text"], "at": int(at), "err": ""}
    if not best["ok"]:
        best["err"] = "抽帧里没识别出文字"
    return best


def _duration(path: Path) -> float:
    exe = shutil.which("ffprobe")
    if not exe:
        return 0.0
    try:
        out = subprocess.run(
            [exe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=20, check=False,
            creationflags=paths.child_flags()).stdout
        return float((out or "0").strip() or 0)
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return 0.0


# ────────────────────────────────────────────────────────── 入库
def enrich_attachment(store, att_id: int, force: bool = False) -> dict[str, Any]:
    """对一份附件跑 OCR / 转写 / 抽帧，并把结果写进 file_text。

    与 textract.index_attachment 共用同一张表：正文和 OCR 文本对检索来说
    没有区别，分开存只会让"搜不到"多一个原因。
    """
    from . import textract                                       # noqa: PLC0415

    c = store.conn()
    row = c.execute("SELECT id, filename, local_path, is_expired FROM attachment WHERE id=?",
                    (int(att_id),)).fetchone()
    if not row:
        return {"ok": False, "err": "没有这个文件"}
    p = Path((row["local_path"] or "").strip())
    if not p.exists():
        return {"ok": False, "err": "源文件已不在"}
    suffix = p.suffix.lower()
    t0 = time.time()
    if suffix in IMAGE_EXT:
        res = ocr_image(p)
        pages = [{"page": 1, "text": res.get("text") or ""}]
        engine = "ocr:" + (res.get("engine") or "")
    elif suffix == ".pdf":
        # 先看有没有文字层；有就不 OCR
        base = textract.extract(p)
        if base["chars"] > 60:
            return {"ok": False, "err": "这份 PDF 已经有文字层，不需要 OCR"}
        res = ocr_pdf(p)
        pages = res.get("pages") or []
        engine = "ocr:pymupdf"
    elif suffix in AUDIO_EXT:
        res = transcribe(p)
        pages = [{"page": 1, "text": res.get("text") or ""}]
        engine = "asr:" + (res.get("engine") or "")
    elif suffix in VIDEO_EXT:
        res = video_frames(p)
        pages = [{"page": 1, "text": res.get("text") or ""}]
        engine = "vlm:" + str(res.get("at") or 0)
    else:
        return {"ok": False, "err": "这类文件不做识别"}
    if not res.get("ok"):
        return {"ok": False, "err": res.get("err") or "没识别出内容", "engine": engine}

    text = "\n".join(pg.get("text") or "" for pg in pages)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    have = c.execute("SELECT text FROM file_text WHERE att_id=?", (int(att_id),)).fetchone()
    if have and (have["text"] or "") and not force:
        text = (have["text"] or "") + "\n" + text
    c.execute(
        "INSERT INTO file_text(att_id, text, pages, chars, engine, err, at)"
        " VALUES(?,?,?,?,?,?,?) ON CONFLICT(att_id) DO UPDATE SET"
        " text=excluded.text, pages=excluded.pages, chars=excluded.chars,"
        " engine=excluded.engine, err=excluded.err, at=excluded.at",
        (int(att_id), text, json.dumps(pages, ensure_ascii=False),
         len(text), engine, "", now))
    c.execute("DELETE FROM file_chunk WHERE att_id=?", (int(att_id),))
    for ch in textract.chunks(pages):
        c.execute("INSERT OR REPLACE INTO file_chunk(att_id, page, ord, text) VALUES(?,?,?,?)",
                  (int(att_id), ch["page"], ch["ord"], ch["text"]))
    c.commit()
    return {"ok": True, "chars": len(text), "engine": engine,
            "ms": int((time.time() - t0) * 1000)}


def enrich_pending(store, limit: int = 6) -> dict[str, Any]:
    """给图片/语音/视频补一轮识别。同步循环里调用，一次只跑几份。

    只挑"引擎能处理、且还没识别过"的：图片看 file_text 有没有 ocr 结果，
    语音看有没有 asr 结果。已经抽过文字的一律跳过，避免每轮重复烧 CPU。
    """
    caps = available()
    exts: list[str] = []
    if caps["ocr"]["ok"]:
        exts += sorted(IMAGE_EXT)
        exts.append(".pdf")
    if caps["asr"]["ok"]:
        exts += sorted(AUDIO_EXT)
    if caps["video"]["ok"]:
        exts += sorted(VIDEO_EXT)
    if not exts:
        return {"tried": 0, "ok": 0, "fail": 0}

    c = store.conn()
    # 按后缀在 Python 里筛（SQLite 没有正则），限制扫描量，避免每轮全表翻
    cand = c.execute(
        "SELECT a.id, a.filename FROM attachment a"
        " WHERE a.is_expired=0 AND a.local_path<>''"
        "   AND a.id NOT IN (SELECT att_id FROM file_text"
        "                     WHERE engine LIKE 'ocr:%' OR engine LIKE 'asr:%'"
        "                        OR engine LIKE 'vlm:%')"
        " ORDER BY a.id DESC LIMIT 400").fetchall()
    want = set(exts)
    rows = [r for r in cand
            if Path(r["filename"] or "").suffix.lower() in want][:max(1, min(40, limit))]

    ok = fail = 0
    for r in rows:
        res = enrich_attachment(store, int(r["id"]))
        if res.get("ok"):
            ok += 1
        else:
            fail += 1
    return {"tried": len(rows), "ok": ok, "fail": fail}
