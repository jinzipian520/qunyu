"""资料库检索：把文件正文也接进问答。

问答以前只翻聊天记录。可群里真正把话说死的往往是附件——《助学金评审办法》
写了申请条件，《调课通知.pdf》写了新时间——消息里只有一句"见附件"。
只搜消息，用户问"助学金要什么材料"就只能得到"没有明确说明"。

**为什么不直接用 file_fts**：它用 unicode61 分词，一段中文会被切成整块 token，
只有整串完全相同才命中。用户问「助学金申请条件」，《助学金评审办法.docx》
的正文永远命中不了——那等于资料库对问答不存在（只有整串复制文件名才搜得到）。
这里改成按 2 字词块做子串匹配（`instr`），用"命中几个词块"当相关性：
中文不需要词边界，子串反而更准。代价是一次全表扫描，资料库是几百份文件、
百万字量级，实测 40ms 上下，比一次模型调用便宜三个数量级。

三条边界：
  1. **只读**：这里不改任何表。
  2. **不出错**：任何异常都退化成"没有资料"，不能让问答因为资料库坏了而失败。
  3. **不冒充**：命中几条就报几条，一个词块碰上的不算相关（见 _MIN_HIT）。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 一次给模型看几份文件。多了它只会挑第一份看，剩下的白占上下文。
DOC_LIMIT = 4
# 词块最多用几个：SQL 里每个词块一个 instr，太多会把一条查询拉长到几百毫秒。
MAX_TERMS = 10
# 片段左右各取多少字。太短看不出上下文，太长会把提示词挤爆。
SNIP = 60


def _terms(q: str, terms: list[str] | None = None) -> list[str]:
    """挑出用来做子串匹配的词块。

    优先用调用方给的（kb 那边已经切好 2 字词块），没有就自己从问题里切。
    单字一律不要：一个"学"字能命中资料库里九成的文件，那不叫检索。
    """
    out: list[str] = []
    for t in (terms or []):
        t = (t or "").strip().lower()
        if len(t) < 2 or t in out:
            continue
        out.append(t)
        if len(out) >= MAX_TERMS:
            break
    if out:
        return out
    # 没给词块：按标点切，再切 2 字滑窗，行为和 kb.terms_of 一致
    text = re.sub(r"[\s，,。.？?！!；;：:、/\\|（）()\[\]【】<>《》\"'“”‘’]+", " ", q or "")
    for chunk in text.split():
        chunk = chunk.lower()
        if len(chunk) < 2:
            continue
        if len(chunk) == 2:
            cand = [chunk]
        else:
            cand = [chunk[i:i + 2] for i in range(len(chunk) - 1)]
        for t in cand:
            if t not in out:
                out.append(t)
            if len(out) >= MAX_TERMS:
                return out
    return out


def _min_hit(n_terms: int) -> int:
    """命中几个词块才算"这份文件真的在讲这件事"。

    一个词块（"军训"）时，命中它就是全部；两个词块时只中一个往往是巧合
    （问"有没有补课"，文档里的"补充式"里就有"补"）；词块越多要求越高。
    文件名直接写着这件事的，可以放宽到 1——"《助学金评审办法》"就算正文
    只出现一次"助学"，它也是在讲助学金。
    """
    if n_terms <= 1:
        return 1
    if n_terms <= 4:
        return 2
    return 3


def search(store, q: str = "", terms: list[str] | None = None,
           limit: int = DOC_LIMIT, chat_key: str | None = None,
           blocked: set[str] | None = None) -> list[dict[str, Any]]:
    """在资料库正文里找和问题相关的文件，返回按相关度排好的几份。

    返回每项：att_id / filename / ext / sent_at / chat_name / chat_id /
    page / snippet / text / score / hit_terms / gone。
    `text` 是片段，给上层做"日期是否在原文里"的体检用（和聊天命中的字段对齐）。
    """
    terms = _terms(q, terms)
    if not terms:
        return []
    need = _min_hit(len(terms))
    expr = " + ".join(["(instr(lower(t.text), ?) > 0)"] * len(terms))
    # SQL 只筛"至少中一个词块"，真正的门槛在下面按文件名再放宽一次：
    # 文件名就叫《助学金评审办法》的，正文里只出现一次"助学"也算相关。
    # 门槛写死在 SQL 里就没法放宽了，只能把这类文件整份丢掉。
    sql = (
        "SELECT * FROM ("
        "  SELECT t.att_id AS att_id, " + expr + " AS n, t.chars AS chars,"
        "         a.filename AS filename, a.is_expired AS is_expired,"
        "         m.sent_at AS sent_at, m.id AS message_id,"
        "         c.id AS chat_id, c.name AS chat_name, c.chat_key AS chat_key"
        "    FROM file_text t"
        "    JOIN attachment a ON a.id = t.att_id"
        "    JOIN message m ON m.id = a.message_id"
        "    JOIN chat c ON c.id = m.chat_id"
        "   WHERE t.chars > 0"
        ") WHERE n >= 1"
    )
    args: list[Any] = list(terms)
    # 被拉黑的群（家人、私聊）在问答里连证据都不该出现——和聊天检索同一个口径，
    # 否则"屏蔽了还是能被问出来"，屏蔽就成了摆设。
    where: list[str] = []
    if blocked:
        where.append("chat_key NOT IN (%s)" % ",".join("?" * len(blocked)))
        args.extend(sorted(blocked))
    if chat_key:
        where.append("chat_key = ?")
        args.append(chat_key)
    if where:
        sql += " AND " + " AND ".join(where)
    sql += " ORDER BY n DESC, sent_at DESC LIMIT 60"

    try:
        rows = [dict(r) for r in store.conn().execute(sql, args)]
    except Exception:                                    # noqa: BLE001
        return []                                        # 资料库坏了不该拖垮问答

    if not rows:
        return []
    # 文件名命中是强信号：问"助学金"，《助学金评审办法.docx》比一份正文里
    # 顺带提了一句助学金的名单更可能是答案。
    kept: list[dict[str, Any]] = []
    for r in rows:
        name = (r.get("filename") or "").lower()
        r["name_hit"] = sum(1 for t in terms if t in name)
        r["score"] = round(float(r["n"]) + 1.5 * r["name_hit"], 2)
        # 相关性下限：问"调课通知"时，库里一堆《关于…的通知》只中了"通知"
        # 这一个词块，把它们当证据等于让模型拿无关文件编答案。
        # 词块多的长问题还有一层：只中三四个零散词块（"计算""流程"）在
        # 几百万字里是必然发生的，要求过半、或至少中 4 个、或文件名就占一半。
        ratio = float(r["n"]) / max(1, len(terms))
        name_ratio = float(r["name_hit"]) / max(1, len(terms))
        # 文件名占了一半以上词块的，正文命中可以少一个：名字就叫
        # 《助学金评审办法》的文件，正文里只提一次"助学"也是在讲它。
        if r["n"] < need and name_ratio < 0.5:
            continue
        if len(terms) >= 5 and r["n"] < 4 and ratio < 0.5 and name_ratio < 0.5:
            continue
        kept.append(r)
    rows = kept
    if not rows:
        return []

    rows.sort(key=lambda r: (-r["score"], -(r["sent_at"] or 0)))
    picked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows:
        # 同一个文件可能在几个群里各发过一次：只留最新的那份，
        # 列四遍同样的正文对回答没有任何帮助。
        key = (r.get("filename") or "").strip()
        if key and key in seen:
            continue
        seen.add(key)
        picked.append(r)
        if len(picked) >= max(1, min(8, limit)):
            break

    out: list[dict[str, Any]] = []
    for r in picked:
        page, snip = _snippet(store, int(r["att_id"]), terms)
        if not snip:
            continue
        name = r.get("filename") or "附件"
        out.append({
            "att_id": int(r["att_id"]),
            "filename": name,
            "ext": name.rsplit(".", 1)[-1].lower() if "." in name else "",
            "sent_at": int(r.get("sent_at") or 0),
            "chat_name": r.get("chat_name") or "",
            "chat_id": int(r.get("chat_id") or 0),
            "page": page,
            "snippet": snip,
            "text": snip,          # 与聊天命中的字段对齐，供 qa.validate 用
            "score": r["score"],
            "hit_terms": int(r["n"]),
            "chars": int(r.get("chars") or 0),
            "gone": bool(r.get("is_expired")),
            "src": "file",
        })
    return out


def _snippet(store, att_id: int, terms: list[str]) -> tuple[int, str]:
    """从这份文件里挑一段最能说明问题的正文，顺带给出页码。

    按"这一页命中几个词块"挑页，而不是取正文开头：长文档开头是封面和目录，
    贴给用户看等于没贴。同一页里再从第一个命中词前后各取几十字。
    """
    try:
        row = store.conn().execute(
            "SELECT pages, text FROM file_text WHERE att_id=?", (int(att_id),)).fetchone()
    except Exception:                                    # noqa: BLE001
        return 0, ""
    if not row:
        return 0, ""
    pages: list[dict[str, Any]] = []
    try:
        pages = json.loads(row["pages"] or "[]") or []
    except (ValueError, TypeError):
        pages = []
    if not pages:
        pages = [{"page": 1, "text": row["text"] or ""}]

    best: tuple[int, int, str] | None = None
    for pg in pages:
        body = str(pg.get("text") or "")
        if not body:
            continue
        low = body.lower()
        n = sum(1 for t in terms if t in low)
        if not n:
            continue
        pos = min([low.find(t) for t in terms if low.find(t) >= 0] or [0])
        start = max(0, pos - SNIP // 2)
        frag = re.sub(r"\s+", " ", body[start:start + SNIP * 2]).strip()
        if best is None or n > best[0]:
            best = (n, int(pg.get("page") or 1), frag)
    if best is None:
        # 只在整段拼接文本里命中（分页信息缺失的文档）：退回全局找一次
        body = re.sub(r"\s+", " ", row["text"] or "")
        low = body.lower()
        pos = min([low.find(t) for t in terms if low.find(t) >= 0] or [0])
        if not body:
            return 0, ""
        return 0, body[max(0, pos - SNIP // 2):max(0, pos - SNIP // 2) + SNIP * 2].strip()
    return best[1], best[2]


def stats(store) -> dict[str, Any]:
    """资料库可检索的规模。给设置页/诊断用，也让"搜不到"能有个参照。"""
    try:
        row = store.conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(chars),0) AS c"
            "  FROM file_text WHERE chars>0").fetchone()
    except Exception:                                    # noqa: BLE001
        return {"files": 0, "chars": 0}
    return {"files": int(row["n"] or 0), "chars": int(row["c"] or 0)}
