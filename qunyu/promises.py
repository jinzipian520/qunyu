"""口头承诺追踪（C02）。

「我来弄」「我明天发」「我下午去一趟」——这些话说完就散，到期没人记得
是谁答应的。班级群务里，"谁答应了什么"比"有什么活"更容易丢。

**只做"候选"，不自动落成待办。** 第一人称承诺句在群聊里非常多，其中一半
是客套（"我来看看""我尽量"）。自动生成待办会把列表灌满噪音，用户三天后
就不再信任它。所以这里只列出来，一条一条点"认领为待办"。

判据（保守）：

- 必须**第一人称**开头或紧邻（我/俺/咱），且带一个**动作**动词；
- 必须有**时间指向**（今天/明天/周X/几点/之前）或明确的交付物（"表""名单"）；
- 排除"我来看看/我试试/我尽量/我问问"这类没有承诺边界的说法；
- 已经在待办里的（文本高度相似）不重复列。
"""

from __future__ import annotations

import re
import time
from typing import Any

DAY = 86400

_ACT = ("交", "发", "整理", "填", "写", "做", "弄", "准备", "联系", "问", "统计",
        "收集", "汇总", "打印", "报名", "搬", "订", "预约", "买",
        "带", "送", "取", "上传", "提交", "核对", "确认", "改", "修", "订正")
_SOFT = ("看看", "瞅瞅", "瞧瞧", "试试", "试下", "试一下", "尽量", "问问", "了解",
         "考虑", "研究", "想想", "争取", "可能", "看情况", "有空", "不确定", "估计")
# 疑问/征询：出现就不是承诺，而是聊天
_ASK = ("怎么", "如何", "为什么", "为啥", "是不是", "能不能", "要不要", "有没有",
        "可不可以", "行不行", "谁", "哪个", "多少")
_ME = re.compile(r"(?:^|[，。！？\s])(我|俺|咱)(?!们)")
_TIME = re.compile(r"(今天|今晚|明天|明早|明晚|后天|本周|这周|下周|周[一二三四五六日天]|"
                   r"星期[一二三四五六日天]|\d{1,2}\s*[月/]\s*\d{1,2}|\d{1,2}\s*[点时]|"
                   r"截止|之前|以前|之前交)")
_FUT = re.compile(r"(今天|今晚|明天|明早|明晚|后天|本周|这周|下周|待会|一会|等会|"
                  r"马上|回头|周[一二三四五六日天]|星期[一二三四五六日天])")
_THING = re.compile(r"(表|名单|材料|文件|截图|作业|报告|报名|链接|表格|名单|证|卡|书)")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _norm(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", text or "")


def scan(store, days: int = 14, limit: int = 200, now: int | None = None) -> list[dict[str, Any]]:
    """近两周的承诺候选，按"越近越靠前"排。"""
    now = int(now or time.time())
    since = now - max(1, days) * DAY
    rows = store.conn().execute(
        "SELECT m.id, m.text, m.sent_at, ch.name AS chat_name, ch.chat_key,"
        "       p.display_name AS sender, p.wxid_hash AS sender_key"
        "  FROM message m JOIN chat ch ON ch.id=m.chat_id"
        "  LEFT JOIN participant p ON p.id=m.participant_id"
        " WHERE m.sent_at>=? AND m.kind='text' AND m.is_noise=0"
        "   AND length(m.text) BETWEEN 4 AND 120"
        "   AND (m.text LIKE '%我%' OR m.text LIKE '%俺%' OR m.text LIKE '%咱%')"
        " ORDER BY m.sent_at DESC LIMIT 20000", (since,)).fetchall()
    # 已有待办的规范化文本，用来去重
    have = {_norm(r["text"])[:40] for r in store.conn().execute(
        "SELECT text FROM todo WHERE status IN ('open','done')")
        .fetchall()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows:
        text = _clean(r["text"])
        if not text or not _ME.search(text):
            continue
        if any(s in text for s in _SOFT):
            continue
        # 问句不是承诺：「我怎么发研文件给你啊」「我是不是要交」
        if text.rstrip("。，！ ").endswith(("吗", "呢", "?", "？")):
            continue
        # 「我」之后 15 字内必须出现动作动词——否则是别的分句里的动作
        m = _ME.search(text)
        tail = text[m.end():]
        if any(k in tail[:6] for k in _ASK):
            continue
        # 承诺的动词和"我"在同一个分句里：「我靠，……改了个文件夹」不算
        first = re.split(r"[，,。！？；;!?\s]", tail, maxsplit=1)[0][:14]
        if not any(a in first for a in _ACT):
            continue
        # 已经做完的（"我弄好了"）不列；但"明天就要交了"是将来
        if first.endswith(("了", "过", "完了")) and not _FUT.search(first):
            continue
        # 只有"将来"的动作才是承诺：「我之前88买的」「我记得只能买服务器」不算
        if not _FUT.search(first):
            continue
        if not (_TIME.search(text) or _THING.search(text)):
            continue
        # 去掉"我"后面的客套开头，留下动作
        key = _norm(text)[:48]
        if key in have or key in seen:
            continue
        seen.add(key)
        due = None
        try:
            from .todo import extract_todos
            cands = extract_todos(text, sent_at=int(r["sent_at"]))
            if cands:
                due = getattr(cands[0], "due_at", None)
        except Exception:                              # noqa: BLE001
            due = None
        out.append({
            "message_id": int(r["id"]), "text": text[:120],
            "chat_name": r["chat_name"] or "", "chat_key": r["chat_key"],
            "sender": r["sender"] or "", "sender_key": r["sender_key"] or "",
            "sent_at": int(r["sent_at"]), "due_at": due,
            "has_time": bool(_TIME.search(text)),
        })
        if len(out) >= limit:
            break
    return out


def adopt(store, message_id: int, text: str = "") -> dict[str, Any]:
    """把一条承诺认领成待办。指回原消息，方便以后核对"他当时到底怎么说的"。"""
    row = store.conn().execute(
        "SELECT m.id, m.text, m.sent_at, p.display_name AS sender FROM message m"
        "  LEFT JOIN participant p ON p.id=m.participant_id WHERE m.id=?",
        (int(message_id),)).fetchone()
    if not row:
        return {"ok": False, "detail": "找不到这条消息"}
    body = (text or row["text"] or "").strip()[:200]
    due = None
    try:
        from .todo import extract_todos
        cands = extract_todos(body, sent_at=int(row["sent_at"]))
        if cands:
            due = getattr(cands[0], "due_at", None)
    except Exception:                                  # noqa: BLE001
        pass
    tid = store.add_todo(body, due_at=due, assignee=row["sender"] or "",
                         promise=1)
    store.link_todo(tid, int(message_id))
    return {"ok": True, "id": tid, "due_at": due}
