"""把日历导出成 .ics。

为什么需要这一步：提醒是窗口里弹托盘气泡，窗口关了就弹不出来——考试当天
早上关机，那就什么都不会发生。`.ics` 交给手机自带日历，关机、锁屏、换电脑
都还在。这是唯一一个"离开这台电脑也有效"的输出。
"""

from __future__ import annotations

import time
from typing import Any

# 每周重复的要用 RRULE，否则导出后只出现一周
_WD = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _esc(s: str) -> str:
    return (str(s or "")
            .replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r", "").replace("\n", "\\n"))


def _dt(ts: int) -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.localtime(int(ts)))


def _fold(line: str) -> str:
    """RFC 5545 要求每行不超过 75 字节，中文一行只有 25 个字。"""
    out, cur, n = [], "", 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if n + b > 73:
            out.append(cur)
            cur, n = " " + ch, 1 + b
        else:
            cur += ch
            n += b
    out.append(cur)
    return "\r\n".join(out)


def build(events: list[dict[str, Any]], now: int | None = None,
          cal_name: str = "群语日程") -> str:
    now = int(now or time.time())
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//qunyu//schedule//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_esc(cal_name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
    ]
    for e in events:
        start = int(e.get("start_at") or 0)
        if not start:
            continue
        dur = int(e.get("end_at") or 0) - start
        if dur <= 0:
            dur = 1800
        uid = f"qy-{e.get('source','event')}-{e.get('id')}@qunyu.local"
        desc = []
        if e.get("chat_name"):
            desc.append(f"来自：{e['chat_name']}")
        if e.get("label"):
            desc.append(f"类型：{e['label']}")
        if e.get("message_id"):
            desc.append(f"原消息 #{e['message_id']}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{_dt(now)}Z",
            f"DTSTART:{_dt(start)}",
            f"DTEND:{_dt(start + dur)}",
            f"SUMMARY:{_esc(e.get('title') or '日程')}",
        ]
        if e.get("place"):
            lines.append(f"LOCATION:{_esc(e['place'])}")
        if desc:
            lines.append(f"DESCRIPTION:{_esc(chr(10).join(desc))}")
        rep = (e.get("repeat") or "").lower()
        if rep in ("weekly", "week", "每周"):
            wd = _WD[int(time.localtime(start).tm_wday)]
            lines.append(f"RRULE:FREQ=WEEKLY;BYDAY={wd}")
        elif rep in ("daily", "每天"):
            lines.append("RRULE:FREQ=DAILY")
        # 提前 30 分钟 + 当天早上 8 点各响一次：一个防迟到，一个防睡过头
        lines += [
            "BEGIN:VALARM",
            "TRIGGER:-PT30M",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_esc(e.get('title') or '日程')}",
            "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"
