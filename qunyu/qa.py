"""问题理解与答案校验：让"问答"从"检索到几条 + 让模型自由发挥"变成"有据可查的作答"。

这个模块只做判断，不碰数据库、不调模型，所以每一条规则都能单独测。

四件事：

1. **读懂问题**（`analyze`）—— 意图、实体、时间范围、是不是接着上一句问的。
   检索之前先弄清"问的是哪一类信息、有没有指定是谁/哪个群/哪段时间"，
   后面才知道该给哪条消息加分、以及答案该长什么样。

2. **检查证据**（`coverage_of` / `conflicts_of`）—— 问到的实体在证据里出现了没有；
   原文之间有没有互相打架（两条通知给了两个不同的日期）。

3. **校验答案**（`validate`）—— 结论里的日期、时间必须能在原文里找到。
   找不到就是编的：这是"模型很自信地答错"最常见的形态，也是唯一能自动查出来的。
   查出来之后不再原样展示，退回原文关键句，并说清哪句没依据。

4. **给出把握**（`confidence_of`）—— 一个 0~1 的分数加一句人话原因。
   分数低不代表答案错，但足够让界面提示"先核对原文"，而不是让人误以为很确定。

**为什么不用向量、不用第二个模型。** 这里要的是"能不能自动判定"，不是"更像人"。
日期对不对、人名出现没出现、两条通知的日期是否冲突，都是可判定的；
再叠一个模型去判断模型，只会把不确定性藏起来，还多一次可能失败的网络调用。
"""

from __future__ import annotations

import datetime as _dt
import re
import time
import unicodedata
from typing import Any

# ── 基础工具 ────────────────────────────────────────────────
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _norm(s: str) -> str:
    """去空白 + NFKC：比对"12 月 9 日"和"12月9日"时必须先归一。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


def _day0(d: _dt.datetime) -> _dt.datetime:
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def _span(a: _dt.datetime, b: _dt.datetime, label: str) -> dict[str, Any]:
    """[a 当天 00:00, b 次日 00:00) —— 两端都是闭区间的自然日。"""
    s = _day0(a)
    e = _day0(b) + _dt.timedelta(days=1)
    return {"since": int(s.timestamp()), "until": int(e.timestamp()), "label": label}


# ── 1. 时间范围 ─────────────────────────────────────────────
_ABS_MD = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
# "最近三天""近两周""最近 3 个月"——中文数字也得认，不然"最近三天"整条规则失效
_RECENT = re.compile(r"(?:最近|近)\s*([0-9一二三四五六七八九十两]+)\s*(天|日|周|个?月)")
_CN_DIGIT = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_num(s: str) -> int | None:
    """把"三""十五""20"这类写法转成整数。只处理到 99，够用了。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_DIGIT:
        return _CN_DIGIT[s]
    if "十" in s:
        head, _, tail = s.partition("十")
        a = _CN_DIGIT.get(head, 1) if head else 1
        b = _CN_DIGIT.get(tail, 0) if tail else 0
        return a * 10 + b
    return None

_WEEK_X = re.compile(r"(本|这|上|下)?(?:周|星期|礼拜)([一二三四五六日天])")
_WEEK = re.compile(r"(本|这|上|下)(?:周|星期|礼拜)")
_MONTH = re.compile(r"(本|这|上|下)个?月")
_YEAR = re.compile(r"(今年|去年|前年)")
_DAY = re.compile(r"(今天|今日|昨天|昨日|昨晚|前天|大前天|明天|后天|今晚|明晚"
                  r"|今早|今儿|昨早|明早|今晨|昨儿)")
# "12月1日到12月9日""12月1日至9日"——跨天的区间比单日更常见（一周的活动）
_RANGE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:到|至|~|-|—)\s*"
                    r"(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]")
# "这两天""这几天"——不定量，但明显指向最近
_THESE = re.compile(r"这\s*(两|几|一二)\s*天")


def time_window(q: str, now_ts: int | None = None) -> dict[str, Any] | None:
    """把"上周""昨天""最近三天""12月9日"翻成一个时间区间。

    只回答"用户问的是哪一段"，不决定怎么用——要不要裁剪、加多少分，
    由 scope_of() 定档、由 kb.search 决定（见那边的说明）。
    """
    now = _dt.datetime.fromtimestamp(int(now_ts or time.time()))
    s = _norm(q)

    m = _RANGE.search(s)
    if m:
        mo1, da1 = int(m.group(1)), int(m.group(2))
        mo2 = int(m.group(3) or mo1)
        da2 = int(m.group(4))
        try:
            a = now.replace(month=mo1, day=da1)
            b = now.replace(month=mo2, day=da2)
        except ValueError:
            a = b = None
        if a and b:
            if b < a:                       # 跨年（12月28日到1月3日）
                b = b.replace(year=b.year + 1)
            elif a > now + _dt.timedelta(days=1):
                a = a.replace(year=a.year - 1)
                b = b.replace(year=b.year - 1)
            return _span(a, b, f"{mo1}月{da1}日–{mo2}月{da2}日")

    m = _ABS_MD.search(s)
    if m:
        mo, da = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12 and 1 <= da <= 31):
            return None
        try:
            d = now.replace(month=mo, day=da)
        except ValueError:
            return None
        # 说"12月9日"时如果那天还没到，通常指去年的（群里问的多是已经发生的事）
        if d > now + _dt.timedelta(days=1):
            try:
                d = d.replace(year=now.year - 1)
            except ValueError:
                return None
        return _span(d, d, f"{mo}月{da}日")

    m = _RECENT.search(s)
    if m:
        n = _cn_num(m.group(1)) or 1
        n = max(1, n)
        unit = m.group(2)
        days = n * (7 if unit == "周" else 30 if "月" in unit else 1)
        return {"since": int(now.timestamp()) - days * 86400,
                "until": int(now.timestamp()) + 86400, "label": f"最近{n}{unit}"}

    if _THESE.search(s):
        d = _day0(now) - _dt.timedelta(days=2)
        return _span(d, _day0(now), "这两天")

    m = _WEEK_X.search(s)
    if m:
        pre, wd = m.group(1) or "", m.group(2)
        monday = _day0(now) - _dt.timedelta(days=now.weekday())
        base = monday + _dt.timedelta(weeks={"上": -1, "下": 1}.get(pre, 0))
        d = base + _dt.timedelta(days=_WEEKDAY[wd])
        return _span(d, d, f"{pre or '本'}周{wd}")

    m = _WEEK.search(s)
    if m:
        pre = m.group(1)
        monday = _day0(now) - _dt.timedelta(days=now.weekday())
        base = monday + _dt.timedelta(weeks={"上": -1, "下": 1}.get(pre, 0))
        return {"since": int(base.timestamp()),
                "until": int((base + _dt.timedelta(days=7)).timestamp()),
                "label": f"{pre}周"}

    m = _MONTH.search(s)
    if m:
        pre = m.group(1)
        first = _day0(now).replace(day=1)
        if pre in ("上",):
            first = (first - _dt.timedelta(days=1)).replace(day=1)
        elif pre in ("下",):
            first = (first + _dt.timedelta(days=32)).replace(day=1)
        nxt = (first + _dt.timedelta(days=32)).replace(day=1)
        return {"since": int(first.timestamp()), "until": int(nxt.timestamp()),
                "label": f"{pre}个月"}

    m = _YEAR.search(s)
    if m:
        y = {"今年": now.year, "去年": now.year - 1, "前年": now.year - 2}[m.group(1)]
        a = _dt.datetime(y, 1, 1)
        b = _dt.datetime(y + 1, 1, 1)
        return {"since": int(a.timestamp()), "until": int(b.timestamp()),
                "label": f"{y}年"}

    m = _DAY.search(s)
    if m:
        w = m.group(1)
        off = {"今天": 0, "今日": 0, "今晚": 0, "今早": 0, "今儿": 0, "今晨": 0,
               "昨天": -1, "昨日": -1, "昨晚": -1, "昨早": -1, "昨儿": -1,
               "前天": -2, "大前天": -3,
               "明天": 1, "明晚": 1, "明早": 1, "后天": 2}[w]
        d = _day0(now) + _dt.timedelta(days=off)
        return _span(d, d, w)
    return None


_DAYPART = re.compile(r"(凌晨|清晨|早晨|早上|上午|中午|下午|傍晚|晚上|夜里|半夜|夜间)")


def strip_time(q: str) -> tuple[str, list[str]]:
    """把问题里的时间表达拿掉，只留内容词。返回 (剩余问题, 被拿掉的部分)。

    为什么要拿掉：检索是按 bigram 做 OR 的，"昨天晚上有补课吗"拆出来的词里有
    "昨天""晚上"，于是半年前那句"今天晚上有空吗"也能命中——而且因为短、
    词密度高，bm25 还排得挺前。时间本来就该交给时间窗去管，
    留在检索词里只会污染相关性。
    """
    s = unicodedata.normalize("NFKC", q or "")
    removed: list[str] = []
    for rx in (_RANGE, _ABS_MD, _RECENT, _WEEK_X, _WEEK, _MONTH, _YEAR, _THESE, _DAY):
        s = rx.sub(lambda m: (removed.append(m.group(0)), " ")[1], s)
    # "昨天下午"里的"下午"跟着日期一起拿掉；但"晚上有课吗"这种单纯问时段，
    # 也拿掉——时段对检索没帮助，对答案有帮助（留给提示词）。
    s = _DAYPART.sub(lambda m: (removed.append(m.group(0)), " ")[1], s)
    # 空格要留：用户手打的"奖学金 申请"是两个词块，合并成一个会改变 AND 语义
    s = re.sub(r"[ \t]+", " ", s).strip()
    return s, [r for r in removed if r]


def in_window(ts: int, win: dict[str, Any] | None) -> bool:
    if not win:
        return False
    try:
        return int(win["since"]) <= int(ts) < int(win["until"])
    except (KeyError, TypeError, ValueError):
        return False


def _window_days(win: dict[str, Any] | None) -> set[tuple[int, int]]:
    """区间覆盖到的「月, 日」集合。用来判断一句话说的是不是这几天的事。"""
    if not win:
        return set()
    try:
        t, end = int(win["since"]), int(win["until"])
    except (KeyError, TypeError, ValueError):
        return set()
    days: set[tuple[int, int]] = set()
    end = min(end, t + 86400 * 62)         # 区间超过两个月就不逐天推了
    while t < end:
        d = _dt.datetime.fromtimestamp(t)
        days.add((d.month, d.day))
        t += 86400
    return days


def mentions_window(text: str, win: dict[str, Any] | None) -> bool:
    """这句话里有没有点到区间内的日期（「定于12月9日上午11:00」）。"""
    days = _window_days(win)
    return bool(days and (_date_pairs(str(text or "")) & days))


# 相对说法 → 相对发送日期的天数偏移。按长度降序匹配：先认「大后天」，
# 否则会被「后天」抢先吃掉一半。
_REL_DAYS = (("大后天", 3), ("后天", 2), ("明天", 1), ("今天", 0),
             ("昨天", -1), ("前天", -2), ("昨晚", -1), ("今早", 0), ("明早", 1))

# 星期几。群里说「周三晚上大讲堂」不会带日期，但那就是某个具体的一天。
# 换算基准是**这条消息自己的发送日期所在那一周**（周一为第一天），
# 不是"现在"——三个月前的「周五交表」说的是那周的周五。
# 长的写法排在前面：「下周三」必须先于「周三」匹配，否则会被当成本周三。
_WEEKDAY = (("下周一", 7), ("下周二", 8), ("下周三", 9),
            ("下周四", 10), ("下周五", 11),
            ("周一", 0), ("星期一", 0), ("周二", 1), ("星期二", 1),
            ("周三", 2), ("星期三", 2), ("周四", 3), ("星期四", 3),
            ("周五", 4), ("星期五", 4), ("周六", 5), ("星期六", 5),
            ("周日", 6), ("星期日", 6), ("周天", 6), ("星期天", 6))


def weekday_hit(text: str, sent_at: int, win: dict[str, Any] | None) -> bool:
    """内容里说的「周三」是不是窗口那天。

    12-07（周一）的截图写着「周三晚上大讲堂 104 上课」，问「昨天有没有补课」
    （昨天=12-09，周三）——按发送时间在窗口外，按星期正好对上。
    不认星期，这种图就永远只算"相关材料"，不算"答案"。
    """
    if not win or not sent_at:
        return False
    days = _window_days(win)
    if not days:
        return False
    txt = str(text or "")
    try:
        base = _dt.datetime.fromtimestamp(int(sent_at))
    except (ValueError, OSError, OverflowError):
        return False
    monday = base.date() - _dt.timedelta(days=base.weekday())
    for word, off in _WEEKDAY:
        if word not in txt:
            continue
        d = monday + _dt.timedelta(days=off)
        if (d.month, d.day) in days:
            return True
    return False


def content_time_hit(text: str, sent_at: int,
                     win: dict[str, Any] | None) -> bool:
    """这条**内容说的是不是**窗口那几天（而不是"哪天发的"）。

    这是"那天没人说话 ≠ 那天没这件事"的分水岭。群里 12-08 发一句
    「明天补课」，问「昨天有没有补课」（昨天=12-09）时，按发送时间它落在
    窗口外，可它正是答案。绝对日期（「12月9日」）走 `mentions_window`，
    相对说法（「明天」「今天」）必须**以这条消息自己的发送日期为基准**
    换算——不能拿"现在"当基准，否则三个月前的「明天军训」会被算成明天。
    """
    if not win:
        return False
    txt = str(text or "")
    if mentions_window(txt, win):
        return True
    days = _window_days(win)
    if not days or not sent_at:
        return False
    if weekday_hit(txt, sent_at, win):
        return True
    for word, off in _REL_DAYS:
        if word not in txt:
            continue
        try:
            d = _dt.datetime.fromtimestamp(int(sent_at) + off * 86400)
        except (ValueError, OSError, OverflowError):
            continue
        if (d.month, d.day) in days:
            return True
    return False


def prefigures(hits: list[dict[str, Any]], win: dict[str, Any] | None) -> bool:
    """范围外的消息里，有没有「定于这段时间」的预告。

    问"昨天有会议吗"，通知是**前一天**发的（「定于12月9日上午11:00…」）：
    那段时间本身没人说话，但答案就在那条预告里。这时不能按"那几天没消息"
    把把握压到最低——否则界面上会一边答对一边挂"把握不大"，自相矛盾。
    """
    return any(mentions_window(h.get("text") or "", win) for h in hits or [])


# ── 1b. 时间范围怎么用：定档 + 打分 ─────────────────────────
# (范围内加分, 范围外扣分)。窄区间才敢说"答案就在这几天"；
# 宽区间（今年、去年）只加一点点，绝不扣分——按年裁剪等于没裁。
_STRENGTH = {"strong": (14.0, 8.0), "medium": (9.0, 5.0), "weak": (5.0, 0.0)}


def scope_of(win: dict[str, Any] | None) -> dict[str, Any] | None:
    """给时间区间定档。范围越窄，越能拿它来排序和裁剪。

    - strong（≤2 天，如"昨天""12月9日"）：可以裁剪，范围内够多时压掉范围外的；
    - medium（≤10 天，如"上周""最近三天"）：只排序 + 少量裁剪；
    - weak（更长）：只排序，不裁剪，不扣分。
    """
    if not win:
        return None
    try:
        since, until = int(win["since"]), int(win["until"])
    except (KeyError, TypeError, ValueError):
        return None
    if until <= since:
        return None
    width = max(1, int(round((until - since) / 86400)))
    if width <= 2:
        strength, strict, lead = "strong", True, 7
    elif width <= 10:
        strength, strict, lead = "medium", True, 10
    elif width <= 45:
        strength, strict, lead = "weak", False, 14
    else:
        strength, strict, lead = "weak", False, 0
    out = dict(win)
    out.update({"since": since, "until": until, "width": width,
                "strength": strength, "strict": strict, "lead": lead})
    return out


def time_bonus(ts: int, scope: dict[str, Any] | None) -> tuple[float, str]:
    """(加分, 档位)。A 落在范围内 / B 范围内的"预告、余波" / C 完全在外。

    B 档存在的原因：群里通知"明天补课"是提前一天发的，问"昨天有补课吗"时
    真正的答案可能在前一天那条消息里。只认 A 档会把它压下去。
    """
    if not scope:
        return 0.0, "none"
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return 0.0, "none"
    if in_window(ts, scope):
        return _STRENGTH[scope["strength"]][0], "A"
    lead = int(scope.get("lead") or 0)
    tail = max(1, lead // 3) if lead else 0
    if lead and scope["since"] - lead * 86400 <= ts < scope["since"]:
        return 2.5, "B"
    # 余波：问"昨天"时，今天早上那句"昨晚补课取消了"也是答案。
    if tail and scope["until"] <= ts < scope["until"] + tail * 86400:
        return 2.0, "B"
    pen = _STRENGTH[scope["strength"]][1]
    if not pen:
        return 0.0, "C"
    away = ((ts - scope["until"]) if ts >= scope["until"]
            else (scope["since"] - ts)) / 86400
    # 越远越不该出现，但扣分封顶：扣太狠会把"唯一相关的那条"压到看不见
    return -pen * min(1.0, 0.45 + away / 45.0), "C"


# ── 2. 意图与实体 ───────────────────────────────────────────
_TIME_Q = ("什么时候", "啥时候", "多会儿", "几号", "哪天", "多少号", "几点", "何时",
           "时间", "日期", "截止", "几时", "多久")
_PLACE_Q = ("在哪里", "在哪儿", "在哪", "哪里", "哪儿", "地点", "地址", "什么地方",
            "哪个教室", "哪个楼", "哪个校区")
_PERSON_Q = ("谁负责", "找谁", "谁管", "负责人", "联系人", "谁组织", "是谁")
_AMOUNT_Q = ("多少钱", "多少元", "费用", "价格", "收费", "几个人", "多少人", "多少分")
_LIST_Q = ("有哪些", "有什么", "清单", "列表", "名单", "都有啥", "包括")
_HOW_Q = ("怎么", "如何", "流程", "步骤", "怎么办", "怎样")
_YESNO_Q = ("吗", "是不是", "有没有", "要不要", "能不能", "是否")
_PRONOUN = re.compile(r"^(那|那么|还有|另外|然后|他|她|它|这个|那个|上面|刚才|刚刚|前面)")
_BARE_FOLLOW = {"呢", "时间", "地点", "几点", "什么时候", "在哪", "谁", "多少钱", "多少人"}

# 这些词太泛，当成人名/群名会误判（群里真有叫"老师""大家"的昵称）
_GENERIC_NAMES = {"大家", "所有人", "同学", "老师", "各位", "全员", "我", "你", "他", "她"}


def intent_of(q: str) -> dict[str, bool]:
    """问的是哪一类信息。比 kb.intents_of 多几类，但保留 time/place 两个键。"""
    t = _norm(q)
    return {
        "time": any(w in t for w in _TIME_Q),
        "place": any(w in t for w in _PLACE_Q),
        "person": any(w in t for w in _PERSON_Q),
        "amount": any(w in t for w in _AMOUNT_Q),
        "list": any(w in t for w in _LIST_Q),
        "how": any(w in t for w in _HOW_Q),
        "yesno": any(w in t for w in _YESNO_Q),
    }


def _names(store) -> list[str]:
    """已知的人名与群名，按长度降序（长的先匹配，避免"张三"抢了"张三丰"）。

    缓存在 store 上：每个问题都全表扫一遍没必要，而且这些名字基本不变。
    """
    if store is None:
        return []
    cached = getattr(store, "_qa_names", None)
    if cached is not None:
        return cached
    names: set[str] = set()
    try:
        for r in store.conn().execute(
                "SELECT DISTINCT display_name AS n FROM participant"
                " WHERE length(display_name) BETWEEN 2 AND 12 LIMIT 5000"):
            if r["n"]:
                names.add(str(r["n"]).strip())
        for r in store.conn().execute(
                "SELECT name AS n FROM chat WHERE length(name) BETWEEN 2 AND 20 LIMIT 800"):
            if r["n"]:
                names.add(str(r["n"]).strip())
    except Exception:                                    # noqa: BLE001
        pass
    out = [n for n in sorted(names, key=len, reverse=True) if n not in _GENERIC_NAMES]
    try:
        store._qa_names = out
    except Exception:                                    # noqa: BLE001
        pass
    return out


_QUOTED = re.compile(r"[“\"「『《]([^”\"」』》]{1,24})[”\"」』》]")


def entities_of(q: str, store=None) -> list[str]:
    """问题里点名提到的东西：引号里的、以及已知的人名/群名。

    这些是"硬要求"——问"张三的申请交了吗"，结果里一条都没提到张三，
    那不管检索分多高都不该当作答案。
    """
    s = q or ""
    out: list[str] = []
    for m in _QUOTED.finditer(s):
        t = m.group(1).strip()
        if len(t) >= 2 and t not in out:
            out.append(t)
    for n in _names(store):
        if n and n in s and n not in out:
            out.append(n)
    return out[:6]


# ── 3. 多轮追问 ─────────────────────────────────────────────
def is_followup(q: str, prev: str | None) -> bool:
    """这一问是不是接着上一句说的（省略了主语）。

    只认明显的形态：以"那/还有/他/这个/刚才"开头、以"呢"结尾、
    或者整句只剩一个疑问词（"地点""几点"）。宁可漏判，也不要把
    两个独立的问题拼在一起——拼错了检索会跑到别的话题上。
    """
    if not prev:
        return False
    q = (q or "").strip()
    if not q or len(q) > 16:
        return False
    bare = re.sub(r"[？?。！!，,、\s]+", "", q)
    if bare in _BARE_FOLLOW:
        return True
    if _PRONOUN.match(bare):
        return True
    return bare.endswith("呢")


def merge_followup(q: str, prev: str | None) -> str:
    """把追问补成一句能检索的问题：上一问 + 这一问。

    检索要的是话题（上一问提供），回答要的是这一问（原句保留），
    所以拼起来给检索用，原句仍然单独传给模型。
    """
    if not is_followup(q, prev):
        return q or ""
    return f"{str(prev).strip()} {q.strip()}"


def analyze(q: str, now_ts: int | None = None, prev: str | None = None,
            store=None) -> dict[str, Any]:
    """一次把问题读清楚。返回的东西后面每一步都要用。"""
    raw = (q or "").strip()
    merged = merge_followup(raw, prev)
    ents = entities_of(merged, store)
    win = time_window(merged, now_ts)
    scope = scope_of(win)
    q_terms, stripped = strip_time(merged)
    intent = intent_of(merged)
    bare = re.sub(r"[？?。！!，,、\s]+", "", raw)
    # 指代不明：句子里有"那个/他/刚才"，却没有上一问可接，也没点名任何东西
    vague = bool(_PRONOUN.match(bare)) and not prev and not ents
    return {
        "raw": raw,
        "q": merged,
        "q_terms": q_terms,
        "time_words": stripped,
        "followup": merged != raw,
        "prev": prev or "",
        "intent": intent,
        "window": win,
        "scope": scope,
        "entities": ents,
        "vague": vague,
    }


# ── 4. 证据检查 ─────────────────────────────────────────────
def _corpus(hits: list[dict[str, Any]]) -> str:
    parts = []
    for h in hits or []:
        parts.append(str(h.get("text") or ""))
        nxt = h.get("next") or {}
        if nxt.get("text"):
            parts.append(str(nxt["text"]))
    return _norm(" ".join(parts))


def coverage_of(ents: list[str], hits: list[dict[str, Any]]) -> float:
    """点名提到的实体，有多少真的出现在证据里。0~1。"""
    if not ents:
        return 1.0
    body = _corpus(hits)
    if not body:
        return 0.0
    hit = sum(1 for e in ents if _norm(e) in body)
    return hit / len(ents)


_DATE_ANY = re.compile(r"(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*[日号]?")
_PLACE_ANY = re.compile(r"([\u4e00-\u9fa5]{2,6}(?:楼|馆|厅|室|场|教室|广场|操场|校区|食堂|门))")


def _date_pairs(text: str) -> set[tuple[int, int]]:
    out = set()
    for m in _DATE_ANY.finditer(_norm(text)):
        mo, da = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= da <= 31:
            out.add((mo, da))
    return out


_CHANGE = re.compile(r"改为|改到|调整为|调到|推迟|提前|延期|取消|变更|顺延")


def _key_terms(q: str, limit: int = 3) -> list[str]:
    """问题里的关键词（去掉疑问词之后剩下的实词），用来判断两条消息是不是在说同一件事。"""
    t = _norm(q)
    for w in ("什么时候", "啥时候", "几号", "哪天", "几点", "在哪里", "在哪儿", "在哪",
              "是谁", "谁负责", "多少钱", "怎么", "如何", "有没有", "是不是", "吗", "呢"):
        t = t.replace(w, " ")
    out = [x for x in re.split(r"[\s，,。.？?！!、]+", t) if len(x) >= 2]
    return out[:limit]


def conflicts_of(hits: list[dict[str, Any]], intent: dict[str, bool],
                 q: str = "") -> dict[str, Any]:
    """原文之间有没有互相矛盾。

    群里每天都有好几件不同的事，各自有各自的日期 —— 那不是矛盾。
    只认这一种：**两条消息在说同一件事**（都提到问题的关键词），
    其中一条用了"改为/推迟/取消"这类变更措辞，且两者给的日期不同。
    这一条宁可少报：报错了，模型会去解释一个根本不存在的矛盾。
    """
    if not (intent or {}).get("time"):
        return {"conflict": False, "dates": [], "places": []}
    arrange = re.compile(r"定于|定在|安排|通知|将于|届时|举行|开展|改为|调整为|截止|报到|集合")
    keys = _key_terms(q)
    rows: list[tuple[str, str, bool, int]] = []      # (日期, 原文, 有变更措辞, id)
    for h in hits or []:
        text = str(h.get("text") or "")
        if not arrange.search(text):
            continue
        # 和问题对不上号的消息不参与比较（问军训时，"补课改到12月12日"不算矛盾）
        if keys and not any(k in text for k in keys):
            continue
        for m in _DATE_ANY.finditer(_norm(text)):
            mo, da = int(m.group(1)), int(m.group(2))
            if not (1 <= mo <= 12 and 1 <= da <= 31):
                continue
            rows.append((f"{mo}月{da}日", text, bool(_CHANGE.search(text)),
                         int(h.get("id") or 0)))
    dates = list(dict.fromkeys(r[0] for r in rows))
    conflict = False
    if len(dates) >= 2:
        # 至少一条带"改为/推迟"，另一条日期不同，才算真冲突
        changed = [r for r in rows if r[2]]
        conflict = any(r[0] != c[0] for r in rows for c in changed)
    return {"conflict": conflict, "dates": dates[:4], "places": []}


# ── 5. 答案校验 ─────────────────────────────────────────────
_T_DATE = re.compile(r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*[日号]?"
                     r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
                     r"|\d{1,2}\s*[-/]\s*\d{1,2}(?!\d)")
_T_TIME = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}|\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分|\s*半)?")


def _scope_dates(scope: dict[str, Any] | None) -> set[tuple[int, int]]:
    """时间窗里那几天的 (月, 日)。

    用户问"昨天"，答案写"2026年12月9日"是对的——那个日期来自这台电脑的钟，
    不是从原文里抄的。只拿原文比对，就会把正确答案判成编造，再挂一句
    "这个日期在原文里没找到"，反而把对的答案说成错的。
    只在窄区间（≤10 天）放开：宽区间（今年、去年）整年都放开等于不校验。
    """
    if not scope or scope.get("width", 99) > 10:
        return set()
    out: set[tuple[int, int]] = set()
    try:
        a = _dt.datetime.fromtimestamp(int(scope["since"]))
        b = _dt.datetime.fromtimestamp(int(scope["until"]))
    except (KeyError, TypeError, ValueError, OSError):
        return out
    d = a
    while d < b and len(out) < 12:
        out.add((d.month, d.day))
        d += _dt.timedelta(days=1)
    return out


def _time_pairs(text: str) -> set[tuple[int, int]]:
    out = set()
    for m in re.finditer(r"(\d{1,2})\s*[:：点]\s*(\d{1,2})?", _norm(text)):
        h = int(m.group(1))
        mi = int(m.group(2) or 0)
        if 0 <= h <= 24 and 0 <= mi < 60:
            out.add((h, mi))
    return out


def validate(answer: dict[str, Any], hits: list[dict[str, Any]],
             coverage: float = 1.0, conflicts: dict[str, Any] | None = None,
             relaxed: bool = False, top_score: float = 0.0,
             scope: dict[str, Any] | None = None) -> dict[str, Any]:
    """给模型的结论做体检，并算一个把握分数。

    体检只看**能被自动判定**的东西：日期和时间是否出现在原文里。
    "这句话讲得对不对"判断不了，但"这个日期原文里根本没有"是可以确定的，
    而后者正是编造最典型的样子。

    `scope` 是这次提问的时间窗。问"昨天"时答案写"12月9日"不算编造——
    那个日期是从系统时钟推出来的，原文里当然没有。
    """
    concl = str(answer.get("conclusion") or "")
    body = _corpus(hits)
    body_dates = _date_pairs(body)
    body_times = _time_pairs(body)
    allow = _scope_dates(scope)

    bad: list[str] = []
    for tok in _T_DATE.findall(_norm(concl)):
        got = _date_pairs(tok)
        if got and not (got & body_dates) and not (got & allow):
            bad.append(tok)
    for tok in _T_TIME.findall(_norm(concl)):
        got = _time_pairs(tok)
        if got and not (got & body_times):
            bad.append(tok)
    # 同一个数字重复报没意义
    bad = list(dict.fromkeys(bad))[:5]

    n_hits = len(hits or [])
    conf = (0.40 * max(0.0, min(1.0, coverage))
            + 0.25 * max(0.0, min(1.0, float(top_score or 0) / 22.0))
            + 0.20 * min(1.0, n_hits / 4.0)
            + 0.15 * (0.0 if relaxed else 1.0))
    if (conflicts or {}).get("conflict"):
        conf -= 0.25
    conf -= min(0.45, 0.18 * len(bad))
    # 结论里出现原文根本没有的日期/时间，是编造最硬的证据：
    # 不管别的项多好，把握都不能算高，否则界面不会提示核对。
    if bad:
        conf = min(conf, max(0.15, 0.40 - 0.05 * (len(bad) - 1)))
    # 点名问的人/群，一条原文都没提到（coverage 0 而证据非空）：
    # 这些命中只是"词碰上了"，不该被当成有把握的答案。
    if n_hits and coverage <= 0:
        conf = min(conf, 0.30)
    conf = round(max(0.0, min(1.0, conf)), 2)

    reasons: list[str] = []
    if bad:
        reasons.append("结论里的「" + "、".join(bad[:2]) + "」在原文里没找到")
    if coverage < 1.0:
        reasons.append("你问的人/群没有全部出现在证据里")
    if (conflicts or {}).get("conflict"):
        reasons.append("原文里有 " + "、".join((conflicts or {}).get("dates") or [])[:2] +
                       " 等不同说法")
    if relaxed:
        reasons.append("关键词太严，已放宽过")
    if n_hits <= 1:
        reasons.append("只找到一条原文")

    return {
        "confidence": conf,
        "low": conf < 0.45,
        "ungrounded": bad,
        "reasons": reasons[:3],
        "coverage": round(max(0.0, min(1.0, coverage)), 2),
    }


# ── 6. 把"说给模型听的话"从答案里摘掉 ───────────────────────
# 提示词里那些要求（"范围外只能当背景""不要拿范围外的消息冒充这段时间"）
# 模型会当成材料一起复述出来，界面上就出现了：
#   ·「提示明确说明在"昨天（2026-12-09）"范围内检索不到任何消息记录」
#   ·「请勿将 12月8日的班会当作昨天的会议」
#   ·「不能依据范围外消息推断昨天情况」
# 用户看到的是模型在跟自己说话。这里只**删整句**，不改写任何事实：
# 判断"这句是不是自言自语"靠固定的说法，剩下的原样保留。
_LEAK = re.compile(
    # 只存在于提示词里的东西：模型一提到"提示""材料""检索范围"，就是在复述要求
    r"提示(?:里|中|明确|要求|指出|已经|当中|词|说明|显示|表明)"
    r"|提供的?材料|材料(?:中|里)不(?:包含|含)"
    r"|检索范围|所给(?:记录|材料)|用户(?:问的|询问|所说|说的|提到)"
    # 叮嘱自己的禁令（"请勿把 12月8日的班会当成昨天的"）
    r"|请勿|切勿|不要将|不要拿|不要用.{0,8}(?:补齐|冒充|凑)"
    r"|(?:不能|不要|不可|不应)(?:依据|据此|因此|凭|拿)"
)
# 只有编号没有内容的句子（"[4][6]" 单独成句），删掉不留空壳
_ONLY_CITE = re.compile(r"^[\s，、。；;：:·\-—]*\[[^\]]{1,6}\][\s，、。；;：:·\-—]*$")
# 文件编号是给模型看的（界面上只认 [数字]），留着就是 "[F1]" 这种天书
_F_CITE = re.compile(r"\s*\[F\d{1,2}\]")
# "注意"里只重复一句"范围内没有消息"的，时间提示条已经说过了
_EMPTY_RESTATE = re.compile(
    r"没有(?:任何)?(?:相关)?(?:消息|记录)|检索不到"
    r"|无(?:任何)?(?:相关)?(?:消息|记录|信息)|无任何关于"
    r"|都没有(?:明确)?(?:说明|提到|提及)"
)
_CHANGE_WORD = re.compile(r"改为|改到|推迟|延期|取消|调整|不一致|不同|推翻|往年|去年")
# 第二类泄漏：模型不写"提示里说"，而是**描述自己查到了什么、材料里写了什么**。
# 真实原句（2026-12-10 第二次截图，改了第一版规则之后还在出现）：
#   ·「手册[F1]仅提及基地设施，未涉及具体会议时间，故以群消息为准。」
#   ·「聊天记录中无任何关于2026年12月9日开会的信息，无法证明昨天有会。」
#   ·「检索到的消息发生在12月8日及之前，均不是昨天（12月9日）的安排。」
# 这类话对用户没用：他要的是"昨天有没有会、几点"，不是检索过程的自述。
# 所以单独归一类，而不是继续往 _LEAK 里堆关键词——两类话的判定条件不一样：
# _LEAK 命中就一定删；这一类只要句子里带着真提醒（改为/去年/不同）就留。
_PROC = re.compile(
    r"检索(?:到|出|范围|结果|时|中|后)|本次检索|召回"
    r"|仅(?:提及|提到|涉及|介绍)|只(?:提及|提到)"
    r"|未(?:明确)?(?:说明|提及|提到|涉及|包含|给出|记载)"
    r"|没有(?:提到|提及|说明|记载)"
    r"|无法(?:证明|据此)|不能证明|不足以(?:证明|说明)"
    r"|资料库(?:文件|里|中)|材料(?:中|里|内)|所给(?:记录|材料)"
    # 第三类：把答案跟问题对着念一遍（"与提问中的'昨天'相符"）
    r"|提问(?:中|里|的)|与(?:提问|问题|用户|题干).{0,14}(?:相符|一致|对应)"
)
# "以群消息为准""以[6]为准"：模型在替自己交代优先级，不是讲事实。
# 但"去年那份和今年不一样，以今年为准"是真的提醒，有变更词就不能删。
_AS_AUTHORITY = re.compile(r"以.{0,12}为准")


def _proc_talk(s: str) -> bool:
    """这句是不是在讲"我怎么查的/材料里写了什么"，而不是在讲事实。"""
    if _CHANGE_WORD.search(s):        # 带真提醒，措辞再啰嗦也留着
        return False
    return bool(_PROC.search(s) or _AS_AUTHORITY.search(s))

# 「注意」里不许猜。真实原句："聊天记录中的"进入会议"提醒发生在12月8日晚间，
# 可能为线上会议或误用词汇，但正式通知明确指向…"——这是在替群友下判断，
# 用户要的是"哪两份通知不一样"，不是模型的猜测。
_GUESS = re.compile(r"可能(?:为|是|指|属于)|疑似|推测|猜测|误用|或许")
# 「注意」专门再拦一类：讲"这条消息是不是在指那件事""第几条"的，
# 那是模型给自己做的笔记。删掉编号之后这类句子还会变成病句
# （"但结合可知前一天确有安排"），不如整句不要。
_META = re.compile(r"指代|编号|第\s*\d+\s*条|上文|上面那条|\[|\]")


def _sentences(s: str) -> list[str]:
    """按句号切，保留标点。换行也算断句（模型爱一行一句）。"""
    out: list[str] = []
    for line in (s or "").splitlines():
        if not line.strip():
            continue
        out.extend(p for p in re.split(r"(?<=[。！？；;!?])", line) if p.strip())
    return out


def tidy(text: str, keep_cite: bool = True, fallback: bool = True) -> str:
    """删掉答案里"对模型说的话"，顺手清掉没用的编号。

    `keep_cite=True` 用在结论/要点上：`[3]` 是界面上可点的出处，必须留。
    `keep_cite=False` 用在「注意」上：那一段是纯文本，编号点不动，
    留着只会让人读到 "[4]" 这种看不懂的东西。
    `fallback=False` 用在「注意」上：整段都是自言自语时宁可不显示，
    也不要因为"怕丢内容"把那段话原样贴回界面（那正是要修的东西）。
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    kept: list[str] = []
    for sent in _sentences(raw):
        if _LEAK.search(sent) or _proc_talk(sent) or _ONLY_CITE.match(sent):
            continue
        kept.append(sent)
    body = "".join(kept)
    if not body.strip():
        if not fallback:
            return ""
        # 整段都是自言自语：宁可留原话（至少还带着信息），也不要变成空白
        body = raw
    body = _F_CITE.sub("", body)
    if not keep_cite:
        body = re.sub(r"\s*\[[^\]]{1,6}\]", "", body)
    # 删句之后常留下"，，"和双空格
    body = re.sub(r"[ \t]{2,}", " ", body)
    body = re.sub(r"([，、；;])\1+", r"\1", body)
    body = re.sub(r"^[\s，、；;。]+|[\s，、]+$", "", body).strip()
    return body


def tidy_caveat(text: str) -> str:
    """「注意」那一行单独再收紧一次：只重复"没有消息"的就不要了。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    # 先把编号摘掉再判断：带 [3] 的「注意」往往正是真话
    # （"原定 12月8日，后改为 12月9日 [3]"），不能因为一个点不动的编号
    # 就把整句删掉——那等于把唯一有价值的提醒丢了。
    # 句首的编号不能直接抹掉："[6]是12月8日发的通知"会变成"是12月8日…"，
    # 主语没了就是病句，换成"这条消息"。
    bare = re.sub(r"(^|[。！？；;])\s*\[[^\]]{1,6}\]\s*(?=是|而非|属于)",
                  r"\1这条消息", (text or "").strip())
    bare = re.sub(r"\s*\[[^\]]{1,6}\]", "", bare)
    kept = [s for s in _sentences(bare)
            if not _META.search(s) and not _LEAK.search(s) and not _proc_talk(s)
            and not (_GUESS.search(s) and not _CHANGE_WORD.search(s))]
    s = tidy("".join(kept), keep_cite=False, fallback=False)
    if not s:
        return ""
    if _EMPTY_RESTATE.search(s) and not _CHANGE_WORD.search(s):
        return ""
    return s


def low_note(v: dict[str, Any]) -> str:
    """低置信时给用户看的一句话。不吓人，但要说清楚为什么。"""
    why = "；".join(v.get("reasons") or [])
    if v.get("ungrounded"):
        return ("这句里的 " + "、".join(v["ungrounded"][:2]) +
                " 在原文里没找到，可能不准。下面列了原文，建议核对一眼。")
    if why:
        return f"把握不大（{why}）。下面列了原文，建议核对一眼。"
    return "把握不大，建议核对下面的原文。"


# ── 7. 类别词扩一扩：问"会议"要能搜到"动员大会" ─────────────
# 群里说的是具体名目（军训动员大会、心委与宿舍长培训会议），用户问的是类别（会议）。
# FTS 按字面匹配，"会议"两个字在"动员大会"里一个都没有，于是 2026-12-10 出现过
# 这一幕：问"昨天有什么关于军训的会议"答得出 11:00 的动员大会，问"昨天有什么会议"
# 却答"没有会议"——同一件事，两个答案，用户当然认为没修好。
# 只收校园群里高频、且不会把结果带偏的几组；纯加法，不改原词的权重。
# 只补**名词形**，不补动词形（"开会"）：试过加"开会"，"到205开会!""
# "不来开会吗"这种两句闲聊被 bm25 顶到最前面，真正那条"定于12月9日
# 上午11:00…动员大会"反而掉出前八。加"班会"也一样，会把"这个班会"顶上来，
# 把动员大会从第 2 位挤到第 6 位——所以只留"大会"这一个。
_SYN: dict[str, tuple[str, ...]] = {
    "会议": ("大会",),
    "活动": ("比赛", "讲座", "晚会"),
    "考试": ("补考", "期末", "测验"),
    # 同一件事的不同叫法：截图里写「调课」，用户问「补课」，字面一个字
    # 都不重合，不补同义词就永远搜不到。只加宽 OR，不收紧 AND——
    # 所以不会把"只沾了个近义词"的东西塞进答案，只是让该出现的出现。
    # "上课"必须带上：截图里写的是「明晚周二晚上大讲堂104上课」，
    # 用户问的是「昨天有补课吗」——字面一个字都不重合，不补就永远搜不到
    # 那张图，而它恰恰是答案。（会带进一些"在上课"之类的闲聊，
    # 但那些排在后面，图有内容时间加分，不会被顶掉。）
    "补课": ("调课", "加课", "串课", "补上", "上课"),
    "调课": ("补课", "串课", "换课"),
    "停课": ("停上", "暂停"),
    "开学": ("报到", "返校"),
    "缴费": ("交费", "收费", "学费"),
    "宿舍": ("寝室",),
    "开会": ("会议", "大会"),
}


def expand_terms(toks: list[str]) -> list[str]:
    """给一个词块补上类别近义写法。顺序不变，原词永远排最前。"""
    out = list(toks)
    for t in toks:
        for alt in _SYN.get(t, ()):
            if alt not in out:
                out.append(alt)
    return out


# ── 8. 「这张图」不是检索词 ────────────────────────────────
# 用户附了图再问"这张图是哪个群发的"，检索词里就带着"这张图"三个字，
# 于是把群里所有说过"这张图"的消息都捞上来——它们和这次提问毫无关系，
# 而且因为短、词密度高，bm25 还排得挺前。指代词对检索没有信息量，
# 真正的内容（"缴费码""截止"）才该留下。
# 只认带指示代词或方位后缀的写法，裸"图"不动——"图书馆""图片展"是正经词。
_IMG_REF = re.compile(
    r"(?:这|那|该|上|下|前|后)\s*(?:一|两|几|多|数)?\s*(?:张|个|幅|份)?\s*"
    r"(?:图片|图像|图|截图|照片|相片)"
    r"(?:里|中|上|里面|当中|内|上面|里面)?"
    r"|(?:图片|图像|截图|照片|相片)(?:里|中|上|里面|当中|内)"
    r"|图里|图中")


def strip_image_refs(q: str) -> str:
    """把"这张图""图片里"这类指代去掉，只留真正的提问内容。

    返回剥完的句子；剥完是空的，说明这句纯粹是在说图本身
    （"这张图是哪个群发的"），检索就没有意义——调用方据此跳过检索，
    直接用图片的元信息回答。
    """
    s = _IMG_REF.sub(" ", q or "")
    s = re.sub(r"[ \t]+", " ", s).strip()
    return s.strip("，。！？、,.!?：:；; ")


# 整句都是虚词/指代时（"这张图是哪个群发的"剥完只剩"是哪个群发的"），
# 检索没有意义：拆出来的词块全是"群发""发的"这种到处都有的碎片，
# 只会把无关消息灌进提示词。这类问题答案本来就在图片的元信息里。
# 判定方式：把这些字全去掉，看还剩不剩东西。留着当白名单比列停用词稳——
# 虚词是封闭集合，而内容词是开放的。
_SCAFFOLD = re.compile(
    "[的是了吗呢吧啊呀哪那个谁什么时候几在有何和与发群图这该上下里中能可以怎样"
    "为多少请问帮我找查说讲关于些一下看有没什您它他她们张幅份里外前后面来去]"
    "|[\\s\\W_]+")


def is_scaffold(q: str) -> bool:
    """这句话是不是只由虚词和指代组成（剥完不剩内容词）。"""
    s = (q or "").strip()
    if not s:
        return True
    return not _SCAFFOLD.sub("", s).strip()
