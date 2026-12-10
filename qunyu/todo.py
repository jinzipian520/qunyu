"""从群消息里抽待办。

群里的"待办"有三种写法，都要认：
  1. 显式标记：`#todo`、`【待办】`、`待办：`、`TODO`；
  2. 祈使句：`请…`、`麻烦…`、`务必…`、`记得…`、`X 负责…`；
  3. 带截止时间的陈述：`报名截止 12 月 10 日`、`周五前交`。

只抽"有动作 + 有对象"的句子。一句"好的""收到"不是待办，
"请大家注意"也不是——没有具体动作的提醒，抽出来只会让清单变成垃圾场。
宁可漏，不可滥：清单一旦掺水，用户就不看了。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

# 显式标记：命中就直接收，不看别的
_MARKERS = [
    re.compile(r"#\s*待办", re.I),
    re.compile(r"【\s*待办\s*】"),
    re.compile(r"待办\s*[:：]"),
    re.compile(r"\bTODO\b", re.I),
    re.compile(r"^\s*\[\s*\]\s*", re.M),
]

# 祈使信号：分强弱。"请"单用太泛（"请问"也含请），所以"请问/请知悉"要排除
_STRONG_IMPERATIVE = [
    "请提交", "请填写", "请回复", "请完成", "请上报", "请统计", "请汇总",
    "请于", "请在", "请尽快", "麻烦大家", "麻烦你", "务必", "记得", "别忘",
    "截止时间", "截止日期", "前提交", "前完成", "尽快完成", "落实一下",
    "负责", "需要你", "需要大家", "帮忙", "安排一下",
]
_WEAK_IMPERATIVE = [
    "请", "提交", "填写", "上报", "汇总", "统计", "核对", "确认", "跟进",
    "报名", "完成", "整理", "准备", "参加", "回复", "交", "发给", "上传",
    "填", "签到", "打卡", "领取", "缴费", "打印", "带到", "带上",
]
# 这些不是待办，是寒暄或纯信息
_NEGATIVE = [
    "请问", "请知悉", "收到请回复" , "谢谢", "辛苦了", "哈哈哈", "早上好",
    "晚安", "在吗", "有人吗",
]

# 邮箱里的 @ 不是"@某人"：前面连着字母数字（wctqxq@163.com）就不算
_AT = re.compile(r"(?<![A-Za-z0-9._%+-])@([^\s@，,。:：、]{1,20})")
# 域名不是人名
_DOMAIN = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_OWNER = re.compile(r"(?:由|让|交给|请)\s*([\u4e00-\u9fa5A-Za-z0-9_]{2,8})\s*(?:负责|来|去|处理|跟进)")
# "请添加相关负责人""请自行妥善处理"里的"添加相关""自行妥善"不是人
_OWNER_BAD = ("添加", "自行", "尽快", "及时", "提前", "务必", "大家", "全体", "所有", "各班", "各位")
_NUM_PREFIX = re.compile(r"^\s*(?:[#\-*·•]|\d{1,2}[.、)）]|[（(]\d{1,2}[)）])\s*")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")
_SPACES = re.compile(r"[ \t\u3000]+")

# 时间表达
_TODAY = ("今天", "今日", "今晚", "今早")
_TOMORROW = ("明天", "明日", "明早", "明晚")
_DAY_AFTER = ("后天", "后日")
_URGENT = ("紧急", "马上", "立刻", "立即", "尽快", "速", "急")
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_PM = ("下午", "晚上", "傍晚", "晚", "夜间", "夜")
_AM = ("上午", "早上", "早晨", "凌晨")


def meridiem(text: str, pos: int) -> int:
    """时间点前面最近的"下午/晚上"决定要不要 +12。

    不做这一步，"明晚 9 点开会"会被记成上午 9 点——日程上直接错 12 小时，
    比没有时间更糟。
    """
    head = text[max(0, pos - 8):pos]
    if any(w in head for w in _PM):
        return 12
    return 0


@dataclass
class TodoCandidate:
    text: str
    owner: str = ""
    due_at: int | None = None
    priority: str = "normal"       # high / normal / low
    score: int = 0
    evidence: list[str] = field(default_factory=list)

    def dedupe(self) -> str:
        norm = re.sub(r"[\s\W_]+", "", self.text)[:60]
        return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def _base_dt(ts: int) -> datetime:
    # 时间戳异常时按"现在"算，别让待办因为一条脏数据全废
    return datetime.fromtimestamp(ts) if ts and ts > 946684800 else datetime.now()


def find_day(text: str, base_ts: int) -> datetime | None:
    """定位一句话说的是"哪一天"，返回当天 23:59。找不到返回 None。

    单独抽出来是因为日程也要用：待办要的是"截止时刻"，日程要的是
    "这一天 + 具体时段"，两者的日期判断必须完全一致，否则同一条消息
    在待办里是周三、在日程里是周四，用户会立刻发现并失去信任。
    """
    base = _base_dt(base_ts)
    day: datetime | None = None

    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", text)
    if m:
        month, dd = int(m.group(1)), int(m.group(2))
        year = base.year
        try:
            cand = base.replace(year=year, month=month, day=dd, hour=23, minute=59, second=0)
        except ValueError:
            return None
        if cand < base - timedelta(days=180):        # 明显是明年的日期
            try:
                cand = cand.replace(year=year + 1)
            except ValueError:
                return None
        day = cand
    elif any(k in text for k in _DAY_AFTER):
        day = (base + timedelta(days=2)).replace(hour=23, minute=59, second=0)
    elif any(k in text for k in _TOMORROW):
        day = (base + timedelta(days=1)).replace(hour=23, minute=59, second=0)
    elif any(k in text for k in _TODAY):
        day = base.replace(hour=23, minute=59, second=0)
    else:
        m = re.search(r"(下)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天])", text)
        if m:
            target = _WEEKDAY[m.group(2)]
            delta = (target - base.weekday()) % 7
            if m.group(1):                            # "下周三" = 下周那一轮
                delta += 7 if delta == 0 else 7
            elif delta == 0:
                delta = 7                             # "周三"说的是下一个周三，不是今天
            day = (base + timedelta(days=delta)).replace(hour=23, minute=59, second=0)
        elif "月底" in text:
            nxt = (base.replace(day=28) + timedelta(days=4)).replace(day=1)
            day = (nxt - timedelta(days=1)).replace(hour=23, minute=59, second=0)

    return day


def parse_due(text: str, base_ts: int) -> int | None:
    """从一句话里解析截止时间，返回时间戳（精确到分钟时按分钟）。

    只做"群聊够用"的粒度：今天/明天/后天/周X/下周X/M月D日/HH:MM。
    解析不出来就返回 None——猜错日期比没有日期更糟。
    """
    day = find_day(text, base_ts)
    if day is None:
        return None
    m = (re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})", text)
         or re.search(r"(\d{1,2})\s*[点时](?:\s*(\d{1,2})\s*分?)?", text))
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        hh += meridiem(text, m.start())
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            day = day.replace(hour=hh, minute=mm)
    return int(day.timestamp())


def _clean(sentence: str) -> str:
    s = sentence
    for r in _MARKERS:
        s = r.sub("", s)
    s = _NUM_PREFIX.sub("", s)
    s = _EMOJI.sub("", s)
    s = _SPACES.sub(" ", s).strip(" \t，,。;；:：")
    return s[:160]


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"[。！？!?\n]+|(?<=[；;])", text)
    return [p for p in (x.strip() for x in parts) if p]


def extract_todos(text: str, kind: str = "text", sent_at: int = 0,
                  sender_name: str = "") -> list[TodoCandidate]:
    """返回这条消息里能当待办的句子（通常 0 或 1 条，列表消息可能多条）。"""
    body = (text or "").strip()
    if not body or kind in ("system", "recall", "emoji"):
        return []
    if len(body) < 6:
        return []
    # 合并转发的聊天记录是一整段历史，不是一件事；抽出来只会占满清单
    if body.startswith("群聊的聊天记录") or body.startswith("[聊天记录]"):
        return []

    has_marker = any(r.search(body) for r in _MARKERS)
    at_names = []
    for m in _AT.finditer(body):
        name = m.group(1).rstrip("。，,.;；、")
        if name and not _DOMAIN.match(name):
            at_names.append(name)
    owner_m = _OWNER.search(body)
    # "请添加相关负责人"这种是泛指的动词短语，不是人；@ 提到的名字直接采信
    if owner_m and not owner_m.group(1).startswith(_OWNER_BAD):
        owner = owner_m.group(1)
    elif len(at_names) == 1:
        owner = at_names[0]
    else:
        owner = ""
    if owner and _DOMAIN.match(owner):
        owner = ""

    out: list[TodoCandidate] = []
    for sentence in _split_sentences(body):
        clean = _clean(sentence)
        if len(clean) < 6:
            continue
        if len(clean) <= 12 and any(n in clean for n in _NEGATIVE):
            continue

        score = 0
        evidence: list[str] = []
        if has_marker:
            score += 5
            evidence.append("显式标记")

        strong = [w for w in _STRONG_IMPERATIVE if w in clean]
        weak = [w for w in _WEAK_IMPERATIVE if w in clean and w not in strong]
        if strong:
            score += 3 + min(len(strong) - 1, 2)
            evidence.extend(strong)
        if weak:
            score += min(len(weak), 2)
            evidence.extend(weak)

        due = parse_due(clean, sent_at)
        if due:
            score += 2
            evidence.append("截止时间")
        if at_names:
            score += 1
            evidence.append("@指派")
        # 纯问句不是待办（"谁能帮我""可以晚点到吗"是商量，不是派活）。
        # 带强祈使的疑问句仍保留："请确认一下周五前能否提交"确实是任务。
        if not strong and (re.search(r"[?？]\s*$", clean) or clean.endswith("吗")):
            continue

        # 有序号的列表条目通常是"多件事"，本身带一点任务属性
        if _NUM_PREFIX.match(sentence):
            score += 1
            evidence.append("列表项")

        if score < 4:
            continue

        priority = "normal"
        if due and due - (sent_at or int(datetime.now().timestamp())) <= 2 * 86400:
            priority = "high"
        if any(u in clean for u in _URGENT):
            priority = "high"
        if not due and priority == "normal" and not strong:
            priority = "low"

        out.append(TodoCandidate(
            text=clean, owner=owner, due_at=due,
            priority=priority, score=score, evidence=evidence,
        ))
    return out
