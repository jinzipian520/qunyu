"""从群消息里抽"日程"：截止日期、上课时间、考试、会议、活动。

和待办的分工：
  - 待办回答"我要做什么"，只有一件事、有动作；
  - 日程回答"什么时候有什么事"，重点是**时间**，哪怕不是我的活。

所以一条"周三 1-2 节 大学英语 教一301"不是待办（没有动作），
但必须进日程——否则用户还是得回去翻群。

两条硬规则：
  1. 必须能定位到具体某一天，定位不到就丢弃。宁可漏，不可编。
  2. 具体时刻优先于类型词。有"14:00-16:00"就按时段放，
     只有"周三开会"没时刻才当全天。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .todo import find_day, meridiem as _meridiem

KIND_LABELS = {
    "deadline": "截止",
    "class": "上课",
    "exam": "考试",
    "meeting": "会议",
    "activity": "活动",
    "other": "日程",
}

# 节次 → 起止时刻。取的是多数高校的作息（45 分钟一节、两节连排）。
# 各校有差异，放在 config 的 schedule.periods 里可覆盖，不写死在代码里。
DEFAULT_PERIODS: dict[int, tuple[str, str]] = {
    1: ("08:00", "08:45"), 2: ("08:55", "09:40"),
    3: ("10:00", "10:45"), 4: ("10:55", "11:40"),
    5: ("14:00", "14:45"), 6: ("14:55", "15:40"),
    7: ("16:00", "16:45"), 8: ("16:55", "17:40"),
    9: ("19:00", "19:45"), 10: ("19:55", "20:40"),
    11: ("20:50", "21:35"), 12: ("21:45", "22:30"),
}

# 类型判定。顺序即优先级：一条消息同时像"考试"和"上课"时按考试算。
_KIND_WORDS: list[tuple[str, tuple[str, ...]]] = [
    ("deadline", ("截止", "deadline", "ddl", "前提交", "前完成", "前上传", "报名截止",
                  "截止日期", "截止时间", "最后一天")),
    ("exam", ("考试", "测验", "期末考", "期中考", "补考", "考场", "机考", "笔试", "面试",
              "答辩", "四六级", "普通话测试")),
    ("class", ("上课", "课程", "课表", "教室", "教学楼", "任课", "调课", "补课", "学分",
               "节次", "上午课", "下午课")),
    ("meeting", ("会议", "例会", "开会", "班会", "组会", "座谈", "茶话会", "工作会")),
    ("activity", ("讲座", "宣讲", "活动", "比赛", "培训", "沙龙", "分享会", "招新",
                  "晚会", "演出", "展览", "报名", "开幕式", "运动会", "志愿")),
]

_PERIOD_WORDS = re.compile(r"第?\s*(\d{1,2})\s*(?:[-~—–、,，]\s*(\d{1,2}))?\s*节")
_REPEAT = re.compile(r"每\s*(?:周|星期|礼拜)")
_WEEKDAY_WORD = re.compile(r"(?:每)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天])")

# 时间区间："14:00-16:00" / "下午2点到4点" / "19:30~21:00"
_RANGE_COLON = re.compile(
    r"(\d{1,2})\s*[:：]\s*(\d{2})\s*[-~—–至到]\s*(\d{1,2})\s*[:：]\s*(\d{2})")
_RANGE_CLOCK = re.compile(
    r"(\d{1,2})\s*[点时](?:\s*(\d{1,2})\s*分?)?\s*[-~—–至到]\s*(\d{1,2})\s*[点时](?:\s*(\d{1,2})\s*分?)?")
_CLOCK = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})|(\d{1,2})\s*[点时](?:\s*(\d{1,2})\s*分?)?")


_PLACE_A = re.compile(r"(?:地点|地址|教室|会场)\s*[:：]?\s*([^\s，,。；;、]{2,24})")
_PLACE_B = re.compile(
    r"(?:在|到|于)\s*([\u4e00-\u9fa5A-Za-z0-9]{1,12}(?:楼|室|馆|厅|堂|中心|校区|操场|会议室)"
    r"[A-Za-z0-9\-]{0,8})")
# "教三201""一教101"：简称里没有"楼/室"字样，但确实是教室
_PLACE_C = re.compile(r"([一二三四五六七八九十]?教\s*[一二三四五六七八九十\d]{1,3}\s*\d{3})")

_STRIP = [
    re.compile(r"\d{4}\s*年"),
    re.compile(r"今天|今日|明天|明日|后天|后日|今晚|明晚"),
    re.compile(r"每\s*(?:周|星期|礼拜)\s*[一二三四五六日天]"),
    re.compile(r"(?:这|本|下)?\s*(?:周|星期|礼拜)\s*[一二三四五六日天]"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]\s*(?:前|之前|以前)?"),
    re.compile(r"\d{1,2}\s*[:：]\s*\d{2}\s*[-~—–至到]\s*\d{1,2}\s*[:：]\s*\d{2}"),
    re.compile(r"\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分?)?\s*[-~—–至到]\s*\d{1,2}\s*[点时]"
               r"(?:\s*\d{1,2}\s*分?)?"),
    re.compile(r"第?\s*\d{1,2}\s*(?:[-~—–、,，]\s*\d{1,2})?\s*节"),
    # 单点时间要放在区间之后：先删"9:00-11:00"，才不会只剩后半截
    re.compile(r"\d{1,2}\s*[:：]\s*\d{2}\s*(?:前|之前|以前)?"),
    re.compile(r"\d{1,2}\s*[点时]\s*(?:整|半)?(?:\s*\d{1,2}\s*分?)?\s*(?:前|之前|以前)?"),
    re.compile(r"(?:上午|下午|晚上|早上|中午|傍晚|晚)"),
    re.compile(r"(?:时间|地点|日期|教室)\s*[:：]"),
    re.compile(r"[（(]\s*(?:\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{1,2}\s*[日号]"
               r"|(?:周|星期|礼拜)\s*[一二三四五六日天])\s*[)）]"),
    re.compile(r"[（(]\s*[周星期礼拜一二三四五六日天]*\s*[)）]"),
    re.compile(r"@所有人|@全体成员"),
]
_SPACES = re.compile(r"[ \t\u3000]+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")

# 截止类必须真的在说"要交/要报"，只写个"ddl"的吐槽（"ddl 的视频没剪完"）
# 不是日程——它没有可执行的时点，只是焦虑。
_DEADLINE_HINT = ("截止", "提交", "报名", "上传", "填写", "报送", "缴纳", "缴费",
                  "上交", "发到", "发至", "发送至", "交到")


# 否则"垃圾清运时间改成…""问卷星"这类边角料会把日程塞满。
_EVENT_VERBS = (
    "举行", "举办", "召开", "开展", "开始", "结束", "截止", "上课", "开课", "开讲",
    "培训", "值班", "体检", "接种", "集合", "出发", "开会", "报到", "领取", "发放",
    "演练", "彩排", "决赛", "初赛", "开放", "关闭", "停水", "停电", "检修",
)


@dataclass
class EventCandidate:
    kind: str
    title: str
    start_at: int
    end_at: int | None = None
    all_day: int = 0
    place: str = ""
    repeat: str = ""            # "" 或 "weekly"
    weekday: int | None = None
    evidence: list[str] = field(default_factory=list)

    def dedupe(self) -> str:
        norm = re.sub(r"[\s\W_]+", "", self.title)[:40]
        return hashlib.sha1(
            f"{self.kind}|{self.start_at // 60}|{norm}".encode("utf-8")).hexdigest()


def _base_dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts) if ts and ts > 946684800 else datetime.now()


def _kind_of(text: str) -> str:
    # 有"3-4 节"这种节次，一定是课，不管有没有写"上课"两个字
    if _PERIOD_WORDS.search(text):
        return "class"
    for kind, words in _KIND_WORDS:
        if any(w in text for w in words):
            return kind
    return "other"


def _period_range(text: str, periods: dict[int, tuple[str, str]]
                  ) -> tuple[datetime, datetime] | None:
    """把"3-4 节"换成具体时刻。只取第一个匹配。"""
    m = _PERIOD_WORDS.search(text)
    if not m:
        return None
    first = int(m.group(1))
    last = int(m.group(2) or m.group(1))
    if first > last:
        first, last = last, first
    start = periods.get(first)
    end = periods.get(last)
    if not start or not end:
        return None
    s = datetime.strptime(start[0], "%H:%M")
    e = datetime.strptime(end[1], "%H:%M")
    return s, e


def _clock_range(text: str) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """返回 ((时,分), (时,分))，只有起始时刻时结束按 +90 分钟。"""
    m = _RANGE_COLON.search(text)
    if m:
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        h1 += _meridiem(text, m.start())
        h2 += _meridiem(text, m.start(3))
        if 0 <= h1 <= 23 and 0 <= h2 <= 23 and m1 < 60 and m2 < 60:
            return (h1, m1), (h2, m2)
        return None
    m = _RANGE_CLOCK.search(text)
    if m:
        h1 = int(m.group(1)); m1 = int(m.group(2) or 0)
        h2 = int(m.group(3)); m2 = int(m.group(4) or 0)
        h1 += _meridiem(text, m.start())
        h2 += _meridiem(text, m.start(3))
        if 0 <= h1 <= 23 and 0 <= h2 <= 23 and m1 < 60 and m2 < 60:
            return (h1, m1), (h2, m2)
        return None
    m = _CLOCK.search(text)
    if m:
        if m.group(1) is not None:
            h, mi = int(m.group(1)), int(m.group(2))
        else:
            h, mi = int(m.group(3)), int(m.group(4) or 0)
        h += _meridiem(text, m.start())
        if 0 <= h <= 23 and mi < 60:
            end = datetime(2000, 1, 1, h, mi) + timedelta(minutes=90)
            return (h, mi), (end.hour, end.minute)
    return None


def _place(text: str) -> str:
    m = _PLACE_A.search(text) or _PLACE_B.search(text) or _PLACE_C.search(text)
    if not m:
        return ""
    return m.group(1).strip(" 　，,。；;、")[:24]


def _title(text: str, fallback: str, place: str = "") -> str:
    s = text
    for r in _STRIP:
        s = r.sub(" ", s)
    if place:
        # 地点单独显示在日程条目上，标题里再留一遍就是重复
        s = s.replace(place, " ")
    s = _EMOJI.sub("", s)
    s = _SPACES.sub(" ", s)
    # "在 前提交" "在 举办"：地点被摘掉后残留的介词
    s = re.sub(r"在\s*(?=前|之前)", "", s)
    s = re.sub(r"(?:^|\s)[在到于](?=\s|$)", " ", s)
    s = re.sub(r"[在到于]\s*$", "", s)
    s = re.sub(r"^前\s*[，,、]?\s*", "", s)
    s = re.sub(r"(?<=[\u4e00-\u9fa5])\s*前(?=\s|[，,、]|$)", "", s)
    s = re.sub(r"\s+([，,。；;、])", r"\1", s)
    s = s.strip(" 　，,。；;:：-—、·（()）")
    # 时间词被摘掉后常在句子中间留下窟窿（"学院定于 开展…"）。
    # 取最长的连续片段，比留着空格或回退整段通知都更像一句话。
    parts = [p.strip(" 　，,。；;:：-—、·") for p in s.split(" ") if len(p.strip()) >= 2]
    if parts:
        s = max(parts, key=len)
    s = s.lstrip("通知公告：: ")
    if len(s) < 3:
        # 这一句只剩时间（"时间：12月9日9:00"），标题借用消息第一行——
        # 通知类消息的第一行通常就是标题，比整段正文可读得多
        s = _SPACES.sub(" ", _EMOJI.sub("", fallback)).strip()[:60]
    return s[:60]


_META_LINE = re.compile(r"^(?:时间|地点|日期|教室|会场|地址|形式)\s*[:：]")


def _split(text: str) -> list[str]:
    """切句。多行通知里"时间：""地点："常单独成行，必须并回上一行。

    否则"时间：12月9日9:00"这一行单独看只是一句没有主语的时间，
    既判不出类型也判不出地点，整条通知就白丢了。
    """
    lines = [ln.strip() for ln in re.split(r"[\n\r]+", text) if ln.strip()]
    merged: list[str] = []
    for ln in lines:
        if _META_LINE.match(ln):
            # 往上找最近一行"有事件语义"的（通常是标题），拼上去。
            # 不能简单拼给上一行——上一行往往只是"大家好!"这种寒暄，
            # 拼过去之后还会被感叹号切开，等于白拼。
            for i in range(len(merged) - 1, -1, -1):
                if _kind_of(merged[i]) != "other":
                    merged[i] = merged[i] + " " + ln
                    break
            else:
                if merged:
                    merged[-1] = merged[-1] + " " + ln
                else:
                    merged.append(ln)
        else:
            merged.append(ln)
    out: list[str] = []
    for ln in merged:
        out.extend(p.strip() for p in re.split(r"(?<=[；;])|(?<=[。！!])", ln) if p.strip())
    return out


def extract_events(text: str, kind: str = "text", sent_at: int = 0,
                   sender_name: str = "",
                   periods: dict[int, tuple[str, str]] | None = None
                   ) -> list[EventCandidate]:
    """返回这条消息里的日程条目。抽不出来就是空列表。"""
    body = (text or "").strip()
    if not body or kind in ("system", "recall", "emoji"):
        return []
    if len(body) < 6:
        return []
    if body.startswith("群聊的聊天记录") or body.startswith("[聊天记录]"):
        return []

    periods = periods or DEFAULT_PERIODS
    first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), body)[:60]
    out: list[EventCandidate] = []
    seen: set[str] = set()

    for sentence in _split(body):
        if len(sentence) < 5:
            continue
        day = find_day(sentence, sent_at)
        if day is None:
            continue
        ekind = _kind_of(sentence)
        place = _place(sentence)

        span = _period_range(sentence, periods)
        if span is None:
            clocks = _clock_range(sentence)
            if clocks:
                (h1, m1), (h2, m2) = clocks
                span = (datetime(2000, 1, 1, h1, m1), datetime(2000, 1, 1, h2, m2))
        has_time = span is not None

        # 没有具体时刻时，只有"截止/考试"这类日子本身就是重点的才收；
        # "明天见""周三好"这种纯口语不该占满日程。
        if not has_time and ekind not in ("deadline", "exam"):
            continue
        if ekind == "other" and not any(v in sentence for v in _EVENT_VERBS) and not place:
            continue
        if ekind == "deadline" and not any(w in sentence for w in _DEADLINE_HINT):
            continue

        d = day.date()
        if span:
            start = datetime.combine(d, span[0].time())
            end = datetime.combine(d, span[1].time())
            if end <= start:
                end = start + timedelta(minutes=90)
        else:
            # 全天事件挂在 00:00，前端按"全天"显示
            start = datetime.combine(d, datetime.min.time())
            end = None

        title = _title(sentence, first_line, place)
        if len(title) < 3:
            continue
        cand = EventCandidate(
            kind=ekind, title=title, start_at=int(start.timestamp()),
            end_at=int(end.timestamp()) if end else None,
            all_day=0 if span else 1, place=place,
            repeat="weekly" if _REPEAT.search(sentence) else "",
            weekday=d.weekday() if _REPEAT.search(sentence) else None,
            evidence=[w for _k, ws in _KIND_WORDS for w in ws if w in sentence][:4],
        )
        key = cand.dedupe()
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
        if len(out) >= 20:      # 一张课表最多十几门，再多基本是转发的大段文本
            break

    return out


# ────────────────────────────────────────────────────────── 手工添加
def parse_when(date_s: str, time_s: str = "") -> int:
    """'2026-12-09' + '14:30' → 本地时区时间戳。

    不用 datetime.fromisoformat 拼：用户只填日期、不填时刻是常态
    （"那天有个活动，几点还不知道"），那种情况落到当天 00:00 当天，
    再让界面按"全天"显示，而不是报错拒收。
    """
    date_s = (date_s or "").strip()
    time_s = (time_s or "").strip()
    if not date_s:
        raise ValueError("缺少日期")
    raw = f"{date_s} {time_s}".strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(raw, fmt).timestamp())
        except ValueError:
            continue
    raise ValueError(f"看不懂的日期：{raw}")


def span_of(start_at: int, end_s: str, all_day: int = 0) -> int | None:
    """把「结束时间 HH:MM」换算成当天的绝对时刻。

    结束早于开始，说明跨到次日（22:00–01:00 的通宵活动），
    往前推一天；推完还不合理就当没填。
    """
    end_s = (end_s or "").strip()
    if all_day or not end_s:
        return None
    try:
        hh, mm = (int(x) for x in end_s.split(":")[:2])
    except (ValueError, TypeError):
        return None
    base = datetime.fromtimestamp(int(start_at))
    end = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if end <= base:
        end = end + timedelta(days=1)
    return int(end.timestamp())
