"""从课程表图片里认出课程：图片 → 大模型视觉解析 → 结构化课表。

链路：
  1. 前端把图片读成 data URL 发上来（不落盘：课表可能带姓名学号）；
  2. 发给配置里的多模态模型，让它吐严格 JSON（agnes-3.0-flash 实测能看图）；
  3. plan_rows 把「第 5 周 周三 3-4 节」翻译成具体某天某时的事件，逐周铺开。

为什么逐周落成独立事件、而不是 repeat=weekly 一条：
  课表常有单双周、短学期（3-10 周才上），weekly 只会"每周都上、往前铺 18 周"，
  没法表达只上某几周。逐条落成手动事件还支持单条删除。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 图上没写周次时按一学期 16 周算。宁可多铺几周让用户删，也不要漏掉课。
DEFAULT_WEEKS = 16
# data URL 解码后的图片体积上限。超过 10MB 时 base64 进 JSON 会顶到
# 服务端 16MB 的请求上限，索性在识别前就拦下，让用户改用截图。
MAX_IMAGE = 10 * 1024 * 1024

PROMPT = """这是一张课程表（教务系统截图、拍照的纸质课表、群里转发的课表图片都可能）。
请把里面每门课提取成 JSON。只输出 JSON，不要任何解释或markdown。

格式：
{"courses":[{"title":"课程名","day":1,"weeks":[1,2,3],"start":"08:00","end":"09:40","place":"教一301","periods":[1,2]}]}

规则：
- day：1=周一，2=周二，…，7=周日
- weeks：这门课在第几周上，把范围展开成具体数字（"1-16周"→[1,2,…,16]）。单周=只奇数，双周=只偶数。图上看不出周次就给 1 到 16。
- start/end：图上写了钟点（如 08:00-09:40）就填；只写了节次（如"3-4节"）就填 periods、start/end 留空字符串。
- place：教室/地点，没有就给空字符串。
- 一门课一周上两次（如周一 3-4 节和周三 1-2 节）要拆成两个条目。
- 表头、标题、图例、备注文字不要当成课。识别不出的单元格直接忽略。"""


# ---------------------------------------------------------------- 回复解析

def _json_reply(text: str) -> dict | None:
    """从模型回复里抠出 JSON。容忍 ```json 围栏和前后闲话。"""
    t = (text or "").strip()
    if not t:
        return None
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except (ValueError, TypeError):
        pass
    i, j = t.find("{"), t.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(t[i:j + 1])
        except (ValueError, TypeError):
            return None
    return None


def _as_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (ValueError, TypeError):
        return default


def _hhmm(v: Any) -> str:
    """"8:5"/"08:00"/"8点" 都归一成 "HH:MM"，认不出就空串。"""
    s = str(v or "").strip()
    m = re.match(r"^(\d{1,2})\s*[:：点时]\s*(\d{1,2})?$", s)
    if not m:
        return ""
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return f"{h:02d}:{mi:02d}"
    return ""


def _expand_nums(v: Any, lo: int, hi: int) -> list[int]:
    """int / [1,2,3] / "1-16" / "1-8,10-16" → 去重升序的具体数字。"""
    out: list[int] = []

    def add(n: int) -> None:
        if lo <= n <= hi and n not in out:
            out.append(n)

    if isinstance(v, list):
        for x in v:
            if isinstance(x, bool):
                continue
            add(_as_int(x, -1))
    elif isinstance(v, int) and not isinstance(v, bool):
        add(v)
    elif isinstance(v, str):
        found = False
        for a, b in re.findall(r"(\d+)\s*[-–~—至]\s*(\d+)", v):
            lo2, hi2 = sorted((int(a), int(b)))
            for n in range(lo2, hi2 + 1):
                add(n)
            found = True
        if not found:
            for n in re.findall(r"\d+", v):
                add(int(n))
    return sorted(out)


def norm_course(raw: dict) -> dict | None:
    """模型吐的一条课 → 固定形状。认不出关键字段就返回 None。"""
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    day = _as_int(raw.get("day"), 0)
    if not title or not 1 <= day <= 7:
        return None
    periods = _expand_nums(raw.get("periods"), 1, 20)
    weeks = _expand_nums(raw.get("weeks"), 1, 30)
    return {
        "title": title[:60],
        "day": day,
        "weeks": weeks,                      # 空 = 按 1..16 周铺
        "start": _hhmm(raw.get("start")),
        "end": _hhmm(raw.get("end")),
        "periods": periods,
        "place": str(raw.get("place") or "").strip()[:40],
    }


def norm_courses(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        return []
    return [c for c in (norm_course(r) for r in raw if isinstance(r, dict)) if c]


# ---------------------------------------------------------------- 图片识别

def extract(conf: dict, data_url: str) -> tuple[list[dict], str]:
    """图片 data URL → 课程列表。返回 (courses, 错误)，错误为空串即成功。"""
    from . import agent as agent_mod     # 局部导入：agent 不依赖本模块

    if not agent_mod.is_ready(conf):
        return [], "还没配置 AI 模型。在「助手」里填好 API Key 再识别。"
    s = str(data_url or "")
    if not s.startswith("data:image/"):
        return [], "只认图片（png / jpg / webp）。"
    if len(s) * 3 // 4 > MAX_IMAGE:
        return [], "图片太大（超过 10MB）。改用截图或压缩后再试。"
    messages = [
        {"role": "system", "content": "你是课程表识别器，只输出 JSON。"},
        {"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": s}},
        ]},
    ]
    data, err = agent_mod._request(
        conf, {"messages": messages, "temperature": 0}, timeout=120)
    if err:
        return [], err
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return [], f"返回格式看不懂：{str(data)[:200]}"
    obj = _json_reply(text or "")
    if obj is None:
        return [], "模型没按格式回答。换张更清楚的课表图片再试。"
    courses = norm_courses(obj.get("courses"))
    if not courses:
        return [], "没认出有效的课程条目。图片再拍正一点、字再大一点试试。"
    return courses, ""


# ---------------------------------------------------------------- 落到日程

def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def plan_rows(courses: list[dict], term_start: int,
              periods: list[list] | None) -> tuple[list[dict], list[str]]:
    """课程列表 → 逐周落到具体日期的事件行。返回 (rows, 警告)。

    term_start 是「第 1 周的周一 00:00」的时间戳；第 w 周周 k 就是
    term_start + (w-1)*7 天 + (k-1) 天。作息表（节次→时刻）来自 config，
    学校不同可覆盖，所以不写死。
    """
    pmap: dict[int, tuple[int, int]] = {}
    for p in periods or []:
        try:
            pmap[int(p[0])] = (_minutes(str(p[1])), _minutes(str(p[2])))
        except (ValueError, TypeError, IndexError):
            continue
    rows: list[dict] = []
    warns: list[str] = []
    for c in courses:
        s = _minutes(c["start"]) if c.get("start") else None
        e = _minutes(c["end"]) if c.get("end") else None
        if s is None and c.get("periods"):
            hit = [n for n in c["periods"] if n in pmap]
            if hit:
                s = pmap[min(hit)][0]
                if e is None:
                    e = pmap[max(hit)][1]
        if s is None:
            warns.append(f"「{c['title']}」没认出时间，跳过")
            continue
        if e is None or e <= s:
            e = s + 45            # 只认出开始时刻，按一节 45 分钟算
        weeks = c.get("weeks") or list(range(1, DEFAULT_WEEKS + 1))
        for w in weeks:
            base = int(term_start) + (w - 1) * 7 * 86400 + (c["day"] - 1) * 86400
            rows.append({
                "kind": "class",
                "title": c["title"],
                "start_at": base + s * 60,
                "end_at": base + e * 60,
                "place": c.get("place") or "",
            })
    return rows, warns
