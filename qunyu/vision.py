"""图片识别：把图里的文字取出来，能配视觉模型时再让它描述画面。

**为什么要自己探测引擎。** 群里绝大多数"通知"是截图：缴费码、课表、名单、
二维码旁边的说明。它们在库里只是 `[图片]`，搜"缴费截止"永远搜不到。
把图里的字取出来并进检索，这些截图才算真正进了知识库。

**三个引擎，按"装了就用、没装就退"排优先级：**

| 引擎 | 依赖 | 说明 |
|---|---|---|
| `winsdk` | pip 装 winsdk | 直接调 Windows.Media.Ocr，最快 |
| `pytesseract` | 另装 Tesseract + chi_sim | 识别率好，但要装东西 |
| `winps` | **无**（系统自带 PowerShell） | 零依赖兜底，本项目默认走这条 |

`winps` 这条是关键：Windows 10/11 自带 OCR 引擎和中文语言包，PowerShell 能直接
调 WinRT，于是"装完就能用"和"exe 不变大"两个目标同时成立。脚本见
`qunyu/win_ocr.ps1`，一次进程处理整批图（单次启动约 300ms，逐张启动会拖垮体验）。

**识别质量要说实话。** 系统 OCR 对**小字**很吃力，界面截图里 12px 的中文经常
认错（"产物"→"产土殇"）。所以：① 识别前把图放大 2 倍再识别，明显更准；
② 结果原样存，界面标注"识别可能有误差"；③ 不拿它当唯一证据——
答案里图片文字和聊天原文分开列，谁说的清清楚楚。
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import paths

CJK = r"\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"


# ────────────────────────────────────────────────────────── 引擎探测
def _has(mod: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


def _ps_script() -> Path:
    return paths.resource("win_ocr.ps1")


def _tail(path: Path, limit: int = 300) -> str:
    """读子进程 stderr 的尾部。PowerShell 的真正原因常压在最后几行。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    # PowerShell 在中文系统上按 GBK 输出，先按 UTF-8 试，坏了再退 GBK
    for enc in ("utf-8", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    text = " ".join(text.split())
    return text[-limit:] if text else ""


def _winps_ok() -> bool:
    return sys.platform == "win32" and _ps_script().exists()


def engine() -> str:
    if _has("winsdk.windows.media.ocr"):
        return "winsdk"
    if _has("pytesseract"):
        return "pytesseract"
    if _winps_ok():
        return "winps"
    return ""


def available() -> dict[str, Any]:
    eng = engine()
    hint = ""
    if not eng:
        hint = "本机没有可用的 OCR：Windows 10+ 一般自带，非 Windows 需要装 pytesseract"
    return {"ok": bool(eng), "engine": eng, "hint": hint,
            "scale": 2.0, "vision": bool(_vision_conf().get("ready"))}


# ────────────────────────────────────────────────────────── 文本清洗
def clean(text: str) -> str:
    """收拾 OCR 输出。

    系统 OCR 会在汉字之间插空格（"今 日 待 办"），不清掉的话检索"今日"命中不了，
    而这两个字在界面上看着是连着的——这种"看得见却搜不到"最难解释。
    """
    if not text:
        return ""
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    # 汉字与汉字之间的空白（**包括换行**）直接去掉。系统 OCR 会在字间插空格
    # （"今 日 待 办"），窄截图还会把一个词拆到两行（"缴" / "费"）。不合并的话
    # 检索"今日""缴费"永远命中不了，而界面上看着是连着的——这种"看得见却搜不到"
    # 最难解释。代价是原文的分行没了，可这段文字主要给检索和提示词用，
    # 保住"搜得到"比保住"排版"要紧。
    t = re.sub(rf"(?<=[{CJK}])\s+(?=[{CJK}])", "", t)
    # 汉字与中文标点之间的空白
    t = re.sub(rf"\s+(?=[，。！？、；：）》】」』”’])", "", t)
    t = re.sub(rf"(?<=[（《【「『“‘])\s+", "", t)
    # 行尾行首的零星空格保留一个，方便阅读
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def usable(text: str, min_chars: int = 4) -> bool:
    """这段识别结果值不值得存。

    210px 的缩略图经常只认出一两个字（"色"、"元"），存进去只会污染检索，
    还让用户以为"这张图就这些内容"。
    """
    t = re.sub(r"[\s\W_]+", "", text or "")
    return len(t) >= min_chars


# ────────────────────────────────────────────────────────── OCR
def _run_winps(files: list[Path], scale: float) -> dict[str, dict[str, Any]]:
    """一次 PowerShell 进程识别整批。返回 {原始路径: 结果}。

    送进去的是**复制到临时目录后的短名副本**，不是原路径。原因是 WinRT 的
    `GetFileFromPathAsync` 对长路径/中文路径会偶发报
    「指定的路径过长，超过了最大长度 -446631480」——同一个文件重跑一次又好，
    极难复现。复制一份代价很小（识别本身才是瓶颈），换来的是稳定。
    """
    if not files:
        return {}
    out: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="qy-ocr-") as td:
        lst = Path(td) / "in.txt"
        res = Path(td) / "out.jsonl"
        alias: dict[str, str] = {}
        lines: list[str] = []
        for i, src in enumerate(files):
            suffix = (src.suffix or ".img").lower()
            if suffix not in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"):
                suffix = ".png"
            dst = Path(td) / f"p{i}{suffix}"
            try:
                dst.write_bytes(src.read_bytes())
            except OSError:
                continue
            alias[str(dst)] = str(src)
            lines.append(str(dst))
        if not lines:
            return {}
        lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
        errf = Path(td) / "err.txt"
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(_ps_script()), "-List", str(lst), "-Out", str(res),
               "-Scale", str(scale)]
        flags = paths.child_flags()
        rc = None
        try:
            # stderr 落到文件而不是 DEVNULL：脚本没产出结果时，原因就在这几行里
            # （执行策略被组策略覆盖、语言包没装、WinRT 类型没注册……）。
            # 全丢掉的话现场只剩"识别进程没有产出结果"，等于什么都没说。
            with errf.open("wb") as eh:
                # 和 ffmpeg 共用一把锁：两边同时起进程，打包版会莫名失败
                with paths.proc_lock():
                    cp = subprocess.run(cmd, check=False,
                                        timeout=60 + 4 * len(files),
                                        stdout=subprocess.DEVNULL, stderr=eh,
                                        creationflags=flags, env=paths.child_env())
            rc = cp.returncode
        except (subprocess.TimeoutExpired, OSError) as exc:
            for p in files:
                out[str(p)] = {"ok": False, "text": "", "err": f"识别进程失败：{exc}", "ms": 0}
            return out
        if not res.exists():
            why = _tail(errf)
            if not why:
                # 退出码能区分"根本没起来"和"起来了但脚本报错却什么都没写"：
                # 负数一般是系统级失败（缺 DLL、被安全软件拦），0 才是脚本自身问题。
                why = f"识别进程没有产出结果（退出码 {rc}）"
            for p in files:
                out[str(p)] = {"ok": False, "text": "", "err": why, "ms": 0}
            return out
        for line in res.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = alias.get(str(obj.get("path") or ""))
            if key:
                out[key] = obj
    return out


def _run_one(path: Path, scale: float) -> dict[str, Any]:
    eng = engine()
    if not eng:
        return {"ok": False, "text": "", "err": "本机没有 OCR 引擎", "engine": ""}
    if eng == "winps":
        got = _run_winps([path], scale).get(str(path)) or {}
        got.setdefault("err", "没有结果")
        got["engine"] = "winps"
        return got
    t0 = time.time()
    try:
        if eng == "winsdk":
            from .media import _ocr_winsdk                    # noqa: PLC0415
            text = _ocr_winsdk(path)
        else:
            from .media import _ocr_tesseract                  # noqa: PLC0415
            text = _ocr_tesseract(path)
    except Exception as exc:                                   # noqa: BLE001
        return {"ok": False, "text": "", "err": f"{type(exc).__name__}: {exc}"[:160],
                "engine": eng, "ms": int((time.time() - t0) * 1000)}
    text = clean(text or "")
    return {"ok": bool(text), "text": text, "engine": eng,
            "err": "" if text else "没识别出文字",
            "ms": int((time.time() - t0) * 1000)}


def ocr_paths(files: list[str | Path], scale: float = 2.0) -> dict[str, dict[str, Any]]:
    """批量识别本地图片。返回 {原路径字符串: {ok,text,err,ms,engine}}。"""
    real = [Path(f) for f in files if Path(f).exists()]
    if not real:
        return {}
    if engine() == "winps":
        raw = _run_winps(real, scale)
        out = {}
        for p in real:
            got = raw.get(str(p)) or {"ok": False, "text": "", "err": "没有结果", "ms": 0}
            text = clean(got.get("text") or "")
            out[str(p)] = {"ok": bool(text), "text": text, "engine": "winps",
                           "err": got.get("err") or ("" if text else "没识别出文字"),
                           "ms": got.get("ms") or 0, "lang": got.get("lang") or ""}
        return out
    return {str(p): _run_one(p, scale) for p in real}


def ocr_bytes(data: bytes, suffix: str = ".jpg", scale: float = 2.0) -> dict[str, Any]:
    """识别内存里的图片（解密出来的图走这条）。"""
    if not data:
        return {"ok": False, "text": "", "err": "空图片"}
    with tempfile.TemporaryDirectory(prefix="qy-ocrimg-") as td:
        p = Path(td) / f"x{suffix}"
        p.write_bytes(data)
        got = ocr_paths([p], scale).get(str(p)) or {}
    return got or {"ok": False, "text": "", "err": "没有结果"}


# ────────────────────────────────────────────────────────── 视觉模型（可选）
def _vision_conf() -> dict[str, Any]:
    """视觉模型沿用 agent 段的 base_url / api_key，另给一个可选的 vision_model。

    没填 api_key 就是不可用——不猜、不静默降级，界面直接说"只做了文字识别"。
    """
    try:
        from .config import Config                              # noqa: PLC0415
        data = Config.load().data or {}
        ag = data.get("agent") or {}
        vis = data.get("vision") or {}
        base = (vis.get("base_url") or ag.get("base_url") or "").strip()
        key = (ag.get("api_key") or vis.get("api_key") or "").strip()
        model = (vis.get("model") or ag.get("model") or "").strip()
        return {"base_url": base, "api_key": key, "model": model,
                "ready": bool(key and base and model)}
    except Exception:                                          # noqa: BLE001
        return {"base_url": "", "api_key": "", "model": "", "ready": False}


_VISION_PROMPT = (
    "用中文描述这张图片。要求：\n"
    "1. 如果是截图或通知，把里面的关键文字**原样抄出来**（时间、地点、金额、"
    "学号、群号、网址、二维码旁边的话），不要概括；\n"
    "2. 如果是照片，说清楚画面里有什么、在做什么、能看出的文字；\n"
    "3. 看不清就说看不清，不要猜。\n"
    "输出控制在 200 字以内，先给一句结论，再列要点。"
)


def describe(data: bytes, mime: str = "image/jpeg") -> dict[str, Any]:
    """让视觉模型看一眼图。没配置就返回 {ok:False, err:"没配置"}。"""
    conf = _vision_conf()
    if not conf["ready"]:
        return {"ok": False, "text": "", "err": "没有配置视觉模型（agent.api_key 为空）"}
    import urllib.error
    import urllib.request
    b64 = base64.b64encode(data).decode()
    body = {
        "model": conf["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": _VISION_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }],
        "temperature": 0.2,
    }
    url = conf["base_url"].rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {conf['api_key']}"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            obj = json.loads(r.read().decode("utf-8", "replace"))
        text = ((obj.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return {"ok": bool(text.strip()), "text": (text or "").strip(),
                "err": "" if text.strip() else "模型没返回内容", "model": conf["model"]}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "text": "", "err": f"模型服务返回 {exc.code}"}
    except Exception as exc:                                   # noqa: BLE001
        return {"ok": False, "text": "", "err": f"{type(exc).__name__}: {exc}"[:160]}
