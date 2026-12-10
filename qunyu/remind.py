"""提前半小时提醒：到点在右下角弹一个气泡。

为什么自己开一个线程，而不是挂在同步循环里：同步一轮可能跑几十秒
（整理几百个文件、读 PDF 正文），提醒会跟着迟到。提醒必须按自己的节奏走。

两件事必须做对：
  1. 同一件事只弹一次。弹出的记录写进 meta（`remind:<id>@<开始时刻>`），
     重启程序也不会重复弹。
  2. 全天的"截止"不按提前半小时算。这类记录的时刻是 23:59 占位，
     提前半小时是半夜 23:29，弹了也没人看——改成当天早上 9 点提一次。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

LEAD_DEFAULT = 30 * 60      # 提前多久，秒
GRACE = 150                 # 允许迟到多久再弹：机器休眠回来别把提醒直接吞掉
KEEP = 7 * 86400            # 弹过的记录留 7 天，够去重，也不至于把 meta 撑大


def _clock(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def remind_at(item: dict[str, Any], lead: int = LEAD_DEFAULT) -> int | None:
    """这件事该在什么时刻提醒。"""
    start = int(item.get("start_at") or 0)
    if not start:
        return None
    if item.get("all_day"):
        day = datetime.fromtimestamp(start)
        return int(day.replace(hour=9, minute=0, second=0, microsecond=0).timestamp())
    return start - lead


def _title(item: dict[str, Any], lead: int) -> str:
    label = item.get("label") or "日程"
    if item.get("all_day"):
        return f"{label} · 今天"
    mins = max(1, round(lead / 60))
    return f"{label} · {mins} 分钟后"


def _body(item: dict[str, Any]) -> str:
    parts: list[str] = []
    if not item.get("all_day"):
        t = _clock(int(item["start_at"]))
        if item.get("end_at"):
            t += "–" + _clock(int(item["end_at"]))
        parts.append(t)
    if item.get("place"):
        parts.append(str(item["place"]))
    head = " ".join(parts)
    title = str(item.get("title") or "").strip()
    return f"{title}\n{head}" if head else title


class Reminder:
    """定时扫一遍日程，该弹的弹掉。没有托盘时只记日志，不弹窗。"""

    def __init__(self, store, tray=None, lead: int = LEAD_DEFAULT, log=None):
        self.store = store
        self.tray = tray
        self.lead = int(lead)
        self._log = log or (lambda _s: None)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_prune = 0.0

    # ------------------------------------------------------------ 开关
    @property
    def enabled(self) -> bool:
        return self.store.meta_get("remind_enabled", "1") != "0"

    def set_enabled(self, on: bool) -> None:
        self.store.meta_set("remind_enabled", "1" if on else "0")

    def set_lead(self, seconds: int) -> int:
        self.lead = max(60, min(int(seconds), 6 * 3600))
        self.store.meta_set("remind_lead", str(self.lead))
        return self.lead

    def start(self, interval: float = 20.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(interval,),
                                        name="qunyu-remind", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, interval: float) -> None:
        # 启动先等一会儿：这会儿正在同步、整理文件，别跟着抢磁盘
        if self._stop.wait(4):
            return
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:      # 提醒出错不能把线程带走
                self._log(f"提醒出错：{exc}")
            self._stop.wait(interval)

    # ------------------------------------------------------------ 主逻辑
    def upcoming(self, now: int | None = None) -> dict[str, Any] | None:
        """未来 24 小时里的下一件事。给托盘提示和界面顶部用。"""
        now = int(now or time.time())
        rows = self.store.schedule(now, now + 86400, limit=80)
        for r in rows:
            if int(r["start_at"]) >= now - 60:
                return {
                    "id": r["id"], "title": r["title"], "label": r["label"],
                    "at": int(r["start_at"]), "place": r.get("place") or "",
                    "all_day": int(r.get("all_day") or 0),
                }
        return None

    def tick(self, now: int | None = None) -> list[dict[str, Any]]:
        """扫一遍，返回这次真弹了哪些（测试直接调这个）。"""
        now = int(now or time.time())
        if not self.enabled:
            return []
        fired: list[dict[str, Any]] = []
        rows = self.store.schedule(now, now + self.lead + 120, limit=200)
        for r in rows:
            at = remind_at(r, self.lead)
            if at is None or not (now - GRACE <= at <= now):
                continue
            key = f"remind:{r['id']}@{int(r['start_at'])}"
            if self.store.meta_get(key):
                continue
            self.store.meta_set(key, str(now))
            self._pop(r)
            fired.append(r)
        self._guard(now)
        self._prune(now)
        self._tooltip(now)
        return fired

    def _guard(self, now: int) -> None:
        """待办的截止守卫。

        日程那边的提醒是"开始前 30 分钟"，覆盖不到待办——待办的截止日在
        23:59 占位，提前 30 分钟是半夜，等于没有提醒。所以这里单独按
        "还剩 6 小时"来报，并且只报待办来源的（日程自己已经报过了）。
        """
        try:
            from .insight import alerts
            for item in alerts(self.store, now):
                left = item["hours_left"]
                if left < 0:
                    title = "已经逾期 · 截止"
                    when = "刚刚过期"
                else:
                    title = "截止临近"
                    when = (f"还有 {round(left)} 小时" if left >= 1
                            else f"还有 {max(1, round(left * 60))} 分钟")
                body = f"{item['title']}\n{when} · {item['chat_name']}".strip()
                self._log(f"提醒 {title}｜{body.replace(chr(10), ' ')}")
                if self.tray is not None:
                    try:
                        self.tray.notify(title, body)
                    except Exception:
                        pass
        except Exception as exc:              # 守卫坏了不能把提醒线程带走
            self._log(f"截止守卫出错：{exc}")

    def _pop(self, item: dict[str, Any]) -> None:
        title, body = _title(item, self.lead), _body(item)
        self._log(f"提醒 {title}｜{body.replace(chr(10), ' ')}")
        if self.tray is not None:
            try:
                self.tray.notify(title, body)
            except Exception:
                pass

    def _tooltip(self, now: int) -> None:
        """托盘悬停时能直接看到下一件事，不用点开窗口。"""
        if self.tray is None:
            return
        nxt = self.upcoming(now)
        text = "群语"
        if nxt:
            d = datetime.fromtimestamp(nxt["at"])
            same = d.date() == datetime.fromtimestamp(now).date()
            when = d.strftime("%H:%M") if same else d.strftime("%m/%d %H:%M")
            text = f"群语 · 下一项 {when} {str(nxt['title'])[:14]}"
        try:
            self.tray.set_tooltip(text)
        except Exception:
            pass

    def _prune(self, now: int) -> None:
        # 每 10 分钟清一次就够，不必每轮都 DELETE
        if now - self._last_prune < 600:
            return
        self._last_prune = now
        try:
            c = self.store.conn()
            c.execute("DELETE FROM meta WHERE k LIKE 'remind:%'"
                      " AND CAST(v AS INTEGER) < ?", (now - KEEP,))
            c.commit()
        except Exception:
            pass

    def status(self, now: int | None = None) -> dict[str, Any]:
        now = int(now or time.time())
        return {
            "available": True,
            "enabled": self.enabled,
            "lead": self.lead,
            "next": self.upcoming(now),
            "now": now,
        }
