"""文本归一化、去重键、分类、以及中文可检索的分词。

关键设计（对应 v2 方案 D1/D3）：
  - 归一化结果可随时重算，原文永远不动。
  - 去重键分两级：服务端 ID 优先，内容指纹兜底。
  - 中文用「双字 bigram + 原词组」建索引，避免引入分词依赖。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone

# ---------------------------------------------------------------- 基础清洗

_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\u00ad]")
_MULTI_SPACE = re.compile(r"[ \t\u3000]+")
_MULTI_NL = re.compile(r"\n{3,}")

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def normalize_text(text: str | None) -> str:
    """统一全半角、去不可见字符、压缩空白。幂等。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = _INVISIBLE.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _MULTI_SPACE.sub(" ", s)
    s = _MULTI_NL.sub("\n\n", s)
    return s.strip()


def is_cjk(ch: str) -> bool:
    return bool(CJK_RE.match(ch))


# ---------------------------------------------------------------- 分词（索引侧）

def tokenize(text: str) -> list[str]:
    """把文本切成可索引的 token。

    中文按双字 bigram 切（单字串保留单字）；拉丁/数字按词切并转小写。
    这样 FTS5 的 unicode61 分词器就能命中中文，且不依赖第三方分词库。
    """
    out: list[str] = []
    buf: list[str] = []
    buf_cjk: bool | None = None

    def flush() -> None:
        nonlocal buf, buf_cjk
        if not buf:
            return
        s = "".join(buf)
        if buf_cjk:
            if len(s) == 1:
                out.append(s)
            else:
                out.extend(s[i : i + 2] for i in range(len(s) - 1))
        else:
            out.append(s.lower())
        buf = []
        buf_cjk = None

    for ch in text:
        if is_cjk(ch):
            if buf_cjk is not True:
                flush()
            buf.append(ch)
            buf_cjk = True
        elif ch.isalnum():
            if buf_cjk is not False:
                flush()
            buf.append(ch)
            buf_cjk = False
        else:
            flush()
    flush()
    return out


def token_string(text: str) -> str:
    return " ".join(tokenize(text))


def query_tokens(q: str) -> list[str]:
    return tokenize(normalize_text(q))


def fts_usable(tokens: list[str]) -> bool:
    """全是单字中文时 FTS 索引里没有对应 token，退回 LIKE 扫描。"""
    return bool(tokens) and not all(len(t) == 1 and is_cjk(t) for t in tokens)


# ---------------------------------------------------------------- 消息分类

_PATTERNS: list[tuple[str, str]] = [
    (r"撤回了一条消息", "recall"),
    (r"加入了群聊|加入群聊|通过扫描二维码加入", "system"),
    (r"移出了群聊|移出群聊|被移出", "system"),
    (r"修改群名为|修改了群名", "system"),
    (r"拍了拍", "system"),
    (r"领取了.{0,10}红包|红包已被领完|你收到一个红包", "redpacket"),
    (r"开启了群聊邀请确认|关闭了群聊邀请确认", "system"),
    (r"^\s*\[(动画)?表情\]\s*$", "emoji"),
    # 微信把媒体消息存成占位符，正文里没有别的线索；不识别它们，
    # 一百张图片会全被算成"文字"，筛选和统计就废了。
    (r"^\[图片\]", "image"),
    (r"^\[(小)?视频\]|^\[视频\s", "video"),
    (r"^\[语音(\s|\]|$)", "voice"),
    (r"^\[文件\]", "file"),
    (r"^\[(链接|引用)\]", "link"),
    (r"^(https?://\S+)$", "link"),
]
_COMPILED = [(re.compile(p), k) for p, k in _PATTERNS]

_URL_RE = re.compile(r"https?://[^\s\u4e00-\u9fff]+")
_IMG_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
_FILE_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".txt", ".csv", ".md", ".mp4", ".mp3", ".wav", ".apk")


def classify(text: str, *, filename: str | None = None) -> tuple[str, bool]:
    """返回 (kind, is_noise)。is_noise 只影响默认可见性，数据仍然入库。"""
    t = (text or "").strip()
    if filename:
        low = filename.lower()
        if low.endswith(_IMG_EXT):
            return "image", False
        if low.endswith(_FILE_EXT):
            return "file", False
        return "file", False
    for rx, kind in _COMPILED:
        if rx.search(t):
            return kind, kind in {"system", "recall", "emoji"}
    if _URL_RE.search(t):
        return "link", False
    if not t:
        return "empty", True
    return "text", False


def is_system_like(text: str) -> bool:
    return classify(text)[1]


# ---------------------------------------------------------------- 发言人归一

SYSTEM_SENDER_NAMES = {
    "系统", "系统消息", "系统通知", "系统提示", "微信团队", "群助手",
    "system", "System", "SYSTEM", "SYSTEM MESSAGE", "System Message",
}
SYSTEM_SENDER_KEY = "system"
SYSTEM_SENDER_LABEL = "系统消息"


def canonical_sender(sender_key: str, sender_name: str) -> tuple[str, str]:
    """把「系统消息」这类伪发言人收敛到统一的 system 身份。

    导入文件里常拿"系统消息/系统通知"当发言人标签。若不收敛，同一个东西会
    变成两个发言人（`system` 和 `user:系统消息`），筛选项里重名、统计翻倍，
    而且"XX 撤回了一条消息"会被算成某个人说的话。这是真实脏数据里最常见的坑之一。
    """
    key = (sender_key or "").strip()
    name = (sender_name or "").strip()
    if key == SYSTEM_SENDER_KEY or name in SYSTEM_SENDER_NAMES:
        return SYSTEM_SENDER_KEY, SYSTEM_SENDER_LABEL
    if not name:
        return key or "unknown", "未知"
    return key or f"user:{name}", name


# ---------------------------------------------------------------- 去重键

SEP = "\x1f"


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()


def dedupe_keys(
    chat_key: str,
    sender_key: str,
    sent_at: int,
    text: str,
    server_id: str | None,
) -> tuple[str, str]:
    """返回 (dedupe_key, dup_key2)。

    dedupe_key 是唯一索引依据：有 server_id 时用它（跨通道天然合并）；
    否则用内容指纹。dup_key2 始终按内容算，用来发现"疑似重复但不该自动删"。
    """
    dup2 = _sha1(SEP.join([chat_key, sender_key, str(sent_at), text]))
    if server_id:
        # server_id 从 SQLite 读出来常是 INTEGER，直接拼字符串会 TypeError；
        # 统一收敛成 str，跨通道比对才不会出现 "123" 与 123 两种键。
        return _sha1(SEP.join([chat_key, "sid:" + str(server_id)])), dup2
    return dup2, dup2


# ---------------------------------------------------------------- 时间

def to_epoch(value, fmt: str = "auto") -> int:
    """把各种输入收敛成 UTC 秒。异常时间标记由调用方处理。"""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        v = float(value)
        return int(v / 1000) if v > 1e11 else int(v)
    s = str(value).strip()
    if not s:
        return 0
    if s.isdigit():
        return to_epoch(int(s))
    if fmt == "unix":
        return int(float(s))
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                    "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y年%m月%d日 %H:%M"):
        try:
            return int(datetime.strptime(s, pattern).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return 0


def fmt_time(epoch: int) -> str:
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def plausible_time(epoch: int) -> bool:
    """挡掉 1970、未来时间这类污染数据。"""
    return 946684800 <= epoch <= 4102444800  # 2000-01-01 ~ 2100-01-01
