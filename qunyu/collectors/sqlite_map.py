"""通用 SQLite 通道（sqlite_map）。

这是一个「映射式」采集器：你给它一个 SQLite 文件、一张表、一套字段名，
它按游标增量地把行转成标准消息结构。通道本身不关心数据来自哪里，
也不做任何解密、注入或协议模拟——那些不在本项目范围内。

用法：在 config.json 里填好 db_path / table / columns，enabled 改成 true。

    "db_path": "D:/path/to/your.db",
    "table":   "messages",
    "id_column": "rowid",
    "columns": {
        "chat_key": "talker",      "chat_name": "talker_name",
        "sender_key": "sender",    "sender_name": "sender_name",
        "sent_at": "create_time",  "text": "content",
        "server_id": "msg_svr_id", "kind": "type"
    },
    "sent_at_format": "unix",      // unix | text | auto
    "static": {"chat_key": "g1", "chat_name": "某个群", "chat_type": "group"}

sent_at_format 选 auto 时会自动判断秒 / 毫秒 / 字符串时间。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..normalize import normalize_text, to_epoch
from ..store import RawMessage
from .base import Collector


class SqliteMapCollector(Collector):
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.name = cfg.get("name") or "src-db"
        self.label = "SQLite 映射"
        self.db_path = Path(cfg.get("db_path") or "")
        self.table = (cfg.get("table") or "").strip()
        self.id_column = cfg.get("id_column") or "rowid"
        self.columns: dict[str, str] = {k: v for k, v in (cfg.get("columns") or {}).items() if v}
        self.static: dict[str, Any] = cfg.get("static") or {}
        self.batch = int(cfg.get("batch") or 500)
        self.ts_format = cfg.get("sent_at_format") or "auto"

    # ------------------------------------------------------------ 探测
    def probe(self) -> dict[str, Any]:
        if not self.table or not self.db_path:
            return {"ok": False, "detail": "未配置 db_path / table（在 config.json 里填写后启用）"}
        if not self.db_path.exists():
            return {"ok": False, "detail": f"源库不存在：{self.db_path}"}
        try:
            conn = self._open()
            row = conn.execute(f'SELECT COUNT(*) FROM "{self.table}"').fetchone()
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{self.table}")')}
            conn.close()
        except Exception as exc:
            return {"ok": False, "detail": f"打开失败：{exc}"}
        missing = [c for c in self.columns.values() if c not in cols]
        if missing:
            return {"ok": False, "detail": f"表中缺少字段：{', '.join(missing)}"}
        return {"ok": True, "detail": f"{row[0]} 行，字段映射就绪"}

    def _open(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------ 拉取
    def pull(self, cursor: dict[str, Any]) -> tuple[list[RawMessage], dict[str, Any]]:
        if not self.table or not self.db_path.exists():
            return [], cursor
        last = cursor.get("last_seq")
        last_id = int(last) if last and str(last).isdigit() else 0

        select_cols = sorted({self.id_column, *self.columns.values()})
        col_sql = ", ".join(f'"{c}"' for c in select_cols)
        sql = (
            f'SELECT {col_sql} FROM "{self.table}" '
            f'WHERE "{self.id_column}" > ? ORDER BY "{self.id_column}" ASC LIMIT ?'
        )

        conn = self._open()
        try:
            rows = conn.execute(sql, (last_id, self.batch)).fetchall()
        finally:
            conn.close()

        out: list[RawMessage] = []
        max_id = last_id
        for row in rows:
            d = {k: row[k] for k in row.keys()}
            max_id = max(max_id, int(d.get(self.id_column) or 0))
            msg = self._to_message(d)
            if msg:
                out.append(msg)

        return out, {"last_seq": str(max_id), "last_ts": None}

    def _val(self, d: dict, key: str, default: Any = "") -> Any:
        col = self.columns.get(key)
        if col and d.get(col) not in (None, ""):
            return d[col]
        return self.static.get(key, default)

    def _to_message(self, d: dict) -> RawMessage | None:
        text = self._val(d, "text", "")
        if not normalize_text(str(text)):
            return None
        chat_name = str(self._val(d, "chat_name", "未命名会话"))
        chat_key = str(self._val(d, "chat_key", f"chat:{chat_name}"))
        sender_name = str(self._val(d, "sender_name", "未知"))
        sender_key = str(self._val(d, "sender_key", f"user:{sender_name}"))
        sid = self._val(d, "server_id", "")
        return RawMessage(
            chat_key=chat_key,
            chat_name=chat_name,
            chat_type=str(self._val(d, "chat_type", "group")),
            text=str(text),
            sent_at=to_epoch(self._val(d, "sent_at", 0), self.ts_format),
            sender_key=sender_key,
            sender_name=sender_name,
            server_id=str(sid) if sid else None,
            kind=str(self._val(d, "kind", "")) or None,
            raw=json.loads(json.dumps({k: str(v) for k, v in d.items()}, ensure_ascii=False)),
            source=self.name,
        )
