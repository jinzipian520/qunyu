"""文件投放通道（fsdrop）。

最简单也最稳的一条路：把聊天记录导出物丢进一个目录，这里负责解析入库。
支持 .txt / .csv / .tsv / .jsonl / .json。

它同时承担两个角色：
  1. 真实可用的采集方式（很多导出工具产出的就是这些格式）；
  2. 其他通道的测试替身——M1 阶段用它在几分钟内验证整条管道。

解析层的两条原则，来自真实脏数据的教训：
  - 编码先探测再解码。Excel 导出的中文 CSV 绝大多数是 GB18030，按 UTF-8 硬读
    会得到一堆 U+FFFD，用户看到的是"乱码"而不是报错，这比崩溃更糟。
  - 解析结果必须可解释。每条被丢弃的行都要计数（orphan / bad_time），
    由 inspect 命令原样报给用户，而不是静默吞掉。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..normalize import normalize_text, plausible_time, to_epoch
from ..store import RawMessage
from .base import Collector

# ---------------------------------------------------------------- 时间与行模式

_TS = r"\d{2,4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?"
_TS_TIME_ONLY = r"\d{1,2}:\d{2}(?::\d{2})?"
_DATE_ONLY = r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?"

# ① [时间] 发言人: 正文     —— 最常见的复制粘贴形态
P_TS_SENDER_COLON = re.compile(
    rf"^\[?(?P<ts>{_TS})\]?\s*(?P<sender>[^:：\n]{{1,40}}?)\s*[:：]\s*(?P<text>.*)$")
# ② 时间 发言人             —— 微信 PC「导出为 txt」的块头，正文在下一行起
P_TS_SENDER = re.compile(rf"^\[?(?P<ts>{_TS})\]?\s+(?P<sender>[^:：\n]{{1,40}})$")
# ③ 发言人 时间             —— 部分第三方导出工具的列顺序
P_SENDER_TS = re.compile(rf"^(?P<sender>[^:：\n]{{1,40}}?)\s+\[?(?P<ts>{_TS})\]?$")
# ④ 只有时间没有日期          —— 配合 ⑤ 的日期分隔行使用
P_TIME_ONLY = re.compile(rf"^\[?(?P<ts>{_TS_TIME_ONLY})\]?\s*(?P<sender>[^:：\n]{{1,40}}?)\s*[:：]\s*(?P<text>.*)$")
# ⑤ ------- 2026-12-01 ------- 日期分隔行
P_DATE_SEP = re.compile(rf"^[\s\-—=_*·.]{{0,12}}(?P<date>{_DATE_ONLY})[\s\-—=_*·.]{{0,12}}$")
# ⑥ 发言人: 正文（无时间）
P_SENDER_COLON = re.compile(r"^(?P<sender>[^:：\n]{1,40}?)\s*[:：]\s*(?P<text>.+)$")

TXT_COLUMNS = {
    "time": ("时间", "time", "ts", "sent_at", "日期", "发送时间"),
    "sender": ("发言人", "发送人", "sender", "from", "昵称", "用户", "发送者"),
    "text": ("内容", "消息", "text", "content", "body", "消息内容"),
    "chat": ("群名", "群聊", "chat", "chat_name", "会话", "群名称"),
}
JSON_FIELDS = {
    "chat_key": ("chat_key", "chatId", "chat_id", "conversation"),
    "chat_name": ("chat_name", "chatName", "room_name", "group", "群名"),
    "sender_key": ("sender_key", "senderId", "sender_id", "wxid"),
    "sender_name": ("sender_name", "senderName", "sender", "nickname", "发言人"),
    "sent_at": ("sent_at", "time", "timestamp", "createTime", "ts", "时间"),
    "text": ("text", "content", "message", "body", "内容"),
    "server_id": ("server_id", "msgId", "msg_id", "serverId", "id"),
    "kind": ("kind", "type", "msgType"),
    "filename": ("filename", "fileName", "file_name"),
}

SUPPORTED_EXT = {".txt", ".csv", ".tsv", ".jsonl", ".json"}


# ---------------------------------------------------------------- 解析报告

@dataclass
class ParseReport:
    """解析结果的账本。用户要能看到"丢了多少、为什么丢"。"""

    file: str
    fmt: str = ""
    encoding: str = ""
    lines: int = 0
    parsed: int = 0
    orphans: int = 0          # 有内容但定位不到发言人/时间的行
    dropped_empty: int = 0    # 空白消息
    bad_time: int = 0         # 时间解析失败
    chats: list[str] = field(default_factory=list)
    first_at: int = 0
    last_at: int = 0
    notes: list[str] = field(default_factory=list)

    def sample_orphans(self, rows: Iterable[str], n: int = 3) -> None:
        rows = list(rows)[:n]
        if rows:
            self.notes.append("无法识别的行示例：" + " / ".join(r[:40] for r in rows))

    @property
    def ok(self) -> bool:
        return self.parsed > 0 and self.bad_time == 0

    def summary(self) -> str:
        bits = [f"{self.fmt}", f"编码 {self.encoding}", f"解析 {self.parsed} 条"]
        if self.orphans:
            bits.append(f"无法识别 {self.orphans} 行")
        if self.bad_time:
            bits.append(f"时间异常 {self.bad_time}")
        if self.dropped_empty:
            bits.append(f"空消息 {self.dropped_empty}")
        return " · ".join(bits)


# ---------------------------------------------------------------- 编码探测

BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def read_text(p: Path) -> tuple[str, str]:
    """按"先 BOM、再 UTF-8、再 GB18030"的顺序解码。

    顺序不能反：gb18030 几乎不会解码失败，放前面会把 UTF-8 文件读成乱码。
    """
    raw = p.read_bytes()
    for bom, enc in BOMS:
        if raw.startswith(bom):
            try:
                return raw.decode(enc), enc
            except UnicodeDecodeError:
                break
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8(有损)"


def _pick(d: dict, names: tuple[str, ...], default: Any = None) -> Any:
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return default


class FolderDropCollector(Collector):
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.name = cfg.get("name") or "fs-export"
        self.label = "文件投放"
        self.path = Path(cfg.get("path") or "sample")
        self.default_chat = cfg.get("default_chat_name") or self.path.name
        # 群白名单：留空=全部。将来接微信采集时，这份名单就是数据边界。
        self.allowlist = [s.strip() for s in (cfg.get("chat_allowlist") or []) if s.strip()]
        self.last_reports: list[ParseReport] = []

    # ------------------------------------------------------------ 探测
    def probe(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"ok": False, "detail": f"目录不存在：{self.path}"}
        files = self._candidates()
        detail = f"{len(files)} 个待处理文件"
        if self.allowlist:
            detail += f" · 仅收 {len(self.allowlist)} 个指定群"
        return {"ok": True, "detail": detail}

    def _candidates(self) -> list[Path]:
        if not self.path.exists():
            return []
        return sorted(p for p in self.path.rglob("*")
                      if p.is_file() and p.suffix.lower() in SUPPORTED_EXT)

    @staticmethod
    def _fingerprint(p: Path) -> str:
        st = p.stat()
        return hashlib.sha1(f"{p.name}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()

    # ------------------------------------------------------------ 拉取
    def pull(self, cursor: dict[str, Any]) -> tuple[list[RawMessage], dict[str, Any]]:
        seen: dict[str, str] = dict(cursor.get("extra", {}).get("files", {}))
        out: list[RawMessage] = []
        fresh = dict(seen)
        self.last_reports = []

        for p in self._candidates():
            fp = self._fingerprint(p)
            if seen.get(str(p)) == fp:
                continue
            try:
                msgs, report = self.parse_file(p)
            except Exception as exc:  # 单个文件失败不该拖垮整批
                fresh[str(p)] = fp
                out.append(self._error_marker(p, exc))
                self.last_reports.append(
                    ParseReport(file=p.name, fmt=p.suffix.lower(), notes=[f"解析异常：{exc}"]))
                continue
            report = self._apply_allowlist(msgs, report)
            msgs = [m for m in msgs
                    if not self.allowlist or m.chat_name in self.allowlist]
            out.extend(msgs)
            self.last_reports.append(report)
            fresh[str(p)] = fp

        return out, {"extra": {"files": fresh}}

    def _apply_allowlist(self, msgs: list[RawMessage], report: ParseReport) -> ParseReport:
        if not self.allowlist:
            return report
        kept = [m for m in msgs if m.chat_name in self.allowlist]
        if len(kept) != len(msgs):
            report.notes.append(
                f"按群白名单跳过 {len(msgs) - len(kept)} 条"
                f"（白名单：{', '.join(self.allowlist)}）")
        return report

    def _error_marker(self, p: Path, exc: Exception) -> RawMessage:
        return RawMessage(
            chat_key=f"__error__/{p.name}",
            chat_name=f"解析失败：{p.name}",
            text=str(exc),
            sent_at=0,
            sender_key="system",
            sender_name="系统消息",
            kind="system",
            source=self.name,
        )

    # ------------------------------------------------------------ 分发
    def parse_file(self, p: Path) -> tuple[list[RawMessage], ParseReport]:
        suffix = p.suffix.lower()
        if suffix == ".jsonl":
            return self._parse_jsonl(p)
        if suffix == ".json":
            return self._parse_json(p)
        if suffix in (".csv", ".tsv"):
            return self._parse_csv(p)
        return self._parse_txt(p)

    # ------------------------------------------------------------ JSON
    def _mk(self, d: dict, fallback_chat: str) -> RawMessage | None:
        text = _pick(d, JSON_FIELDS["text"], "")
        chat_name = _pick(d, JSON_FIELDS["chat_name"], fallback_chat)
        chat_key = _pick(d, JSON_FIELDS["chat_key"], f"chat:{chat_name}")
        sender_name = _pick(d, JSON_FIELDS["sender_name"], "未知")
        sender_key = _pick(d, JSON_FIELDS["sender_key"], f"user:{sender_name}")
        if not normalize_text(str(text)):
            return None
        return RawMessage(
            chat_key=str(chat_key),
            chat_name=str(chat_name),
            chat_type="group",
            text=str(text),
            sent_at=to_epoch(_pick(d, JSON_FIELDS["sent_at"], 0)),
            sender_key=str(sender_key),
            sender_name=str(sender_name),
            server_id=(str(_pick(d, JSON_FIELDS["server_id"])) if _pick(d, JSON_FIELDS["server_id"]) else None),
            filename=_pick(d, JSON_FIELDS["filename"]),
            raw=d,
            source=self.name,
        )

    def _parse_jsonl(self, p: Path) -> tuple[list[RawMessage], ParseReport]:
        text, enc = read_text(p)
        rep = ParseReport(file=p.name, fmt="jsonl", encoding=enc)
        out: list[RawMessage] = []
        bad: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            rep.lines += 1
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                bad.append(line)
                continue
            m = self._mk(d, self.default_chat)
            if m:
                out.append(m)
            else:
                rep.dropped_empty += 1
        rep.orphans = len(bad)
        rep.sample_orphans(bad)
        self._fill(rep, out)
        return out, rep

    def _parse_json(self, p: Path) -> tuple[list[RawMessage], ParseReport]:
        text, enc = read_text(p)
        rep = ParseReport(file=p.name, fmt="json", encoding=enc)
        data = json.loads(text)
        items = data.get("messages") if isinstance(data, dict) else data
        if not isinstance(items, list):
            rep.notes.append("顶层既不是数组，也没有 messages 数组")
            return [], rep
        out = []
        for d in items:
            if isinstance(d, dict):
                m = self._mk(d, self.default_chat)
                if m:
                    out.append(m)
                else:
                    rep.dropped_empty += 1
        rep.lines = len(items)
        self._fill(rep, out)
        return out, rep

    # ------------------------------------------------------------ CSV
    @staticmethod
    def _sniff_delimiter(text: str) -> str:
        head = "\n".join(text.splitlines()[:5])
        try:
            return csv.Sniffer().sniff(head, delimiters=",\t;|").delimiter
        except csv.Error:
            # 供 Tab 分隔但存成 .txt/.csv 的很常见
            return "\t" if head.count("\t") > head.count(",") else ","

    def _parse_csv(self, p: Path) -> tuple[list[RawMessage], ParseReport]:
        text, enc = read_text(p)
        rep = ParseReport(file=p.name, fmt="csv", encoding=enc)
        if p.suffix.lower() == ".tsv":
            delim = "\t"
        else:
            delim = self._sniff_delimiter(text)
        reader = csv.DictReader(io.StringIO(text), delimiter=delim)
        if not reader.fieldnames:
            rep.notes.append("没有表头，无法映射列")
            return [], rep
        rep.notes.append("分隔符 " + ("制表符" if delim == "\t" else repr(delim)))

        mapping: dict[str, str] = {}
        for fieldname in reader.fieldnames:
            f = (fieldname or "").strip()
            for key, aliases in TXT_COLUMNS.items():
                if f in aliases or f.lower() in [a.lower() for a in aliases]:
                    mapping[key] = fieldname
        if "text" not in mapping:
            rep.notes.append(f"没有识别出内容列，表头是：{reader.fieldnames}")
            return [], rep

        out: list[RawMessage] = []
        for row in reader:
            rep.lines += 1
            text_val = row.get(mapping["text"], "") or ""
            if not normalize_text(text_val):
                rep.dropped_empty += 1
                continue
            sender = (row.get(mapping["sender"], "") if mapping.get("sender") else "") or "未知"
            chat = ((row.get(mapping["chat"], "") if mapping.get("chat") else "") or p.stem).strip()
            sent_at = to_epoch(row.get(mapping["time"], 0)) if mapping.get("time") else 0
            if mapping.get("time") and not plausible_time(sent_at):
                rep.bad_time += 1
            out.append(
                RawMessage(
                    chat_key=f"chat:{chat}",
                    chat_name=chat,
                    text=text_val,
                    sent_at=sent_at,
                    sender_key=f"user:{sender}",
                    sender_name=sender,
                    raw=dict(row),
                    source=self.name,
                )
            )
        self._fill(rep, out)
        return out, rep

    # ------------------------------------------------------------ TXT
    def _parse_txt(self, p: Path) -> tuple[list[RawMessage], ParseReport]:
        """逐行状态机。支持四种常见导出形态，见文件顶部的 ①-⑥。"""
        chat_name = p.stem
        text, enc = read_text(p)
        rep = ParseReport(file=p.name, fmt="txt", encoding=enc)
        out: list[RawMessage] = []
        current: dict | None = None
        pending_date: str = ""
        orphans: list[str] = []

        def flush() -> None:
            nonlocal current
            if not current:
                return
            body = "\n".join(current["text"]).strip()
            if not body:
                rep.dropped_empty += 1
                current = None
                return
            ts, sent_at = current["ts"], to_epoch(current["ts"])
            if ts and not plausible_time(sent_at):
                rep.bad_time += 1
            sender = current["sender"].strip() or "未知"
            out.append(RawMessage(
                chat_key=f"chat:{chat_name}",
                chat_name=chat_name,
                text=body,
                sent_at=sent_at,
                sender_key=f"user:{sender}",
                sender_name=sender,
                raw={"txt": True, "ts": ts, "date_ctx": current.get("date_ctx", "")},
                source=self.name,
            ))
            current = None

        for raw_line in text.splitlines():
            line = raw_line.rstrip()
            if not line.strip():
                continue
            rep.lines += 1
            stripped = line.strip()

            # ⑤ 日期分隔行：只更新日期上下文，不是消息
            sep = P_DATE_SEP.match(stripped)
            if sep and not re.search(r"\d{1,2}:\d{2}", stripped):
                flush()
                pending_date = sep.group("date").replace("年", "-").replace("月", "-").replace("日", "")
                if not any(n.startswith("含日期分隔行") for n in rep.notes):
                    rep.notes.append(f"含日期分隔行（如 {sep.group('date')}）")
                continue

            # ① 时间 + 发言人: 正文
            m = P_TS_SENDER_COLON.match(stripped)
            if m:
                flush()
                current = {"ts": m.group("ts"), "sender": m.group("sender"), "text": [m.group("text")]}
                continue

            # ② 时间 + 发言人（正文在下一行起）
            m = P_TS_SENDER.match(stripped)
            if m:
                flush()
                current = {"ts": m.group("ts"), "sender": m.group("sender"), "text": []}
                continue

            # ③ 发言人 + 时间（正文在下一行起）
            m = P_SENDER_TS.match(stripped)
            if m:
                flush()
                current = {"ts": m.group("ts"), "sender": m.group("sender"), "text": []}
                continue

            # ④ 只有时间，日期来自 ⑤ 的上下文
            m = P_TIME_ONLY.match(stripped)
            if m and pending_date:
                flush()
                current = {"ts": f"{pending_date} {m.group('ts')}",
                           "sender": m.group("sender"),
                           "text": [m.group("text")],
                           "date_ctx": pending_date}
                continue

            # ⑥ 发言人: 正文（无时间）——时间留 0，下游会标 time_suspect
            if current is None:
                m = P_SENDER_COLON.match(stripped)
                if m and len(m.group("text")) > 0:
                    current = {"ts": "", "sender": m.group("sender"), "text": [m.group("text")]}
                    continue
                orphans.append(stripped)
                continue

            # 兜底：正文续行（多行消息、[图片] 之类）
            current["text"].append(line)
        flush()

        rep.orphans = len(orphans)
        rep.sample_orphans(orphans)
        self._fill(rep, out)
        return out, rep

    # ------------------------------------------------------------ 汇总
    @staticmethod
    def _fill(rep: ParseReport, msgs: list[RawMessage]) -> None:
        rep.parsed = len(msgs)
        chats = sorted({m.chat_name for m in msgs})
        rep.chats = chats
        stamps = [m.sent_at for m in msgs if m.sent_at]
        if stamps:
            rep.first_at = min(stamps)
            rep.last_at = max(stamps)
