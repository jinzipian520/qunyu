"""本地 HTTP 服务：给界面提供只读 API + 一个手动同步入口。

只绑定 127.0.0.1，不接受外部连接——这条和"数据不出机"是同一件事。
"""

from __future__ import annotations

import csv
import hmac
import io
import json
import mimetypes
import os
import queue
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from .bus import BUS
from .collectors import build
from .config import Config
from .normalize import fmt_time, to_epoch
from . import paths
from .paths import resource
from .preview import describe as describe_file
from .preview import render_pdf
from .schedule import parse_when, span_of
from .service import SyncService
from .store import RawMessage, Store
from .topics import TOPIC_LABELS

MAX_BODY = 16 * 1024 * 1024   # 单次推送上限 16MB，够 5 万条短消息

WEB_DIR = resource("web")


class BadParam(ValueError):
    """参数能看懂但不对（不是数字、越界太多）。冒泡到路由层转成 400。"""


def qint(qs: Any, key: str, default: int = 0, lo: int = 0,
         hi: int | None = None) -> int:
    """从 query string / JSON body 里取一个整数，夹在 lo..hi 之间。

    以前各处都是 `min(int(...), 500)`：只封了上界，`limit=-5` 活着传给 SQLite，
    而 SQLite 把负 LIMIT 当成"不限"，一条 URL 就能把整个库吐出来（37MB）。
    非数字以前是 500 + Python 报错原文，现在抛 BadParam，由路由层回 400。
    """
    raw = qs.get(key) if hasattr(qs, "get") else None
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    if raw is None or raw == "":
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        raise BadParam(f"{key} 应该是整数") from None
    if hi is not None and v > hi:
        v = hi
    if v < lo:
        v = lo
    return v


def payload_to_messages(payload: Any, source: str = "ingest") -> list[RawMessage]:
    """把 API 收到的 JSON 转成 RawMessage。

    宽容一点：接受 `{"messages":[...]}`、裸数组、单个对象三种形态。
    缺 chat_key 就用 chat_name 推，缺 sent_at 就记 0（标记为时间异常），
    宁可入库后由用户修，也不要整批 400——采集端最怕因为一条坏数据全批被拒。
    """
    if isinstance(payload, list):
        items, default_chat = payload, None
    elif isinstance(payload, dict):
        if isinstance(payload.get("messages"), list):
            items, default_chat = payload["messages"], payload.get("chat_name")
        elif "text" in payload:
            items, default_chat = [payload], payload.get("chat_name")
        else:
            return []
    else:
        return []

    out: list[RawMessage] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        chat_name = (raw.get("chat_name") or default_chat or "未命名群").strip()
        sender_name = (raw.get("sender_name") or "未知").strip() or "未知"
        ts = raw.get("sent_at")
        if isinstance(ts, str):
            ts = to_epoch(ts)
        out.append(RawMessage(
            chat_key=raw.get("chat_key") or f"chat:{chat_name}",
            chat_name=chat_name,
            chat_type=raw.get("chat_type") or "group",
            text=raw.get("text") or "",
            sent_at=int(ts or 0),
            sender_key=raw.get("sender_key") or f"user:{sender_name}",
            sender_name=sender_name,
            server_id=raw.get("server_id"),
            kind=raw.get("kind"),
            filename=raw.get("filename"),
            raw=raw.get("raw") or {"api": True},
            source=raw.get("source") or source,
        ))
    return out


class Api:
    def __init__(self, store: Store, service: SyncService, token: str | None = None):
        self.store = store
        self.service = service
        # 非 None 时启用令牌校验：本机其他进程不能随便读这个库
        self.token = token
        self.httpd = None
        self.stopping = False
        self.enricher = service.enricher
        self.agent = service.agent
        # 上次屏蔽的群，用于「取消屏蔽」时判断哪些群要重扫补抽
        self._prev_muted: set[str] = set()
        # 待办那份屏蔽名单上次的值，用来在"取消屏蔽"时知道该补抽哪些群
        self._prev_todo_muted: set[str] = set()
        # 隐私黑名单要在这里挂一次：所有查询都从 store 走，晚一步挂上，
        # 启动后头几秒的界面就会把被屏蔽的群漏出来。
        try:
            from . import privacy
            privacy.apply(store, service.cfg)
        except Exception:                        # noqa: BLE001
            pass
        # 同义词表（B04）。挂在 store 上而不是每次查询传：_where 是唯一入口。
        try:
            syn = (service.cfg.data.get("search") or {}).get("synonyms") or {}
            store.synonyms = {str(k): [str(x) for x in v] for k, v in syn.items()
                              if isinstance(v, list) and v}
        except Exception:                        # noqa: BLE001
            store.synonyms = {}
        # PIN 锁：设了 PIN 就默认锁上，解锁之前所有数据接口都不给。
        # 只在界面上盖一层是骗人的——DOM 里照样有内容，F12 一看就全在。
        try:
            from . import privacy as _pv
            self.locked = bool(_pv.opts(service.cfg).get("pin_hash"))
        except Exception:                        # noqa: BLE001
            self.locked = False

    def check_token(self, qs: dict[str, list[str]], headers) -> bool:
        if not self.token:
            return True
        given = (qs.get("t", [""])[0] or headers.get("X-Qunyu-Token") or "")
        return hmac.compare_digest(given, self.token)

    def files_listing(self, limit: int = 100, chat: str | None = None,
                      cat: str | None = None, topic: str | None = None,
                      folder: str | int | None = None,
                      offset: int = 0, q: str = "", tag: str = "") -> dict[str, Any]:
        """资料库一页。返回 {rows, total}，total 是筛完之后的总数，前端据此分页。"""
        return self.enricher.files.page(limit=limit, chat=chat, cat=cat,
                                        topic=topic, folder=folder, offset=offset,
                                        q=q, tag=tag)

    # ------------------------------------------------ 通讯录
    def people_list(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import people

        def one(k, d=""):
            return (qs.get(k) or [d])[0]

        chat = one("chat")
        chat_id = None
        if chat:
            # 前端下拉用的是 chat_key（"xxx@chatroom"），也允许直接给数字 id
            if chat.isdigit():
                chat_id = int(chat)
            else:
                row = self.store.conn().execute(
                    "SELECT id FROM chat WHERE chat_key=?", (chat,)).fetchone()
                chat_id = int(row["id"]) if row else None
        try:
            limit = min(500, max(1, int(one("limit", "200"))))
        except ValueError:
            limit = 200
        try:
            offset = max(0, int(one("offset", "0")))
        except ValueError:
            offset = 0
        out = people.listing(self.store, q=one("q").strip(), chat_id=chat_id,
                             role=one("role").strip(), sort=one("sort", "recent"),
                             limit=limit, offset=offset)
        out["stats"] = people.stats(self.store)
        out["roles"] = people.roles(self.store)
        return out

    def person_detail(self, pid: int) -> dict[str, Any]:
        from . import people
        d = people.detail(self.store, pid)
        return d or {"ok": False, "detail": "找不到这个人"}

    def person_role(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import people
        try:
            pid = int(body.get("id"))
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 id"}
        ok = people.set_role(self.store, pid, str(body.get("role") or ""))
        return {"ok": ok, "detail": "" if ok else "找不到这个人"}

    def people_merge(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import people
        try:
            keep, drop = int(body.get("keep")), int(body.get("drop"))
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 keep / drop"}
        return people.merge(self.store, keep, drop)

    def people_sync(self) -> dict[str, Any]:
        """手动刷新名册：立刻读一次微信的群成员，不必等下一轮同步。"""
        from . import people
        from .collectors import build

        rows: list[dict[str, Any]] = []
        detail = ""
        for ccfg in self.service.cfg.collectors():
            col = build(ccfg)
            if col is None:
                continue
            try:
                if not col.probe().get("ok"):
                    continue
                rows.extend(col.roster(force=True) or [])
            except Exception as exc:  # noqa: BLE001
                detail = str(exc)
                continue
        if not rows:
            return {"ok": False, "detail": detail or "当前通道读不到群成员名册"}
        out = people.upsert_roster(self.store, rows, log=self.service.log)
        out["ok"] = True
        out["stats"] = people.stats(self.store)
        return out

    # ------------------------------------------------ 察觉层 / 接龙 / 问答 / 交接
    def insight(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        """今天一屏要用的全部数据：简报、学期节律、欠账、截止守卫。

        合成一个接口而不是四个：这四块是同一屏的四个卡片，拆开就是四次
        往返；而且它们共用同一个 now，分开请求会出现"简报说今天 3 件事、
        守卫说 4 个截止"这种因为跨了几秒而不一致的画面。
        """
        from . import insight as ins

        def one(k, d=""):
            return (qs.get(k) or [d])[0]

        now = int(time.time())
        raw_now = one("now", "")
        if raw_now.isdigit():          # 仅供本地核对界面，前端不会带这个参数
            now = int(raw_now)
        try:
            weeks = int(one("weeks", "") or 0) or None
        except ValueError:
            weeks = None
        return {
            "briefing": ins.briefing(self.store, now),
            "rhythm": ins.rhythm(self.store, now, weeks),
            "arrears": ins.arrears(self.store, now),
            "guard": ins.guard(self.store, now, 72),
            "now": now,
        }

    def insight_term(self, body: dict[str, Any]) -> dict[str, Any]:
        """改学期起点。日期由前端给 yyyy-mm-dd。"""
        from .schedule import parse_when
        raw = str(body.get("date") or "").strip()
        try:
            start = parse_when(raw)
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        # 归一化到周一 00:00：周次按整周算，起点落在周三会让"第 3 周"
        # 跨两个自然周，课表和节律对不上。
        lt = time.localtime(start)
        start -= lt.tm_wday * 86400
        lt = time.localtime(start)
        start = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
        try:
            weeks = int(body.get("weeks") or 20)
        except (TypeError, ValueError):
            weeks = 20
        term = self.store.set_term(start, weeks, str(body.get("name") or ""))
        return {"ok": True, "term": term}

    def relay_list(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import relay as relay_mod

        def one(k, d=""):
            return (qs.get(k) or [d])[0]

        # 进页面顺手重扫一遍（内部有 10 分钟限频）：接龙是"越晚看越全"的东西，
        # 每次都要用户点一下"刷新"没有人会点。
        scan = relay_mod.sync(self.store)
        try:
            limit = min(300, max(1, int(one("limit", "100"))))
        except ValueError:
            limit = 100
        try:
            offset = max(0, int(one("offset", "0")))
        except ValueError:
            offset = 0
        out = relay_mod.listing(self.store, status=one("status", "open"),
                                q=one("q").strip(), limit=limit, offset=offset)
        out["scan"] = scan
        return out

    def relay_detail(self, rid: int) -> dict[str, Any]:
        from . import relay as relay_mod
        return relay_mod.detail(self.store, rid)

    def relay_scan(self) -> dict[str, Any]:
        from . import relay as relay_mod
        return relay_mod.sync(self.store, force=True)

    def relay_status(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import relay as relay_mod
        try:
            rid = int(body.get("id"))
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 id"}
        return relay_mod.set_status(self.store, rid, str(body.get("status") or ""))

    def relay_extra(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import relay as relay_mod
        try:
            rid = int(body.get("id"))
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 id"}
        if body.get("remove"):
            return relay_mod.remove_extra(self.store, rid, str(body.get("name") or ""))
        return relay_mod.add_extra(self.store, rid, str(body.get("name") or ""),
                                   str(body.get("note") or ""))

    def kb_ask(self, body: dict[str, Any]) -> dict[str, Any]:
        """在本地消息里找依据，可再让模型总结成一句答案。

        mode=search 只检索（不联网、不花 token）；mode=ai 在检索结果之上
        让模型归纳。**先检索再回答**——模型只看这十几条原文，不能自己编，
        这也是没配模型时功能仍然可用的原因。

        注意 `self.agent.conf` 是 property 不是方法：早先这里写成 `conf()`，
        结果每次勾"AI 归纳"都抛 `'dict' object is not callable`，
        被外面兜住之后界面只显示"AI 归纳没成功"，等于功能一直是坏的。
        """
        from . import kb

        q = str(body.get("q") or "").strip()
        chat = str(body.get("chat") or "").strip() or None
        # 追问（"那地点呢"）本身没有话题，得靠上一问补齐检索词。
        # 前端会带上来；没带就当作独立问题。
        prev = str(body.get("prev") or "").strip() or None
        # 图库里选中的图。它们和聊天记录、资料库一样是"依据"，
        # 只是能提供的东西不同：来源信息 + 同一时段群聊 + OCR 文字。
        images = [int(x) for x in (body.get("images") or []) if str(x).isdigit()]
        try:
            limit = min(20, max(1, int(body.get("limit") or 8)))
        except (TypeError, ValueError):
            limit = 8
        try:
            return kb.ask(self.store, self.agent.conf, q, limit=limit, chat_key=chat,
                          mode="ai" if body.get("mode") == "ai" else "search",
                          prev=prev, images=images)
        except Exception as exc:                       # noqa: BLE001
            # 检索本身炸了也别抛 500：界面会把整段 JSON 当答案画出来。
            from .agent import human_error
            why = human_error(str(exc)) or "检索这一步没跑通"
            return {"ok": False, "detail": why, "q": q, "terms": [],
                    "hits": [], "scanned": 0, "chats": 0}

    # ---------------------------------------------------------- 扩展接口
    def files_tags(self) -> dict[str, Any]:
        return {"tags": self.enricher.files.tags()}

    def file_tags_of(self, att_id: int) -> dict[str, Any]:
        return {"id": att_id, "tags": self.enricher.files.tags_of(int(att_id))}

    def file_tag(self, body: dict[str, Any]) -> dict[str, Any]:
        ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
        if not ids:
            return {"ok": False, "detail": "没有选中文件"}
        return self.enricher.files.set_tags(ids, body.get("tags") or [],
                                            mode=str(body.get("mode") or "add"))

    def file_text_index(self, body: dict[str, Any]) -> dict[str, Any]:
        """抽正文。给一个 id 就抽一份，给 all=1 就补一批。"""
        from . import textract
        if body.get("all"):
            n = max(1, min(200, int(body.get("limit") or 40)))
            return {"ok": True, **textract.index_pending(self.store, n),
                    "status": textract.status(self.store)}
        try:
            att_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 id"}
        if not att_id:
            return {"ok": False, "detail": "缺少 id"}
        return {**textract.index_attachment(self.store, att_id,
                                            force=bool(body.get("force"))),
                "status": textract.status(self.store)}

    def file_media(self, body: dict[str, Any]) -> dict[str, Any]:
        """OCR / 语音转写 / 视频抽帧。没有引擎就明确告诉用户缺什么。"""
        from . import media
        try:
            att_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少 id"}
        if not att_id:
            return {"ok": False, "detail": "缺少 id"}
        return media.enrich_attachment(self.store, att_id, force=bool(body.get("force")))

    def media_caps(self) -> dict[str, Any]:
        from . import media, textract
        return {"caps": media.available(), "text": textract.status(self.store)}

    def near_dups(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import searchx
        days = qint(qs, "days", 30, 1, 365)
        return {"days": days, "groups": searchx.near_groups(self.store, days=days)}

    def searches(self) -> dict[str, Any]:
        from . import searchx
        return {"rows": searchx.saved_list(self.store)}

    def search_save(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import searchx
        return searchx.saved_add(self.store, str(body.get("name") or ""),
                                 str(body.get("query") or ""),
                                 body.get("filters") or {},
                                 bool(body.get("pinned")))

    def search_parse(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import searchx
        q = (qs.get("q") or [""])[0]
        parsed = searchx.resolve(self.store, searchx.parse_query(q))
        # 同义词只扩"关键词"那部分：把 from:/after: 一起塞进变体会搜出荒唐的东西
        base = (parsed.get("text") or "").strip()
        return {"parsed": {k: v for k, v in parsed.items() if k != "raw"},
                "expanded": searchx.expand(base, getattr(self.store, "synonyms", {})) if base else []}

    def synonyms_get(self) -> dict[str, Any]:
        from . import searchx
        return searchx.synonyms_get(self.service.cfg)

    def synonyms_set(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import searchx
        res = searchx.synonyms_set(self.service.cfg, body.get("groups") or {})
        # 立刻生效：不用重启，下一次检索就用新的同义词组
        if res.get("ok"):
            self.store.synonyms = {
                str(k): [str(x) for x in (v or [])] for k, v in
                ((self.service.cfg.data.get("search") or {}).get("synonyms") or {}).items()}
        return res

    def me_state(self) -> dict[str, Any]:
        from . import searchx
        info = searchx.my_keys(self.store, self.service.cfg)
        return {"me": searchx.me(self.service.cfg), "matched": len(info["keys"]),
                "keys": info["keys"][:20]}

    def me_save(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import searchx
        res = searchx.set_me(self.service.cfg, body.get("names") or [],
                             str(body.get("wxid") or ""))
        return res

    def hygiene(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import hygiene as hy
        mode = (qs.get("mode") or ["day"])[0]
        if mode == "gaps":
            return hy.gaps(self.store)
        if mode == "audit":
            return hy.audit(self.store)
        if mode == "missing":
            return hy.missing(self.store)
        if mode == "cold":
            return hy.cold(self.store, qint(qs, "days", 180, 7, 3650))
        if mode == "size":
            return hy.size(self.store)
        return hy.day_report(self.store)

    def hygiene_fix(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import hygiene as hy
        action = str(body.get("action") or "")
        if action == "vacuum":
            return hy.vacuum(self.store)
        return hy.fix(self.store, action)

    def people_candidates(self, qs) -> dict[str, Any]:
        from . import peoplex
        return {"rows": peoplex.candidates(self.store, qint(qs, "limit", 40, 1, 200))}

    def people_graph(self, qs) -> dict[str, Any]:
        from . import peoplex
        return peoplex.graph(self.store, limit=qint(qs, "limit", 60, 10, 300))

    def people_timeline(self, qs) -> dict[str, Any]:
        from . import peoplex
        pid = qint(qs, "id", 0, 0, 2 ** 62)
        if not pid:
            return {"ok": False, "detail": "缺少 id"}
        return {"ok": True, **peoplex.timeline(self.store, pid)}

    def people_profile(self, qs) -> dict[str, Any]:
        from . import peoplex
        pid = qint(qs, "id", 0, 0, 2 ** 62)
        return peoplex.profile(self.store, pid) if pid else {"ok": False}

    def people_vcard(self) -> dict[str, Any]:
        from . import report
        name = time.strftime("通讯录-%Y%m%d-%H%M.vcf")
        path = self._gen_dir() / name
        r = report.save_text(path, report.vcard(self.store))
        return {**r, "rel": name}

    def relay_reminder(self, qs) -> dict[str, Any]:
        from . import relay
        rid = qint(qs, "id", 0, 0, 2 ** 62)
        return relay.reminder_text(self.store, rid) if rid else {"ok": False}

    def relay_board(self, qs) -> dict[str, Any]:
        from . import relay
        return relay.board(self.store, (qs.get("status") or ["open"])[0])

    def todo_stats(self, qs) -> dict[str, Any]:
        days = qint(qs, "days", 30, 0, 3650)
        since = int(time.time()) - days * 86400 if days else None
        return {"assignees": self.store.todo_by_assignee(since=since)}

    def prompts(self) -> dict[str, Any]:
        rows = self.store.conn().execute(
            "SELECT id, name, body, builtin FROM prompt_tpl ORDER BY builtin DESC, id").fetchall()
        return {"rows": [dict(r) for r in rows]}

    def prompt_save(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()[:40]
        text = str(body.get("body") or "").strip()
        if not name or not text:
            return {"ok": False, "detail": "名字和内容都要填"}
        c = self.store.conn()
        if body.get("id"):
            c.execute("UPDATE prompt_tpl SET name=?, body=? WHERE id=? AND builtin=0",
                      (name, text, int(body["id"])))
        else:
            c.execute("INSERT INTO prompt_tpl(name, body, builtin, created_at) VALUES(?,?,0,?)",
                      (name, text, time.strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
        return {"ok": True}

    def prompt_del(self, body: dict[str, Any]) -> dict[str, Any]:
        if not body.get("id"):
            return {"ok": False, "detail": "缺少 id"}
        self.store.conn().execute("DELETE FROM prompt_tpl WHERE id=? AND builtin=0",
                                  (int(body["id"]),))
        self.store.conn().commit()
        return {"ok": True}

    def feedback_add(self, body: dict[str, Any]) -> dict[str, Any]:
        vote = 1 if int(body.get("vote") or 0) > 0 else -1
        c = self.store.conn()
        c.execute("INSERT INTO feedback(q, answer, vote, note, created_at)"
                  " VALUES(?,?,?,?,?)",
                  (str(body.get("q") or "")[:500], str(body.get("answer") or "")[:4000],
                   vote, str(body.get("note") or "")[:300],
                   time.strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
        return {"ok": True}

    def feedback_stats(self) -> dict[str, Any]:
        c = self.store.conn()
        row = c.execute("SELECT SUM(CASE WHEN vote>0 THEN 1 ELSE 0 END) AS up,"
                        " SUM(CASE WHEN vote<0 THEN 1 ELSE 0 END) AS down FROM feedback").fetchone()
        up, down = int(row["up"] or 0), int(row["down"] or 0)
        low = [dict(r) for r in c.execute(
            "SELECT q, note, created_at FROM feedback WHERE vote<0"
            " ORDER BY id DESC LIMIT 10")]
        return {"up": up, "down": down,
                "rate": round(up / (up + down), 3) if (up + down) else None,
                "low": low}

    def diag(self) -> dict[str, Any]:
        """诊断包（H08）：只含版本、计数与日志尾部，**绝不含消息正文**。"""
        from . import __version__, backup, media, textract
        st = self.store.stats()
        return {
            "version": __version__,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "stats": {k: st.get(k) for k in ("messages", "chats", "participants",
                                             "db_bytes", "todos_open")},
            "text": textract.status(self.store),
            "media": media.available(),
            "backup": {k: v for k, v in backup.status(self.store, self.service.cfg).items()
                       if k != "files"},
            "log": (self.service.log_lines[-30:] if hasattr(self.service, "log_lines") else []),
            "paths": {"db": str(self.store.db_path),
                      "data": str(Path(self.store.db_path).parent)},
        }

    def report_make(self, body: dict[str, Any]) -> dict[str, Any]:
        """生成早报长图 / 周报 / 台账 / 通讯录。返回相对路径，前端用生成物接口取。"""
        from . import report
        kind = str(body.get("kind") or "morning")
        out = self._gen_dir()
        stamp = time.strftime("%Y%m%d-%H%M")
        if kind == "morning":
            html_text = report.morning_html(self.store)
            name = f"今日三件事-{stamp}.png"
            res = report.render_png(html_text, out / name)
            if not res.get("ok"):
                hname = f"今日三件事-{stamp}.html"
                report.save_text(out / hname, html_text)
                return {"ok": False, "detail": res.get("err"), "rel": hname,
                        "hint": "图没渲染出来，已生成 HTML，可直接打开后截图"}
            return {"ok": True, "rel": name, "bytes": res.get("bytes")}
        if kind == "weekly":
            md = report.weekly_markdown(self.store)
            name = f"周报-{stamp}.md"
            return {**report.save_text(out / name, md), "rel": name, "text": md}
        if kind == "xlsx":
            r = report.export_workbook(self.store, out)
            return {**r, "rel": Path(r["path"]).name}
        if kind == "vcard":
            return self.people_vcard()
        if kind == "share":
            mid = int(body.get("id") or 0)
            html_text = report.share_html(self.store, mid, redact=bool(body.get("redact", True)))
            if not html_text:
                return {"ok": False, "detail": "找不到这条消息"}
            name = f"分享卡-{stamp}.png"
            res = report.render_png(html_text, out / name, width=680, height=520)
            if res.get("ok"):
                return {"ok": True, "rel": name, "bytes": res.get("bytes")}
            hname = f"分享卡-{stamp}.html"
            report.save_text(out / hname, html_text)
            return {"ok": False, "rel": hname, "detail": res.get("err")}
        return {"ok": False, "detail": "不认识的类型"}

    def digest(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import kb
        days = max(1, min(60, int(body.get("days") or 7)))
        return kb.digest(self.store, days=days, chat_key=body.get("chat") or None,
                         conf=self.agent.conf)

    def longdoc(self, body: dict[str, Any]) -> dict[str, Any]:
        """长文档问答（C14）：只在指定文件里找答案，回答带页码。"""
        from . import kb, textract
        try:
            att_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "detail": "缺少文件 id"}
        q = str(body.get("q") or "").strip()
        if not att_id or not q:
            return {"ok": False, "detail": "需要文件与问题"}
        chs = textract.best_chunks(self.store, [att_id], q, k=6)
        if not chs:
            info = textract.index_attachment(self.store, att_id)
            chs = textract.best_chunks(self.store, [att_id], q, k=6)
            if not chs:
                return {"ok": False, "detail": "这份文件里没找到相关内容",
                        "index": info}
        ctx = "\n\n".join(f"[第 {c['page']} 页] {c['text']}" for c in chs)
        text = ""
        off = False
        try:
            from .agent import chat as agent_chat, is_ready
            if is_ready(self.agent.conf):
                out, err = agent_chat(self.agent.conf, [
                    {"role": "system", "content": "只根据给定原文回答，句末用（第 N 页）标注来源。"
                                                  "原文没有的写「原文没写」。"},
                    {"role": "user", "content": f"问题：{q}\n\n原文：\n{ctx}"}], timeout=90)
                if not err:
                    text = out or ""
        except Exception:                              # noqa: BLE001
            text = ""
        if not text:
            off = True
            text = chs[0]["text"][:400]
        return {"ok": True, "text": text, "offline": off,
                "pages": [{"page": c["page"], "text": c["text"][:300]} for c in chs[:4]],
                "blocks": kb.blocks_of(text)}

    def term_plan(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """学期 20 周表（D12）：每周起止、日程数、假期标记。"""
        t = self.store.term()
        start = int(t["start_at"])
        weeks = int(t["weeks"] or 20)
        try:
            holidays = json.loads(self.store.meta_get("term_holidays", "[]") or "[]")
        except ValueError:
            holidays = []
        if body and body.get("holidays") is not None:
            holidays = sorted({int(x) for x in body["holidays"] if str(x).isdigit()
                               and 1 <= int(x) <= weeks})
            self.store.meta_set("term_holidays", json.dumps(holidays))
        rows = []
        for i in range(1, weeks + 1):
            s = start + (i - 1) * 7 * 86400
            e = s + 7 * 86400 - 1
            n = self.store.conn().execute(
                "SELECT COUNT(*) FROM event WHERE start_at BETWEEN ? AND ?",
                (s, e)).fetchone()[0]
            rows.append({"week": i, "start": s, "end": e, "events": n,
                         "holiday": i in holidays})
        return {"term": t, "rows": rows, "holidays": holidays}

    def settings(self) -> dict[str, Any]:
        """设置页要的东西都很轻：学期（含"是你设的还是推算的"）、库的基本盘、版本。

        刻意不走 /api/insight——那一条要跑简报、节律、守卫，重得多；
        打开设置页只想看几个数字，不该等一整套察觉层算完。
        """
        from . import __version__
        from . import backup as bk
        from . import privacy

        cfg = getattr(self.service, "cfg", None)
        conf = self.agent.conf if hasattr(self.agent, "conf") else {}
        return {
            "term": self.store.term(),
            "stats": self.store.stats(),
            "version": __version__,
            "backup": bk.status(self.store, cfg),
            "privacy": privacy.state(cfg, self.store),
            "agent": {"configured": bool(conf and conf.get("api_key")),
                      "model": (conf or {}).get("model") or "",
                      "base_url": (conf or {}).get("base_url") or "",
                      # 密钥永不回传，只说尾巴四位
                      "key_hint": ("已保存 ····" + str((conf or {}).get("api_key") or "")[-4:])
                      if (conf or {}).get("api_key") else ""},
            "paths": {"db": str(self.store.db_path),
                      "data": str(self.store.db_path.parent)},
        }

    def quick(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        """全局搜索一条：四类各给前几条 + 总数，前端一个面板就能画完。"""
        from . import quick as qk
        q = (qs.get("q") or [""])[0]
        return qk.search(self.store, q, limit_each=qint(qs, "n", 5, 1, 10))

    def handover(self, body: dict[str, Any]) -> dict[str, Any]:
        """生成换届交接包（写进 AI生成/，顺带打一个 zip）。"""
        from . import handover as ho

        keys = [str(k) for k in (body.get("chats") or []) if str(k).strip()]
        try:
            max_files = max(1, min(int(body.get("max_files") or 60), 500))
            max_mb = max(1, min(int(body.get("max_mb") or 60), 2000))
        except (TypeError, ValueError):
            max_files, max_mb = 60, 60
        out_dir = self._gen_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            return ho.build(self.store, out_dir, keys or None,
                            max_files=max_files, max_mb=max_mb)
        except OSError as exc:
            return {"ok": False, "detail": f"写入失败：{exc}"}

    # ------------------------------------------------ 图库
    def gallery_root(self) -> Path:
        """收件箱目录。和资料库一样：配置留空就放在库旁边。

        为什么要有这个目录：群里的图片微信只在库里留一句 `[图片]`，原图在它
        自己的加密缓存里，本项目不碰。用户想拿一张截图来问，最直接的办法是
        把它拖进来——拖进来的图落在这个目录，图库扫到就能用。
        """
        opts = (self.service.cfg.data.get("enrich") or {}).get("gallery") or {}
        root = str(opts.get("root") or "").strip()
        if root:
            return Path(root)
        return Path(self.store.db_path).parent / "图片"

    def gallery_list(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        from . import gallery

        def g(k, d=""):
            return (qs.get(k, [d])[0] or d)

        order = g("order", "time:desc")
        if order not in ("time:desc", "time:asc"):
            order = "time:desc"
        # 第一次进图库页：表还是空的就顺手扫一遍。
        # 不这么做的话，用户不点"重新扫描"就永远看到"图库是空的"，
        # 而库里明明躺着几千条图片消息。只在空表 + 无筛选时触发，
        # 扫完就有了，不会每次请求都扫。
        if not (g("q") or g("chat") or g("source")) and not gallery.stats(self.store)["n"]:
            try:
                gallery.scan(self.store, self.gallery_root())
            except Exception:                            # noqa: BLE001
                pass
        return gallery.items(
            self.store, q=g("q"), chat=g("chat"), source=g("source"),
            order=order,
            limit=qint(qs, "limit", 60, 1, 300),
            offset=qint(qs, "offset", 0, 0, 10_000_000))

    def gallery_scan(self, with_wx: bool = True) -> dict[str, Any]:
        """重新扫描。默认连微信图片目录一起扫（约 20 秒），这是用户主动点的动作，
        可以等；打开图库页时走的是 gallery_list 里那条快路径，不带微信。"""
        from . import gallery

        return {"ok": True, **gallery.scan(self.store, self.gallery_root(),
                                          ocr_limit=24, with_wx=with_wx)}

    def gallery_ocr(self, limit: int = 30) -> dict[str, Any]:
        """单独跑一轮识别。图库页上的"识别图片文字"按钮走这里。"""
        from . import gallery, vision

        n = gallery.ocr(self.store, limit=max(1, min(200, limit)))
        return {"ok": True, "done": n, "engine": vision.engine(),
                "stats": gallery.stats(self.store)}

    def gallery_ocr_range(self, body: dict[str, Any]) -> dict[str, Any]:
        """按时间段排一个批量识别任务（图库页「识别时间段」按钮）。

        只排队，不在这里跑：几千张图一次认完会让请求超时、界面卡死。
        真正的活由同步循环每轮做一批，进度从 `gallery_ocr_job` 查。
        """
        from . import gallery

        def day(key: str, default: int) -> int:
            raw = str(body.get(key) or "").strip()
            if not raw:
                return default
            try:
                return int(time.mktime(time.strptime(raw[:10], "%Y-%m-%d")))
            except ValueError:
                return default

        now = int(time.time())
        since = day("since", now - 30 * 86400)
        until = day("until", now) + 86400        # 选到的那天要包含在内
        if until <= since:
            return {"ok": False, "detail": "结束日期要晚于开始日期"}
        label = (time.strftime("%Y-%m-%d", time.localtime(since)) + " 至 "
                 + time.strftime("%Y-%m-%d", time.localtime(until - 1)))
        res = self.service.request_ocr(since, until, label)
        res["engine"] = ""
        try:
            from . import vision
            res["engine"] = vision.engine()
        except Exception:                        # noqa: BLE001
            pass
        res["stats"] = gallery.stats(self.store)
        return res

    def gallery_add(self, body: dict[str, Any]) -> dict[str, Any]:
        """收一张图进图库。两条路：页面拖进来的 base64，或本机路径（探针/CLI 用）。

        走 base64 而不是 multipart：标准库没有现成的 multipart 解析，
        为一个上传功能手写边界解析不值得，而截图一般也就几百 KB。
        """
        import base64
        import tempfile

        from . import gallery

        raw_path = str(body.get("path") or "").strip()
        if raw_path:
            return gallery.add_file(self.store, raw_path, self.gallery_root())
        data = str(body.get("data") or "")
        if not data:
            return {"ok": False, "detail": "没有收到图片数据"}
        # 前端 FileReader 给的是 data:image/png;base64,xxx，前缀要剥掉
        if data.startswith("data:") and "," in data:
            data = data.split(",", 1)[1]
        name = str(body.get("name") or "图片.png").strip() or "图片.png"
        name = os.path.basename(name)
        try:
            blob = base64.b64decode(data, validate=False)
        except Exception:                                # noqa: BLE001
            return {"ok": False, "detail": "图片数据坏了"}
        if not blob:
            return {"ok": False, "detail": "图片是空的"}
        if len(blob) > 20 * 1024 * 1024:
            return {"ok": False, "detail": "图片太大了（超过 20MB）"}
        with tempfile.TemporaryDirectory(prefix="qy-gal-") as td:
            tmp = Path(td) / name
            try:
                tmp.write_bytes(blob)
            except OSError as exc:
                return {"ok": False, "detail": f"写入失败：{exc}"}
            return gallery.add_file(self.store, tmp, self.gallery_root())

    def gallery_item(self, gid: int) -> dict[str, Any]:
        from . import gallery

        row = gallery.item(self.store, gid)
        if not row:
            return {"error": "没有这张图"}, 404
        p = gallery.path_of(row)
        # showable：有文件且能解开（微信 .dat 要解密、wxgf 要 ffmpeg）。
        # 只报 has_file 的话，前端会把解不开的图也当能显示，裂一片。
        got = gallery.load_image(row)
        return {**row, "has_file": bool(p), "showable": bool(got.get("ok")),
                "why": got.get("err") or "",
                "context": gallery.context_of(self.store, row)}

    def gallery_remove(self, body: dict[str, Any]) -> dict[str, Any]:
        from . import gallery

        ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
        if not ids:
            return {"ok": False, "detail": "没有选中图片"}
        return gallery.remove(self.store, ids)

    # ------------------------------------------------ 资料库：分类与文件夹
    def file_cats(self) -> dict[str, Any]:
        return {"cats": self.store.file_cats()}

    def file_cat_add(self, body: dict[str, Any]) -> dict[str, Any]:
        label = str(body.get("label") or "").strip()
        if not label:
            return {"ok": False, "detail": "分类名不能为空"}
        if len(label) > 20:
            return {"ok": False, "detail": "分类名太长了（最多 20 个字）"}
        got = self.store.file_cat_add(label)
        if not got:
            return {"ok": False, "detail": "已经有同名分类了"}
        return {"ok": True, "cat": got}

    def file_cat_rename(self, body: dict[str, Any]) -> dict[str, Any]:
        key = str(body.get("key") or "")
        label = str(body.get("label") or "").strip()
        if not label:
            return {"ok": False, "detail": "分类名不能为空"}
        if len(label) > 20:
            return {"ok": False, "detail": "分类名太长了（最多 20 个字）"}
        if not self.store.file_cat_rename(key, label):
            return {"ok": False, "detail": "改名失败：分类不存在或名字重复"}
        return {"ok": True, "cats": self.store.file_cats()}

    def file_cat_delete(self, body: dict[str, Any]) -> dict[str, Any]:
        """删分类：先把里面文件夹的文件搬回原群目录，再清记录和空目录。

        顺序不能反——store 那步会把 folder_id 清空，之后就没法知道
        哪些文件原本在文件夹里了。
        """
        key = str(body.get("key") or "")
        lib = self.enricher.files
        folders = [f for f in self.store.folders(key)]
        for fol in folders:
            ids = [r["id"] for r in self.store.conn().execute(
                "SELECT id FROM attachment WHERE folder_id=?", (fol["id"],))]
            if ids:
                lib.move(ids, to_root=True)
        got = self.store.file_cat_delete(key)
        if not got.get("ok"):
            return got
        for fol in folders:
            self._rmdir_if_empty(Path(lib.root) / fol["rel"])
        self._rmdir_if_empty(Path(lib.root) / "分类")
        return {"ok": True, "cats": self.store.file_cats()}

    def folders(self, cat: str | None = None) -> dict[str, Any]:
        return {"folders": self.store.folders(cat)}

    def folder_add(self, body: dict[str, Any]) -> dict[str, Any]:
        cat = str(body.get("cat") or "").strip()
        name = str(body.get("name") or "").strip()
        if not cat:
            return {"ok": False, "detail": "先选一个分类"}
        if not name:
            return {"ok": False, "detail": "文件夹名不能为空"}
        if len(name) > 40:
            return {"ok": False, "detail": "文件夹名太长了（最多 40 个字）"}
        if not any(c["key"] == cat for c in self.store.file_cats()):
            return {"ok": False, "detail": "分类不存在"}
        lib = self.enricher.files
        rel = str(lib.folder_dir(name).relative_to(lib.root)).replace("\\", "/")
        got = self.store.folder_add(cat, name, rel)
        if not got:
            return {"ok": False, "detail": "这个分类下已经有同名文件夹了"}
        (Path(lib.root) / rel).mkdir(parents=True, exist_ok=True)
        return {"ok": True, "folder": got}

    def folder_rename(self, body: dict[str, Any]) -> dict[str, Any]:
        fid = body.get("id")
        name = str(body.get("name") or "").strip()
        if fid is None:
            return {"ok": False, "detail": "缺少文件夹"}
        if not name:
            return {"ok": False, "detail": "文件夹名不能为空"}
        fol = self.store.folder_get(int(fid))
        if not fol:
            return {"ok": False, "detail": "文件夹不存在"}
        lib = self.enricher.files
        old = Path(lib.root) / fol["rel"]
        # 目录名要跟着改，不然界面上名字变了、资源管理器里还是旧的
        new_rel = str(lib.folder_dir(name).relative_to(lib.root)).replace("\\", "/")
        if not self.store.folder_rename(int(fid), name, new_rel):
            return {"ok": False, "detail": "改名失败：这个分类下已有同名文件夹"}
        try:
            new_dir = Path(lib.root) / new_rel
            if old.is_dir() and old != new_dir:
                new_dir.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new_dir)
                # 目录换了位置，里面每个文件的 local_path 都得跟着改
                c = self.store.conn()
                for r in c.execute("SELECT id, local_path FROM attachment WHERE folder_id=?",
                                   (int(fid),)).fetchall():
                    p = Path(r["local_path"])
                    c.execute("UPDATE attachment SET local_path=? WHERE id=?",
                              (str(new_dir / p.name), r["id"]))
        except OSError as exc:
            return {"ok": False, "detail": f"改目录失败：{exc}"}
        return {"ok": True, "folders": self.store.folders(fol["cat"])}

    def folder_delete(self, body: dict[str, Any]) -> dict[str, Any]:
        """删文件夹：里面的文件搬回原群目录（不删文件），再删空目录。"""
        fid = body.get("id")
        if fid is None:
            return {"ok": False, "detail": "缺少文件夹"}
        fol = self.store.folder_get(int(fid))
        if not fol:
            return {"ok": False, "detail": "文件夹不存在"}
        lib = self.enricher.files
        ids = [r["id"] for r in self.store.conn().execute(
            "SELECT id FROM attachment WHERE folder_id=?", (int(fid),))]
        moved = lib.move(ids, to_root=True) if ids else {"moved": 0, "failed": 0}
        got = self.store.folder_delete(int(fid))
        if not got.get("ok"):
            return got
        self._rmdir_if_empty(Path(lib.root) / fol["rel"])
        self._rmdir_if_empty(Path(lib.root) / "分类")
        return {"ok": True, "moved": moved.get("moved", 0),
                "failed": moved.get("failed", 0),
                "folders": self.store.folders(fol["cat"])}

    def files_move(self, body: dict[str, Any]) -> dict[str, Any]:
        """把文件放进文件夹 / 移出 / 只改分类。三种动作一个入口。"""
        ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
        if not ids:
            return {"ok": False, "detail": "没有选中文件"}
        lib = self.enricher.files
        cat = body.get("cat")
        if body.get("to_root"):
            return lib.move(ids, to_root=True, cat=(cat or None))
        if body.get("folder_id") is not None:
            return lib.move(ids, folder_id=int(body["folder_id"]))
        if cat is not None:
            return lib.set_cat(ids, str(cat))
        return {"ok": False, "detail": "没说清楚要做什么"}

    @staticmethod
    def _rmdir_if_empty(path: Path, tries: int = 3) -> bool:
        """只在空的时候删目录。里面还有用户自己放的东西就别动。

        Windows 上刚被搬走的文件有时还占着句柄，rmdir 会报"目录不是空的"，
        等一下重试通常就好了——为这个留个空目录不值得。
        """
        for i in range(tries):
            try:
                if not path.is_dir():
                    return False
                if any(path.iterdir()):
                    return False
                path.rmdir()
                return True
            except OSError:
                if i == tries - 1:
                    return False
                time.sleep(0.06)
        return False


    def periods(self) -> list[list[Any]]:
        """作息表：[[节次, "08:00", "08:45"], …]。课表的时间轴按这个画。"""
        periods = getattr(self.enricher, "periods", None) or {}
        return [[int(k), v[0], v[1]] for k, v in sorted(periods.items())]

    def reminder_status(self) -> dict[str, Any]:
        rem = getattr(self, "reminder", None)
        if rem is None:
            # 后台/无托盘模式：提醒线程没起，别让界面显示成"已开"
            return {"available": False, "enabled": False, "lead": 1800, "next": None}
        return rem.status()

    def reminder_config(self, body: dict[str, Any]) -> dict[str, Any]:
        rem = getattr(self, "reminder", None)
        if rem is None:
            return {"ok": False, "detail": "提醒只在桌面窗口模式可用", **self.reminder_status()}
        if "enabled" in body:
            rem.set_enabled(bool(body.get("enabled")))
        if body.get("lead"):
            try:
                rem.set_lead(int(body["lead"]))
            except (TypeError, ValueError):
                pass
        return {"ok": True, **rem.status()}

    # ------------------------------------------------------------ 手工日程
    def add_event(self, body: dict[str, Any]) -> dict[str, Any]:
        """界面里"加一条日程"。

        时间由前端拆成 date + time 两个字段传过来，不传 ISO 串：
        <input type="date"> 和 <input type="time"> 本来就是分开的，
        在浏览器里拼字符串反而容易因为时区差一小时。
        """
        try:
            start = parse_when(str(body.get("date") or ""), str(body.get("time") or ""))
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        all_day = 1 if body.get("all_day") else 0
        # 只填了日期、没填时刻 → 当天全天。填了时刻才算具体时段。
        if not str(body.get("time") or "").strip():
            all_day = 1
        end = span_of(start, str(body.get("end") or ""), all_day)
        try:
            eid = self.store.add_event(
                kind=str(body.get("kind") or "other"),
                title=str(body.get("title") or ""),
                start_at=start, end_at=end, all_day=all_day,
                place=str(body.get("place") or ""),
                repeat="weekly" if body.get("repeat") else "",
            )
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        return {"ok": True, "id": eid}

    def delete_event(self, event_id: int) -> dict[str, Any]:
        ok = self.store.delete_event(event_id)
        return {"ok": ok, "detail": "" if ok else "没找到这条日程"}

    def update_event(self, body: dict[str, Any]) -> dict[str, Any]:
        """改一条日程的细节（时间、标题、地点等）。

        字段和「新建日程」保持一致：前端把日期和时刻拆开传，
        这里再拼回时间戳，理由同 add_event。
        """
        try:
            eid = int(body.get("event_id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "detail": "bad id"}
        if eid <= 0:
            return {"ok": False, "detail": "bad id"}
        try:
            start = parse_when(str(body.get("date") or ""), str(body.get("time") or ""))
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        all_day = 1 if body.get("all_day") else 0
        if not str(body.get("time") or "").strip():
            all_day = 1
        end = span_of(start, str(body.get("end") or ""), all_day)
        try:
            ok = self.store.update_event(
                eid,
                kind=str(body.get("kind") or "other"),
                title=str(body.get("title") or ""),
                start_at=start, end_at=end, all_day=all_day,
                place=str(body.get("place") or ""),
                repeat="weekly" if body.get("repeat") else "",
            )
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        return {"ok": ok, "detail": "" if ok else "没找到这条日程"}

    # ------------------------------------------------------------ 手工待办
    def _todo_due(self, body: dict[str, Any]) -> int | None:
        """把 date + time 拼成截止时间戳；没填日期就是"没有截止"。

        只填日期按当天 23:59 算，和自动抽取的口径一致——否则"12月9日截止"
        会在 9 号 00:00 就整条变红，一整个白天都在喊过期。
        """
        date_s = str(body.get("date") or "").strip()
        if not date_s:
            return None
        time_s = str(body.get("time") or "").strip() or "23:59"
        return parse_when(date_s, time_s)

    def add_todo(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            due = self._todo_due(body)
            tid = self.store.add_todo(
                text=str(body.get("text") or ""),
                due_at=due,
                owner=str(body.get("owner") or ""),
                priority=str(body.get("priority") or "normal"),
            )
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        return {"ok": True, "id": tid, "counts": self.store.todo_counts()}

    def update_todo(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            tid = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "detail": "bad id"}
        if tid <= 0:
            return {"ok": False, "detail": "bad id"}
        try:
            due = self._todo_due(body)
            ok = self.store.update_todo(
                tid,
                text=str(body.get("text") or ""),
                due_at=due,
                owner=str(body.get("owner") or ""),
                priority=str(body.get("priority") or "normal"),
            )
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        return {"ok": ok, "detail": "" if ok else "这条不是自己加的，改不了",
                "counts": self.store.todo_counts()}

    def delete_todo(self, todo_id: int) -> dict[str, Any]:
        ok = self.store.delete_todo(todo_id)
        return {"ok": ok, "detail": "" if ok else "这条不是自己加的，删不了",
                "counts": self.store.todo_counts()}

    # -------------------------------------------------------- 日程来源管理
    def schedule_sources(self) -> dict[str, Any]:
        """日程的来源群 + 当前屏蔽状态，供界面勾选「哪些群不抽日程」。"""
        muted = {
            str(x).strip() for x in
            ((self.service.cfg.data.get("enrich") or {}).get("schedule") or {})
            .get("muted_chats") or []
            if str(x).strip()
        }
        return {
            "ok": True,
            "sources": self.store.schedule_sources(),
            "muted": sorted(muted),
        }

    def set_schedule_sources(self, body: dict[str, Any]) -> dict[str, Any]:
        """保存「屏蔽的日程来源群」。改完立即重算一遍日程，让屏蔽生效。"""
        muted = [
            str(x).strip() for x in (body.get("muted") or [])
            if str(x).strip()
        ]
        cfg = self.service.cfg
        enrich = cfg.data.setdefault("enrich", {})
        sched = enrich.setdefault("schedule", {})
        sched["muted_chats"] = muted
        cfg.save()
        # 同步更新运行中的 enricher，别等下次重启才生效
        self.enricher.muted_chats = set(muted)
        # 无论屏蔽还是取消，相关群的消息都重扫一遍：
        # 屏蔽 → 清掉已抽的；取消 → 把之前没抽的补回来。
        affected = set(muted) | self._prev_muted
        self._prev_muted = set(muted)
        if affected:
            c = self.store.conn()
            placeholders = ",".join("?" for _ in affected)
            args = list(affected)
            # 屏蔽群：清掉已抽的日程和未完成待办
            if muted:
                c.execute(
                    f"DELETE FROM event WHERE chat_id IN ("
                    f"  SELECT id FROM chat WHERE name IN ({placeholders}))"
                    f"  AND manual=0",
                    args)
                c.execute(
                    f"DELETE FROM todo WHERE chat_id IN ("
                    f"  SELECT id FROM chat WHERE name IN ({placeholders}))"
                    f"  AND status='open' AND manual=0", args)
            # 相关群消息标记重扫（屏蔽的会跳过，取消的会补抽）
            c.execute(
                f"UPDATE message SET enriched=0 WHERE chat_id IN ("
                f"  SELECT id FROM chat WHERE name IN ({placeholders}))", args)
            c.commit()
        return {"ok": True, "muted": muted, "pending": self.enricher.pending()}

    # -------------------------------------------------------- 待办来源管理
    def todo_sources(self) -> dict[str, Any]:
        """待办的来源群 + 当前屏蔽状态。和日程那套同构，但数据各算各的。"""
        muted = self._todo_muted()
        return {
            "ok": True,
            "sources": self.store.todo_sources(),
            "muted": sorted(muted),
        }

    def _todo_muted(self) -> set[str]:
        """读待办屏蔽名单。没单独配过就沿用日程那份，老配置行为不变。"""
        enrich = self.service.cfg.data.get("enrich") or {}
        todo = enrich.get("todo") or {}
        if "muted_chats" in todo:
            src = todo.get("muted_chats") or []
        else:
            src = (enrich.get("schedule") or {}).get("muted_chats") or []
        return {str(x).strip() for x in src if str(x).strip()}

    def set_todo_sources(self, body: dict[str, Any]) -> dict[str, Any]:
        """保存「屏蔽的待办来源群」。只动待办，不碰日程的名单。"""
        muted = [
            str(x).strip() for x in (body.get("muted") or [])
            if str(x).strip()
        ]
        cfg = self.service.cfg
        enrich = cfg.data.setdefault("enrich", {})
        todo = enrich.setdefault("todo", {})
        todo["muted_chats"] = muted
        cfg.save()
        self.enricher.todo_muted = set(muted)
        affected = set(muted) | self._prev_todo_muted
        self._prev_todo_muted = set(muted)
        if affected:
            c = self.store.conn()
            placeholders = ",".join("?" for _ in affected)
            args = list(affected)
            if muted:
                # 只清未完成的：用户自己勾过"做完了"的是他的记录，不该被抹掉
                c.execute(
                    f"DELETE FROM todo WHERE chat_id IN ("
                    f"  SELECT id FROM chat WHERE name IN ({placeholders}))"
                    f"  AND status='open' AND manual=0", args)
            c.execute(
                f"UPDATE message SET enriched=0 WHERE chat_id IN ("
                f"  SELECT id FROM chat WHERE name IN ({placeholders}))", args)
            c.commit()
        return {"ok": True, "muted": muted, "pending": self.enricher.pending()}

    # -------------------------------------------------------- 课程表图片导入
    def import_parse(self, body: dict[str, Any]) -> dict[str, Any]:
        """图片 → 识别出的课程列表（只识别不写库，用户确认后再 apply）。"""
        from .courseimg import extract
        courses, err = extract(self.agent.conf, str(body.get("image") or ""))
        if err:
            return {"ok": False, "detail": err}
        return {"ok": True, "courses": courses}

    def import_apply(self, body: dict[str, Any]) -> dict[str, Any]:
        """识别结果 → 逐周落到具体日期，写进日程。"""
        import time as _time

        from .courseimg import norm_courses, plan_rows

        courses = norm_courses(body.get("courses"))
        if not courses:
            return {"ok": False, "detail": "课程数据不对，重新识别一次"}
        try:
            y, m, d = str(body.get("term_start") or "").split("-")
            ts = int(_time.mktime((int(y), int(m), int(d), 0, 0, 0, 0, 0, -1)))
        except (ValueError, TypeError):
            return {"ok": False, "detail": "先选「第一周的周一」是哪天"}
        # 用户手滑选了周三，也当那一周的周一用：这个字段的语义就是"第 1 周从周一开始"
        lt = _time.localtime(ts)
        ts -= lt.tm_wday * 86400
        rows, warns = plan_rows(courses, ts, self.periods())
        if not rows:
            return {"ok": False,
                    "detail": "一条都没排出来。" + (warns[0] if warns else "重新识别一次")}
        created = 0
        for r in rows:
            self.store.add_event(
                kind=r["kind"], title=r["title"],
                start_at=r["start_at"], end_at=r["end_at"],
                all_day=0, place=r["place"])
            created += 1
        return {"ok": True, "created": created,
                "courses": len(courses), "warnings": warns}

    def open_library(self) -> dict[str, Any]:
        """在资源管理器里打开资料库。只在用户点按钮时调用。"""
        root = self.enricher.library_root
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "detail": f"目录不可用：{exc}"}
        if os.name != "nt":
            return {"ok": False, "detail": str(root)}
        try:
            os.startfile(str(root))       # noqa: S606 - 用户主动点开自己的目录
            return {"ok": True, "path": str(root)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "path": str(root)}

    def launch_file(self, att_id: int) -> dict[str, Any]:
        """用系统默认程序打开单个文件（预览不了时的兜底出口）。"""
        p = self.enricher.files.path_of(att_id)
        if p is None:
            return {"ok": False, "detail": "文件不在资料库里了"}
        try:
            self.enricher.files.mark_opened(int(att_id))
        except Exception:                             # noqa: BLE001
            pass
        try:
            os.startfile(str(p))          # noqa: S606
            return {"ok": True, "path": str(p)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "path": str(p)}

    def reveal_file(self, att_id: int) -> dict[str, Any]:
        """在资源管理器里定位到文件（选中它，而不是只打开目录）。"""
        p = self.enricher.files.path_of(att_id)
        if p is None:
            return {"ok": False, "detail": "文件不在资料库里了"}
        if os.name != "nt":
            return {"ok": False, "detail": str(p.parent)}
        try:
            # 必须禁掉控制台窗口，否则窗口化 exe 会闪一个黑框
            subprocess.Popen(
                ["explorer", "/select,", str(p)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
            )
            return {"ok": True, "path": str(p)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc)}

    def reveal_folder(self, folder_id: int) -> dict[str, Any]:
        """在资源管理器里打开某个文件夹目录（文件夹是真实目录）。"""
        fol = self.store.folder_get(int(folder_id))
        if not fol:
            return {"ok": False, "detail": "文件夹不存在"}
        d = Path(self.enricher.files.root) / fol["rel"]
        if not d.is_dir():
            return {"ok": False, "detail": "目录不在了，重新整理一次试试"}
        if os.name != "nt":
            return {"ok": True, "path": str(d)}
        try:
            os.startfile(str(d))          # noqa: S606
            return {"ok": True, "path": str(d)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "path": str(d)}

    def _gen_dir(self) -> Path:
        return Path(self.enricher.files.root).parent / "AI生成"

    def _gen_file(self, rel: str) -> Path | None:
        """把前端传来的相对路径（AI生成/xxx 或 xxx）解析成目录内的绝对路径。

        越界一律返回 None——重命名/删除都是不可逆动作，绝不能让它顺着
        `..` 或者绝对路径摸到目录外面去。
        """
        out_dir = self._gen_dir()
        rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
        if rel.startswith("AI生成/"):
            rel = rel[len("AI生成/"):]
        if not rel or ".." in rel.split("/"):
            return None
        try:
            p = (out_dir / rel).resolve()
            p.relative_to(out_dir.resolve())
        except (OSError, ValueError):
            return None
        return p

    def list_generated_files(self) -> dict[str, Any]:
        """列出「AI生成」目录里 AI 产出的文件，按修改时间倒序。

        产出物单列一个区域后，前端整屏列出来，点一行就能打开。
        """
        d = self._gen_dir()
        if not d.exists():
            return {"ok": True, "files": [], "dir": str(d)}
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "files": []}
        out: list[dict[str, Any]] = []
        for p in entries:
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({"name": p.name, "size": st.st_size,
                        "mtime": int(st.st_mtime), "path": f"AI生成/{p.name}",
                        # 前端按类型排序、挑图标都要用，别让它自己再切一遍字符串
                        "ext": (p.suffix.lstrip(".") or "").lower()})
            if len(out) >= 200:
                break
        return {"ok": True, "files": out, "dir": str(d)}

    def open_generated_dir(self) -> dict[str, Any]:
        """在资源管理器里打开「AI生成」目录（没有就建一个）。"""
        d = self._gen_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "detail": f"目录不可用：{exc}"}
        if os.name != "nt":
            return {"ok": True, "path": str(d)}
        try:
            os.startfile(str(d))          # noqa: S606 - 用户主动点开自己的目录
            return {"ok": True, "path": str(d)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "path": str(d)}

    def open_generated(self, rel_path: str) -> dict[str, Any]:
        """用系统默认程序打开 AI生成/ 里的文件。

        只允许打开 AI生成 目录下的文件，路径必须是相对路径——防止
        通过这个接口打开任意系统文件。
        """
        p = self._gen_file(rel_path)
        if p is None:
            return {"ok": False, "detail": "路径不合法"}
        if not p.exists():
            return {"ok": False, "detail": "文件不存在"}
        if os.name != "nt":
            return {"ok": True, "path": str(p)}
        try:
            os.startfile(str(p))          # noqa: S606
            return {"ok": True, "path": str(p)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc), "path": str(p)}

    # -------------------------------------------------------- 产出物的资源管理器动作
    def reveal_generated(self, body: dict[str, Any]) -> dict[str, Any]:
        """在资源管理器里定位到某个产出物（选中它，不是只打开目录）。"""
        p = self._gen_file(str(body.get("path") or ""))
        if p is None:
            return {"ok": False, "detail": "路径不合法"}
        if not p.exists():
            return {"ok": False, "detail": "文件不在了"}
        if os.name != "nt":
            return {"ok": False, "detail": str(p.parent)}
        try:
            subprocess.Popen(
                ["explorer", "/select,", str(p)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
            )
            return {"ok": True, "path": str(p)}
        except OSError as exc:
            return {"ok": False, "detail": str(exc)}

    def rename_generated(self, body: dict[str, Any]) -> dict[str, Any]:
        """改产出物的文件名。用户没写扩展名就沿用原来的，避免文件失去关联。"""
        from .fsops import safe_name

        p = self._gen_file(str(body.get("path") or ""))
        if p is None:
            return {"ok": False, "detail": "路径不合法"}
        if not p.exists():
            return {"ok": False, "detail": "文件不在了"}
        name = safe_name(str(body.get("name") or ""))
        if not name:
            return {"ok": False, "detail": "名字不能为空"}
        if not Path(name).suffix and p.suffix:
            name += p.suffix
        target = p.with_name(name)
        if target == p:
            return {"ok": True, "name": p.name, "path": f"AI生成/{p.name}"}
        if target.exists():
            return {"ok": False, "detail": "这个名字已经有文件了"}
        try:
            p.rename(target)
        except OSError as exc:
            return {"ok": False, "detail": f"改不了：{exc}"}
        return {"ok": True, "name": name, "path": f"AI生成/{name}"}

    def delete_generated(self, body: dict[str, Any]) -> dict[str, Any]:
        """批量删除产出物（进回收站）。前端会先让用户确认一遍。"""
        from .fsops import recycle

        raw = body.get("paths")
        if raw is None:
            raw = [body.get("path")] if body.get("path") else []
        if not isinstance(raw, list):
            return {"ok": False, "detail": "参数不对"}
        if len(raw) > 200:
            return {"ok": False, "detail": "一次最多删 200 个"}
        done: list[str] = []
        failed: list[dict[str, str]] = []
        for rel in raw:
            p = self._gen_file(str(rel))
            if p is None:
                failed.append({"path": str(rel), "detail": "路径不合法"})
                continue
            if not p.exists():
                failed.append({"path": str(rel), "detail": "文件不在了"})
                continue
            ok, detail = recycle(p)
            if ok:
                done.append(p.name)
            else:
                failed.append({"path": p.name, "detail": detail})
        return {"ok": not failed, "deleted": done, "failed": failed}

    # -------------------------------------------------------- 资料库文件动作
    def delete_files(self, body: dict[str, Any]) -> dict[str, Any]:
        """批量删除资料库里的文件副本（进回收站），并把记录标成已失效。

        只删库内的副本：`files.path_of` 会挡住指向微信缓存目录的路径，
        所以 copy=false 的配置不会误删微信自己的文件。
        """
        from .fsops import recycle

        raw = body.get("ids")
        if not isinstance(raw, list):
            raw = [body.get("id")] if body.get("id") else []
        ids: list[int] = []
        for x in raw[:200]:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        if not ids:
            return {"ok": False, "detail": "没有要删的文件"}
        c = self.store.conn()
        done: list[int] = []
        failed: list[dict[str, Any]] = []
        for att_id in ids:
            p = self.enricher.files.path_of(att_id)
            if p is None:
                failed.append({"id": att_id, "detail": "文件不在资料库里"})
                continue
            ok, detail = recycle(p)
            if not ok:
                failed.append({"id": att_id, "detail": detail})
                continue
            # 磁盘上的副本没了，消息记录还留着：清掉路径、标失效，
            # 界面显示「源文件已清理」而不是给一个点不开的行
            c.execute("UPDATE attachment SET local_path=NULL, is_expired=1 WHERE id=?",
                      (att_id,))
            done.append(att_id)
        c.commit()
        return {"ok": not failed, "deleted": done, "failed": failed}

    def parse_filters(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        g = lambda k, d=None: (qs.get(k, [d])[0] or d)
        out: dict[str, Any] = {
            "q": g("q"),
            "chat_key": g("chat"),
            "sender_key": g("sender"),
            "kind": g("kind"),
            "topic": g("topic"),
            "include_noise": g("noise") == "1",
        }
        for k, key in (("start", "start"), ("end", "end")):
            v = g(k)
            if v:
                out[key] = to_epoch(v) or None
        # 高级语法（B06）：`from:张三 in:班群 after:11-01 has:file`
        # 解析失败就整串当关键词——宁可搜得杂，也不要什么都不出来。
        from . import searchx
        q = out.get("q")
        if q:
            parsed = searchx.parse_query(q)
            if any((parsed["from_"], parsed["in_"], parsed["after"],
                    parsed["before"], parsed["has"])):
                res = searchx.resolve(self.store, parsed)
                out["q"] = parsed["text"] or None
                if res.get("sender_key") and not out["sender_key"]:
                    out["sender_key"] = res["sender_key"]
                if res.get("chat_key") and not out["chat_key"]:
                    out["chat_key"] = res["chat_key"]
                if parsed["after"] and not out.get("start"):
                    out["start"] = parsed["after"]
                if parsed["before"] and not out.get("end"):
                    out["end"] = parsed["before"]
                if parsed["has"] and not out["kind"]:
                    out["kind"] = parsed["has"]
        # 「我发的 / @我的」（B07）：靠"我是谁"（F05）算出来
        if g("me") == "1" or g("atme") == "1":
            info = searchx.my_keys(self.store, self.service.cfg)
            if g("atme") == "1":
                if info["names"]:
                    out["mention"] = info["names"]
            elif info["keys"]:
                out["sender_keys"] = info["keys"]
            else:
                out["q"] = (out.get("q") or "") + " " + (
                    info["names"][0] if info["names"] else "")
        return out


def _pv_has_pin(cfg) -> bool:
    try:
        from . import privacy
        return bool(privacy.opts(cfg).get("pin_hash"))
    except Exception:                        # noqa: BLE001
        return False


def make_handler(api: Api):

    class Handler(BaseHTTPRequestHandler):
        server_version = "qunyu/0.1"

        def log_message(self, *args):  # 静默，避免污染终端
            pass

        # -------------------------------------------------- 输出helper
        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            extra = extra or {}
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # 默认不缓存；调用方显式给了 Cache-Control 就以它为准（PDF 翻页需要缓存）
            if "Cache-Control" not in extra:
                self.send_header("Cache-Control", "no-store")
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, code: int = 200):
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _file(self, path: Path):
            if not path.exists():
                self._json({"error": "not found"}, 404)
                return
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript",):
                ctype += "; charset=utf-8"
            self._send(200, path.read_bytes(), ctype)

        def _bytes(self, data: bytes, ctype: str = "application/octet-stream",
                   cache: str = "private, max-age=3600"):
            """直接回一段内存里的字节。

            图片要解密后才能给浏览器，手上只有字节没有文件，走不了 _stream_file。
            加缓存头是因为图库一页几十张缩略图，翻页翻回来时不必再解一遍。
            """
            self._send(200, data, ctype, {"Cache-Control": cache})

        def _stream_file(self, path: Path, download: bool = False):
            """把资料库里的文件流给浏览器，支持 Range（音视频要能拖进度条）。"""
            try:
                size = path.stat().st_size
            except OSError:
                return self._json({"error": "文件读不了"}, 404)

            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if ctype in ("application/octet-stream", "text/plain", "text/x-python"):
                # Windows 注册表里的 mimetypes 经常把 .md/.log 认成八进制流
                if path.suffix.lower() in (".md", ".log", ".ini", ".yml", ".yaml",
                                           ".toml", ".conf", ".cfg", ".srt", ".lrc"):
                    ctype = "text/plain"
            if ctype.startswith("text/") or ctype in ("application/json",
                                                     "application/javascript"):
                ctype += "; charset=utf-8"

            start, end, code = 0, max(size - 1, 0), 200
            rng = self.headers.get("Range") or ""
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m and size:
                s, e = m.group(1), m.group(2)
                if s:
                    start = int(s)
                    end = int(e) if e else size - 1
                elif e:                                   # bytes=-500 取尾部
                    start = max(size - int(e), 0)
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                code = 206

            length = end - start + 1 if size else 0
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            disp = "attachment" if download else "inline"
            self.send_header("Content-Disposition",
                             f"{disp}; filename*=UTF-8''{quote(path.name)}")
            if path.suffix.lower() == ".svg":
                # SVG 能带脚本；即使只当 <img> 用，也别给它执行的机会
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; style-src 'unsafe-inline'")
            self.end_headers()
            with path.open("rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _page(self):
            """把启动令牌写进页面。页面用它调 API，避免本机其他程序直接读接口。"""
            html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            html = html.replace('"__QUNYU_TOKEN__"', json.dumps(api.token or ""))
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

        # -------------------------------------------------- 路由
        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if not api.check_token(qs, self.headers):
                    return self._json({"error": "unauthorized"}, 401)

                if path in ("/", "/index.html"):
                    return self._page()

                # 锁着的时候只放行"查锁状态/解锁"这两条，其余一律 423。
                # 页面本身要能打开，否则连输 PIN 的地方都没有。
                if api.locked and path not in ("/api/privacy", "/api/privacy/unlock"):
                    return self._json({"locked": True, "detail": "先输入 PIN 解锁"}, 423)

                if path == "/api/stats":
                    cols = []
                    for ccfg in api.service.cfg.collectors():
                        c = build(ccfg)
                        if c is not None:
                            cols.append({"name": c.name, "label": c.label, "probe": c.probe()})
                    return self._json({
                        "stats": api.store.stats(),
                        "enrich": api.enricher.status(),
                        "collectors": cols,
                        "service": {
                            "last_run": api.service.last_run,
                            "log": api.service.log_lines[-12:],
                        },
                    })

                if path == "/api/filters":
                    qs_f = parse_qs(parsed.query)
                    chat = (qs_f.get("chat", [""])[0] or None)
                    data = api.store.filters(chat_key=chat)
                    # 前端只认 key 显示不出来，这里把中文名一起给过去
                    for t in data.get("topics") or []:
                        t["label"] = TOPIC_LABELS.get(t["topic"], t["topic"])
                    return self._json(data)

                if path == "/api/search":
                    f = api.parse_filters(qs)
                    limit = qint(qs, "limit", 50, 1, 500)
                    offset = qint(qs, "offset", 0, 0, 10_000_000)
                    rows, total = api.store.search(limit=limit, offset=offset, **f)
                    for r in rows:
                        r["sent_at_str"] = fmt_time(r["sent_at"])
                    return self._json({"rows": rows, "total": total, "limit": limit, "offset": offset})

                if path == "/api/context":
                    mid = qint(qs, "id", 0, 0, 2 ** 62)
                    n = qint(qs, "n", 8, 1, 40)
                    rows = api.store.context(mid, n)
                    for r in rows:
                        r["sent_at_str"] = fmt_time(r["sent_at"])
                        r["is_anchor"] = r["id"] == mid
                    return self._json({"rows": rows})

                if path == "/api/todos":
                    g = lambda k, d="": (qs.get(k, [d])[0] or d)
                    # days=0/不传 = 不限时间；给了就只看这段时间里的
                    # （已完成按完成时间，未完成按消息出现时间）
                    try:
                        days = int(g("days", "0") or 0)
                    except (TypeError, ValueError):
                        days = 0
                    days = max(0, min(days, 3650))
                    since = (int(time.time()) - days * 86400) if days > 0 else None
                    return self._json({
                        "rows": api.store.list_todos(
                            status=g("status", "open") or "open",
                            chat_key=g("chat") or None,
                            limit=qint(qs, "limit", 100, 1, 500),
                            offset=qint(qs, "offset", 0, 0, 10_000_000),
                            since=since,
                        ),
                        # 顶部小计跟着时间窗走，不然"未完成 23"配着 4 行列表像坏了
                        "counts": api.store.todo_counts(since=since),
                        # 角标是全局的：还有多少活没干，不该被时间窗藏掉
                        "counts_all": api.store.todo_counts(),
                    })

                if path == "/api/files":
                    g = lambda k, d="": (qs.get(k, [d])[0] or d)
                    summary = api.enricher.files.summary()
                    # 内容分类的计数来自 file_topic 表，和 summary 分开算
                    summary["topics"] = api.enricher.file_topics.counts()
                    summary["topics_pending"] = api.enricher.file_topics.pending()
                    summary["cats"] = api.store.file_cats()
                    # folder: '' 全部 / 'root' 分类根 / '<id>' 某个文件夹
                    fraw = g("folder")
                    folder: str | int | None = None
                    if fraw == "root":
                        folder = "root"
                    elif fraw.isdigit():
                        folder = int(fraw)
                    page = api.files_listing(
                        limit=qint(qs, "limit", 100, 1, 500),
                        offset=qint(qs, "offset", 0, 0, 10_000_000),
                        chat=g("chat") or None,
                        cat=g("cat") or None,
                        topic=g("topic") or None,
                        folder=folder,
                        q=g("q"),
                        tag=g("tag"))
                    return self._json({
                        "rows": page["rows"],
                        "total": page["total"],
                        "summary": summary,
                        "folders": api.store.folders(g("topic") or None),
                        "tags": api.enricher.files.tags(),
                    })

                if path == "/api/files/cats":
                    return self._json(api.file_cats())

                # 通讯录：列表（搜索/筛选/排序）、单人详情
                if path == "/api/people":
                    return self._json(api.people_list(qs))
                if path.startswith("/api/people/"):
                    tail = path[len("/api/people/"):].strip("/")
                    if tail.isdigit():
                        return self._json(api.person_detail(int(tail)))

                # 去重：重复组列表、统计、疑似版本。都是只读，扫描会补 md5。
                if path == "/api/files/dups":
                    return self._json({
                        "stats": api.enricher.files.dedup_stats(),
                        "groups": [{k: v for k, v in g.items() if k != "rows"} | {
                            "rows": [{kk: r.get(kk) for kk in
                                      ("id", "filename", "size", "local_path",
                                       "sent_at", "chat_name")} for r in g["rows"]]
                        } for g in api.enricher.files.dedup_groups()],
                        "versions": api.enricher.files.version_hints(),
                    })

                if path == "/api/files/dedup/scan":
                    return self._json(api.enricher.files.dedup_scan())

                if path == "/api/files/folders":
                    g = lambda k, d="": (qs.get(k, [d])[0] or d)
                    return self._json(api.folders(g("cat") or None))

                # 图库：列表 / 单张详情 / 原图。搜索、筛选、分页都在 gallery 里，
                # 这里只做参数转换，和 /api/files 一个写法。
                if path == "/api/gallery":
                    return self._json(api.gallery_list(qs))

                # 图片密钥的状态。不出密钥本身，只说"能不能用、用的哪个账号、
                # 拿什么验的"——用户遇到"图全打不开"时，这一条就能看出是
                # 微信换了版本、账号目录没找到，还是密钥推导方式变了。
                # 批量识别的进度。前端每两秒问一次，认完了自动停。
                if path == "/api/gallery/ocr_job":
                    return self._json(api.service.ocr_status())

                if path == "/api/gallery/keys":
                    from . import wxpic
                    k = wxpic.keys()
                    out = {
                        "ok": bool(k.get("ok")),
                        "root": k.get("root") or "",
                        "code": k.get("code") or 0,
                        "wxid": k.get("wxid") or "",
                        "xor": k.get("xor") or 0,
                        "verified_by": k.get("verified_by") or "",
                        "why": k.get("why") or "",
                        "aes_len": len(k.get("aes") or b""),
                        "frozen": paths.is_frozen(),
                        "ffmpeg": wxpic.ffmpeg(),
                    }
                    return self._json(out)

                if path == "/api/gallery/item":
                    try:
                        gid = int(qs.get("id", ["0"])[0])
                    except ValueError:
                        return self._json({"error": "bad id"}, 400)
                    return self._json(api.gallery_item(gid))

                if path == "/api/gallery/img":
                    from . import gallery as _gal

                    try:
                        gid = int(qs.get("id", ["0"])[0])
                    except ValueError:
                        return self._json({"error": "bad id"}, 400)
                    row = _gal.item(api.store, gid)
                    # 微信图片存的是加密的 .dat，要先解密（wxgf 还要过 ffmpeg）。
                    # 解不开就把原因原样回给前端，界面据此画占位并说明为什么。
                    got = _gal.load_image(row)
                    if not got.get("ok"):
                        return self._json({"error": got.get("err") or "这张图打不开"}, 404)
                    return self._bytes(got["data"], got.get("mime") or "image/jpeg")

                # 全库检索：问答用的那一路，也开一个只读接口，
                # 方便"检索范围"设置页显示到底覆盖了哪些表、各有多少条。
                if path == "/api/universe":
                    from . import universe as _uni

                    q = (qs.get("q", [""])[0] or "").strip()
                    if q:
                        return self._json(_uni.search(api.store, q))
                    return self._json(_uni.stats(api.store))

                # 察觉层：简报 / 学期节律 / 欠账 / 截止守卫
                if path == "/api/insight":
                    return self._json(api.insight(qs))

                # 接龙：列表（进入时顺手重扫）、单条详情
                if path == "/api/relay":
                    return self._json(api.relay_list(qs))
                if path.startswith("/api/relay/"):
                    tail = path[len("/api/relay/"):].strip("/")
                    if tail.isdigit():
                        return self._json(api.relay_detail(int(tail)))

                if path == "/api/schedule/sources":
                    return self._json(api.schedule_sources())

                if path == "/api/todos/sources":
                    return self._json(api.todo_sources())

                if path == "/api/schedule":
                    g = lambda k, d="": (qs.get(k, [d])[0] or d)
                    lt = time.localtime()
                    today0 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                              0, 0, 0, 0, 0, -1)))
                    start = int(g("start") or 0) or today0
                    if g("end"):
                        end = int(g("end"))
                    else:
                        days = max(1, min(int(g("days", "30") or 30), 365))
                        end = start + days * 86400
                    rows = api.store.schedule(start, end,
                                              limit=min(int(g("limit", "400") or 400), 2000))
                    counts: dict[str, int] = {}
                    for r in rows:
                        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
                    # 课表要按"第几周"排，周次得有个起点。前端不自己算：
                    # 学期起点、作息表都在这边，算好一次给过去，两边不会对不上。
                    term = api.store.term_start()
                    week = int((start - term) // (7 * 86400)) + 1
                    return self._json({"rows": rows, "start": start, "end": end,
                                       "today0": today0, "counts": counts,
                                       "periods": api.periods(),
                                       "term_start": term, "week_no": max(0, week),
                                       "now": int(time.time())})

                if path == "/api/remind":
                    return self._json(api.reminder_status())

                if path == "/api/agent":
                    return self._json(api.agent.status())

                if path == "/api/chats":
                    return self._json({"chats": api.agent.chats()})

                if path == "/api/settings":
                    return self._json(api.settings())

                if path == "/api/quick":
                    return self._json(api.quick(qs))

                if path == "/api/stars":
                    return self._json({"rows": api.store.stars(
                        (qs.get("kind") or [""])[0] or None,
                        limit=qint(qs, "limit", 200, 1, 500))})

                if path == "/api/backup":
                    from . import backup as bk
                    return self._json(bk.status(api.store, api.service.cfg))

                if path == "/api/privacy":
                    from . import privacy
                    return self._json(privacy.state(api.service.cfg, api.store))

                # ---------------- 100 条改造带来的只读接口 ----------------
                if path == "/api/files/tags":
                    return self._json(api.files_tags())

                if path == "/api/media/caps":
                    return self._json(api.media_caps())

                if path == "/api/search/near":
                    return self._json(api.near_dups(qs))

                if path == "/api/search/parse":
                    return self._json(api.search_parse(qs))

                if path == "/api/searches":
                    return self._json(api.searches())

                if path == "/api/synonyms":
                    return self._json(api.synonyms_get())

                if path == "/api/me":
                    return self._json(api.me_state())

                if path == "/api/hygiene":
                    return self._json(api.hygiene(qs))

                if path == "/api/relay/board":
                    return self._json(api.relay_board(qs))

                if path == "/api/relay/reminder":
                    return self._json(api.relay_reminder(qs))

                if path == "/api/todos/stats":
                    return self._json(api.todo_stats(qs))

                if path == "/api/prompts":
                    return self._json(api.prompts())

                if path == "/api/feedback":
                    return self._json(api.feedback_stats())

                if path == "/api/diag":
                    body = json.dumps(api.diag(), ensure_ascii=False, indent=2).encode("utf-8")
                    self._send(200, body, "application/json; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="qunyu-diag.json"'})
                    return

                if path == "/api/term/plan":
                    return self._json(api.term_plan())

                if path == "/api/generated/file":
                    rel = (qs.get("rel") or [""])[0]
                    p = api._gen_file(rel)
                    if not p or not p.exists() or not p.is_file():
                        return self._json({"ok": False, "detail": "文件不在"}, 404)
                    ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                    if ctype.startswith("text/"):
                        ctype += "; charset=utf-8"
                    return self._send(200, p.read_bytes(), ctype,
                                      {"Content-Disposition": "inline"})

                if path.startswith("/api/people/"):
                    tail = path[len("/api/people/"):].strip("/")
                    if tail == "candidates":
                        return self._json(api.people_candidates(qs))
                    if tail == "graph":
                        return self._json(api.people_graph(qs))
                    if tail == "timeline":
                        return self._json(api.people_timeline(qs))
                    if tail == "profile":
                        return self._json(api.people_profile(qs))
                    if tail == "vcard":
                        return self._json(api.people_vcard())

                if path == "/api/schedule/ics":
                    from . import ics
                    days = qint(qs, "days", 120, 1, 400)
                    t0 = int(time.time()) - 86400
                    eid = qint(qs, "id", 0, 0, 2 ** 62)
                    if eid:
                        # 单条日程（D09）：只想把一节课加进手机日历
                        rows = [r for r in api.store.schedule(t0 - 30 * 86400,
                                                              t0 + 400 * 86400, limit=4000)
                                if int(r.get("id") or 0) == eid]
                    else:
                        start = qint(qs, "start", 0, 0, 2 ** 62) or t0
                        end = qint(qs, "end", 0, 0, 2 ** 62) or (start + days * 86400)
                        rows = api.store.schedule(start, end, limit=2000)
                    text = ics.build(rows)
                    fname = f"qunyu-{eid}.ics" if eid else "qunyu.ics"
                    self._send(200, text.encode("utf-8"),
                               "text/calendar; charset=utf-8",
                               {"Content-Disposition": f'attachment; filename="{fname}"'})
                    return

                if path == "/api/generated":
                    return self._json(api.list_generated_files())

                if path == "/api/chat":
                    g = lambda k, d="0": (qs.get(k, [d])[0] or d)
                    try:
                        cid = int(g("id"))
                        after = int(g("after"))
                    except ValueError:
                        return self._json({"error": "bad id"}, 400)
                    return self._json(api.agent.chat_detail(cid, after))

                if path == "/api/agent/run":
                    g = lambda k, d="": (qs.get(k, [d])[0] or d)
                    try:
                        rid = int(g("id") or 0)
                    except ValueError:
                        return self._json({"error": "bad id"}, 400)
                    return self._json(api.agent.get_run(rid))

                if path == "/api/files/raw":
                    return self._file_raw(qs)

                if path == "/api/files/preview":
                    return self._file_preview(qs)

                if path == "/api/files/pdf":
                    return self._file_pdf(qs)

                if path == "/api/enrich":
                    return self._json(api.enricher.status())

                if path == "/api/export":
                    return self._export(qs)

                if path == "/api/stream":
                    return self._stream()

                if path == "/api/ingest":
                    # 让采集端也能用 GET 探活（有些客户端不方便发 POST）
                    return self._json({"ok": True, "hint": "POST JSON 到这里推送消息",
                                       "subscribers": BUS.subscribers})

                self._json({"error": "unknown route"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except BadParam as exc:
                # 旧书签、被截断的链接都会走到这里。以前回的是 500 + Python 原文，
                # 用户只看到一句英文，也没法判断到底哪里错了。
                try:
                    self._json({"detail": str(exc)}, 400)
                except OSError:
                    pass
            except Exception as exc:
                try:
                    self._json({"error": str(exc)}, 500)
                except OSError:
                    pass

        def do_POST(self):
            """POST 也套一层：以前这里完全没有兜底，参数抛异常会直接把连接掐掉，
            浏览器那边看到的是 net::ERR_EMPTY_RESPONSE，连提示都弹不出来。"""
            try:
                self._post()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except BadParam as exc:
                try:
                    self._json({"ok": False, "detail": str(exc)}, 400)
                except OSError:
                    pass
            except Exception as exc:
                # 这里兜的是"没想到的异常"。给界面一句人话，同时把 traceback 打到
                # 控制台——排查要用栈，用户只需要知道下一步做什么。
                from .agent import human_error
                try:
                    import traceback
                    traceback.print_exc()
                except Exception:                      # noqa: BLE001
                    pass
                try:
                    self._json({"ok": False, "error": human_error(str(exc)) or "这一步没跑通",
                                "detail": human_error(str(exc)) or "这一步没跑通"}, 500)
                except OSError:
                    pass

        def _post(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if not api.check_token(qs, self.headers):
                return self._json({"error": "unauthorized"}, 401)
            if api.locked and parsed.path not in ("/api/privacy", "/api/privacy/unlock"):
                return self._json({"locked": True, "detail": "先输入 PIN 解锁"}, 423)

            if parsed.path == "/api/sync":
                result = api.service.run_once()
                inserted = sum(r.get("inserted", 0) for r in result if r.get("ok"))
                if inserted:
                    BUS.publish("messages", {
                        "inserted": inserted, "merged": 0, "source": "sync",
                        "at": time.time(),
                    })
                return self._json({"result": result})

            if parsed.path == "/api/ingest":
                return self._ingest()

            if parsed.path == "/api/remind":
                body = self._body()
                return self._json(api.reminder_config(body))

            if parsed.path == "/api/schedule":
                return self._json(api.add_event(self._body()))

            if parsed.path == "/api/schedule/delete":
                body = self._body()
                try:
                    eid = int(body.get("event_id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "bad id"}, 400)
                return self._json(api.delete_event(eid))

            if parsed.path == "/api/schedule/update":
                return self._json(api.update_event(self._body()))

            if parsed.path == "/api/todos/add":
                return self._json(api.add_todo(self._body()))

            if parsed.path == "/api/todos/update":
                return self._json(api.update_todo(self._body()))

            if parsed.path == "/api/todos/delete":
                body = self._body()
                try:
                    tid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "bad id"}, 400)
                return self._json(api.delete_todo(tid))

            if parsed.path == "/api/schedule/sources":
                return self._json(api.set_schedule_sources(self._body()))

            if parsed.path == "/api/todos/sources":
                return self._json(api.set_todo_sources(self._body()))

            if parsed.path == "/api/schedule/import-parse":
                return self._json(api.import_parse(self._body()))

            if parsed.path == "/api/schedule/import-apply":
                return self._json(api.import_apply(self._body()))

            if parsed.path == "/api/star":
                body = self._body()
                try:
                    rid = int(body.get("ref_id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "编号不对"}, 400)
                kind = str(body.get("kind") or "")
                if str(body.get("off") or "") in ("1", "true", "True"):
                    return self._json(api.store.star_del(kind, rid))
                return self._json(api.store.star_set(
                    kind, rid, str(body.get("tag") or ""), str(body.get("note") or "")))

            if parsed.path == "/api/backup/run":
                from . import backup as bk
                return self._json(bk.run(api.store, api.service.cfg, reason="manual"))

            if parsed.path == "/api/backup/config":
                body = self._body()
                cfg = api.service.cfg
                bk = cfg.data.get("backup")
                if not isinstance(bk, dict):
                    bk = {}
                if "auto" in body:
                    bk["auto"] = bool(body.get("auto"))
                cfg.data["backup"] = bk
                cfg.save()
                from . import backup as _b
                return self._json({"ok": True, **_b.status(api.store, cfg)})

            if parsed.path == "/api/backup/open":
                from . import backup as bk
                d = bk.dest(api.store, api.service.cfg)
                d.mkdir(parents=True, exist_ok=True)
                try:
                    os.startfile(str(d))          # type: ignore[attr-defined]
                    return self._json({"ok": True, "dir": str(d)})
                except Exception as exc:          # noqa: BLE001
                    return self._json({"ok": False, "detail": str(exc)}, 500)

            if parsed.path == "/api/backup/restore":
                from . import backup as bk
                body = self._body()
                out = bk.restore(api.store, api.service.cfg, str(body.get("name") or ""))
                if not out.get("ok"):
                    return self._json(out, 400)
                # 回完这一句就让进程退出：热替换正在用的 SQLite 文件不可靠，
                # 下次启动时 apply_pending() 会把副本换上去。
                self._json({**out, "restart": True})
                threading.Timer(0.4, lambda: os._exit(0)).start()
                return

            if parsed.path == "/api/privacy/save":
                from . import privacy
                body = self._body()
                out: dict[str, Any] = {"ok": True}
                if "blocked" in body:
                    out.update(privacy.set_blocked(api.service.cfg, body.get("blocked") or []))
                    privacy.apply(api.store, api.service.cfg)
                if "pin" in body:
                    out.update(privacy.set_pin(api.service.cfg, str(body.get("pin") or "")))
                if "lock_after" in body:
                    p = privacy.opts(api.service.cfg)
                    try:
                        p["lock_after"] = max(0, min(120, int(body.get("lock_after") or 0)))
                    except (TypeError, ValueError):
                        p["lock_after"] = 5
                    api.service.cfg.data["privacy"] = p
                    api.service.cfg.save()
                out["privacy"] = privacy.state(api.service.cfg, api.store)
                return self._json(out)

            if parsed.path == "/api/privacy/unlock":
                from . import privacy
                body = self._body()
                ok = privacy.check_pin(api.service.cfg, str(body.get("pin") or ""))
                if ok:
                    api.locked = False
                return self._json({"ok": ok, "detail": "" if ok else "PIN 不对"})

            if parsed.path == "/api/privacy/lock":
                # 界面闲置后自己锁上；也可以手动点"立即锁定"
                api.locked = bool(_pv_has_pin(api.service.cfg))
                return self._json({"ok": True, "locked": api.locked})

            if parsed.path == "/api/agent/config":
                return self._json(api.agent.save_config(self._body()))

            if parsed.path == "/api/agent/test":
                return self._json(api.agent.probe(self._body()))

            if parsed.path == "/api/chat/new":
                body = self._body()
                raw = body.get("ids") or []
                if raw:
                    try:
                        ids = [int(x) for x in raw][:20]
                    except (TypeError, ValueError):
                        return self._json({"ok": False, "detail": "待办编号不对"}, 400)
                    return self._json(
                        api.agent.open_from_todos(ids, str(body.get("mode") or "do"),
                                                  str(body.get("text") or "")))
                cid = api.agent.new_chat(str(body.get("title") or ""))
                return self._json({"ok": True, "chat_id": cid,
                                   "chat": api.agent.chat_detail(cid)})

            if parsed.path == "/api/chat/send":
                body = self._body()
                try:
                    cid = int(body.get("chat_id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "bad chat_id"}, 400)
                if not cid:
                    return self._json({"ok": False, "detail": "先开一个对话"})
                return self._json(api.agent.send(cid, str(body.get("text") or "")))

            if parsed.path == "/api/chat/delete":
                body = self._body()
                try:
                    cid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "bad id"}, 400)
                return self._json(api.agent.delete_chat(cid))

            if parsed.path == "/api/agent/run":
                body = self._body()
                raw = body.get("ids") or []
                try:
                    ids = [int(x) for x in raw][:20]     # 一次最多 20 条，再多提示词就散了
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "待办编号不对"}, 400)
                if not ids:
                    return self._json({"ok": False, "detail": "先勾几条待办"})
                return self._json(api.agent.run_todos(ids, str(body.get("mode") or "do")))

            if parsed.path == "/api/agent/rule":
                return self._json(api.agent.save_rule(self._body()))

            if parsed.path == "/api/agent/rule/delete":
                body = self._body()
                try:
                    rid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "bad id"}, 400)
                return self._json(api.agent.delete_rule(rid))

            if parsed.path == "/api/agent/rule/run":
                body = self._body()
                rules = {int(r["id"]): r for r in api.agent.rules()}
                rid = int(body.get("id") or 0)
                if rid not in rules:
                    return self._json({"ok": False, "detail": "没有这条规则"})
                return self._json(api.agent.run_rule(rules[rid]))

            if parsed.path == "/api/todos/status":
                body = self._body()
                try:
                    tid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"error": "bad id"}, 400)
                try:
                    ok = api.store.set_todo_status(tid, str(body.get("status") or "done"))
                except ValueError as exc:
                    return self._json({"error": str(exc)}, 400)
                return self._json({"ok": ok, "counts": api.store.todo_counts()})

            if parsed.path == "/api/enrich":
                body = self._body()
                if body.get("reset"):
                    api.enricher.reset(str(body.get("reset")))
                limit = int(body.get("limit") or 0) or None
                # 整理可能跑很久（几万条），先回一句，结果走 /api/stats 看
                threading.Thread(
                    target=lambda: api.enricher.run(limit=limit,
                                                    files_limit=int(body.get("files") or 0) or None),
                    daemon=True).start()
                return self._json({"ok": True, "started": True,
                                   "pending": api.enricher.pending()})

            if parsed.path == "/api/files/sync":
                body = self._body()
                limit = int(body.get("limit") or 0) or None
                threading.Thread(
                    target=lambda: api.enricher.run(limit=0, files_limit=limit),
                    daemon=True).start()
                return self._json({"ok": True, "started": True,
                                   "summary": api.enricher.files.summary()})

            if parsed.path == "/api/people/role":
                return self._json(api.person_role(self._body()))

            if parsed.path == "/api/people/merge":
                return self._json(api.people_merge(self._body()))

            if parsed.path == "/api/people/sync":
                # 读一次微信群名册，可能要一两秒，放后台更稳妥；这里同步返回，
                # 前端点完直接刷新列表，能立刻看到人数变化
                return self._json(api.people_sync())

            if parsed.path == "/api/files/dedup/clean":
                # 搬文件是慢操作（几十上百个），放后台跑，前端轮询 /api/files/dups 看结果
                body = self._body()
                keep = (body.get("keep") or "oldest").lower()
                if keep not in ("oldest", "newest"):
                    keep = "oldest"
                box: dict[str, Any] = {}

                def _run() -> None:
                    try:
                        box["result"] = api.enricher.files.dedup_clean(keep=keep)
                    except Exception as exc:                      # noqa: BLE001
                        box["error"] = str(exc)

                t = threading.Thread(target=_run, daemon=True)
                t.start()
                t.join(timeout=25)          # 大多数库几十毫秒就完，等一会儿直接给结果
                if "result" in box:
                    return self._json({"ok": True, "done": True, **box["result"]})
                if "error" in box:
                    return self._json({"ok": False, "error": box["error"]}, 500)
                return self._json({"ok": True, "started": True,
                                   "detail": "文件多，后台继续搬，稍后刷新看统计"})

            if parsed.path == "/api/insight/term":
                return self._json(api.insight_term(self._body()))

            if parsed.path == "/api/relay/scan":
                return self._json(api.relay_scan())

            if parsed.path == "/api/relay/status":
                return self._json(api.relay_status(self._body()))

            if parsed.path == "/api/relay/extra":
                return self._json(api.relay_extra(self._body()))

            if parsed.path == "/api/kb/stream":
                return self._kb_stream()

            if parsed.path == "/api/kb/ask":
                return self._json(api.kb_ask(self._body()))

            if parsed.path == "/api/gallery/add":
                return self._json(api.gallery_add(self._body()))

            if parsed.path == "/api/gallery/scan":
                body = self._body()
                return self._json(api.gallery_scan(with_wx=bool(body.get("wx", True))))

            if parsed.path == "/api/gallery/ocr":
                body = self._body()
                try:
                    limit = int(body.get("limit") or 30)
                except (TypeError, ValueError):
                    limit = 30
                return self._json(api.gallery_ocr(limit))

            if parsed.path == "/api/gallery/ocr_range":
                return self._json(api.gallery_ocr_range(self._body()))

            if parsed.path == "/api/gallery/remove":
                return self._json(api.gallery_remove(self._body()))

            if parsed.path == "/api/handover":
                return self._json(api.handover(self._body()))

            if parsed.path == "/api/files/open":
                return self._json(api.open_library())

            if parsed.path == "/api/files/topics":
                # 全量重算内容分类。跑在后台线程里：几百个文件要读正文，
                # 不能让请求挂在那儿等。
                threading.Thread(
                    target=lambda: api.enricher.file_topics.drain(),
                    daemon=True).start()
                return self._json({"ok": True, "started": True,
                                   "left": api.enricher.file_topics.pending()})

            if parsed.path == "/api/files/launch":
                return self._json(api.launch_file(self._att_id()))

            if parsed.path == "/api/files/reveal":
                return self._json(api.reveal_file(self._att_id()))

            if parsed.path == "/api/files/open-generated":
                body = self._body()
                return self._json(api.open_generated(str(body.get("path") or "")))

            if parsed.path == "/api/files/open-generated-dir":
                return self._json(api.open_generated_dir())

            if parsed.path == "/api/files/reveal-generated":
                return self._json(api.reveal_generated(self._body()))

            if parsed.path == "/api/files/rename-generated":
                return self._json(api.rename_generated(self._body()))

            if parsed.path == "/api/files/delete-generated":
                return self._json(api.delete_generated(self._body()))

            if parsed.path == "/api/files/delete":
                return self._json(api.delete_files(self._body()))

            # ---- 资料库：分类与文件夹 ----
            if parsed.path == "/api/files/cats/add":
                return self._json(api.file_cat_add(self._body()))
            if parsed.path == "/api/files/cats/rename":
                return self._json(api.file_cat_rename(self._body()))
            if parsed.path == "/api/files/cats/delete":
                return self._json(api.file_cat_delete(self._body()))
            if parsed.path == "/api/files/folders/add":
                return self._json(api.folder_add(self._body()))
            if parsed.path == "/api/files/folders/rename":
                return self._json(api.folder_rename(self._body()))
            if parsed.path == "/api/files/folders/delete":
                return self._json(api.folder_delete(self._body()))
            if parsed.path == "/api/files/move":
                return self._json(api.files_move(self._body()))
            if parsed.path == "/api/files/reveal-folder":
                body = self._body()
                try:
                    fid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "detail": "缺少文件夹"})
                return self._json(api.reveal_folder(fid))

            # ---- 100 条改造：写接口 ----
            if parsed.path == "/api/files/tag":
                return self._json(api.file_tag(self._body()))
            if parsed.path == "/api/files/text":
                return self._json(api.file_text_index(self._body()))
            if parsed.path == "/api/files/media":
                return self._json(api.file_media(self._body()))
            if parsed.path == "/api/searches/save":
                return self._json(api.search_save(self._body()))
            if parsed.path == "/api/searches/delete":
                from . import searchx
                return self._json(searchx.saved_delete(api.store, self._att_id()))
            if parsed.path == "/api/searches/pin":
                from . import searchx
                body = self._body()
                return self._json(searchx.saved_pin(api.store, int(body.get("id") or 0),
                                                    bool(body.get("pinned"))))
            if parsed.path == "/api/me/save":
                return self._json(api.me_save(self._body()))
            if parsed.path == "/api/synonyms":
                return self._json(api.synonyms_set(self._body()))
            if parsed.path == "/api/hygiene/fix":
                return self._json(api.hygiene_fix(self._body()))
            if parsed.path == "/api/prompts/save":
                return self._json(api.prompt_save(self._body()))
            if parsed.path == "/api/prompts/delete":
                return self._json(api.prompt_del(self._body()))
            if parsed.path == "/api/feedback":
                return self._json(api.feedback_add(self._body()))
            if parsed.path == "/api/report":
                return self._json(api.report_make(self._body()))
            if parsed.path == "/api/digest":
                return self._json(api.digest(self._body()))
            if parsed.path == "/api/longdoc":
                return self._json(api.longdoc(self._body()))
            if parsed.path == "/api/term/plan":
                return self._json(api.term_plan(self._body()))
            if parsed.path == "/api/todos/link":
                body = self._body()
                try:
                    ok = api.store.link_todo(int(body.get("id") or 0),
                                             int(body.get("message_id") or 0))
                except (TypeError, ValueError):
                    ok = False
                return self._json({"ok": ok})
            if parsed.path == "/api/promises/adopt":
                from . import promises
                body = self._body()
                return self._json(promises.adopt(api.store, int(body.get("id") or 0),
                                                 str(body.get("text") or "")))
            if parsed.path == "/api/promises/scan":
                from . import promises
                body = self._body()
                return self._json({"rows": promises.scan(
                    api.store, days=int(body.get("days") or 14))})

            if parsed.path == "/api/shutdown":
                self._json({"ok": True})
                api.stopping = True
                if api.httpd is not None:
                    threading.Thread(target=api.httpd.shutdown, daemon=True).start()
                return

            self._json({"error": "unknown route"}, 404)

        def _sse(self, obj: dict) -> None:
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
                             .encode("utf-8"))
            self.wfile.flush()

        def _kb_stream(self) -> None:
            """问答的流式版：先回依据，再逐字吐结论。

            HTTP/1.0 + 无 Content-Length，所以每一段写完 flush 就能立刻到浏览器；
            连接在方法返回时关闭，正好当作结束信号。
            """
            from . import kb
            body = self._body()
            q = str(body.get("q") or "").strip()
            chat = str(body.get("chat") or "").strip() or None
            prev = str(body.get("prev") or "").strip() or None
            images = [int(x) for x in (body.get("images") or []) if str(x).isdigit()]
            if len(q) < 2:
                return self._json({"ok": False, "detail": "至少输入两个字"}, 400)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            hits: list[dict[str, Any]] = []
            docs: list[dict[str, Any]] = []
            imgs: list[dict[str, Any]] = []

            def _offline(detail: str) -> None:
                """模型这一层没接上，但原文已经检索到了——别让用户对着一句报错。

                退回抽取式摘要（和 kb.ask 同一条兜底），界面照常列依据，
                末尾轻轻说一句为什么没有结论。资料库那一路也算"原文"：
                只命中文件时，摘要要从文件正文里挑句子。图片同理——有 OCR
                文字时它就是一段正文，没有时就只是元信息，抽不出句子也无所谓。
                """
                from .agent import human_error
                why = human_error(detail) or "模型没接上"
                ex = kb.extractive(hits + docs + imgs, q, why=why)
                ex["ok"] = False
                ex["offline"] = True
                ex["detail"] = why
                self._sse({"type": "done", "ai": ex})

            try:
                # 第一步：本地检索。这一步很快（几十毫秒），先把依据送到，
                # 用户立刻能看到"翻了 9 万条、命中 8 条"，而不是干等模型。
                res = kb.ask(api.store, None, q, limit=8, chat_key=chat, mode="search",
                             prev=prev, images=images)
                hits = res.get("hits") or []
                if res.get("clock"):
                    # 时间基准问题：没有"依据"可列，也不该说"没找到"。
                    self._sse({"type": "hits", "q": q, "hits": [], "scanned": 0,
                               "chats": 0, "terms": [], "relaxed": False,
                               "blocks_used": 0, "clock": True})
                    self._sse({"type": "done", "ai": res.get("ai")})
                    return
                if res.get("clarify"):
                    # 指代不明（"那个什么时候"）：问回去，别硬答
                    self._sse({"type": "hits", "q": q, "hits": [], "scanned": 0,
                               "chats": 0, "terms": [], "relaxed": False,
                               "blocks_used": 0, "clarify": True})
                    self._sse({"type": "done", "ai": {
                        "ok": True, "conclusion": res.get("answer") or "",
                        "points": [], "text": res.get("answer") or "",
                        "used": 0, "clarify": True, "confidence": 0.0}})
                    return
                self._sse({"type": "hits", "q": q,
                           "hits": hits,
                           "docs": res.get("docs") or [],
                           "imgs": res.get("imgs") or [],
                           "scanned": res.get("scanned") or 0,
                           "chats": res.get("chats") or 0,
                           "terms": res.get("terms") or [],
                           "relaxed": bool(res.get("relaxed")),
                           "blocks_used": res.get("blocks_used") or 0,
                           "window": (res.get("analysis") or {}).get("window"),
                           "time_scope": res.get("time_scope"),
                           "entities": res.get("entities") or [],
                           "confidence": res.get("confidence") or 0.0})
                docs = res.get("docs") or []
                imgs = res.get("imgs") or []
                # 「这张图是哪来的」这类问题答案就在元信息里（kb.ask 已经算好了），
                # 别再送模型：它看不到图，只会答"没有找到相关记录"。
                if (res.get("ai") or {}).get("direct"):
                    self._sse({"type": "done", "ai": res["ai"]})
                    return
                if not hits and not docs and not imgs:
                    # 说清楚缺什么：问"张三的申请"却没一条提到张三，
                    # "没找到"三个字帮不上忙，得告诉他换个说法。
                    ents = res.get("entities") or []
                    miss = [e for e in ents if e]
                    detail = (res.get("time_scope") or {}).get("note") \
                        or "聊天记录和资料库里都没有找到相关消息"
                    if miss and not (res.get("time_scope") or {}).get("note"):
                        detail = "没有找到提到「" + "」「".join(miss[:2]) + "」的消息或文件"
                    self._sse({"type": "done", "ai": {
                        "ok": False, "detail": detail,
                        "conclusion": detail, "points": [],
                        "confidence": 0.0}})
                    return
                # 第二步：模型逐字归纳
                for kind, payload in kb.answer_stream(
                        api.agent.conf, q, hits, res.get("intent"),
                        ana=res.get("analysis"), confl=res.get("conflicts"),
                        cover=res.get("coverage") or 0.0,
                        relaxed=bool(res.get("relaxed")),
                        docs=docs, imgs=imgs, pics=res.get("pics") or [],
                        facts=res.get("facts") or {},
                        top_score=max((h["score"] for h in hits), default=0.0)):
                    if kind == "delta":
                        self._sse({"type": "delta", "text": payload})
                    elif kind == "error":
                        _offline(payload)
                        return
                    else:
                        self._sse({"type": "done", "ai": payload})
                        return
            except (BrokenPipeError, ConnectionResetError):
                # 用户点了"停止"或者关掉了页面。这不是错误，安静收场。
                pass
            except Exception as exc:               # noqa: BLE001
                try:
                    if hits or docs or imgs:
                        _offline(str(exc))
                    else:
                        from .agent import human_error
                        self._sse({"type": "error",
                                   "detail": human_error(str(exc)) or "这一步没跑通"})
                except OSError:
                    pass

        def _att_id(self) -> int:
            try:
                return int(self._body().get("id") or 0)
            except (TypeError, ValueError):
                return 0

        def _file_raw(self, qs: dict[str, list[str]]):
            try:
                aid = int(qs.get("id", ["0"])[0])
            except ValueError:
                return self._json({"error": "bad id"}, 400)
            p = api.enricher.files.path_of(aid)
            if p is None:
                return self._json({"error": "文件不在资料库里了"}, 404)
            self._stream_file(p, download=qs.get("dl", ["0"])[0] == "1")

        def _file_preview(self, qs: dict[str, list[str]]):
            """图片/音视频只告诉前端类型（本体走 /raw），文档返回解析后的文字。"""
            try:
                aid = int(qs.get("id", ["0"])[0])
            except ValueError:
                return self._json({"error": "bad id"}, 400)
            row = api.enricher.files.get(aid)
            if not row:
                return self._json({"error": "没有这条附件记录"}, 404)
            p = api.enricher.files.path_of(aid)
            meta = {
                "id": row["id"],
                "filename": row["filename"],
                "size": row["size"],
                "chat_name": row.get("chat_name"),
                "sent_at": row.get("sent_at"),
                "message_id": row.get("message_id"),
            }
            if p is None:
                return self._json({**meta, "kind": "missing",
                                   "note": "文件不在资料库里了：可能已被微信清理，或本地被移动过。"})
            if (row.get("size") or 0) > 200 * 1024 * 1024 and p.suffix.lower() not in (
                    ".pdf", ".mp4", ".mov", ".mkv", ".mp3", ".wav"):
                return self._json({**meta, "kind": "binary",
                                   "note": "文件太大（超过 200MB），窗口里不解析，请用系统程序打开。"})
            return self._json({**meta, **describe_file(p)})

        def _file_pdf(self, qs: dict[str, list[str]]):
            """把 PDF 的某一页渲染成 PNG。分页渲染是为了首屏快、内存稳。"""
            try:
                aid = int(qs.get("id", ["0"])[0])
                page = int(qs.get("page", ["1"])[0] or 1)
                width = int(qs.get("w", ["1200"])[0] or 1200)
            except ValueError:
                return self._json({"error": "bad params"}, 400)
            p = api.enricher.files.path_of(aid)
            if p is None:
                return self._json({"error": "文件不在资料库里了"}, 404)
            try:
                png, total = render_pdf(p, page=page, width=width)
            except Exception as exc:                       # noqa: BLE001
                return self._json({"error": f"渲染失败：{exc}"}, 500)
            self._send(200, png, "image/png",
                       {"X-Pdf-Pages": str(total), "Cache-Control": "private, max-age=600"})

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if n <= 0 or n > MAX_BODY:
                return {}
            try:
                data = json.loads(self.rfile.read(n).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
            return data if isinstance(data, dict) else {}

        # -------------------------------------------------- 推送接入
        def _ingest(self):
            """外部采集端把消息 POST 进来。

            这是"实时"的关键接口：来一条推一条，不需要等任何定时扫描。
            幂等由 Store 保证，所以采集端可以放心重推、乱序推。
            """
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._json({"error": "bad content-length"}, 400)
            if n <= 0:
                return self._json({"error": "empty body"}, 400)
            if n > MAX_BODY:
                return self._json({"error": f"body too large (> {MAX_BODY} bytes)"}, 413)

            try:
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return self._json({"error": f"invalid json: {exc}"}, 400)

            msgs = payload_to_messages(payload)
            if not msgs:
                return self._json({"error": "no messages found", "received": 0}, 400)

            inserted, merged = api.store.insert_messages(msgs)
            if inserted:
                BUS.publish("messages", {
                    "inserted": inserted, "merged": merged,
                    "source": msgs[0].source or "ingest", "at": time.time(),
                })
            return self._json({
                "ok": True, "received": len(msgs),
                "inserted": inserted, "merged": merged,
            })

        # -------------------------------------------------- 实时事件流
        def _stream(self):
            """SSE：服务端有变化就往这条长连接里写，界面无需轮询。

            注意不能用 _send()，它带 Content-Length；流式响应必须自己写。
            """
            q = BUS.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                self.wfile.write(b"event: hello\ndata: {\"ok\":true}\n\n")
                self.wfile.flush()

                while not api.stopping:
                    try:
                        item = q.get(timeout=20)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")   # 心跳，顺便探活
                        self.wfile.flush()
                        continue
                    data = json.dumps(item["data"], ensure_ascii=False)
                    self.wfile.write(
                        f"event: {item['event']}\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                BUS.unsubscribe(q)

        # -------------------------------------------------- 导出
        def _export(self, qs: dict[str, list[str]]):
            f = api.parse_filters(qs)
            fmt = (qs.get("fmt", ["csv"])[0] or "csv").lower()
            rows = api.store.export_rows(**f)
            stamp = __import__("time").strftime("%Y%m%d-%H%M")

            if fmt == "md":
                lines = [f"# 群消息导出 · {len(rows)} 条", ""]
                current = None
                for r in sorted(rows, key=lambda x: x["sent_at"]):
                    if r["chat_name"] != current:
                        current = r["chat_name"]
                        lines += ["", f"## {current}", ""]
                    lines.append(f"- `{fmt_time(r['sent_at'])}` **{r['sender_name']}**：{r['text']}")
                body = "\n".join(lines).encode("utf-8")
                self._send(200, body, "text/markdown; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="qunyu-{stamp}.md"'})
                return

            buf = io.StringIO()
            buf.write("\ufeff")  # Excel 打开中文不乱码
            w = csv.writer(buf)
            w.writerow(["时间", "群", "发言人", "类型", "内容", "状态", "来源"])
            for r in sorted(rows, key=lambda x: x["sent_at"]):
                w.writerow([fmt_time(r["sent_at"]), r["chat_name"], r["sender_name"],
                            r["kind"], r["text"], r["status"], r["source"]])
            self._send(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="qunyu-{stamp}.csv"'})

    return Handler


def make_server(store: Store, cfg: Config, service: SyncService,
                host: str = "127.0.0.1", port: int = 8765,
                token: str | None = None) -> tuple[ThreadingHTTPServer, Api]:
    """建好不启动。桌面模式需要拿到实例才能优雅关闭。"""
    api = Api(store, service, token=token)
    httpd = ThreadingHTTPServer((host, port), make_handler(api))
    api.httpd = httpd
    return httpd, api


def serve(store: Store, cfg: Config, service: SyncService, host: str = "127.0.0.1",
          port: int = 8765, token: str | None = None) -> None:
    httpd, _ = make_server(store, cfg, service, host, port, token)
    print(f"  群语已启动  →  http://{host}:{port}")
    print("  仅本机可访问，数据不出机。Ctrl+C 停止。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止。")
    finally:
        httpd.server_close()
