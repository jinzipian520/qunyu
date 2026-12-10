"""本地库：唯一事实来源。

三个进程（采集 / 管道 / 界面）只通过这个模块读写，不搞 RPC。
所有写入幂等：同一条消息拉三次，库里只有一行。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .normalize import (
    canonical_sender,
    classify,
    dedupe_keys,
    fts_usable,
    normalize_text,
    plausible_time,
    query_tokens,
    to_epoch,
    token_string,
)
from .paths import resource
from .schedule import KIND_LABELS as SCHEDULE_LABELS

SCHEMA_PATH = resource("schema.sql")

# 整理规则版本。改了抽取逻辑就 +1，老库启动时会把消息标记清零重扫一次。
#   1 = 只有分类和待办
#   2 = 加了日程抽取，以及"晚上 9 点"的上午/下午修正
#   3 = 邮箱里的 @ 不再当成"@某人"（负责人曾显示成 qq.com）
ENRICH_VERSION = 3

# 内置提示词模板（C12）。存进 prompt_tpl 表而不是写在前端：
# 用户改过的版本要能持久，前端写死一份就没法改了。
_BUILTIN_TPL = [
    ("会议纪要", "把下面的内容整理成会议纪要：\n"
                 "## 结论\n## 谁负责什么（表格：事项 / 负责人 / 时间）\n## 待确认\n"
                 "只写材料里有的，缺的标「未提及」。\n\n{{内容}}"),
    ("材料清单", "从下面的消息里抽出「要交什么」，输出表格：材料名 / 交给谁 / 截止时间 / 谁说的。\n"
                 "同一样材料在不同群里重复提到的只留一行。\n\n{{内容}}"),
    ("催办话术", "根据下面的名单和截止时间，写一段发到群里的催办消息。"
                 "要点名还没交的人，语气客气但明确，不超过 120 字，不要用 Markdown。\n\n{{内容}}"),
    ("本周周报", "按「本周完成 / 下周安排 / 需要协调」三段写一份周报。"
                 "每条一句话，能落到人和时间就写上。\n\n{{内容}}"),
    ("通知改写", "把下面这段群通知改写成清楚的三行：谁、什么时候、要做什么。"
                 "不要添加原文没有的信息。\n\n{{内容}}"),
    ("活动方案", "基于下面材料写一份活动方案：目的 / 时间地点 / 分工 / 物料 / 风险。\n\n{{内容}}"),
    ("课程复习提纲", "把下面的课程内容整理成复习提纲：按知识点分节，每节 3-5 条，标出考点。\n\n{{内容}}"),
    ("争议点整理", "群里对这件事有分歧。请列出：各方观点 / 依据 / 还没说清的问题。不要站队。\n\n{{内容}}"),
    ("交接说明", "按「谁是谁 / 还没做完 / 什么时候 / 材料在哪」四段写交接说明，给下一任。\n\n{{内容}}"),
    ("一句话总结", "用一句话（不超过 40 字）概括下面内容，再列 3 个要点。\n\n{{内容}}"),
]

# 手工日程的"来源群"。只是给 event.chat_id 找个落脚点，不是真的群。
MANUAL_CHAT_KEY = "manual"
MANUAL_CHAT_NAME = "我添加的"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# 待办的"时间"：已完成的按完成时间，未完成的按消息出现时间（没消息就按抽取时间）。
# 这样「近一周」筛出来的才是"最近发生/最近做完"的事，而不是三个月前的消息今天才整理。
_TODO_TIME = ("COALESCE(CAST(strftime('%s', t.done_at) AS INTEGER),"
              " m.sent_at,"
              " CAST(strftime('%s', t.created_at) AS INTEGER))")


def next_due(rrule: str, due_at: int | None) -> int | None:
    """从当前截止推出下一次。只认最常用的四种，认不出就返回 None。

    `FREQ=WEEKLY;BYDAY=MO`、`FREQ=DAILY;INTERVAL=2`、`FREQ=MONTHLY;BYMONTHDAY=1`。
    刻意不实现完整 RFC 5545：重复待办是"每周值日""每月报表"这种，
    写一个能跑三年的解析器和写一个能跑四种的，收益完全不成比例。
    """
    if not due_at:
        return None
    raw = (rrule or "").upper()
    if "FREQ=" not in raw:
        return None
    parts = {}
    for piece in raw.split(";"):
        if "=" in piece:
            k, v = piece.split("=", 1)
            parts[k.strip()] = v.strip()
    try:
        interval = max(1, min(90, int(parts.get("INTERVAL") or 1)))
    except ValueError:
        interval = 1
    freq = parts.get("FREQ", "")
    base = int(due_at)
    if freq == "DAILY":
        return base + interval * 86400
    if freq == "WEEKLY":
        delta = interval * 7 * 86400
        if parts.get("BYDAY"):
            want = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
            days = [want[x] for x in parts["BYDAY"].split(",") if x in want]
            if days:
                # 从明天起找最近的目标星期，再按周次往后推
                for i in range(1, 8):
                    cand = base + i * 86400
                    if time.localtime(cand).tm_wday in days:
                        return cand + (interval - 1) * 7 * 86400
        return base + delta
    if freq == "MONTHLY":
        lt = time.localtime(base)
        y, m = lt.tm_year, lt.tm_mon + interval
        y += (m - 1) // 12
        m = (m - 1) % 12 + 1
        day = min(lt.tm_mday, 28)
        if parts.get("BYMONTHDAY"):
            try:
                day = max(1, min(28, int(parts["BYMONTHDAY"].split(",")[0])))
            except ValueError:
                pass
        return int(time.mktime((y, m, day, lt.tm_hour, lt.tm_min, 0, 0, 0, -1)))
    if freq == "YEARLY":
        lt = time.localtime(base)
        return int(time.mktime((lt.tm_year + interval, lt.tm_mon, min(lt.tm_mday, 28),
                                lt.tm_hour, lt.tm_min, 0, 0, 0, -1)))
    return None


@dataclass
class RawMessage:
    """采集器的标准输出。所有通道都必须产出这个结构。"""

    chat_key: str
    chat_name: str
    text: str
    sent_at: int
    sender_key: str = "unknown"
    sender_name: str = "未知"
    chat_type: str = "group"
    server_id: str | None = None
    kind: str | None = None
    filename: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    source: str = ""


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        # 隐私黑名单：这些群的聊天记录一律不出现在检索/问答/总览里。
        # 放在 Store 上而不是每个查询各传一遍——_where 是唯一入口，
        # 在这里挂一次，搜索、上下文、问答召回就都跟着生效了。
        self.blocked: set[str] = set()
        # 同义词表：配置里 search.synonyms 挂进来，_where 用它做 OR 召回。
        self.synonyms: dict[str, list[str]] = {}
        self.init_schema()

    # ------------------------------------------------------------ 连接
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    def init_schema(self) -> None:
        with self._init_lock:
            self.conn().executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            self._migrate()
            self.conn().commit()

    def _migrate(self) -> None:
        """给已有库补列。

        schema.sql 全是 CREATE TABLE IF NOT EXISTS，老库不会因为改文件而多出列，
        所以新增字段必须在这里显式 ALTER，否则升级后第一次写入就报 no such column。
        """
        c = self.conn()
        cols = {r["name"] for r in c.execute("PRAGMA table_info(message)")}
        if "topic" not in cols:
            c.execute("ALTER TABLE message ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "enriched" not in cols:
            c.execute("ALTER TABLE message ADD COLUMN enriched INTEGER NOT NULL DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_topic ON message(topic, sent_at DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_enriched ON message(enriched, id DESC)")

        # 手工日程（用户自己加的）要能删；自动抽的删了会被重扫回来，不给删。
        ecols = {r["name"] for r in c.execute("PRAGMA table_info(event)")}
        if "manual" not in ecols:
            c.execute("ALTER TABLE event ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")

        # 待办同理：自己写的那几条要在"重抽/屏蔽来源"时活下来。
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(todo)")}
        if "manual" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")

        # 资料库：文件可以手动改分类、放进文件夹。
        # cat_override 为空表示"听自动分类的"；folder_id 为空表示"在分类根下"。
        acols = {r["name"] for r in c.execute("PRAGMA table_info(attachment)")}
        if "cat_override" not in acols:
            c.execute("ALTER TABLE attachment ADD COLUMN cat_override TEXT NOT NULL DEFAULT ''")
        if "folder_id" not in acols:
            c.execute("ALTER TABLE attachment ADD COLUMN folder_id INTEGER")
        c.execute("CREATE INDEX IF NOT EXISTS idx_att_folder ON attachment(folder_id)")

        # 通讯录：一个"人"要同时记住备注、昵称、拼音。
        # 备注是你起的、昵称是对方起的、群昵称是对方在这个群里起的，三个都可能不同，
        # 以前只压成一个 display_name，改备注就把历史抹了。
        pcols = {r["name"] for r in c.execute("PRAGMA table_info(participant)")}
        if "nick_name" not in pcols:
            c.execute("ALTER TABLE participant ADD COLUMN nick_name TEXT NOT NULL DEFAULT ''")
        if "pinyin" not in pcols:
            c.execute("ALTER TABLE participant ADD COLUMN pinyin TEXT NOT NULL DEFAULT ''")
        if "role" not in pcols:
            # 角色是"人"的属性，不是"人×群"的属性：学委在哪个群都是学委
            c.execute("ALTER TABLE participant ADD COLUMN role TEXT NOT NULL DEFAULT ''")
        if "merged_into" not in pcols:
            # 手动合并：同一个人的两个微信号并到一个，被并的记指向，不删行
            c.execute("ALTER TABLE participant ADD COLUMN merged_into INTEGER")
        c.execute("CREATE INDEX IF NOT EXISTS idx_par_merged ON participant(merged_into)")

        # 群成员关系。消息只能证明"说过话"，通讯录要知道"在不在群里"，
        # 沉默成员只能从名册来，所以必须单独存。
        c.execute(
            "CREATE TABLE IF NOT EXISTS chat_member ("
            " chat_id       INTEGER NOT NULL REFERENCES chat(id),"
            " participant_id INTEGER NOT NULL REFERENCES participant(id),"
            " group_nick    TEXT NOT NULL DEFAULT '',"
            " is_owner      INTEGER NOT NULL DEFAULT 0,"
            " last_seen     INTEGER NOT NULL DEFAULT 0,"
            " updated_at    TEXT NOT NULL DEFAULT '',"
            " PRIMARY KEY(chat_id, participant_id))"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_cm_person ON chat_member(participant_id)")

        # 星标：一条消息/一个文件/一件待办"我以后还要用"。
        # 一张表三种 kind，_migrate 里建而不是 schema.sql——老库已经在了，
        # 走 ALTER 那条路才不会因为 CREATE TABLE 写在别处而漏建。
        c.execute(
            "CREATE TABLE IF NOT EXISTS star ("
            " kind       TEXT NOT NULL,"
            " ref_id     INTEGER NOT NULL,"
            " tag        TEXT NOT NULL DEFAULT '',"
            " note       TEXT NOT NULL DEFAULT '',"
            " created_at INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY(kind, ref_id))"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_star_at ON star(created_at DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_cm_nick ON chat_member(group_nick)")

        self._migrate_v8(c)
        self._seed_file_cats(c)

        # 抽取规则升级 → 老消息要重新过一遍。
        # 只清标记，不删任何数据：重扫是幂等的（INSERT OR IGNORE）。
        row = c.execute("SELECT v FROM meta WHERE k='enrich_version'").fetchone()
        try:
            ver = int(row["v"]) if row else 1
        except (TypeError, ValueError):
            ver = 1
        if ver < ENRICH_VERSION:
            c.execute("UPDATE message SET enriched=0")
            # 自动抽的待办也重抽：旧规则把"晚 9 点"记成了上午 9 点，
            # 留着就是错的数据。用户勾过完成的不动，自己加的也不动。
            c.execute("DELETE FROM todo WHERE status='open' AND manual=0")
            c.execute("INSERT INTO meta(k, v) VALUES('enrich_version', ?)"
                      " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(ENRICH_VERSION),))

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    # ------------------------------------------------------------ 基础实体
    def ensure_account(self, wxid_hash: str = "local", display_name: str = "本机") -> int:
        c = self.conn()
        row = c.execute("SELECT id FROM account WHERE wxid_hash=?", (wxid_hash,)).fetchone()
        if row:
            return row["id"]
        cur = c.execute(
            "INSERT INTO account(wxid_hash, display_name, is_disposable, created_at) VALUES(?,?,?,?)",
            (wxid_hash, display_name, 1, _now_iso()),
        )
        c.commit()
        return int(cur.lastrowid)

    def ensure_chat(self, chat_key: str, name: str, chat_type: str = "group") -> int:
        c = self.conn()
        row = c.execute("SELECT id FROM chat WHERE chat_key=?", (chat_key,)).fetchone()
        if row:
            if name:
                c.execute("UPDATE chat SET name=? WHERE id=? AND (name IS NULL OR name<>?)", (name, row["id"], name))
            return int(row["id"])
        aid = self.ensure_account()
        cur = c.execute(
            "INSERT INTO chat(account_id, chat_key, type, name, created_at) VALUES(?,?,?,?,?)",
            (aid, chat_key, chat_type, name, _now_iso()),
        )
        c.commit()
        return int(cur.lastrowid)

    def ensure_participant(self, sender_key: str, display_name: str, sent_at: int = 0) -> int:
        c = self.conn()
        aid = self.ensure_account()
        row = c.execute(
            "SELECT id, display_name, alias_json FROM participant WHERE account_id=? AND wxid_hash=?",
            (aid, sender_key),
        ).fetchone()
        if row:
            # 别名合并：昵称会变，但 id 不变。保留历史昵称，展示用最新的。
            if display_name and display_name != row["display_name"]:
                try:
                    alias = json.loads(row["alias_json"] or "[]")
                except json.JSONDecodeError:
                    alias = []
                if display_name not in alias:
                    alias.append(display_name)
                c.execute(
                    "UPDATE participant SET display_name=?, alias_json=?, last_seen=? WHERE id=?",
                    (display_name, json.dumps(alias[-12:], ensure_ascii=False),
                     max(sent_at, 0), row["id"]),
                )
            elif sent_at:
                c.execute("UPDATE participant SET last_seen=? WHERE id=? AND (last_seen IS NULL OR last_seen<?)",
                          (sent_at, row["id"], sent_at))
            return int(row["id"])
        cur = c.execute(
            "INSERT INTO participant(account_id, wxid_hash, display_name, alias_json, first_seen, last_seen)"
            " VALUES(?,?,?,?,?,?)",
            (aid, sender_key, display_name, "[]", sent_at, sent_at),
        )
        c.commit()
        return int(cur.lastrowid)

    # ------------------------------------------------------------ 写入
    def insert_messages(self, messages: Sequence[RawMessage]) -> tuple[int, int]:
        """返回 (插入数, 合并数)。合并数 = 命中唯一键被忽略的条数。

        全程幂等：同一条消息重复拉取只落一行。
        重复不是错误，是常态——重叠窗口重扫、双通道采集都会产生它。
        """
        if not messages:
            return 0, 0
        c = self.conn()

        # 一次算清归一化结果与去重键，避免重复计算
        staged: list[tuple] = []
        for m in messages:
            text = normalize_text(m.text)
            kind, is_noise = classify(text, filename=m.filename)
            # 发言人身份必须在算去重键之前收敛，否则同一条消息用两种 key 会重复入库
            m.sender_key, m.sender_name = canonical_sender(m.sender_key, m.sender_name)
            raw_ts = m.sent_at or 0
            sent_at = raw_ts if plausible_time(raw_ts) else 0
            key1, key2 = dedupe_keys(m.chat_key, m.sender_key, sent_at, text, m.server_id)
            staged.append((m, text, kind, is_noise, sent_at, key1, key2))

        # 会话与发言人解析加本地缓存：一批 700 条不再逐条查库
        chat_cache: dict[str, int] = {}
        sender_cache: dict[str, int] = {}
        prepared: list[list] = []
        for m, text, kind, is_noise, sent_at, key1, key2 in staged:
            cid = chat_cache.get(m.chat_key)
            if cid is None:
                cid = self.ensure_chat(m.chat_key, m.chat_name, m.chat_type)
                chat_cache[m.chat_key] = cid
            pid = sender_cache.get(m.sender_key)
            if pid is None:
                pid = self.ensure_participant(m.sender_key, m.sender_name, sent_at)
                sender_cache[m.sender_key] = pid
            prepared.append([cid, pid, m, text, kind, is_noise, sent_at, key1, key2])

        # 一次性查出已存在的内容指纹，用于标记「疑似重复」
        grouped: dict[int, list[str]] = {}
        for row in prepared:
            grouped.setdefault(row[0], []).append(row[8])
        existing: dict[int, set[str]] = {}
        for cid, keys in grouped.items():
            found: set[str] = set()
            uniq = [k for k in {k for k in keys if k}]
            for i in range(0, len(uniq), 400):
                chunk = uniq[i : i + 400]
                q = ("SELECT dup_key2 FROM message WHERE chat_id=? AND dup_key2 IN (%s)"
                     % ",".join("?" * len(chunk)))
                found.update(r["dup_key2"] for r in c.execute(q, [cid, *chunk]))
            existing[cid] = found

        inserted = merged = 0
        seen: dict[int, set[str]] = {}
        c.execute("BEGIN")
        try:
            for cid, pid, m, text, kind, is_noise, sent_at, key1, key2 in prepared:
                bucket = seen.setdefault(cid, set())
                suspected = 1 if (key2 in existing.get(cid, set()) or key2 in bucket) else 0
                bucket.add(key2)
                cur = c.execute(
                    "INSERT OR IGNORE INTO message(chat_id, participant_id, server_id, sent_at, kind, text,"
                    " tokens, raw, status, source, is_noise, suspected_dup, time_suspect, dedupe_key,"
                    " dup_key2, created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid, pid, m.server_id, sent_at, kind, text, token_string(text),
                        json.dumps(m.raw or {}, ensure_ascii=False), "normal",
                        m.source or "unknown", int(is_noise), suspected,
                        0 if sent_at else 1, key1, key2, _now_iso(),
                    ),
                )
                if cur.rowcount:
                    inserted += 1
                else:
                    merged += 1
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        return inserted, merged

    def set_cursor(self, source: str, chat_key: str, last_seq: str | None,
                   last_ts: int | None, extra: dict | None = None) -> None:
        self.conn().execute(
            "INSERT INTO cursor(source, chat_key, last_seq, last_ts, extra, updated_at) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(source, chat_key) DO UPDATE SET last_seq=excluded.last_seq,"
            " last_ts=excluded.last_ts, extra=excluded.extra, updated_at=excluded.updated_at",
            (source, chat_key, last_seq, last_ts,
             json.dumps(extra or {}, ensure_ascii=False), _now_iso()),
        )
        self.conn().commit()

    def get_cursor(self, source: str, chat_key: str = "") -> dict[str, Any]:
        row = self.conn().execute(
            "SELECT * FROM cursor WHERE source=? AND chat_key=?", (source, chat_key)
        ).fetchone()
        if not row:
            return {}
        d = dict(row)
        try:
            d["extra"] = json.loads(d.get("extra") or "{}")
        except json.JSONDecodeError:
            d["extra"] = {}
        return d

    def log_ingest(self, source: str, started_at: str, pulled: int, inserted: int,
                   merged: int, error: str | None = None) -> None:
        self.conn().execute(
            "INSERT INTO ingest_log(source, started_at, ended_at, pulled, inserted, merged, error)"
            " VALUES(?,?,?,?,?,?,?)",
            (source, started_at, _now_iso(), pulled, inserted, merged, error),
        )
        self.conn().commit()

    # ------------------------------------------------------------ 查询
    def _where(self, q: str | None, chat_key: str | None, sender_key: str | None,
               kind: str | None, start: int | None, end: int | None,
               include_noise: bool, topic: str | None = None,
               sender_keys: list[str] | None = None,
               mention: list[str] | None = None) -> tuple[str, list[Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if not include_noise:
            clauses.append("m.is_noise=0")
        if self.blocked:
            marks = ",".join("?" * len(self.blocked))
            clauses.append(f"c.chat_key NOT IN ({marks})")
            params.extend(sorted(self.blocked))
        if chat_key:
            clauses.append("c.chat_key=?")
            params.append(chat_key)
        if sender_key:
            clauses.append("p.wxid_hash=?")
            params.append(sender_key)
        elif sender_keys:
            marks = ",".join("?" * len(sender_keys))
            clauses.append(f"p.wxid_hash IN ({marks})")
            params.extend(sender_keys)
        if mention:
            # "@我的"：昵称可能带空格，所以逐个 LIKE 不做分词
            sub = []
            for name in mention[:6]:
                sub.append("m.text LIKE ? ESCAPE '\\'")
                params.append("%" + name.replace("%", "\\%").replace("_", "\\_") + "%")
            clauses.append("(" + " OR ".join(sub) + ")")
        if kind:
            clauses.append("m.kind=?")
            params.append(kind)
        if topic:
            clauses.append("m.topic=?")
            params.append(topic)
        if start:
            clauses.append("m.sent_at>=?")
            params.append(start)
        if end:
            clauses.append("m.sent_at<=?")
            params.append(end)
        if q:
            # 同义词扩展（B04）：把「教务处」扩成「教务 / jwc / 教务办」的 OR 组。
            # 每个变体仍然是"FTS 命中 或 原文 LIKE 命中"，与原口径一致；
            # 变体之间是 OR，所以扩展只会提高召回，不会漏掉原词。
            from .searchx import expand as _expand
            variants = _expand(q, self.synonyms) or [q]
            groups = []
            for v in variants:
                nq = normalize_text(v)
                toks = query_tokens(nq)
                sub = []
                if fts_usable(toks):
                    sub.append("m.id IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?)")
                    params.append(" AND ".join('"%s"' % t.replace('"', '') for t in toks))
                sub.append("m.text LIKE ? ESCAPE '\\'")
                params.append("%" + nq.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
                groups.append("(" + " OR ".join(sub) + ")")
            clauses.append("(" + " OR ".join(groups) + ")" if len(groups) > 1
                           else groups[0])
        return " AND ".join(clauses), params

    BASE_SELECT = """
        SELECT m.id, m.chat_id, m.sent_at, m.kind, m.text, m.status, m.is_noise, m.suspected_dup,
               m.time_suspect, m.source, m.server_id, m.topic,
               c.chat_key, c.name AS chat_name, c.type AS chat_type,
               p.wxid_hash AS sender_key, p.display_name AS sender_name
        FROM message m
        JOIN chat c ON c.id = m.chat_id
        LEFT JOIN participant p ON p.id = m.participant_id
    """

    def search(self, q: str | None = None, chat_key: str | None = None,
               sender_key: str | None = None, kind: str | None = None,
               start: int | None = None, end: int | None = None,
               include_noise: bool = False, limit: int = 50, offset: int = 0,
               topic: str | None = None, sender_keys: list[str] | None = None,
               mention: list[str] | None = None
               ) -> tuple[list[dict], int]:
        where, params = self._where(q, chat_key, sender_key, kind, start, end,
                                    include_noise, topic, sender_keys, mention)
        total = self.conn().execute(
            f"SELECT COUNT(*) AS n FROM message m JOIN chat c ON c.id=m.chat_id"
            f" LEFT JOIN participant p ON p.id=m.participant_id WHERE {where}", params
        ).fetchone()["n"]
        rows = self.conn().execute(
            f"{self.BASE_SELECT} WHERE {where} ORDER BY m.sent_at DESC, m.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [dict(r) for r in rows], int(total)

    def search_keyset(self, q: str | None = None, chat_key: str | None = None,
                      sender_key: str | None = None, kind: str | None = None,
                      start: int | None = None, end: int | None = None,
                      include_noise: bool = False, limit: int = 50,
                      cursor: tuple[int, int] | None = None,
                      topic: str | None = None,
                      sender_keys: list[str] | None = None,
                      mention: list[str] | None = None) -> dict[str, Any]:
        """(sent_at, id) 游标分页。深翻页不再随页数变慢。

        `OFFSET 50000` 要先把前 5 万行扫出来丢掉，翻到后面每页都像第一次。
        游标只要求"上一页最后一条的 (时间, id)"，走 `idx_msg_chat_time` 直接定位。
        `cursor=None` 表示第一页；返回的 `next` 为空表示到底了。
        """
        where, params = self._where(q, chat_key, sender_key, kind, start, end,
                                    include_noise, topic, sender_keys, mention)
        args = list(params)
        if cursor:
            where += " AND (m.sent_at < ? OR (m.sent_at = ? AND m.id < ?))"
            args += [int(cursor[0]), int(cursor[0]), int(cursor[1])]
        rows = self.conn().execute(
            f"{self.BASE_SELECT} WHERE {where} ORDER BY m.sent_at DESC, m.id DESC LIMIT ?",
            args + [max(1, min(500, limit))]).fetchall()
        out = [dict(r) for r in rows]
        nxt = None
        if len(out) >= limit and out:
            nxt = [int(out[-1]["sent_at"]), int(out[-1]["id"])]
        return {"rows": out, "next": nxt}

    def touch_attachment(self, att_id: int) -> None:
        """记一次"打开过"。冷热分层（E08）只看这个字段。"""
        self.conn().execute("UPDATE attachment SET last_open_at=? WHERE id=?",
                            (int(time.time()), int(att_id)))

    def context(self, message_id: int, n: int = 8) -> list[dict]:
        """取锚点消息及其前后各 n 条，按时间正序返回。"""
        c = self.conn()
        anchor = c.execute(f"{self.BASE_SELECT} WHERE m.id=?", (message_id,)).fetchone()
        if not anchor:
            return []
        before = c.execute(
            f"{self.BASE_SELECT} WHERE m.chat_id=? AND (m.sent_at<? OR (m.sent_at=? AND m.id<?))"
            " ORDER BY m.sent_at DESC, m.id DESC LIMIT ?",
            (anchor["chat_id"], anchor["sent_at"], anchor["sent_at"], message_id, n),
        ).fetchall()
        after = c.execute(
            f"{self.BASE_SELECT} WHERE m.chat_id=? AND (m.sent_at>? OR (m.sent_at=? AND m.id>?))"
            " ORDER BY m.sent_at ASC, m.id ASC LIMIT ?",
            (anchor["chat_id"], anchor["sent_at"], anchor["sent_at"], message_id, n),
        ).fetchall()
        return [dict(r) for r in reversed(before)] + [dict(anchor)] + [dict(r) for r in after]

    def _disk_bytes(self) -> int:
        """库实际占用。WAL 模式下主库文件可能只有 4KB，
        数据都还在 .db-wal 里没落盘，只算主库会显示"0.0 MB"，很误导。"""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return total

    # ------------------------------------------------------------ 星标
    def star_set(self, kind: str, ref_id: int, tag: str = "",
                 note: str = "") -> dict[str, Any]:
        """给一条消息/文件/待办加星，顺手打标签。

        用一张表存三种东西（kind 区分）：它们"被记下来"的理由是同一个，
        没必要开三张结构一样的表。tag 存逗号分隔的短标签，#材料 #奖学金。
        """
        if kind not in ("message", "file", "todo"):
            return {"ok": False, "detail": "不认识的类型"}
        self.conn().execute(
            "INSERT INTO star(kind, ref_id, tag, note, created_at) VALUES(?,?,?,?,?)"
            " ON CONFLICT(kind, ref_id) DO UPDATE SET tag=excluded.tag, note=excluded.note",
            (kind, int(ref_id), (tag or "").strip()[:120], (note or "").strip()[:300],
             int(time.time())))
        return {"ok": True}

    def star_del(self, kind: str, ref_id: int) -> dict[str, Any]:
        self.conn().execute("DELETE FROM star WHERE kind=? AND ref_id=?",
                            (kind, int(ref_id)))
        return {"ok": True}

    def stars(self, kind: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        c = self.conn()
        args: list[Any] = []
        w = "1=1"
        if kind:
            w, args = "s.kind=?", [kind]
        rows = c.execute(
            "SELECT s.kind, s.ref_id, s.tag, s.note, s.created_at,"
            "       m.text AS msg_text, m.sent_at, c.name AS chat_name,"
            "       a.filename, a.size"
            "  FROM star s"
            "  LEFT JOIN message m ON s.kind='message' AND m.id=s.ref_id"
            "  LEFT JOIN chat c ON c.id=m.chat_id"
            "  LEFT JOIN attachment a ON s.kind='file' AND a.id=s.ref_id"
            f" WHERE {w} ORDER BY s.created_at DESC LIMIT ?",
            args + [max(1, min(1000, limit))]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d["kind"] == "message":
                d["title"] = (d.get("msg_text") or "").replace("\n", " ")[:90]
                d["sub"] = d.get("chat_name") or ""
            elif d["kind"] == "file":
                d["title"] = d.get("filename") or "（文件已不在）"
                d["sub"] = ""
            else:
                d["title"] = d.get("note") or f"待办 #{d['ref_id']}"
                d["sub"] = ""
            out.append(d)
        return out

    def stats(self) -> dict[str, Any]:
        c = self.conn()
        one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
        last = c.execute("SELECT * FROM ingest_log ORDER BY id DESC LIMIT 1").fetchone()
        return {
            "messages": one("SELECT COUNT(*) FROM message"),
            "visible": one("SELECT COUNT(*) FROM message WHERE is_noise=0"),
            "noise": one("SELECT COUNT(*) FROM message WHERE is_noise=1"),
            "suspected_dup": one("SELECT COUNT(*) FROM message WHERE suspected_dup=1"),
            "chats": one("SELECT COUNT(*) FROM chat"),
            "participants": one("SELECT COUNT(*) FROM participant"),
            "first_at": one("SELECT MIN(sent_at) FROM message WHERE sent_at>0") or 0,
            "last_at": one("SELECT MAX(sent_at) FROM message WHERE sent_at>0") or 0,
            "db_bytes": self._disk_bytes(),
            "todos_open": one("SELECT COUNT(*) FROM todo WHERE status='open'"),
            "enrich_pending": one("SELECT COUNT(*) FROM message WHERE enriched=0"),
            "last_ingest": dict(last) if last else None,
        }

    def filters(self, chat_key: str | None = None) -> dict[str, Any]:
        """筛选项。传 chat_key 时，发言人只列这个群的成员。

        不联动的话，选了一个 3 人的小群，发言人下拉里还挂着另外两个群的人，
        选下去只会得到"没有匹配"——这种"能选但一定空"的选项是体验杀手。
        """
        c = self.conn()
        chats = [dict(r) for r in c.execute(
            "SELECT c.chat_key, c.name, c.type, COUNT(m.id) AS n FROM chat c"
            " LEFT JOIN message m ON m.chat_id=c.id GROUP BY c.id ORDER BY n DESC")]
        if chat_key:
            senders = [dict(r) for r in c.execute(
                "SELECT p.wxid_hash AS key, p.display_name AS name, COUNT(m.id) AS n"
                " FROM participant p JOIN message m ON m.participant_id=p.id"
                " JOIN chat c ON c.id=m.chat_id WHERE c.chat_key=?"
                " GROUP BY p.id ORDER BY n DESC LIMIT 300", (chat_key,))]
            kinds = [dict(r) for r in c.execute(
                "SELECT m.kind, COUNT(*) AS n FROM message m JOIN chat c ON c.id=m.chat_id"
                " WHERE c.chat_key=? GROUP BY m.kind ORDER BY n DESC", (chat_key,))]
            topics = [dict(r) for r in c.execute(
                "SELECT m.topic, COUNT(*) AS n FROM message m JOIN chat c ON c.id=m.chat_id"
                " WHERE c.chat_key=? AND m.topic<>'' GROUP BY m.topic ORDER BY n DESC",
                (chat_key,))]
        else:
            senders = [dict(r) for r in c.execute(
                "SELECT p.wxid_hash AS key, p.display_name AS name, COUNT(m.id) AS n"
                " FROM participant p LEFT JOIN message m ON m.participant_id=p.id"
                " GROUP BY p.id ORDER BY n DESC LIMIT 300")]
            kinds = [dict(r) for r in c.execute(
                "SELECT kind, COUNT(*) AS n FROM message GROUP BY kind ORDER BY n DESC")]
            topics = [dict(r) for r in c.execute(
                "SELECT topic, COUNT(*) AS n FROM message WHERE topic<>''"
                " GROUP BY topic ORDER BY n DESC")]
        return {"chats": chats, "senders": senders, "kinds": kinds, "topics": topics}

    # ------------------------------------------------------------ 待办
    def list_todos(self, status: str | None = "open", chat_key: str | None = None,
                   limit: int = 100, offset: int = 0,
                   since: int | None = None, now: int | None = None,
                   assignee: str | None = None,
                   parent_id: int | None = None) -> list[dict]:
        q = ("SELECT t.id, t.text, t.owner, t.due_at, t.priority, t.status, t.evidence,"
             "       t.created_at, t.done_at, t.message_id, t.manual,"
             "       t.assignee, t.parent_id, t.blocked_by, t.rrule, t.promise,"
             "       c.chat_key, c.name AS chat_name,"
             "       p.display_name AS sender_name, m.sent_at"
             "  FROM todo t"
             "  JOIN chat c ON c.id = t.chat_id"
             "  LEFT JOIN message m ON m.id = t.message_id"
             "  LEFT JOIN participant p ON p.id = m.participant_id")
        where, args = [], []
        if status and status != "all":
            where.append("t.status = ?")
            args.append(status)
        if chat_key:
            where.append("c.chat_key = ?")
            args.append(chat_key)
        if since:
            where.append(_TODO_TIME + " >= ?")
            args.append(int(since))
        if assignee:
            where.append("t.assignee = ?")
            args.append(assignee)
        if parent_id is not None:
            where.append("t.parent_id = ?")
            args.append(int(parent_id))
        if where:
            q += " WHERE " + " AND ".join(where)
        # 按"离今天多远"倒序：越远的越靠上，今天/明天的压在底下。
        # 用绝对距离（ABS）而不是正负分开算——逾期的和将来的都是"离今天远"，
        # 混在一起才是一条连续的时间轴；没截止的没距离可比，统一垫在最后。
        q += (" ORDER BY (t.due_at IS NULL), ABS(t.due_at - ?) DESC,"
              " t.due_at DESC, t.id DESC LIMIT ? OFFSET ?")
        args += [int(now if now is not None else time.time()), limit, offset]
        return [dict(r) for r in self.conn().execute(q, args)]

    def set_todo_status(self, todo_id: int, status: str) -> bool:
        if status not in ("open", "done", "dropped"):
            raise ValueError(f"非法状态 {status!r}")
        c = self.conn()
        cur = c.execute("UPDATE todo SET status=?, done_at=? WHERE id=?",
                        (status, _now_iso() if status == "done" else None, todo_id))
        # 重复待办（D04）：完成时生成下一条，而不是覆盖——覆盖会让"这条已经
        # 做过三次"变成"一条都没做"。新条目的 due 按 rrule 往后推。
        if status == "done" and cur.rowcount:
            row = c.execute("SELECT * FROM todo WHERE id=?", (int(todo_id),)).fetchone()
            if row and (row["rrule"] or "").strip():
                nxt = next_due(row["rrule"], row["due_at"])
                if nxt:
                    c.execute(
                        "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
                        " status, dedupe, evidence, created_at, done_at, manual,"
                        " assignee, parent_id, blocked_by, rrule, promise)"
                        " VALUES(?,?,?,?,?,'normal','open',?,'',?,NULL,?,?,?,?,?,?)",
                        (row["chat_id"], row["message_id"], row["text"], row["owner"],
                         nxt, f"repeat:{uuid.uuid4().hex}", _now_iso(),
                         1 if row["manual"] else 0, row["assignee"] or "",
                         row["parent_id"], row["blocked_by"], row["rrule"],
                         row["promise"] or 0))
        c.commit()
        return bool(cur.rowcount)

    def add_todo(self, text: str, due_at: int | None = None, owner: str = "",
                 priority: str = "normal", assignee: str = "",
                 parent_id: int | None = None, blocked_by: int | None = None,
                 rrule: str = "", promise: int = 0) -> int:
        """自己加一条待办，返回新 id。

        和手工日程一样挂在虚拟群「我添加的」下：todo.chat_id 是 NOT NULL 外键，
        而自己写的待办没有来源群。dedupe 用随机串——同一天写两条一样的
        "交实验报告"是完全正常的，按内容去重会静默吞掉第二条。
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("内容不能为空")
        if priority not in ("normal", "high"):
            priority = "normal"
        c = self.conn()
        cur = c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, done_at, manual,"
            " assignee, parent_id, blocked_by, rrule, promise)"
            " VALUES(?, NULL, ?, ?, ?, ?, 'open', ?, '', ?, NULL, 1, ?, ?, ?, ?, ?)",
            (self.manual_chat_id(), text, (owner or "").strip(),
             int(due_at) if due_at else None, priority,
             f"manual:{uuid.uuid4().hex}", _now_iso(),
             (assignee or "").strip()[:40], parent_id, blocked_by,
             (rrule or "").strip()[:80], 1 if promise else 0),
        )
        c.commit()
        return int(cur.lastrowid or 0)

    def update_todo(self, todo_id: int, text: str, due_at: int | None = None,
                    owner: str = "", priority: str = "normal",
                    assignee: str | None = None, rrule: str | None = None,
                    blocked_by: int | None = None) -> bool:
        """改自己加的待办。

        只认 manual=1：自动抽出来的改完，下一轮重扫会照原样再写回来，
        让人白改一遍还不如直接不给改。
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("内容不能为空")
        if priority not in ("normal", "high"):
            priority = "normal"
        c = self.conn()
        sets = ["text=?", "owner=?", "due_at=?", "priority=?"]
        args: list[Any] = [text, (owner or "").strip(),
                           int(due_at) if due_at else None, priority]
        if assignee is not None:
            sets.append("assignee=?")
            args.append((assignee or "").strip()[:40])
        if rrule is not None:
            sets.append("rrule=?")
            args.append((rrule or "").strip()[:80])
        if blocked_by is not None:
            sets.append("blocked_by=?")
            args.append(blocked_by or None)
        args.append(int(todo_id))
        cur = c.execute(f"UPDATE todo SET {', '.join(sets)} WHERE id=? AND manual=1", args)
        c.commit()
        return bool(cur.rowcount)

    def todo_children(self, parent_id: int) -> list[dict]:
        rows = self.conn().execute(
            "SELECT id, text, status, due_at, assignee FROM todo WHERE parent_id=?"
            " ORDER BY id", (int(parent_id),)).fetchall()
        return [dict(r) for r in rows]

    def todo_progress(self, parent_id: int) -> dict[str, int]:
        """父项进度按子项算。一条子项都没有时返回 total=0，前端不显示进度条。"""
        row = self.conn().execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS d"
            "  FROM todo WHERE parent_id=?", (int(parent_id),)).fetchone()
        return {"total": int(row["n"] or 0), "done": int(row["d"] or 0)}

    def todo_by_assignee(self, since: int | None = None) -> list[dict[str, Any]]:
        """每人完成率（C03）。只统计有 assignee 的，空的不算"某人"。"""
        q = ("SELECT t.assignee AS name,"
             " SUM(CASE WHEN t.status='open' THEN 1 ELSE 0 END) AS open,"
             " SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END) AS done,"
             " SUM(CASE WHEN t.status='open' AND t.due_at IS NOT NULL"
             "          AND t.due_at < ? THEN 1 ELSE 0 END) AS late"
             "  FROM todo t LEFT JOIN message m ON m.id = t.message_id"
             " WHERE t.assignee<>''")
        args: list[Any] = [int(time.time())]
        if since:
            q += " AND " + _TODO_TIME + " >= ?"
            args.append(int(since))
        q += " GROUP BY t.assignee ORDER BY open DESC, name"
        out = []
        for r in self.conn().execute(q, args):
            total = (r["open"] or 0) + (r["done"] or 0)
            out.append({"name": r["name"], "open": r["open"] or 0,
                        "done": r["done"] or 0, "late": r["late"] or 0,
                        "rate": round((r["done"] or 0) / total, 3) if total else 0})
        return out

    def link_todo(self, todo_id: int, message_id: int) -> bool:
        """把待办指回原文（D13）。自动抽的也有 message_id，这里用于手工补链。"""
        cur = self.conn().execute("UPDATE todo SET message_id=? WHERE id=?",
                                  (int(message_id), int(todo_id)))
        self.conn().commit()
        return bool(cur.rowcount)

    def delete_todo(self, todo_id: int) -> bool:
        """删自己加的待办。自动抽的删了会被重扫回来，所以也只认 manual=1。"""
        c = self.conn()
        cur = c.execute("DELETE FROM todo WHERE id=? AND manual=1", (int(todo_id),))
        c.commit()
        return bool(cur.rowcount)

    def todo_counts(self, since: int | None = None) -> dict[str, int]:
        """按状态数待办。since 给了就只数这个时间点之后的，和列表口径一致。"""
        q = ("SELECT t.status, COUNT(*) AS n FROM todo t"
             "  LEFT JOIN message m ON m.id = t.message_id")
        args: list[Any] = []
        if since:
            q += f" WHERE {_TODO_TIME} >= ?"
            args.append(int(since))
        q += " GROUP BY t.status"
        rows = self.conn().execute(q, args).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ------------------------------------------------------------ 设置 / 周次
    def meta_get(self, key: str, default: str = "") -> str:
        row = self.conn().execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        c = self.conn()
        c.execute("INSERT INTO meta(k, v) VALUES(?,?)"
                  " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))
        c.commit()

    def term_start(self, now: float | None = None) -> int:
        """课表第一周的周一 00:00，用来给周次编号。

        优先用用户设过的学期起点（meta `term_start`）。没设过才推算：取库里
        最早一条日程所在的那一周——这些日程本来就是这学期的事，比让用户
        去设置里填日期省事。库里还没有日程时退回本周一，至少周次是连续的。

        推算值只是兜底：只要有一条随手记的日程标在了开学前，整学期的周次
        就会全错一位，所以界面上给了"改学期起点"，改过就以库里为准。
        """
        raw = self.meta_get("term_start", "")
        if raw.strip().isdigit():
            return int(raw)
        row = self.conn().execute("SELECT MIN(start_at) AS a FROM event").fetchone()
        base = int(row["a"]) if row and row["a"] else int(now or time.time())
        lt = time.localtime(base - time.localtime(base).tm_wday * 86400)
        return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))

    # ------------------------------------------------------------ 学期
    def term(self) -> dict[str, Any]:
        """当前学期的设置。没设过就按推算值给一个，前端可以直接用。"""
        start = self.term_start()
        weeks = 20
        name = ""
        raw_w = self.meta_get("term_weeks", "")
        if raw_w.strip().isdigit():
            weeks = max(1, min(int(raw_w), 30))
        name = self.meta_get("term_name", "")
        return {"start_at": start, "weeks": weeks, "name": name,
                # 是用户设的还是推算的——界面上要说清楚，否则改了课表周次
                # 对不上时用户不知道该信谁
                "manual": bool(self.meta_get("term_start", "").strip().isdigit())}

    def set_term(self, start_at: int, weeks: int = 20, name: str = "") -> dict[str, Any]:
        if not start_at:
            raise ValueError("缺少学期开始日期")
        weeks = max(1, min(int(weeks or 20), 30))
        self.meta_set("term_start", str(int(start_at)))
        self.meta_set("term_weeks", str(weeks))
        self.meta_set("term_name", (name or "").strip())
        return self.term()

    # ------------------------------------------------------------ 日程
    def manual_chat_id(self) -> int:
        """手工日程挂在一个虚拟群里。

        event.chat_id 是 NOT NULL 外键，而自己加的日程没有来源群。
        给它一个固定的「我添加的」群，比给老库重建表省事，
        界面上也能一眼分清哪条是自己排的、哪条是从群里抽的。
        """
        row = self.conn().execute("SELECT id FROM chat WHERE chat_key=?",
                                  (MANUAL_CHAT_KEY,)).fetchone()
        if row:
            return int(row["id"])
        return self.ensure_chat(MANUAL_CHAT_KEY, MANUAL_CHAT_NAME, "group")

    def add_event(self, kind: str, title: str, start_at: int,
                  end_at: int | None = None, all_day: int = 0,
                  place: str = "", repeat: str = "") -> int:
        """加一条手工日程，返回新 id。

        dedupe 用随机串而不是「标题+时间」：同一天上下午各一场同一门课
        是常事，按内容去重会静默吞掉第二条。
        """
        title = (title or "").strip()
        if not title:
            raise ValueError("标题不能为空")
        if not start_at:
            raise ValueError("缺少开始时间")
        if kind not in SCHEDULE_LABELS:
            kind = "other"
        if end_at and int(end_at) <= int(start_at):
            end_at = None            # 结束早于开始，当没填
        c = self.conn()
        cur = c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,NULL,?,?,?,?,?,?,?,?,?,?,1)",
            (self.manual_chat_id(), kind, title, int(start_at),
             int(end_at) if end_at else None, 1 if all_day else 0,
             (place or "").strip(), repeat or "", None,
             f"manual:{uuid.uuid4().hex}", _now_iso()),
        )
        c.commit()
        return int(cur.lastrowid or 0)

    def delete_event(self, event_id: int) -> bool:
        """删任意一条日程（手工 + 自动抽的）。

        自动抽的删了，重扫会把它再抽回来——所以删的同时记一条「墓碑」，
        记录它抽取时的 dedupe 键。下次 insert_events 撞到这个键就跳过，
        这样"删了"才是真删了，而不是下轮整理又冒出来。
        """
        c = self.conn()
        row = c.execute("SELECT dedupe, manual FROM event WHERE id=?",
                        (int(event_id),)).fetchone()
        if not row:
            return False
        cur = c.execute("DELETE FROM event WHERE id=?", (int(event_id),))
        # 自动抽的（manual=0）才需要墓碑：手工的 dedupe 是随机串，
        # 不会在重扫里重建，记了也没用。
        if int(row["manual"]) == 0 and row["dedupe"]:
            c.execute(
                "INSERT OR IGNORE INTO event_tomb(dedupe, created_at) VALUES(?,?)",
                (row["dedupe"], _now_iso()))
        c.commit()
        return bool(cur.rowcount)

    def update_event(self, event_id: int, **fields: Any) -> bool:
        """改一条日程的细节（时间、标题、地点等）。

        自动抽出来的也能改——认错时间是抽取的常见错，用户手动纠正后
        应该留住。所以改完就打上 manual 标记：下次重扫时 INSERT OR IGNORE
        撞到同一 dedupe 会跳过，用户的修改不会被原样覆盖回去。
        """
        allowed = ("kind", "title", "start_at", "end_at", "all_day", "place", "repeat")
        sets: list[str] = []
        args: list[Any] = []
        for k in allowed:
            if k not in fields:
                continue
            v = fields[k]
            if k == "kind" and v not in SCHEDULE_LABELS:
                v = "other"
            if k == "title":
                v = (v or "").strip()
                if not v:
                    raise ValueError("标题不能为空")
            if k == "start_at":
                if not v:
                    raise ValueError("缺少开始时间")
                v = int(v)
            if k == "end_at":
                v = int(v) if v else None
            if k == "place":
                v = (v or "").strip()
            if k == "all_day":
                v = 1 if v else 0
            if k == "repeat":
                v = v or ""
            sets.append(f"{k}=?")
            args.append(v)
        if not sets:
            return False
        # 结束早于开始：和 add_event 一致，当没填
        if "end_at" in fields and fields.get("end_at") and fields.get("start_at"):
            if int(fields["end_at"]) <= int(fields["start_at"]):
                # 把已经加进 sets 的 end_at 改成 None
                for i, s in enumerate(sets):
                    if s == "end_at=?":
                        args[i] = None
        # 用户改过的视同手工管理：可删、重扫不覆盖
        sets.append("manual=1")
        args.append(int(event_id))
        c = self.conn()
        cur = c.execute(f"UPDATE event SET {', '.join(sets)} WHERE id=?", args)
        c.commit()
        return bool(cur.rowcount)

    def insert_events(self, rows: Sequence[tuple]) -> int:
        if not rows:
            return 0
        # 墓碑里的 dedupe 键不抽回来：这些是用户删过的，重扫跳过。
        tombs = {r["dedupe"] for r in self.conn().execute("SELECT dedupe FROM event_tomb")}
        if tombs:
            rows = [r for r in rows if r[10] not in tombs]
        if not rows:
            return 0
        cur = self.conn().executemany(
            "INSERT OR IGNORE INTO event(chat_id, message_id, kind, title, start_at,"
            " end_at, all_day, place, repeat, weekday, dedupe, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        return cur.rowcount or 0

    def schedule(self, start: int, end: int, limit: int = 400) -> list[dict]:
        """窗口内的日程：抽取的事件 + 待办的截止日。

        两路合并而不是各给一个列表：用户问的是"我接下来有什么事"，
        分成"日程"和"截止"两个视图，等于让他自己拼。
        """
        c = self.conn()
        rows: list[dict] = []

        base = ("SELECT e.id, e.kind, e.title, e.start_at, e.end_at, e.all_day,"
                "       e.place, e.repeat, e.weekday, e.message_id, e.manual,"
                "       c.name AS chat_name"
                "  FROM event e JOIN chat c ON c.id = e.chat_id")

        def add(e: dict, ts: int, eid) -> None:
            dur = (int(e["end_at"]) - int(e["start_at"])) if e["end_at"] else None
            rows.append({
                "id": eid, "kind": e["kind"],
                "label": SCHEDULE_LABELS.get(e["kind"], "日程"),
                "title": e["title"], "start_at": ts,
                "end_at": (ts + dur) if dur and dur > 0 else None,
                "all_day": int(e["all_day"]), "place": e["place"] or "",
                "owner": "", "chat_name": e["chat_name"],
                "message_id": e["message_id"], "source": "event",
                "repeat": e["repeat"] or "",
                # 只有手动的能删；自动抽的删了下次重扫又回来
                "manual": int(e.get("manual") or 0),
                "event_id": int(e["id"]),
                # 每周重复的行是展开出来的某一occurrence，编辑时要写回
                # 系列的锚点日期，不能把某一周的日期当成整串的起点。
                "base_start_at": int(e["start_at"]),
            })

        for r in c.execute(base + " WHERE e.repeat='' AND e.start_at>=? AND e.start_at<=?",
                           (start, end)):
            add(dict(r), int(r["start_at"]), f"e{r['id']}")

        # 重复事件按周展开。只往前铺 18 周：一学期够了，再往后就是
        # "每周一开会"这种一次性通知被无限复制，反而污染日程。
        for r in c.execute(base + " WHERE e.repeat='weekly' AND e.start_at<=?", (end,)):
            e = dict(r)
            cur, step = int(e["start_at"]), 0
            while cur <= end and step < 18 * 7:
                if cur >= start:
                    add(e, cur, f"e{e['id']}@{cur}")
                cur += 7 * 86400
                step += 7

        # 待办补上"消息没被抽成事件、但确实有截止日"的那些。
        # 同一条消息已经有具体时段的事件时跳过：否则"晚 9 点开班会"会同时
        # 出现一条 21:00 的会议和一条 21:00 的截止，用户以为有两件事。
        event_mids = {int(r["message_id"]) for r in rows if r["message_id"]}
        for r in c.execute(
            "SELECT t.id, t.text AS title, t.due_at, t.owner, t.message_id,"
            "       c.name AS chat_name"
            "  FROM todo t JOIN chat c ON c.id = t.chat_id"
            " WHERE t.status='open' AND t.due_at IS NOT NULL"
            "   AND t.due_at>=? AND t.due_at<=? ORDER BY t.due_at",
            (start, end),
        ):
            if r["message_id"] and int(r["message_id"]) in event_mids:
                continue
            ts = int(r["due_at"])
            rows.append({
                "id": f"t{r['id']}", "kind": "deadline", "label": "截止",
                "title": r["title"], "start_at": ts, "end_at": None,
                # 23:59 是"当天为止"的约定，不是真的要半夜开会
                "all_day": 1 if (ts % 86400) >= 86340 else 0,
                "place": "", "owner": r["owner"] or "",
                "chat_name": r["chat_name"], "message_id": r["message_id"],
                "source": "todo", "repeat": "",
                "manual": 0, "event_id": None,
                "base_start_at": None,
            })

        rows.sort(key=lambda x: (x["start_at"], x["kind"] != "deadline"))
        # 同一条通知常被转到好几个班群，日程里出现三遍只会让人以为有三场。
        # 但自己加的日程不参与这层去重：同一天上下午各一场同名课是常事，
        # 按"标题+日期"去重会静默吞掉第二条。
        out: list[dict] = []
        seen2: set[tuple[str, int]] = set()
        for r in rows:
            if r.get("manual"):
                out.append(r)
                continue
            k = (re.sub(r"[\s\W_]+", "", r["title"])[:24], r["start_at"] // 86400)
            if k in seen2:
                continue
            seen2.add(k)
            out.append(r)
        return out[:limit]

    def schedule_sources(self) -> list[dict]:
        """日程的来源群：每个群抽出了多少条日程，用于「屏蔽无用来源」。

        只统计真正的日程（event），不含待办截止；手工加的挂在一个虚拟群
        「我添加的」下，单独归一类。
        """
        c = self.conn()
        rows = c.execute(
            "SELECT c.name AS chat_name, c.chat_key AS chat_key, c.type AS chat_type,"
            "       COUNT(e.id) AS n"
            "  FROM event e JOIN chat c ON c.id = e.chat_id"
            " GROUP BY e.chat_id"
            " ORDER BY n DESC, c.name").fetchall()
        return [
            {"chat_name": r["chat_name"], "chat_key": r["chat_key"],
             "chat_type": r["chat_type"], "n": int(r["n"])}
            for r in rows
        ]

    def todo_sources(self) -> list[dict]:
        """待办的来源群：每个群抽出多少条待办。

        口径和日程那边一样，但只数 todo 表——一个群可能只发作业不排日程，
        用日程的数字去管待办会漏掉它。
        """
        rows = self.conn().execute(
            "SELECT c.name AS chat_name, c.chat_key AS chat_key, c.type AS chat_type,"
            "       COUNT(t.id) AS n,"
            "       SUM(CASE WHEN t.status='open' THEN 1 ELSE 0 END) AS open_n"
            "  FROM todo t JOIN chat c ON c.id = t.chat_id"
            " GROUP BY t.chat_id"
            " ORDER BY n DESC, c.name").fetchall()
        return [
            {"chat_name": r["chat_name"], "chat_key": r["chat_key"],
             "chat_type": r["chat_type"], "n": int(r["n"]),
             "open_n": int(r["open_n"] or 0)}
            for r in rows
        ]

    # ------------------------------------------------------------ 资料库分类
    def _migrate_v8(self, c: sqlite3.Connection) -> None:
        """100 条改造带来的新表与新列。

        全部 IF NOT EXISTS / 判断后再 ALTER：老库升级不该有任何一步要求
        "先清库"。新列一律带默认值，老数据不用回填也能正常工作。
        """
        # --- 文件正文（B01 / C14）。正文与 OCR 文本共用一张表：
        #     对检索来说"字从哪来"不重要，分两张表只会让"搜不到"多一个原因。
        c.execute(
            "CREATE TABLE IF NOT EXISTS file_text ("
            " att_id INTEGER PRIMARY KEY REFERENCES attachment(id) ON DELETE CASCADE,"
            " text   TEXT NOT NULL DEFAULT '',"
            " pages  TEXT NOT NULL DEFAULT '[]',"
            " chars  INTEGER NOT NULL DEFAULT 0,"
            " engine TEXT NOT NULL DEFAULT '',"
            " err    TEXT NOT NULL DEFAULT '',"
            " at     TEXT NOT NULL DEFAULT '')"
        )
        c.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5("
            " text, content='file_text', content_rowid='att_id',"
            " tokenize='unicode61 remove_diacritics 2')"
        )
        c.execute("CREATE TRIGGER IF NOT EXISTS file_text_ai AFTER INSERT ON file_text BEGIN"
                  " INSERT INTO file_fts(rowid, text) VALUES(new.att_id, new.text); END")
        c.execute("CREATE TRIGGER IF NOT EXISTS file_text_ad AFTER DELETE ON file_text BEGIN"
                  " INSERT INTO file_fts(file_fts, rowid, text)"
                  " VALUES('delete', old.att_id, old.text); END")
        c.execute("CREATE TRIGGER IF NOT EXISTS file_text_au AFTER UPDATE OF text ON file_text BEGIN"
                  " INSERT INTO file_fts(file_fts, rowid, text)"
                  " VALUES('delete', old.att_id, old.text);"
                  " INSERT INTO file_fts(rowid, text) VALUES(new.att_id, new.text); END")
        # 切片：长文档问答按页取，页码要能回到原页
        c.execute(
            "CREATE TABLE IF NOT EXISTS file_chunk ("
            " att_id INTEGER NOT NULL, page INTEGER NOT NULL DEFAULT 1,"
            " ord INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL,"
            " PRIMARY KEY(att_id, page, ord))"
        )

        # --- 文件标签（E01）：分类是一棵树，标签是横向的，两者叠加筛
        c.execute(
            "CREATE TABLE IF NOT EXISTS file_tag ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,"
            " color TEXT NOT NULL DEFAULT '', at TEXT NOT NULL DEFAULT '')"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS file_tag_map ("
            " att_id INTEGER NOT NULL REFERENCES attachment(id) ON DELETE CASCADE,"
            " tag_id INTEGER NOT NULL REFERENCES file_tag(id) ON DELETE CASCADE,"
            " PRIMARY KEY(att_id, tag_id))"
        )

        # --- 保存的检索（B08）
        c.execute(
            "CREATE TABLE IF NOT EXISTS saved_search ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " query TEXT NOT NULL DEFAULT '', filters TEXT NOT NULL DEFAULT '{}',"
            " pinned INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '')"
        )

        # --- 回答反馈（C13）
        c.execute(
            "CREATE TABLE IF NOT EXISTS feedback ("
            " id INTEGER PRIMARY KEY, q TEXT NOT NULL DEFAULT '',"
            " answer TEXT NOT NULL DEFAULT '', vote INTEGER NOT NULL DEFAULT 0,"
            " note TEXT NOT NULL DEFAULT '', chat_id INTEGER,"
            " created_at TEXT NOT NULL DEFAULT '')"
        )

        # --- 提示词模板（C12）
        c.execute(
            "CREATE TABLE IF NOT EXISTS prompt_tpl ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL, body TEXT NOT NULL,"
            " builtin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '')"
        )

        # --- 自动归档规则（E07）
        c.execute(
            "CREATE TABLE IF NOT EXISTS archive_rule ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
            " match_json TEXT NOT NULL DEFAULT '{}', target TEXT NOT NULL DEFAULT '',"
            " enabled INTEGER NOT NULL DEFAULT 1, last_run TEXT,"
            " created_at TEXT NOT NULL DEFAULT '')"
        )

        # --- 链接卡片（A07）：抓过一次就缓存，失败也缓存（30 天后重试）
        c.execute(
            "CREATE TABLE IF NOT EXISTS link_card ("
            " url TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',"
            " desc_text TEXT NOT NULL DEFAULT '', site TEXT NOT NULL DEFAULT '',"
            " at TEXT NOT NULL DEFAULT '')"
        )

        acols = {r["name"] for r in c.execute("PRAGMA table_info(attachment)")}
        if "last_open_at" not in acols:
            c.execute("ALTER TABLE attachment ADD COLUMN last_open_at INTEGER NOT NULL DEFAULT 0")
        if "text_state" not in acols:
            # '' 未抽 / ok / none（抽不出）/ err
            c.execute("ALTER TABLE attachment ADD COLUMN text_state TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE INDEX IF NOT EXISTS idx_att_open ON attachment(last_open_at)")

        # --- 待办：分派（C03）、子任务（D03）、重复（D04）、承诺（C02）
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(todo)")}
        if "assignee" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN assignee TEXT NOT NULL DEFAULT ''")
        if "parent_id" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN parent_id INTEGER")
        if "blocked_by" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN blocked_by INTEGER")
        if "rrule" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN rrule TEXT NOT NULL DEFAULT ''")
        if "promise" not in tcols:
            c.execute("ALTER TABLE todo ADD COLUMN promise INTEGER NOT NULL DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_todo_parent ON todo(parent_id)")

        # --- 消息：引用回复（A04）、合并转发的子消息（A06）、撤回（A05）
        mcols = {r["name"] for r in c.execute("PRAGMA table_info(message)")}
        if "reply_to" not in mcols:
            c.execute("ALTER TABLE message ADD COLUMN reply_to INTEGER")
        if "sub_of" not in mcols:
            c.execute("ALTER TABLE message ADD COLUMN sub_of INTEGER NOT NULL DEFAULT 0")
        if "ocr_text" not in mcols:
            c.execute("ALTER TABLE message ADD COLUMN ocr_text TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_reply ON message(reply_to)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_msg_sub ON message(sub_of)")

        # 默认提示词模板。只在表为空时灌一次，用户删光了也不重灌。
        n = c.execute("SELECT COUNT(*) FROM prompt_tpl").fetchone()[0]
        if not n:
            for name, body in _BUILTIN_TPL:
                c.execute("INSERT INTO prompt_tpl(name, body, builtin, created_at) VALUES(?,?,?,?)",
                          (name, body, 1, _now_iso()))

    def _seed_file_cats(self, c: sqlite3.Connection) -> None:
        """把内置分类写进 file_cat，只在缺的时候补，不覆盖用户改过的名字。

        内置分类的 key 由 filetopic 的自动分类器产出，两边必须一致，
        所以这里直接读它的 LABELS / PRIORITY，不另抄一份。
        """
        from .filetopic import LABELS, PRIORITY      # 延迟导入：filetopic 反过来 import 本模块
        have = {r["key"] for r in c.execute("SELECT key FROM file_cat")}
        now = _now_iso()
        for i, key in enumerate(PRIORITY):
            if key in have:
                continue
            c.execute("INSERT INTO file_cat(key, label, sort, builtin, at)"
                      " VALUES(?,?,?,1,?)",
                      (key, LABELS.get(key, key), i * 10, now))

    def file_cats(self) -> list[dict[str, Any]]:
        """分类列表，带每个分类下的文件数。

        数的是**生效分类**：用户手动改过的按改过的算，没改的按自动分类算。
        这样改完分类，胶囊上的数字立刻跟着动，不会出现"改了但数没变"。
        """
        c = self.conn()
        counts: dict[str, int] = {}
        for r in c.execute(
            "SELECT COALESCE(NULLIF(a.cat_override,''), NULLIF(t.topic,''), 'other') AS k,"
            "       COUNT(*) AS n"
            "  FROM attachment a LEFT JOIN file_topic t ON t.att_id = a.id"
            " GROUP BY k"
        ):
            counts[r["k"]] = int(r["n"])
        rows = c.execute("SELECT key, label, sort, builtin FROM file_cat"
                         " ORDER BY sort, key").fetchall()
        return [{**dict(r), "builtin": int(r["builtin"]), "n": counts.get(r["key"], 0)}
                for r in rows]

    def file_cat_add(self, label: str) -> dict[str, Any] | None:
        """新建自定义分类。重名（不区分大小写）就返回 None。"""
        label = (label or "").strip()
        if not label:
            return None
        c = self.conn()
        dup = c.execute("SELECT key FROM file_cat WHERE label=? COLLATE NOCASE",
                        (label,)).fetchone()
        if dup:
            return None
        # key 用递增序号而不是拼音/哈希：中文转写不可靠，而 key 只是内部引用，
        # 用户在界面上永远只看得到 label。
        n = 0
        for r in c.execute("SELECT key FROM file_cat WHERE key LIKE 'u_%'"):
            try:
                n = max(n, int(r["key"][2:]))
            except ValueError:
                pass
        key = f"u_{n + 1}"
        top = c.execute("SELECT COALESCE(MAX(sort), 0) m FROM file_cat").fetchone()["m"]
        c.execute("INSERT INTO file_cat(key, label, sort, builtin, at) VALUES(?,?,?,0,?)",
                  (key, label, int(top) + 10, _now_iso()))
        return {"key": key, "label": label, "sort": int(top) + 10,
                "builtin": 0, "n": 0}

    def file_cat_rename(self, key: str, label: str) -> bool:
        label = (label or "").strip()
        if not label:
            return False
        c = self.conn()
        dup = c.execute("SELECT key FROM file_cat WHERE label=? COLLATE NOCASE AND key<>?",
                        (label, key)).fetchone()
        if dup:
            return False
        cur = c.execute("UPDATE file_cat SET label=? WHERE key=?", (label, key))
        return cur.rowcount > 0

    def file_cat_delete(self, key: str) -> dict[str, Any]:
        """删自定义分类：它下面的文件回落到自动分类，文件夹记录一并清掉。

        内置分类不给删——自动分类器还会产出这个 key，删了下次整理又冒出来，
        用户会觉得"删不掉"。改名可以，删不行。
        """
        c = self.conn()
        row = c.execute("SELECT builtin FROM file_cat WHERE key=?", (key,)).fetchone()
        if not row:
            return {"ok": False, "detail": "分类不存在"}
        if int(row["builtin"]):
            return {"ok": False, "detail": "内置分类不能删除，可以改名"}
        folders = [dict(r) for r in c.execute(
            "SELECT id, rel FROM file_folder WHERE cat=?", (key,))]
        c.execute("UPDATE attachment SET folder_id=NULL WHERE folder_id IN"
                  " (SELECT id FROM file_folder WHERE cat=?)", (key,))
        c.execute("UPDATE attachment SET cat_override='' WHERE cat_override=?", (key,))
        c.execute("DELETE FROM file_folder WHERE cat=?", (key,))
        c.execute("DELETE FROM file_cat WHERE key=?", (key,))
        return {"ok": True, "folders": folders}

    # ------------------------------------------------------------ 资料库文件夹
    def folders(self, cat: str | None = None) -> list[dict[str, Any]]:
        """文件夹列表，带每个文件夹里的文件数。"""
        c = self.conn()
        q = ("SELECT f.id, f.cat, f.name, f.rel, f.at, COUNT(a.id) AS n"
             "  FROM file_folder f LEFT JOIN attachment a ON a.folder_id = f.id")
        args: list[Any] = []
        if cat:
            q += " WHERE f.cat = ?"
            args.append(cat)
        q += " GROUP BY f.id ORDER BY f.name"
        return [{**dict(r), "n": int(r["n"])} for r in c.execute(q, args)]

    def folder_get(self, folder_id: int) -> dict[str, Any] | None:
        row = self.conn().execute(
            "SELECT id, cat, name, rel FROM file_folder WHERE id=?",
            (int(folder_id),)).fetchone()
        return dict(row) if row else None

    def folder_add(self, cat: str, name: str, rel: str) -> dict[str, Any] | None:
        name = (name or "").strip()
        if not name:
            return None
        c = self.conn()
        dup = c.execute("SELECT id FROM file_folder WHERE cat=? AND name=? COLLATE NOCASE",
                        (cat, name)).fetchone()
        if dup:
            return None
        cur = c.execute("INSERT INTO file_folder(cat, name, rel, at) VALUES(?,?,?,?)",
                        (cat, name, rel, _now_iso()))
        return {"id": int(cur.lastrowid), "cat": cat, "name": name, "rel": rel, "n": 0}

    def folder_rename(self, folder_id: int, name: str, rel: str) -> bool:
        name = (name or "").strip()
        if not name:
            return False
        c = self.conn()
        row = c.execute("SELECT cat FROM file_folder WHERE id=?",
                        (int(folder_id),)).fetchone()
        if not row:
            return False
        dup = c.execute("SELECT id FROM file_folder WHERE cat=? AND name=? COLLATE NOCASE"
                        " AND id<>?", (row["cat"], name, int(folder_id))).fetchone()
        if dup:
            return False
        c.execute("UPDATE file_folder SET name=?, rel=? WHERE id=?", (name, rel, int(folder_id)))
        return True

    def folder_delete(self, folder_id: int) -> dict[str, Any]:
        """删文件夹记录。里面的文件由调用方先搬出去，这里只清表。"""
        c = self.conn()
        row = c.execute("SELECT id, cat, name, rel FROM file_folder WHERE id=?",
                        (int(folder_id),)).fetchone()
        if not row:
            return {"ok": False, "detail": "文件夹不存在"}
        c.execute("UPDATE attachment SET folder_id=NULL WHERE folder_id=?", (int(folder_id),))
        c.execute("DELETE FROM file_folder WHERE id=?", (int(folder_id),))
        return {"ok": True, "folder": dict(row)}

    def export_rows(self, **kwargs: Any) -> list[dict]:
        kwargs.pop("offset", None)
        rows, _ = self.search(limit=100000, offset=0, **kwargs)
        return rows
