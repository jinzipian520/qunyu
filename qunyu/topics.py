"""消息主题分类：把一条群消息归到"它在干什么"。

为什么用规则而不是模型：
  - 全程离线。群消息里有姓名、电话、学号，不该为了分类把它送去云端；
  - 结果稳定。同一句话今天和明天必须得到同一个分类，否则筛选结果会漂移；
  - 可解释。分错了能指出是哪个词触发的，改一行规则就能修。

规则分两层，这是准确率的关键：
  - **强信号**（hard）几乎只属于某一类，命中即可定性，如"特此通知""截止时间"；
  - **弱信号**（soft）到处都有（"确定""活动""时间"），只加分、不定性。
只靠弱信号堆到很高分才认，否则退到 `chat`。宁可少分，也不要给用户一堆
似是而非的标签——群聊里 90% 本来就是闲聊，误标比漏标更烦人。
"""

from __future__ import annotations

import re
from typing import Any

# 键 → (中文名, 强信号, 弱信号)
TOPICS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "notice": (
        "通知公告",
        ("特此通知", "重要通知", "紧急通知", "通知如下", "通知", "公告", "公示", "名单如下",
         "安排如下", "如下安排", "各位同学", "全体成员", "各位家长", "收到请回复",
         "请转发", "请知悉", "周知", "请注意", "温馨提示"),
        ("提醒", "注意", "务必", "请各位", "请大家", "关于", "名单",
         "时间安排", "发布", "公布", "要求", "规定"),
    ),
    "task": (
        "任务待办",
        ("请提交", "请填写", "请回复", "请完成", "请上报", "请统计", "请汇总",
         "请于", "请在", "请尽快", "麻烦大家", "麻烦你", "务必完成", "记得",
         "截止时间", "截止日期", "前提交", "前完成", "待办", "别忘", "负责",
         "尽快完成", "落实一下", "前把", "前将", "前交", "前发", "发给我",
         "交给我", "发到群里"),
        ("请", "需要", "完成", "提交", "填写", "上报", "汇总", "统计", "整理",
         "安排", "帮忙", "尽快", "核对", "确认", "跟进", "材料"),
    ),
    "meeting": (
        "会议活动",
        ("腾讯会议", "会议室", "开会", "例会", "班会", "签到", "集合",
         "讲座", "培训", "聚餐", "面试", "答辩", "彩排", "决赛", "初赛", "复试",
         "会议时间", "会议地点", "活动时间", "活动地点"),
        ("会议", "时间", "地点", "线上", "线下", "参加", "出席", "准时",
         "教学楼", "教室", "开始", "活动", "名额", "报名"),
    ),
    "decision": (
        "决定结论",
        ("一致同意", "表决", "投票结果", "最终方案", "就这么定", "敲定", "拍板",
         "通过了", "结论是", "决定如下", "会议决定", "定了方案", "会议纪要",
         "决议", "纪要如下"),
        ("决定", "确定", "同意", "方案", "结果", "最终", "选择", "采用",
         "改为", "已定", "达成"),
    ),
    "question": (
        "提问求助",
        ("请问", "求助", "求问", "有没有人", "有没有", "谁知道", "谁有", "谁能",
         "怎么弄", "怎么办", "为什么", "能不能", "可不可以", "求推荐", "求解答",
         "想问一下", "问一下", "有大佬", "求教", "哪个", "哪里能"),
        ("?", "？", "吗", "呢", "谁", "怎么", "什么", "哪", "是否", "如何"),
    ),
    "material": (
        "资料文件",
        ("提取码", "网盘", "课件", "电子版", "压缩包", "下载链接", "附件如下",
         "见附件", "文件已上传", "群文件"),
        ("资料", "文件", "文档", "表格", "下载", "链接", "分享", "参考",
         "版本", "模板", "材料", "附件", "http", "www", "pdf", "excel", "word", "ppt"),
    ),
    "chat": ("闲聊", (), ()),
    "system": ("系统事件", (), ()),
}

TOPIC_LABELS = {k: v[0] for k, v in TOPICS.items()}

# 同分时的优先级：越靠前越"有信息量"。一条消息既像通知又像闲聊时，
# 用户更想按通知归档，而不是被丢进闲聊。
_ORDER = ["system", "notice", "task", "meeting", "decision", "material", "question", "chat"]

_HARD = 4
_SOFT = 1
_SOFT_ONLY_MIN = 5      # 没有强信号时，弱信号要堆到这个分才敢定性

# 结构性信号：不靠词，靠"长什么样"
_DEADLINE = re.compile(
    r"(\d{1,2}\s*月\s*\d{1,2}\s*[日号]|今天|今晚|明天|明早|后天|本周|这周|下周|"
    r"周[一二三四五六日天]|月底|截止|之前|尽快|马上|立刻|\d{1,2}[:：]\d{2})"
)
_AT_SOMEONE = re.compile(r"@[^\s@，,。:：]{1,20}")
_LIST_LIKE = re.compile(r"^\s*(?:\d{1,2}[.、)）]|[一二三四五六七八九十]+[、.])", re.M)
_URL = re.compile(r"https?://\S+")
_QUESTION_TAIL = re.compile(r"[?？]\s*$")

_SHORT = 6             # 少于 6 个字基本是"收到""好的"，不可能承载通知


def _hits(text: str, words: tuple[str, ...]) -> list[str]:
    return [w for w in words if w in text]


def score_topics(text: str, kind: str = "text", filename: str | None = None) -> dict[str, Any]:
    """返回每一类的得分与命中词，便于排查"为什么分到了这一类"。"""
    body = text or ""
    scores: dict[str, int] = {k: 0 for k in TOPICS}
    evidence: dict[str, list[str]] = {k: [] for k in TOPICS}
    hard_hits: dict[str, int] = {k: 0 for k in TOPICS}

    if kind in ("system", "recall"):
        scores["system"] = 10
        evidence["system"].append(f"kind={kind}")
        return {"scores": scores, "evidence": evidence, "hard": hard_hits, "topic": "system"}

    low = body.lower()
    for key, (_label, hard, soft) in TOPICS.items():
        if key in ("chat", "system"):
            continue
        h = _hits(body, hard)
        s = [w for w in _hits(low, soft) if w not in h]
        hard_hits[key] = len(h)
        scores[key] = len(h) * _HARD + len(s) * _SOFT
        evidence[key] = h + s

    # 附件消息天生就是资料，不需要关键词
    if kind == "file" or filename:
        scores["material"] += _HARD
        hard_hits["material"] += 1
        evidence["material"].append("attachment")
    if _URL.search(body):
        scores["material"] += _HARD
        hard_hits["material"] += 1
        evidence["material"].append("url")

    # 有明确时间点 + 有指派语气 → 更像任务；只有时间点 → 更像通知
    if _DEADLINE.search(body):
        scores["task"] += _SOFT
        evidence["task"].append("deadline")
        scores["notice"] += _SOFT
        evidence["notice"].append("deadline")
    if _AT_SOMEONE.search(body):
        scores["task"] += _SOFT
        evidence["task"].append("@某人")
    if _LIST_LIKE.search(body):
        scores["notice"] += _SOFT
        evidence["notice"].append("列表")
    if _QUESTION_TAIL.search(body) and len(body) < 120:
        scores["question"] += _SOFT
        evidence["question"].append("问号结尾")

    # 太短的话，所有分数压到弱信号级别：短句只能说明语气，说明不了主题
    if len(body.strip()) < _SHORT:
        for k in scores:
            if k not in ("chat", "system"):
                scores[k] = min(scores[k], _SOFT)
                hard_hits[k] = 0

    candidates = [k for k in _ORDER if k not in ("chat", "system") and scores[k] > 0]
    best = max(candidates, key=lambda k: (scores[k], -_ORDER.index(k))) if candidates else "chat"
    if best != "chat":
        # 只有弱信号时，必须堆够分才认
        if hard_hits[best] == 0 and scores[best] < _SOFT_ONLY_MIN:
            best = "chat"
    return {"scores": scores, "evidence": evidence, "hard": hard_hits, "topic": best}


def classify_topic(text: str, kind: str = "text", filename: str | None = None) -> str:
    return score_topics(text, kind, filename)["topic"]


def topic_options() -> list[dict[str, str]]:
    return [{"key": k, "label": v[0]} for k, v in TOPICS.items()]
