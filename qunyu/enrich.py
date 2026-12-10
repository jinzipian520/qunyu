"""整理器：把"原始消息"变成"能用的信息"。

三件事，一次扫库做完，都是增量的：
  1. 分类（topics）→ 写 message.topic；
  2. 待办（todo）→ 抽出可执行句子，写 todo 表；
  3. 文件（files）→ 把附件复制到资料库。

为什么放在一个"整理器"里而不是塞进入库路径：
入库只该做一件事——把消息原样、幂等地存下来。分类和抽取都可能改规则、
都可能出错重跑，它们必须能单独重放，而不牵连数据本身。
`enriched` 标记就是重放的游标：规则改了，把标记清零就能全量重算。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config
from .files import FileLibrary
from .filetopic import FileTopics
from .schedule import DEFAULT_PERIODS, extract_events
from .store import Store, _now_iso
from .todo import extract_todos
from .topics import classify_topic


class Enricher:
    def __init__(self, store: Store, cfg: Config):
        self.store = store
        self.cfg = cfg
        self._lock = threading.Lock()
        self._account_root: Path | None = None
        self._account_at = 0.0
        self.last_result: dict[str, Any] = {}
        self.last_run = 0.0
        self.running = False

        opts = (cfg.data.get("enrich") or {})
        self.enabled = bool(opts.get("enabled", True))
        self.batch = int(opts.get("batch", 3000))
        # 太久以前的消息不再抽待办：三个月前的"明天交材料"今天已经没意义，
        # 留在清单里只会把真正要做的挤下去。
        self.todo_max_age = int(opts.get("todo_max_age_days", 120))
        fopts = opts.get("files") or {}
        self.files_enabled = bool(fopts.get("enabled", True))
        # 每轮别拷太多：整理跑在同步线程里，一个大文件拷贝会把采集卡住
        self.files_per_round = int(fopts.get("per_round", 30))
        root = str(fopts.get("root") or "").strip()
        self.library_root = Path(root) if root else (Path(store.db_path).parent / "资料库")
        self.files = FileLibrary(
            store, self.library_root,
            account_root=None,
            max_mb=float(fopts.get("max_mb", 200)),
            copy=bool(fopts.get("copy", True)),
        )
        # 内容分类（名单/报名表/证明…）要读正文，比归档慢，所以单独一个
        # 游标、单独一批跑，不跟消息分类挤在一条路径上。
        self.file_topics = FileTopics(store)
        # 作息表各校不同，允许在 config 的 schedule.periods 里覆盖节次时刻
        self.periods = dict(DEFAULT_PERIODS)
        for k, v in ((opts.get("schedule") or {}).get("periods") or {}).items():
            try:
                self.periods[int(k)] = (str(v[0]), str(v[1]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        # 屏蔽的日程来源群：这些群（广告、通知轰炸…）抽出来的日程不算数，
        # 避免日程页被垃圾塞满。名字匹配，空串不在匹配范围内。
        self.muted_chats = {
            str(x).strip() for x in ((opts.get("schedule") or {}).get("muted_chats") or [])
            if str(x).strip()
        }
        # 待办单独一份屏蔽名单：只发作业不排日程的群，屏蔽了日程不等于也想
        # 屏蔽待办（反之亦然）。老配置里没有 todo.muted_chats 时沿用日程那份，
        # 升级后行为不变。
        todo_muted = (opts.get("todo") or {}).get("muted_chats")
        if todo_muted is None:
            todo_muted = (opts.get("schedule") or {}).get("muted_chats") or []
        self.todo_muted = {
            str(x).strip() for x in todo_muted if str(x).strip()
        }

    # ------------------------------------------------------------ 环境
    def account_root(self) -> Path | None:
        """微信账号目录，用来找附件源文件。10 分钟缓存一次，避免反复扫盘。"""
        now = time.monotonic()
        if self._account_root is not None and now - self._account_at < 600:
            return self._account_root
        try:
            from .collectors.wechat_local import WeChatLocalCollector

            info = WeChatLocalCollector({}).probe()
            for acct in info.get("accounts") or []:
                p = Path(acct["account"])
                if (p / "db_storage").exists():
                    self._account_root = p
                    self._account_at = now
                    return p
        except Exception:
            pass
        return None

    # ------------------------------------------------------------ 状态
    def pending(self) -> int:
        row = self.store.conn().execute(
            "SELECT COUNT(*) n FROM message WHERE enriched=0").fetchone()
        return int(row["n"])

    def status(self) -> dict[str, Any]:
        c = self.store.conn()
        todos = c.execute(
            "SELECT COUNT(*) n FROM todo WHERE status='open'").fetchone()["n"]
        events = c.execute("SELECT COUNT(*) n FROM event").fetchone()["n"]
        files = self.files.summary() if self.files_enabled else {}
        if files:
            files["topics"] = self.file_topics.counts()
            files["topics_pending"] = self.file_topics.pending()
        return {
            "pending": self.pending(),
            "todos_open": todos,
            "events": events,
            "files": files,
            "running": self.running,
            "last": self.last_result,
            "last_run": self.last_run,
        }

    # ------------------------------------------------------------ 主流程
    def run(self, limit: int | None = None, files_limit: int | None = None,
            log=None) -> dict[str, Any]:
        say = log or (lambda _s: None)
        if not self.enabled:
            return {"ok": True, "skipped": True, "detail": "整理已关闭"}
        if not self._lock.acquire(blocking=False):
            return {"ok": True, "skipped": True, "detail": "上一轮整理还没结束"}

        self.running = True
        started = time.time()
        out: dict[str, Any] = {"ok": True, "scanned": 0, "topics": 0, "todos": 0}
        try:
            out.update(self._classify(limit or self.batch, say))
            # files_limit=0 表示"这轮不碰文件"，与"没传"要区分开：
            # 追积压时只跑分类，不能顺手拷几十个文件把同步线程占住。
            per_files = self.files_per_round if files_limit is None else files_limit
            if self.files_enabled and per_files > 0:
                root = self.account_root()
                if root:
                    self.files.account_root = root
                try:
                    fstat = self.files.run(per_files, say)
                    out["files"] = fstat
                except Exception as exc:      # 归档失败不能影响分类与待办
                    out["files"] = {"ok": False, "detail": str(exc)}
                # 归档完顺手给几个新文件打内容分类。读正文比拷贝便宜得多，
                # 每轮只吃一小批，别让"整理"看起来卡住。
                if self.files_enabled:
                    try:
                        out["file_topics"] = self.file_topics.run(12, say)
                    except Exception as exc:
                        out["file_topics"] = {"ok": False, "detail": str(exc)}
                    # 新归档的文件要算 md5，否则它永远不进重复组。
                    # 这一步纯本地、只读磁盘、不改任何文件，可以无人值守地跑。
                    try:
                        out["dedup"] = self.files.dedup_scan(log=say)
                    except Exception as exc:      # 去重失败不影响归档本身
                        out["dedup"] = {"ok": False, "detail": str(exc)}
                    # 正文索引（B01）：每轮只抽 12 份，一份 PDF 几十毫秒到
                    # 一两秒；多了会把"同步一轮"拖成长任务，用户以为卡死。
                    try:
                        from . import textract
                        out["file_text"] = textract.index_pending(self.store, 12)
                    except Exception as exc:      # noqa: BLE001
                        out["file_text"] = {"ok": False, "detail": str(exc)}
                    # 图片 OCR / 语音转写（A01/A02）：只在引擎装了的时候才动。
                    # 没装就是一次能力探测，不产生任何 IO，也不报错。
                    try:
                        from . import media
                        caps = media.available()
                        if caps["ocr"]["ok"] or caps["asr"]["ok"]:
                            out["media"] = media.enrich_pending(self.store, 6)
                    except Exception as exc:      # noqa: BLE001
                        out["media"] = {"ok": False, "detail": str(exc)}
            out["pending"] = self.pending()
            out["elapsed"] = round(time.time() - started, 2)
        except Exception as exc:
            out = {"ok": False, "detail": str(exc), "pending": self.pending()}
            say(f"整理失败：{exc}")
        finally:
            self.running = False
            self._lock.release()
            self.last_result = out
            self.last_run = time.time()
        return out

    def _classify(self, limit: int, say) -> dict[str, Any]:
        c = self.store.conn()
        # 新的先处理：用户最关心刚刚进来的消息能不能立刻分类
        rows = c.execute(
            "SELECT m.id, m.text, m.kind, m.sent_at, m.is_noise, m.chat_id,"
            "       m.participant_id, c.name AS chat_name"
            "  FROM message m JOIN chat c ON c.id = m.chat_id"
            " WHERE m.enriched = 0"
            " ORDER BY m.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        if not rows:
            return {"scanned": 0, "topics": 0, "todos": 0}

        now = int(time.time())
        cutoff = now - self.todo_max_age * 86400
        # 三个月前的事不可能再"即将发生"，抽出来只会占库
        event_floor = now - 90 * 86400
        updates: list[tuple[str, int]] = []
        todo_rows: list[tuple] = []
        event_rows: list[tuple] = []
        names: dict[int, str] = {}

        for r in rows:
            topic = classify_topic(r["text"], r["kind"])
            updates.append((topic, r["id"]))
            if r["is_noise"] or (self.todo_max_age and r["sent_at"] and r["sent_at"] < cutoff):
                continue
            # 屏蔽的来源群：广告/通知轰炸群里的"截止""会议"都是垃圾，不抽。
            # 日程和待办各认各的名单——有的群只发作业不排日程，反之亦然。
            chat_name = r["chat_name"] or ""
            skip_todo = bool(self.todo_muted) and chat_name in self.todo_muted
            skip_event = bool(self.muted_chats) and chat_name in self.muted_chats
            if skip_todo and skip_event:
                continue
            sender = ""
            pid = r["participant_id"]
            if pid:
                if pid not in names:
                    got = c.execute("SELECT display_name FROM participant WHERE id=?",
                                    (pid,)).fetchone()
                    names[pid] = (got["display_name"] if got else "") or ""
                sender = names[pid]
            for cand in ([] if skip_todo else
                         extract_todos(r["text"], r["kind"], r["sent_at"], sender)):
                # 截止日已经过去一周的任务不再入清单：它要么做完了要么黄了，
                # 留着只会让"待办"变成一份历史记录。
                if cand.due_at and cand.due_at < now - 7 * 86400:
                    continue
                todo_rows.append((
                    r["chat_id"], r["id"], cand.text, cand.owner, cand.due_at,
                    cand.priority, cand.dedupe(), json.dumps(cand.evidence, ensure_ascii=False),
                    _now_iso(),
                ))
            for ev in ([] if skip_event else
                       extract_events(r["text"], r["kind"], r["sent_at"], sender,
                                      self.periods)):
                if (ev.end_at or ev.start_at) < event_floor:
                    continue
                event_rows.append((
                    r["chat_id"], r["id"], ev.kind, ev.title, ev.start_at, ev.end_at,
                    ev.all_day, ev.place, ev.repeat, ev.weekday, ev.dedupe(), _now_iso(),
                ))

        c.execute("BEGIN")
        try:
            c.executemany("UPDATE message SET topic=?, enriched=1 WHERE id=?", updates)
            if todo_rows:
                c.executemany(
                    "INSERT OR IGNORE INTO todo(chat_id, message_id, text, owner, due_at,"
                    " priority, dedupe, evidence, created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)", todo_rows)
            if event_rows:
                c.executemany(
                    "INSERT OR IGNORE INTO event(chat_id, message_id, kind, title, start_at,"
                    " end_at, all_day, place, repeat, weekday, dedupe, created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", event_rows)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

        added = len(todo_rows)
        events = len(event_rows)
        if added or events:
            say(f"整理 {len(rows)} 条 · 新待办 {added} 条 · 新日程 {events} 条")
        return {"scanned": len(rows), "topics": len(updates), "todos": added,
                "events": events}

    def drain(self, rounds: int = 20, log=None) -> dict[str, Any]:
        """连续整理到追平为止（有上限）。

        首次升级时积压几万条，如果每 20 秒只吃 3000 条，用户要盯着"整理中"
        等十几分钟。分类本身很快（几万条几秒），所以一次多跑几轮更合理。
        """
        total = {"scanned": 0, "todos": 0, "rounds": 0, "files": 0}
        for i in range(max(1, rounds)):
            # 第一轮顺带归档文件，后面几轮只做分类，把积压快速吃掉
            res = self.run(log=log, files_limit=None if i == 0 else 0)
            if res.get("skipped"):
                break
            total["scanned"] += res.get("scanned", 0)
            total["todos"] += res.get("todos", 0)
            total["files"] += (res.get("files") or {}).get("exported", 0)
            total["rounds"] += 1
            if not res.get("pending"):
                break
        total["pending"] = self.pending()
        return total

    # ------------------------------------------------------------ 重放
    def reset(self, what: str = "all") -> dict[str, Any]:
        """规则改了以后重算。`all` 只清标记，不动消息本体。"""
        c = self.store.conn()
        # 分类和待办是同一次扫描出来的，重算任何一个都要把标记清回去，
        # 否则 enriched=1 的消息再也不会被扫到。
        if what in ("all", "topics", "todos", "events"):
            c.execute("UPDATE message SET enriched=0, topic=''")
        if what in ("all", "todos"):
            # 自动抽的待办可以重算；手动标过完成的不动，自己写的那几条也不动
            # （"重新整理"不该把用户自己敲进去的待办抹掉）
            c.execute("DELETE FROM todo WHERE status='open' AND manual=0")
        if what in ("all", "events"):
            # 手工加的、以及用户改过的（也标成 manual）不能清掉——
            # "重新整理"不该把人自己排的日程抹掉。
            c.execute("DELETE FROM event WHERE manual=0")
        if what in ("all", "files", "file_topics"):
            c.execute("DELETE FROM file_topic")
        return {"ok": True, "pending": self.pending(),
                "file_topics_pending": self.file_topics.pending()}
