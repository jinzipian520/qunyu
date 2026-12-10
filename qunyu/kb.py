"""本地知识库问答：从 7 万条群消息里找出答案，并指回它的出处。

**这不是聊天机器人。** 它先检索、再回答，答案里的每一句都必须能指回一条消息
或一份文件的正文。没配模型时它只做检索（"找依据"），配了模型才多一步
"把这几十段话归纳成一句"。

**两路证据。** 群里真正把话说死的往往是附件：消息只写一句"见附件"，
申请条件、报到时间、名单都在《…办法.docx》《…手册.pdf》里。只搜消息，
用户问"助学金要什么材料"就只能得到"没有明确说明"。所以检索同时走
聊天记录（FTS5 + bm25）和资料库正文（library.py，按词块子串匹配），
两路结果分别标注来源，模型和界面都能看出"这句话是从哪儿来的"。

**为什么用 BM25 而不是向量。** 校园群的消息有三个特点：短、碎、专有名词多
（课名、楼名、老师名、表名）。这类查询里关键词命中的准确率比语义相似度高，
而且 FTS5 自带 `bm25()`，7 万条几毫秒 —— 不需要额外模型、不需要联网、
不需要把聊天记录算成向量传到别处。真正需要语义的"意思相近但用词不同"
目前答不好，这是已知边界，界面上会说明。

**分词必须和索引一致。** 索引侧（normalize.tokenize）用的是「中文双字 bigram
+ 拉丁词」，查询侧如果直接扔一整句进去，FTS5 会把整句当一个短语，永远命不中。
所以这里先把问题拆成词块，再按同样的规则切成 bigram，块与块之间是 AND、
块内是 OR —— "转专业的条件" 变成 `(转专 OR 专业) AND (条件)`。

**口语疑问词不是检索词。** "军训啥时候开始"里的"啥时候"如果当 AND 条件，
就会去原文里找"时候"两个字 —— 可真正回答这个问题的通知写的是"定于 12 月 9 日
上午 11:00"。这类词只说明**问的是哪一类信息**（时间/地点），应该变成
"给带日期的消息加分"，而不是"必须包含这几个字"。先摘意图、再用意图排序，
这是"AI 答得上来"和"AI 只能说没找到"的分水岭。

**召回不够就逐级放宽。** 三个词块 AND 在一起常常只剩两三条，答案往往就在
被筛掉的那批里。少于 4 条时按"前 k 块"逐步放宽（k 从大往小），
并把放宽这件事告诉界面（`relaxed`），不假装一搜就中。
"""

from __future__ import annotations

import re
import time
import unicodedata
from typing import Any

from .normalize import tokenize
from . import qa
from . import library
from . import universe

# 疑问词/语气词：它们不携带检索信息，留着只会让 AND 条件变严。
# 「什么时候/几号/地点」这类也在这里：摘掉之后由 intents_of() 单独记成意图，
# 否则它们会去原文里逐字匹配"时候""地点"，把真正的通知筛掉。
_STOP = (
    "请问", "问一下", "想问", "帮我", "查一下", "找一下", "告诉我", "想问问",
    "怎么样", "怎么办", "怎么", "怎样", "如何", "什么", "哪些", "哪个",
    "哪里", "哪儿", "多少", "多久", "为什么", "是否", "是不是", "有没有",
    "能不能", "可不可以", "关于", "有关", "一下",
    "什么时候", "啥时候", "多会儿", "几号", "哪天", "哪天儿", "多少号",
    "几点", "何时", "日期", "时间", "在哪里", "在哪儿", "在哪", "地点", "地址",
    "吗", "呢", "吧", "啊", "呀",
)
_TIME_Q = ("什么时候", "啥时候", "多会儿", "几号", "哪天", "多少号",
           "几点", "何时", "多久", "日期", "时间", "几时")
_PLACE_Q = ("在哪里", "在哪儿", "在哪", "哪里", "哪儿", "地点", "地址",
            "什么地方", "哪个教室", "哪个楼")
_SPLIT = re.compile(r"[\s，,。.？?！!；;：:、/\\|（）()\[\]【】<>《》\"'“”‘’]+")

# 「今天几号」「现在几点」不是在问聊天记录，是在问这台电脑的钟。
# 以前这类问题照样走检索：翻出"今天是周四""现在10点了"这种旧消息，
# 再交给模型归纳 —— 模型只能照着旧消息答，于是把三个月前的日期当成今天
# （实测把 12 月 10 日答成"2026 年 6 月 8 日，星期一"）。时间基准问题
# 必须直答，不检索、不花 token、不给出处。
_CLOCK_Q = re.compile(
    r"^(?:请问|问一下|帮我看看|告诉我)?"
    r"(?:现在|今天|当前|这会儿|此刻|今儿|今日)?"
    r"(?:是|已经|到)?"
    r"(?:几号|几月几号|几月几日|多少号|星期几|周几|礼拜几|"
    r"几点|几点了|几点钟|什么时间|什么日期|什么日子|哪一天|日期|时间|几时)"
    r"(?:了|啊|呢|呀|来着)?$"
)


def clock_answer(q: str) -> str | None:
    """问的是"今天几号/现在几点"就直接读系统时钟，返回一句人话。

    不是这类问题返回 None，交回原来的检索流程。判断用整句匹配：
    "今天几号考试"含额外内容，不匹配，仍然走检索（那才是真的在问消息）。
    """
    import datetime

    s = _SPLIT.sub("", q or "")
    if not s or not _CLOCK_Q.match(s):
        return None
    now = datetime.datetime.now()
    wk = "一二三四五六日"[now.weekday()]
    hm = f"{now.hour}:{now.minute:02d}"
    if "点" in s or "几时" in s:
        return f"现在是 {hm}。"
    if "星期" in s or "周" in s or "礼拜" in s:
        return f"今天是 {now.year}年{now.month}月{now.day}日，星期{wk}。"
    if "日期" in s or "几号" in s or "几日" in s or "多少号" in s or "哪一天" in s:
        return f"今天是 {now.year}年{now.month}月{now.day}日，星期{wk}。"
    return f"今天是 {now.year}年{now.month}月{now.day}日，星期{wk}，现在 {hm}。"

# 时间表达：有它才可能回答"什么时候"。宁可宽一点——多给一条带日期的消息，
# 模型顶多多看一行；漏掉那条写着"定于 12 月 9 日"的通知，就永远答不上来。
# 绝对时间表达（几月几号、几点）比"明天"更可信：一条两个月前的消息说
# "明天军训"，换算出来是过去的事；而"定于 12 月 9 日"不管哪天看都成立。
_DT_ABS = re.compile(
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|\d{4}\s*[-/年.]\s*\d{1,2}"
    r"|\d{1,2}\s*[:：]\s*\d{2}"
    r"|\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分|\s*半)?"
)
_DT = re.compile(
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|\d{4}\s*[-/年.]\s*\d{1,2}"
    r"|\d{1,2}\s*[:：]\s*\d{2}"
    r"|(?:本|下|上|这)?周[一二三四五六日天]"
    r"|今天|明天|后天|大后天|昨天|今晚|明晚"
    r"|\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分|\s*半)?"
    r"|上午|下午|晚上|中午|早上"
)
# 通知/安排类措辞：和日期一起出现时，基本就是"官方答案"那一句
_ARRANGE = re.compile(r"定于|定在|安排|通知|将于|届时|举行|开展|调整为|改为|"
                      r"开始时间|集合|报到|截止")
_PLACE_HINT = re.compile(r"[楼馆厅室场]|教室|广场|操场|地点|地址|校区|集合|报到")
# 群发通知的样子：带【】、以"各位/大家好"开头、说"通知/招募/公示/接龙"。
# 用来判断"紧接着的那条"是回话还是又一条公告。
_BROADCAST = re.compile(r"【|】|通知|招募|公示|报名|接龙|各位|大家好|收到请回复")


def terms_of(q: str) -> list[list[str]]:
    """把问题拆成「词块 → 检索词」两层。"""
    text = unicodedata.normalize("NFKC", q or "")
    for w in sorted(_STOP, key=len, reverse=True):
        text = text.replace(w, " ")
    blocks: list[list[str]] = []
    for chunk in _SPLIT.split(text):
        chunk = chunk.strip()
        if not chunk:
            continue
        toks = []
        for t in tokenize(chunk):
            t = t.strip()
            if not t:
                continue
            # 单字只在整块只有一个字时才留：中文单字命中率太低，
            # "证书"能搜出"证"，那等于没筛
            if len(t) == 1 and len(chunk) > 1:
                continue
            toks.append(t)
        if toks:
            # 整块都是单字（"算""办""交"）时直接丢掉：这种块做 AND 条件
            # 不增加精度，只会把结果筛没——问"学分怎么算"时留下的"算"
            # 就是这种，它让一条本来能命中的消息都搜不到。
            if all(len(t) == 1 for t in toks):
                continue
            blocks.append(toks)
    return blocks


def intents_of(q: str) -> dict[str, bool]:
    """问的是"什么时候"还是"在哪"。

    不参与检索，只参与排序——问题类型决定了哪条消息更像答案：
    问时间时，"定于 12 月 9 日"比"军训真累"有用得多。
    """
    t = unicodedata.normalize("NFKC", q or "")
    return {
        "time": any(w in t for w in _TIME_Q),
        "place": any(w in t for w in _PLACE_Q),
    }


def match_expr(blocks: list[list[str]]) -> str:
    """拼 FTS5 查询式。每个词都加引号，防止用户输入 `OR`/`NEAR` 改掉语义。"""
    def quote(t: str) -> str:
        return '"' + t.replace('"', '""') + '"'

    parts = []
    for toks in blocks:
        uniq = list(dict.fromkeys(toks))
        parts.append("(" + " OR ".join(quote(t) for t in uniq) + ")")
    return " AND ".join(parts)


def _query(store, expr: str, where: list[str], args: list[Any], pool: int) -> list:
    sql = (
        "SELECT m.id, m.text, m.sent_at, m.kind, m.chat_id, c.name AS chat_name,"
        "       p.display_name AS sender, bm25(message_fts) AS rank"
        "  FROM message_fts JOIN message m ON m.id=message_fts.rowid"
        "  JOIN chat c ON c.id=m.chat_id"
        "  LEFT JOIN participant p ON p.id=m.participant_id"
        f" WHERE {' AND '.join(['message_fts MATCH ?'] + where)}"
        " ORDER BY rank LIMIT ?"
    )
    return store.conn().execute(sql, [expr] + list(args) + [pool]).fetchall()


def _recall(store, blocks: list[list[str]], where: list[str], args: list[Any],
            pool: int) -> tuple[dict[int, Any], int, bool]:
    """按 AND 召回；不够就给前 k 块。返回 {id: row}、用了几块、是否放宽过。"""
    got: dict[int, Any] = {}
    used = len(blocks)
    try:
        for r in _query(store, match_expr(blocks), where, args, pool):
            got[int(r["id"])] = r
    except Exception:                                  # noqa: BLE001
        raise                                          # 交给上层给人话
    relaxed = False
    k = len(blocks)
    while len(got) < 4 and k > 1:
        k -= 1
        relaxed = True
        try:
            for r in _query(store, match_expr(blocks[:k]), where, args, pool):
                got.setdefault(int(r["id"]), r)
        except Exception:                              # noqa: BLE001
            break
        if len(got) >= 4:
            break
        used = k
    if relaxed:
        used = k
    return got, used, relaxed


def _scanned(store, chat_key: str | None) -> int:
    """这次检索覆盖了多少条消息。界面上要说"翻了多少"，不然像在黑箱里猜。"""
    sql = "SELECT COUNT(*) AS n FROM message m JOIN chat c ON c.id=m.chat_id WHERE m.is_noise=0"
    args: list[Any] = []
    if chat_key:
        sql += " AND c.chat_key=?"
        args.append(chat_key)
    try:
        return int(store.conn().execute(sql, args).fetchone()["n"])
    except Exception:                                  # noqa: BLE001
        return 0


def _attach_next(store, hits: list[dict[str, Any]], top: int = 8,
                 window: int = 1800) -> None:
    """给前几条命中补上"紧接着的那条消息"。

    群里问"宿舍几点关门"的不止一个人，答的只有一个——只按关键词召回，
    十条结果能凑出十个提问，却一条答案都没有。答案在问题后面那句里。
    这一步不改排序、只加一列 `next`，让模型（和用户）看得到上下文。

    两个护栏：超过 30 分钟的下一句多半已经换了话题；长且带"【/通知/招募/各位"
    的下一句是新发的通知，不是回话——把它当上下文塞给模型，只会让它答错题。
    """
    c = store.conn()
    for h in hits[:top]:
        try:
            r = c.execute(
                "SELECT m.text, m.sent_at, p.display_name AS sender"
                "  FROM message m LEFT JOIN participant p ON p.id=m.participant_id"
                " WHERE m.chat_id=? AND m.is_noise=0"
                "   AND (m.sent_at>? OR (m.sent_at=? AND m.id>?))"
                "   AND m.sent_at<=?"
                " ORDER BY m.sent_at, m.id LIMIT 1",
                (h["chat_id"], h["sent_at"], h["sent_at"], h["id"],
                 h["sent_at"] + window)).fetchone()
        except Exception:                              # noqa: BLE001
            continue
        if not r or not (r["text"] or "").strip():
            continue
        body = re.sub(r"\s+", " ", r["text"]).strip()
        if len(body) > 220:                            # 回话很少这么长
            continue
        if len(body) > 60 and _BROADCAST.search(body):  # 又是一条群发通知
            continue
        k = _dup_key(body)
        if k and k[:30] and k[:30] in _dup_key(h["text"] or ""):
            continue                                   # 同一份东西的重复
        h["next"] = {"text": body[:300], "sender": r["sender"] or "",
                     "sent_at": int(r["sent_at"])}


def search(store, q: str, limit: int = 8, pool: int = 400,
           chat_key: str | None = None, since: int | None = None,
           now: int | None = None, prev: str | None = None,
           with_docs: bool = True, with_ocr: bool = True) -> dict[str, Any]:
    """检索。返回命中片段 + 一个可以直接看的"答案"（不带模型）。

    `prev` 是上一轮的问题：追问（"那地点呢"）本身没有话题，
    不补上上一问，检索会跑去别的地方。补了之后检索用合并后的问题，
    回答仍然只针对这一问。

    `with_docs` 控制要不要同时翻资料库正文。默认翻——用户问的是"群里说过什么"，
    附件也是群里说的，只是更长更正式；把它排除在外，等于只答一半。

    `with_ocr` 控制"图里一张都没搜到时，要不要现场识别附近几张图"。
    识别一次约 2-4 秒，所以只在**没有别的图片证据**时才做，且只挑时间范围
    附近的几张。关掉它（测试、批量脚本）就退化成"只搜已识别的图"。
    """
    now = int(now or time.time())
    q = (q or "").strip()
    if len(q) < 2:
        return {"ok": False, "detail": "至少输入两个字", "hits": [], "answer": ""}
    # 读懂问题：意图 / 实体 / 时间范围 / 是不是追问
    ana = qa.analyze(q, now, prev, store)
    query = ana["q"] or q
    # 检索词用"剥掉时间表达"的那版：时间交给时间窗，留在词里只会让
    # "今天晚上有空吗"这种旧闲聊混进"昨天晚上有补课吗"的结果。
    # 剥完没词了（问句只有时间，比如"昨天"），退回原问题。
    blocks = terms_of(ana.get("q_terms") or query)
    if not blocks:
        blocks = terms_of(query)
    if not blocks:
        return {"ok": False, "detail": "这句话里没有可检索的词", "hits": [], "answer": "",
                "analysis": ana}
    # 问"会议"要能搜到"动员大会"：群里说的是具体名目，用户问的是类别。
    # 只加不减，原词仍排最前（见 qa.expand_terms）。这一扩对两路都生效——
    # 消息走 FTS，资料库走词块子串，都用同一份词表。
    blocks = [qa.expand_terms(b) for b in blocks]
    # 指代不明（"那个什么时候"）又没有上一问可接：直接问回去，比硬检索出一堆
    # 不相关的东西强。猜错了还答得很确定，是最伤信任的一种错。
    if ana.get("vague"):
        return {"ok": True, "q": q, "clarify": True,
                "answer": "你问的「那个」我看不出指哪件事。带上时间、人名或群名再说一次，"
                          "比如「上周的调课通知」或「张三的申请表」。",
                "hits": [], "terms": [], "chats": 0, "intent": {}, "relaxed": False,
                "blocks_used": 0, "blocks_total": len(blocks),
                "scanned": _scanned(store, chat_key), "now": now,
                "analysis": ana, "coverage": 0.0,
                "conflicts": {"conflict": False, "dates": [], "places": []},
                "confidence": 0.0}

    intent = intents_of(q)
    # 追问（"地点呢"）本身只有"地点"，话题里的"什么时候"在上一问里。
    # 这里要取并集：用 setdefault 的话，键已存在（值 False）就补不进来了，
    # 于是"地点呢"会丢掉时间意图，带日期的通知排不到前面。
    for k, v in (ana.get("intent") or {}).items():
        intent[k] = bool(intent.get(k)) or bool(v)
    where = ["m.is_noise=0"]
    args: list[Any] = []
    # 被拉黑的群（家人、私聊）连"问答能不能翻到"都不该参与：
    # 这一步是检索入口，漏在这里，前面的界面屏蔽就全白做了。
    blocked = getattr(store, "blocked", None) or set()
    if blocked:
        where.append("c.chat_key NOT IN (%s)" % ",".join("?" * len(blocked)))
        args.extend(sorted(blocked))
    if chat_key:
        where.append("c.chat_key=?")
        args.append(chat_key)
    if since:
        where.append("m.sent_at>=?")
        args.append(int(since))

    try:
        rows, used, relaxed = _recall(store, blocks, where, args, max(20, min(pool, 1000)))
    except Exception as exc:                      # noqa: BLE001
        # FTS 语法错误（用户输入了怪字符）不该 500，给一句人话
        return {"ok": False, "detail": f"检索式不对：{exc}", "hits": [], "answer": ""}

    scope = ana.get("scope")
    # 时间范围内单独再捞一次：bm25 是在全库里排的，"昨天"那几十条很容易被
    # 更早的高分词条挤出池子——光靠加分救不回来，必须单独按时间捞。
    if scope and scope.get("strict"):
        tw = where + ["m.sent_at>=?", "m.sent_at<?"]
        ta = list(args) + [int(scope["since"]), int(scope["until"])]
        for k in range(len(blocks), max(0, used - 1), -1):
            try:
                got = _query(store, match_expr(blocks[:k]), tw, ta, min(300, pool))
            except Exception:                      # noqa: BLE001
                break
            for r in got:
                rows.setdefault(int(r["id"]), r)
            if len(got) >= 4:
                break

    all_terms = [t for b in blocks for t in b]
    win = ana.get("window")
    ents = ana.get("entities") or []
    scored = []
    for r in rows.values():
        text = r["text"] or ""
        low = text.lower()
        hit = sum(1 for t in all_terms if t in low)
        cover = hit / max(1, len(all_terms))
        # bm25() 越小越相关，所以取负；再按"命中覆盖度"加权——
        # 只中一个 bigram 的长文，不该排在"整句都在"的短消息前面。
        score = -float(r["rank"]) + 6.0 * cover
        if _phrase_bonus(q, text):
            score += 4.0
        # 问的是时间/地点，就优先给"答案型"的消息：带日期、带"定于/安排"。
        # 这一层不做过滤只做排序——宁可把通知排前面，也不要把闲聊全删掉，
        # 因为有时候答案就是一句闲聊（"就明天啊"）。
        if intent["time"]:
            if _DT_ABS.search(text):
                score += 6.0
            elif _DT.search(text):
                score += 3.0
            if _ARRANGE.search(text):
                score += 2.0
        if intent["place"] and _PLACE_HINT.search(text):
            score += 2.5
        base = score            # 时间加权之前的分：用来判断"范围内这几条到底相关不相关"
        # 说了"上周/昨天/12月9日"：按消息**发送时间**分三档。
        # A 落在范围内；B 范围内的预告与余波（"明天补课"发在前一天、次日说"取消了"）；
        # C 完全在外。C 不是直接删——见下面配额那段。
        tb, tier = qa.time_bonus(int(r["sent_at"]), scope)
        score += tb
        # 正文里点到"这几天"的，要捞回来：通知往往前一天发（「定于12月9日
        # 上午11:00…」），按发送时间它落在 C 档，可它才是答案；而"这里不是
        # 选美大会"这种短句靠 bm25 反而排第一。判的是"说的是哪天的安排"，
        # 跟"哪天发的"分开算。
        if scope and qa.mentions_window(text, scope):
            score += 8.0
        # 点名提到了某个人/某个群：那条消息里出现得越全，越可能是答案。
        # 一条都没提到的人，靠 bm25 也可能排上来（比如同名的课程名），
        # 这里不删，只让"确实提到了"的排前面，覆盖度单独算给界面看。
        if ents:
            body = (text + " " + (r["chat_name"] or "")).lower()
            score += 2.0 * sum(1 for e in ents if e in body) / len(ents)
        scored.append((score, cover, r, tier, base))

    scored.sort(key=lambda x: -x[0])

    def make(score: float, cover: float, r) -> dict[str, Any]:
        return {
            "id": int(r["id"]), "text": (r["text"] or "")[:600],
            "sent_at": int(r["sent_at"]), "kind": r["kind"],
            "chat_name": r["chat_name"] or "", "chat_id": r["chat_id"],
            "sender": r["sender"] or "未知",
            "score": round(score, 2), "cover": round(cover, 2),
        }

    # 时间配额：范围内有 ≥2 条、且其中最好的一条**内容上也过得去**
    # （时间加权前的分不低于全局最高分的一半），才把范围外的压到一小撮。
    # 不设这道相关性门槛就会出事：问"昨天军训开会了吗"，范围内只有
    # "昨天30度"这种词碰上的闲聊，裁掉范围外那条真正的通知就答错了。
    in_win = sum(1 for s in scored if s[3] == "A")
    best_all = max((s[4] for s in scored), default=0.0)
    best_in = max((s[4] for s in scored if s[3] == "A"), default=0.0)
    trim = (bool(scope and scope.get("strict")) and in_win >= 2
            and best_all > 0 and best_in >= 0.5 * best_all)
    quota = max(1, limit // 4) if trim else limit
    kept_c = 0
    dropped = 0

    # 折叠"同一条消息的多个版本"：接龙每加一个人就整份重发，一份名单能刷出
    # 二十条几乎一样的消息。全列出来，用户会以为有二十个不同的答案——
    # 而真相是同一个答案出现了二十次。留最完整的那版，其余只计数。
    hits: list[dict[str, Any]] = []
    keys: list[str] = []
    for score, cover, r, tier, _base in scored:
        k = _dup_key(r["text"] or "")
        merged = False
        if k:
            for j, k2 in enumerate(keys):
                if k2 and (k in k2 or k2 in k):
                    if len(k) > len(k2):          # 这一版更完整，换掉短的
                        # 被换下来的那版也算"合并掉的一版"，否则计数会漏
                        also = (hits[j].get("also") or 0) + 1
                        hits[j] = make(score, cover, r)
                        hits[j]["also"] = also
                        keys[j] = k
                    else:
                        hits[j]["also"] = (hits[j].get("also") or 0) + 1
                    merged = True
                    break
        if not merged:
            if len(hits) >= limit:
                break
            if trim and tier == "C":
                if kept_c >= quota:
                    dropped += 1
                    continue
                kept_c += 1
            hits.append(make(score, cover, r))
            keys.append(k)

    _attach_next(store, hits)

    # 第二路证据：资料库正文。附件才是"把话说死"的那一份——消息里只有
    # "见附件"，条件、时间、名单都在文件里。这一路单独查、单独标注来源，
    # 不和消息混成一个列表：两者的可信度和"能不能点开看"都不一样。
    docs: list[dict[str, Any]] = []
    if with_docs:
        try:
            docs = library.search(store, query, terms=all_terms, limit=4,
                                  chat_key=chat_key, blocked=blocked)
        except Exception:                     # noqa: BLE001
            docs = []                         # 资料库坏了不该拖垮问答
        # 文件也带"发出来的时间"，但它不像通知那样过期：问"昨天"时，
        # 一份上个月的《评审办法》照样是答案。所以只做很小的加分，
        # 不套消息那套强/中/弱三档——那是用来压闲聊的，压文件只会误伤。
        if docs and scope:
            for d in docs:
                if qa.in_window(int(d["sent_at"]), scope):
                    d["score"] = round(d["score"] + 1.0, 2)
            docs.sort(key=lambda d: -d["score"])

    # 第三路：库里其他表（待办、事件、接龙、成员、文件、图片、对话）。
    # 这些问题的答案根本不在消息里——"这个月有哪些待办""张三是什么角色"——
    # 只翻消息就会答"没有找到"，而记录就在旁边一张表。
    facts: dict[str, Any] = {}
    try:
        facts = universe.search(store, query, terms=all_terms)
    except Exception:                     # noqa: BLE001
        facts = {}                        # 某张表坏了不该拖垮问答

    # 第四路：群里发过的**图片里的文字**。很多通知是截图，消息正文只有
    # "[图片]"，搜"补课""调课"永远搜不到——字在图里。这一路把 OCR 文字
    # 当原文用，但和消息分开列、单独标注，因为它可能认错字。
    pics: list[dict[str, Any]] = []
    ocr_note = ""
    if with_docs:                          # 和资料库同一个开关：都算"库里的东西"
        try:
            from . import gallery
            # 先取宽一点：命中的图可能只沾一个词（图里只写「上课」），
            # 排在几条「命中两个词」的调课通知后面，取 6 张正好把它挤掉——
            # 而它才是答案。取 20 张，靠下面的时间加分排序，再截到 8。
            pics = gallery.search_ocr(store, all_terms, limit=20, chat_key=chat_key)
        except Exception:                  # noqa: BLE001
            pics = []
        # 一张都没搜到、而且问的是某段时间：去把那段时间附近的图**现场识别**
        # 几张再搜一遍。不这么做，"图片进检索"就是句空话——库里 8 千多张图
        # 只有几十张识别过，答案很可能正躺在昨天那张没识别过的截图里。
        # 限时 3.5 秒（约 8 张）：后台同步循环每轮也在补 4 张，这里只是
        # "让这次提问多看一眼"，不该让用户干等半分钟。
        if not pics and scope and with_ocr:
            try:
                got = gallery.ocr_near(store, scope["since"], scope["until"],
                                       limit=10, budget=3.5)
                if got.get("done"):
                    pics = gallery.search_ocr(store, all_terms, limit=20,
                                              chat_key=chat_key)
                if got.get("tried"):
                    ocr_note = (f"识别了附近 {got['tried']} 张图"
                                + (f"，还有 {got['left']} 张没识别" if got.get("left") else ""))
            except Exception:              # noqa: BLE001
                pass                       # 识别失败不该拖垮问答，按没有图处理
        if pics and scope:
            # 时间分档同样适用，但**判据换成"图里说的是哪天"**：
            # 12-07 发的截图写着「12月9日补课」，按发送时间在窗口外，
            # 按内容时间正好是答案。两种都算，内容命中给更高的分。
            for p in pics:
                tb, _tier = qa.time_bonus(int(p["sent_at"]), scope)
                p["score"] = round(p["score"] + tb, 2)
                if qa.content_time_hit(p["text"], p["sent_at"], scope):
                    p["score"] = round(p["score"] + 8.0, 2)
                    p["in_scope"] = True
                else:
                    p["in_scope"] = qa.in_window(int(p["sent_at"]), scope)
            pics.sort(key=lambda x: -x["score"])
            pics = pics[:8]          # 排序完再截，答案里列 8 张够看了

    # 证据够不够：点名的实体出现了没有、原文之间有没有互相打架。
    # 这两个数交给上层（和界面），用来决定"能不能直接答"。
    # 覆盖度要按**两路合并**算：问"张三的申请表"，附件里写着张三，
    # 只按聊天记录算覆盖就会判成"没提到张三"，把一份真凭据否掉。
    ev_all = _ev_of(hits, docs, facts=facts, pics=pics)
    cover = qa.coverage_of(ents, ev_all)
    confl = qa.conflicts_of(hits, intent, query)
    top = max((h["score"] for h in hits), default=0.0)
    if docs:
        # 资料库的分数是"命中几个词块"，和消息的 bm25 不同量纲，
        # 折算一下再参与把握计算，避免文件命中反而把把握压低。
        top = max(top, min(12.0, max(d["score"] for d in docs) * 1.2))
    if pics:
        top = max(top, min(12.0, max(p["score"] for p in pics)))
    # 没有模型时也给一个把握：只看证据本身，不看结论。
    base = qa.validate({"conclusion": ""}, ev_all, coverage=cover, conflicts=confl,
                       relaxed=relaxed, top_score=top, scope=scope)

    # 时间范围用得怎么样，要能说清楚：范围内有几条、裁掉几条、
    # 一条都没有时是"那几天没聊"还是"数据没同步到那几天"。
    tinfo: dict[str, Any] | None = None
    content_kinds: list[str] = []
    if scope:
        # 窗口内到底有没有"这件事"的证据，三路一起看：
        #   ① 那几天群里说的话（消息发送时间落在窗口内）；
        #   ② 图里的字说的是这几天（12-07 的截图写着「12月9日补课」）；
        #   ③ 日程/待办的时间就是这几天（事件的 start_at = 12-09）。
        # 只看 ① 是最容易出错的做法：那几天没人说话，就答"没有"——
        # 而截图和日程明明都摆着。用户问"昨天有没有补课"，要的是有没有这回事，
        # 不是"昨天群里聊没聊过"。
        pic_in = sum(1 for p in pics if p.get("in_scope"))
        fwin = _facts_in_window(facts, scope)
        fact_in = len(fwin)
        # 窗口外、但**内容里写到这几天**的消息（12-08 那句「明天补课」）。
        # 它不算"范围内的消息"（那天确实没人说话），但它是"那天有这件事"的证据。
        msg_content = [h for h in hits
                       if qa.content_time_hit(h.get("text") or "",
                                              h.get("sent_at") or 0, scope)]
        empty = (in_win == 0 and pic_in == 0 and fact_in == 0 and not msg_content)
        tinfo = {"label": scope["label"], "strength": scope["strength"],
                 "since": scope["since"], "until": scope["until"],
                 "width": scope["width"], "in_window": in_win,
                 "pic_in": pic_in, "fact_in": fact_in,
                 "msg_content": len(msg_content),
                 "dropped": dropped, "empty": empty, "note": ""}
        if in_win == 0:
            content: list[str] = []
            if pic_in:
                content.append(f"{pic_in} 张图片里的文字")
            if fact_in:
                content.append(f"{fact_in} 条日程/待办")
            if msg_content:
                content.append(f"{len(msg_content)} 条消息里提到的日期")
            content_kinds = list(content)
            tinfo["note"] = _time_gap_note(store, scope, chat_key,
                                           has_other=bool(hits), content=content)
            # 问的那段时间一条消息都没有：列出来的都是范围外的，
            # 就算词碰得再准，也不能算"有把握地回答了这个问题"。
            # 但这几种情况不能这么判：①资料库里有对得上的文件（"昨天发的通知"
            # 常常就是那份附件本身）；②范围外有"定于这几天"的预告
            # （前一天发的「定于12月9日上午11:00开会」就是答案）；
            # ③图里写着这几天的事；④日程就定在这几天。
            # 一起否掉，就会出现"答对了却挂着 25% 把握"。
            pref = (bool(docs) or bool(content) or qa.prefigures(hits, scope)
                    or any(qa.content_time_hit(h.get("text") or "",
                                               h.get("sent_at") or 0, scope)
                           for h in hits))
            if not pref:
                base["confidence"] = min(base["confidence"], 0.25)
                base["low"] = True
                base["reasons"] = ([f"你问的「{scope['label']}」这段时间没有消息"]
                                   + list(base["reasons"]))[:3]
            elif docs and not content:
                tinfo["note"] += f"（资料库里另有 {len(docs)} 份文件提到，见下）"
        ana["time_hits"] = tinfo

    if tinfo and tinfo["note"]:
        # 有图片/日程指向这一天时，它们排在最前面（lead_pics），
        # 因为提示句说的就是"下面这几条说的是这一天"。
        lead = bool(content_kinds)
        if hits:
            head = f"更早的 {len(hits)} 条相关消息（不在「{tinfo['label']}」范围内）："
            ans = tinfo["note"] + "\n" + compose(q, hits, head=head, docs=docs,
                                                 facts=facts, pics=pics,
                                                 lead_pics=lead)
        elif docs or pics:
            ans = tinfo["note"] + "\n" + compose(q, hits, docs=docs, facts=facts,
                                                 pics=pics, lead_pics=lead)
        else:
            ans = tinfo["note"]
    else:
        ans = compose(q, hits, docs=docs, facts=facts, pics=pics)

    return {
        "ok": True,
        "q": q,
        "terms": all_terms,
        "hits": hits,
        "docs": docs,
        "facts": facts,
        "pics": pics,
        "ocr_note": ocr_note,
        "answer": ans,
        "chats": len({h["chat_id"] for h in hits}),
        "intent": intent,
        "relaxed": relaxed,
        "blocks_used": used,
        "blocks_total": len(blocks),
        "scanned": _scanned(store, chat_key),
        "now": now,
        "analysis": ana,
        "window": win,
        "time_scope": tinfo,
        "entities": ents,
        "miss_entities": [e for e in ents
                          if e and e not in qa._corpus(ev_all)],
        "coverage": base["coverage"],
        "conflicts": confl,
        "confidence": base["confidence"],
    }


def _dup_key(text: str) -> str:
    """判断"两条消息是不是同一件事"的键：去掉空白标点后的前 80 字。"""
    s = re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text or ""))
    return s[:80]


def _latest_at(store, chat_key: str | None = None) -> int:
    """库里最新一条消息的时间。用来区分"那几天没人说话"和"还没同步到那几天"。"""
    sql = ("SELECT MAX(m.sent_at) AS t FROM message m JOIN chat c ON c.id=m.chat_id"
           " WHERE m.is_noise=0")
    args: list[Any] = []
    if chat_key:
        sql += " AND c.chat_key=?"
        args.append(chat_key)
    try:
        return int(store.conn().execute(sql, args).fetchone()["t"] or 0)
    except Exception:                                  # noqa: BLE001
        return 0


def _facts_in_window(facts: dict[str, Any] | None,
                     scope: dict[str, Any] | None) -> list[dict[str, Any]]:
    """库里记录的时间落在窗口内的条目。

    这是"内容时间"最硬的信号：一条事件 `start_at=12-09 11:00` 就是
    "12-09 有事"的直接证据，和"12-09 那天群里有没有人说话"无关。
    只认事件、待办、接龙三类——文件、成员、群记录的 `at` 是"活动时间"，
    拿它当"事情发生时间"会误判。
    """
    if not scope:
        return []
    out: list[dict[str, Any]] = []
    for g in (facts or {}).get("groups") or []:
        if g.get("kind") not in ("event", "todo", "relay"):
            continue
        for it in g.get("items") or []:
            try:
                at = int(it.get("at") or 0)
            except (TypeError, ValueError):
                continue
            if at and qa.in_window(at, scope):
                out.append({"kind": g["kind"], "label": g["label"], **it})
    return out


def _time_gap_note(store, scope: dict[str, Any], chat_key: str | None = None,
                   has_other: bool = False,
                   content: list[str] | None = None) -> str:
    """范围内一条都没有时说清原因。

    这两种情况对用户的意义完全不同：真的那几天没人说话（认了），
    还是数据只同步到上个月（去点「立即同步」）。混成一句"没找到"最没用。

    `has_other=True` 表示范围外还有命中。这时不能再写"没有找到相关消息"——
    通知常常是**前一天发的**（"定于12月9日上午11:00…"），那天本身没人说话，
    可答案就在前一天那条里。写成"没找到"，下面却又答出 11:00 开会，
    用户只会觉得前后矛盾。

    `content` 是"内容指向这一天"的东西（图里的字、日程、待办）。有它的时候
    更要说清楚：**当天没人说话不等于当天没事**。用户问"昨天有没有补课"，
    最糟的回答是"昨天没有"——而截图里明明写着 12月9日补课。
    """
    label = scope["label"]
    latest = _latest_at(store, chat_key)
    if content:
        what = "、".join(content)
        return (f"「{label}」当天群里没有新消息，但有 {what}指向这一天"
                f"（下面这几条说的就是「{label}」的安排）：")
    if not latest:
        return f"库里还没有消息，回答不了「{label}」的情况。"
    if latest < int(scope["since"]):
        d = time.strftime("%Y-%m-%d", time.localtime(latest))
        return (f"「{label}」这段时间没有消息记录；库里最新一条是 {d}，"
                f"可能还没同步到最近的消息（点右上角「立即同步」试试）。")
    if has_other:
        return (f"「{label}」当天没有新消息；相关的是前后几天的，"
                f"其中可能就有「定于那天」的通知。")
    return f"「{label}」这段时间没有找到相关消息。"


def _phrase_bonus(q: str, text: str) -> bool:
    """整句（去标点后）原样出现，说明就是这一条，直接加分。"""
    def cut(s: str) -> str:
        return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", s or ""))
    q2 = cut(q)
    if len(q2) < 3:
        return False
    return q2 in cut(text)


def _ev_of(hits: list[dict[str, Any]] | None,
           docs: list[dict[str, Any]] | None,
           imgs: list[dict[str, Any]] | None = None,
           facts: dict[str, Any] | None = None,
           pics: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """把各路证据摊平成 qa 能体检的形状（只要有 text / sent_at / chat_id）。

    单独抽出来，是因为"日期是否出现在原文里""点名的实体有没有出现"这两项
    必须同时看消息和文件：答案里引的日期来自附件，只拿消息去比对，
    就会被判成编造，把一条正确答案否掉。图片同理——OCR 出来的文字和
    同一时段群聊都算原文，否则"图里写着 12月9日"会被判成编的。
    库里其他表的命中（待办、事件、接龙）也一并算进去：一条待办的截止日期
    本来就不在聊天原文里。
    `pics` 是"库里发过的图"（不是用户这次附的）：它的 OCR 文字同样是原文，
    不并进来的话，答"截图里写着 12月9日补课"会被体检判成编造。
    """
    ev: list[dict[str, Any]] = list(hits or [])
    for d in docs or []:
        ev.append({"text": d.get("text") or "", "sent_at": d.get("sent_at") or 0,
                   "chat_id": d.get("chat_id") or 0, "src": "file",
                   "filename": d.get("filename") or ""})
    for im in imgs or []:
        from . import gallery
        ev.append({"text": gallery.blob_text([im]), "sent_at": im.get("sent_at") or 0,
                   "chat_id": 0, "src": "image",
                   "filename": im.get("filename") or ""})
    for p in pics or []:
        ev.append({"text": p.get("text") or "", "sent_at": p.get("sent_at") or 0,
                   "chat_id": p.get("chat_id") or 0, "src": "pic",
                   "filename": ""})
    if (facts or {}).get("groups"):
        ev.append({"text": universe.text_of(facts), "sent_at": 0,
                   "chat_id": 0, "src": "fact", "filename": ""})
    return ev


def compose(q: str, hits: list[dict[str, Any]], head: str = "",
            docs: list[dict[str, Any]] | None = None,
            facts: dict[str, Any] | None = None,
            pics: list[dict[str, Any]] | None = None,
            lead_pics: bool = False) -> str:
    """把命中整理成一段"不用模型也能看"的话。

    刻意不做总结——没模型时的总结只能是"复读第一条"，那比直接列出来更差。
    这里给的是**能被核对的事实**：谁、在哪、什么时候、说了什么。
    `head` 用来换掉开头那句：问的时间段里一条都没有时，写"找到 8 条"会
    和上面那句"这段时间没消息"自相矛盾。
    `docs` 是资料库那一路：文件名 + 页码 + 一句原文，点开就能核。
    `facts` 是库里其他表（待办/事件/接龙/成员/文件/图片）那一路。
    `pics` 是群里发过的图片里的文字——单独一段，因为它可能认错字，
    不能混在群消息里当原话。
    """
    docs = docs or []
    pics = pics or []
    fact_lines = universe.lines(facts or {}, per_group=2)
    if not hits and not docs and not fact_lines and not pics:
        return "聊天记录、资料库和库里其他记录都没有找到。换个说法试试，或者到「消息」里按关键词搜。"
    import datetime
    def _pic_block() -> list[str]:
        out = [f"群里发过的图片（共 {len(pics)} 张，文字是识别出来的）："]
        for p in pics[:3]:
            when = datetime.datetime.fromtimestamp(p["sent_at"]).strftime("%Y-%m-%d")
            body = re.sub(r"\s+", " ", p.get("text") or "").strip()
            if len(body) > 90:
                body = body[:90] + "…"
            who = f"{p['sender']}发" if p.get("sender") else ""
            out.append(f"· {when}《{p['chat_name']}》{who}的图片：{body}")
        return out

    lines: list[str] = []
    # 有"指向这一天"的图片时，图片排在最前面：提示句说的是"下面这几条说的
    # 就是这一天的安排"，紧接着却是范围外的旧消息，读起来自相矛盾。
    if pics and lead_pics:
        lines.extend(_pic_block())
    if hits:
        also = sum(h.get("also") or 0 for h in hits)
        lines.append(head or (f"找到 {len(hits)} 条相关消息（来自 "
                              f"{len({h['chat_id'] for h in hits})} 个群）"
                              + (f"，另有 {also} 版内容重复的已合并" if also else "") + "："))
        for h in hits[:3]:
            d = datetime.datetime.fromtimestamp(h["sent_at"]).strftime("%Y-%m-%d")
            body = re.sub(r"\s+", " ", h["text"]).strip()
            if len(body) > 90:
                body = body[:90] + "…"
            lines.append(f"· {d}《{h['chat_name']}》{h['sender']}：{body}")
    elif (docs or pics) and not lead_pics:
        # 文案要说清是"哪一路"找到的：只说"下面这些地方有"，用户分不清
        # 那是文件还是别人发的截图，而这两者的可信度不一样。
        if docs and pics:
            tip = "聊天记录里没有直接提到，但下面的文件和图片有："
        elif docs:
            tip = "聊天记录里没有直接提到，但资料库里有这几份文件："
        else:
            tip = "聊天记录里没有直接提到，但群里发过的图片写着："
        lines.append(head or tip)
    # 图片单独一段、单独标注。字是 OCR 认出来的，可能错，用户要能点开核对。
    if pics and not lead_pics:
        lines.extend(_pic_block())
    if docs:
        if hits or pics:
            lines.append(f"资料库里有 {len(docs)} 份文件相关：")
        for d in docs[:3]:
            when = datetime.datetime.fromtimestamp(d["sent_at"]).strftime("%Y-%m-%d")
            pg = f"第{d['page']}页" if d.get("page") else ""
            body = re.sub(r"\s+", " ", d.get("snippet") or "").strip()
            if len(body) > 90:
                body = body[:90] + "…"
            lines.append(f"·《{d['filename']}》{pg}（{when} · {d['chat_name']}）：{body}")
    # 库里其他记录单独成段：它们的可信度和聊天原文不一样（待办是程序抽出来的，
    # 图片是识别出来的），混在一起列会让人以为都是群里原话。
    if fact_lines:
        if lines:
            lines.append("库里其他相关记录：")
        else:
            lines.append(head or "聊天记录和资料库里没有直接提到，但库里其他记录有：")
        lines.extend(f"· {x}" for x in fact_lines[:5])
    return "\n".join(lines)


# ────────────────────────────────────────────────────────── 交给模型归纳
_SYS = """你是校园群消息助手。下面是从这个用户的本地资料里按关键词检索出来的原始材料，
分五部分：
· 资料库原文（编号 F 开头）：群里发过的附件正文，比如通知、办法、手册、名单；
· 聊天记录（编号是数字）：群消息，每条前面有发送时间和所在群；有的消息下面有一行
"↳ 紧接着 …"，那是同一时间段里紧接着说的一句话，常常正是上一句问题（或通知）的补充；
· 库里其他记录：程序从群消息里整理出来的待办、事件、接龙、成员、文件、图片，
  它们**不是群里的原话**，引用时要说清是哪一类（"待办里有这么一条""接龙名单上有 28 人"）；
· 群里发过的图片（编号 P 开头）：别人发在群里的图，后面写的是图里识别出来的文字。
  文字是 OCR 认的，可能有个别错字；引用时说「某张图片里写着」，不要当成群里的原话；
· 用户附的图片：他这次提问带上的图，图里的文字（OCR）会写出来，看不到就明说看不到。

要求：
1. 只依据给出的材料回答。不要用你自己的常识补充，不要猜，不要编造时间地点。
2. 第一行必须以「结论：」开头，用一句话直接回答（带上关键时间/地点/人名）。\
如果这些材料里确实没有答案，就写「结论：聊天记录和资料库里都没有明确说明」。
3. 然后给 2-4 条要点，每条单独一行以「- 」开头，末尾标注依据：引用群消息写 [编号]，\
引用文件写《文件名》，引用群里的图片写 [P编号]。要点只写**事实**（时间、地点、人名、\
金额、要求），不要写"某人询问了什么""该信息发布在某个群"这类描述；没有值得列的就不要列。
4. 如果不同材料说法不一致，或有更新的通知推翻了旧的，单独一行以「注意：」开头\
（这一行不要再加「- 」，它不是要点），说明哪条更新、差多少（带上日期）。\
**文件正文的效力高于群消息**：文件里写了条件、时间、名单，就以文件为准；\
群里有人转述得不一样，用「注意：」指出，不要各写一半。
5. 不要复述问题，不要写"根据以上消息""综上所述"这类空话。全文不超过 200 字。
6. 用中文，把"明天""下周三"这种相对说法换算成具体日期（材料里给了发送时间）。
7. 结论里的每个日期、时间、人名都必须能在上面的材料里逐字找到。找不到就写\
「聊天记录和资料库里都没有明确说明」，不要用常识补齐，也不要把"发送时间"当成"活动时间"。
8. 证据只够回答一部分时，就只答那一部分，剩下的写「原文没写」。宁可少答一句，\
也不要为了完整而编。
9. 提示里说了用户问的是哪段时间时：那条范围内的消息才是答案，范围外的只能当背景。\
但"范围内一条消息都没有"**不等于**这件事没发生——通知往往是前一天发的\
（「定于12月9日上午11:00…」），也可能是一张截图（图里写着「12月9日补课」），\
还可能只记在日程里。这种情况就照这些材料回答，说清它是哪天发的、写在哪；\
**确实一点线索都没有**，才说这段时间没有记录。\
不要把"当天没人说话"写成"没有这回事"。
10. 材料里有资料库原文时，它是附件正文，比群消息正式，但**也可能只是"提到了相关词"\
而不是在回答这个问题**（问军训时间，手册里讲的是后勤保障）。文件确实写了这个问题的\
答案时才以文件为准；文件里没有对应内容，就照常用消息回答，不要因为"文件优先"硬套。\
文件可能是往年的（年份对不上）要在「注意：」里说明。
11. 写出来的是给用户看的答案，不是你的工作记录：不要提「提示」「材料」「编号」，\
不要写「请勿…」「不能依据…」这种叮嘱自己的话，也不要解释你是怎么排除某条消息的。\
**更不要描述检索过程**——「检索到…」「资料库里没有…」「文件里仅提及…」「以群消息为准」\
这些一律不写；文件没写答案就直接不提它，让界面自己去列那份文件。\
「注意：」只在两种材料确实说法不同（改了时间、换了地点、新旧通知打架）时才写，\
一句话说清是哪两件事、差在哪个日期；没有这种情况就不要写这一行。
12. 用户附了图片（「图1」「图2」）时，那是他这次提问的一部分，**优先回答图里的问题**，\
群里其他消息只作补充。图里能提供三种信息：谁在哪个群什么时候发的、同一时段群里说了什么、\
以及（本机装了 OCR 才有）图里的文字。**没有给"图里的文字"就是你没看到图**，\
这时只能按来源信息和前后群聊回答，绝对不要写"图片显示…""从图中可以看到…"，\
也不要猜图里是什么。引用了哪张图就写「图1」，不要写别的编号。"""


def _hint_lines(q: str, ana: dict[str, Any] | None,
                confl: dict[str, Any] | None,
                n_docs: int = 0, n_imgs: int = 0, n_pics: int = 0) -> str:
    """把"问题理解"的结果写成给模型的几句提示。

    这些提示不是装饰：模型看不到检索过程，不知道用户说的是哪段时间、
    点名了谁、原文里是不是有两个互相矛盾的日期。不告诉它，它就只能猜。
    """
    out: list[str] = []
    # 用户附了图，但图里没有文字层：得先说清楚"你看不到图"，
    # 否则模型会顺着"用户发了图"编一段图片描述——那是最难被发现的一种错。
    if n_imgs:
        out.append(f"（用户这次附了 {n_imgs} 张图，见下面「用户附的图片」。"
                   f"有「图里的文字」的按文字回答；没有的那几张你看不到内容，"
                   f"只能按群、发送人、时间和前后群聊说，不要描述图里有什么。）")
    # 资料库这一路命中了几份，但"命中"不等于"回答了问题"：模型不知道这件事，
    # 一旦文件里没写答案，它就会说成"资料库里什么都没有"——而界面上明明
    # 列着那份文件，两句话互相打脸。这一段不依赖 ana，所以放在最前面。
    if n_docs:
        out.append(f"（另外检索到 {n_docs} 份资料库文件，排在最前面。它们可能只是"
                   f"提到了这个词、也可能不是今年的。文件里确实写着答案就用文件答；"
                   f"文件里没写，就说这份文件里没有，不要说成「资料库里什么都没有」。）")
    if not ana:
        return ("\n".join(out) + "\n") if out else ""
    if ana.get("followup"):
        out.append(f"（这是接着上一问说的：上一问是「{ana.get('prev')}」。"
                   f"这一问只问「{ana.get('raw')}」，回答只针对这一点，"
                   f"不要重复上一问的整段答案。）")
    win = ana.get("window")
    if win:
        out.append(f"（用户问的时间范围是「{win['label']}」。"
                   f"如果原文里的时间对不上这个范围，要在「注意：」里说明。）")
    th = ana.get("time_hits") or {}
    if th.get("label"):
        # 要分清"消息哪天发的"和"事情哪天办的"：问"昨天有军训会议吗"，
        # 答案常常是前天发的那句"定于明天上午11点"。只写"范围外的只作背景"，
        # 模型就会把这条真正的答案当成背景，答成"昨天没有会议记录"。
        if th.get("empty"):
            out.append(f"（这次检索在「{th['label']}」范围内**一条消息都没有**，"
                       f"下面列出的都是该范围之外的消息。不要拿它们冒充这段时间发生的事；"
                       f"但如果其中一条正是这段时间的**预告或后续**（前一天发的"
                       f"「明天上午开会」、第二天说的「昨晚取消了」），要说清它是哪天发的、"
                       f"说的是哪天的安排。）")
        else:
            out.append(f"（下面 {th.get('in_window')} 条落在「{th['label']}」范围内。"
                       f"范围外的消息也可以当答案——只要它说的是这段时间发生的事"
                       f"（前一天发的「明天上午开会」正是这一天的会）。"
                       f"要分清「哪天发的」和「哪天办的」。）")
    ents = ana.get("entities") or []
    if ents:
        out.append("（用户点名提到了 " + "、".join(f"「{e}」" for e in ents) +
                   "，回答必须和它对应；原文里没有这个人/这个群，就说没有。）")
    if (confl or {}).get("conflict"):
        out.append("（原文里出现了 " + "、".join(confl.get("dates") or []) +
                   " 等不同日期。判断哪个是最终生效的，并单独用「注意：」说明差异，"
                   "不要把两个日期混在一句结论里。）")
    return ("\n".join(out) + "\n") if out else ""


def evidence(hits: list[dict[str, Any]], limit: int = 16, per_chat: int = 4,
             budget: int = 6000) -> list[dict[str, Any]]:
    """挑出要给模型看的那些条。

    不是简单取前 N 条：一个热闹的群里能刷出十条近似消息，全给模型，
    等于用一个群的声音替所有群说话。所以按群限额，并且卡总字数——
    模型上下限不一样，宁少勿滥，剩下的仍在下面的"依据"里可查。
    """
    out: list[dict[str, Any]] = []
    seen_chat: dict[int, int] = {}
    used = 0
    for h in hits:
        cid = h["chat_id"]
        if seen_chat.get(cid, 0) >= per_chat:
            continue
        body = re.sub(r"\s+", " ", h["text"] or "").strip()
        if not body:
            continue
        if used + len(body) > budget and out:
            continue
        out.append(dict(h, text=body[:500]))
        used += len(body)
        seen_chat[cid] = seen_chat.get(cid, 0) + 1
        if len(out) >= limit:
            break
    return out


def parse_answer(text: str) -> dict[str, Any]:
    """把模型那段话拆成「结论 / 要点 / 注意」。

    用固定标记解析而不是要求 JSON：小模型对 JSON 的服从度很差，一旦少个引号
    整段就废了；而"结论："这种标记即使写歪了，最坏也只是退化成整段显示。
    模型爱加 `**加粗**`，界面上不渲染 markdown，所以先剥掉，免得显示成星号。
    """
    conclusion = ""
    points: list[str] = []
    caveat = ""
    rest: list[str] = []
    cleaned = (text or "").replace("**", "").replace("`", "")
    for raw in cleaned.splitlines():
        s = raw.strip()
        if not s:
            continue
        # 先剥掉列表符号再认标记：模型常写成「- 注意：…」，
        # 按顺序判断的话会被当成一条普通要点，界面上就少了那个黄色提示。
        body = re.sub(r"^[-·•*—]\s*", "", s)
        bullet = body != s
        if body.startswith("结论") and ("：" in body[:5] or ":" in body[:5]):
            conclusion = re.split(r"[：:]", body, maxsplit=1)[-1].strip()
        elif body.startswith("注意") and ("：" in body[:4] or ":" in body[:4]):
            caveat = re.split(r"[：:]", body, maxsplit=1)[-1].strip()
        elif bullet:
            if body:
                points.append(body)
        elif not conclusion:
            conclusion = body
        else:
            rest.append(body)
    if not conclusion:                       # 完全没按格式写，也不要丢内容
        conclusion = re.sub(r"\s+", " ", cleaned).strip()[:300]
    # 拆完再过一道"去自言自语"：模型会把提示词里的要求（"范围外只能当背景"、
    # "请勿把 12月8日的班会当成昨天的"）当成材料一起复述出来，界面上就成了
    # 一段它跟自己的对话。删句不改写，编号只留界面上点得动的 [数字]。
    pts = [qa.tidy(p, fallback=False) for p in points[:5]]
    pts = [p for p in pts if p]
    raw_concl = (conclusion or "").strip()
    concl = qa.tidy(raw_concl, fallback=False)
    if not concl and raw_concl:
        # 结论整句都是"我查了什么"（"聊天记录和资料库里都没有明确说明…"），
        # 但要点里往往正写着答案。这时拿第一条要点顶上，绝不能塞一句
        # "都没有明确说明"——那会和下面"定于12月9日上午11:00"直接打架。
        concl = pts[0] if pts else "没有找到相关记录。"
        if pts and pts[0] == concl:
            pts = pts[1:]              # 顶上去了就别再重复列一遍
    return {
        # 本来就没写结论（空回复）时保持空，别凭空造一句。
        "conclusion": concl,
        "points": pts,
        "caveat": qa.tidy_caveat(caveat),
        "extra": " ".join(rest)[:400],
    }


def prompt_of(q: str, hits: list[dict[str, Any]],
              intent: dict[str, bool] | None = None,
              ana: dict[str, Any] | None = None,
              confl: dict[str, Any] | None = None,
              docs: list[dict[str, Any]] | None = None,
              imgs: list[dict[str, Any]] | None = None,
              facts: dict[str, Any] | None = None,
              pics: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """把检索结果拼成给模型的 messages。

    抽出来是因为现在有两条路：一次性拿完整答案，和流式逐字吐。
    两条路的提示词必须一模一样，否则"同一次提问，流式和普通模式给出两个答案"。

    资料库原文排在聊天记录前面：模型对开头的东西看得更仔细，而文件是
    "把话说死"的那一份。每条都带文件名和页码，答案里才引得出处。
    """
    import datetime

    now = datetime.datetime.now()
    ev = evidence(hits)
    doc_lines: list[str] = []
    for i, d in enumerate((docs or [])[:6], 1):
        day = datetime.datetime.fromtimestamp(int(d.get("sent_at") or 0)).strftime("%Y-%m-%d")
        pg = f"第{d['page']}页 " if d.get("page") else ""
        doc_lines.append(f"[F{i}] 《{d['filename']}》{pg}（{day} 发在《{d['chat_name']}》）："
                         f"{(d.get('snippet') or d.get('text') or '')[:400]}")
    lines = []
    for i, h in enumerate(ev, 1):
        d = datetime.datetime.fromtimestamp(h["sent_at"]).strftime("%Y-%m-%d %H:%M")
        lines.append(f"[{i}] {d} 《{h['chat_name']}》{h['sender']}：{h['text'][:500]}")
        nxt = h.get("next")
        if nxt:
            lines.append(f"     ↳ 紧接着 {nxt['sender'] or '某人'}：{nxt['text'][:300]}")
    ask = ""
    if intent and intent.get("time"):
        ask = "（用户问的是时间，优先找明确写了几月几日或几点的那条。）\n"
    elif intent and intent.get("place"):
        ask = "（用户问的是地点，优先找写了楼名、教室、地点的那条。）\n"
    elif intent and intent.get("person"):
        ask = "（用户问的是谁负责，优先找写了负责人、联系人、@某人的那条。）\n"
    elif intent and intent.get("amount"):
        ask = "（用户问的是钱或人数，优先找写了金额、人数、收费的那条。）\n"
    elif intent and intent.get("how"):
        ask = "（用户问的是流程，按原文里的步骤顺序答，不要补原文没有的步骤。）\n"
    hints = _hint_lines(q, ana, confl, n_docs=len(docs or []),
                        n_imgs=len(imgs or []), n_pics=len(pics or []))
    body = f"问题：{q}\n{hints}{ask}"
    if imgs:
        from . import gallery
        body += ("\n用户附的图片（共 %d 张，这是他这次提问的一部分，不是背景）：\n"
                 % len(imgs)) + "\n".join(gallery.prompt_lines(imgs))
    # 群里发过的图片：OCR 出来的文字。单列一段并写明"识别结果"，
    # 否则模型会把它当成谁在群里说过的话来引用——而它可能认错了字。
    if pics:
        plines = []
        for i, p in enumerate(pics[:4], 1):
            d = datetime.datetime.fromtimestamp(int(p["sent_at"])).strftime("%Y-%m-%d %H:%M")
            who = f"{p['sender']} " if p.get("sender") else ""
            plines.append(f"[P{i}] {d} 《{p['chat_name']}》{who}发的图片，"
                          f"图里的文字：{(p.get('text') or '')[:400]}")
        body += ("\n群里发过的图片（共 %d 张。文字是 OCR 识别出来的，可能有个别错字，"
                 "引用时说「某张图片里写着」，不要当成群里的原话）：\n"
                 % len(pics)) + "\n".join(plines)
    if doc_lines:
        body += f"\n资料库原文（共 {len(doc_lines)} 份文件）：\n" + "\n".join(doc_lines)
    # 库里其他表的命中：待办、事件、接龙、成员、文件、图片。
    # 单列一段并写明"这是库里整理过的记录，不是群里的原话"——否则模型会
    # 把一条待办当成某人在群里说过的话来引用。
    fact_lines = universe.lines(facts or {}, per_group=2)
    if fact_lines:
        body += ("\n库里其他记录（程序从群消息里整理出来的，不是原话，"
                 "引用时要说清是待办/事件/接龙/成员）：\n") + "\n".join(fact_lines)
    body += (f"\n聊天记录（共 {len(ev)} 条）：\n" + "\n".join(lines)) if lines \
        else "\n聊天记录：这次没有检索到相关的群消息。"
    user = body
    # 把"现在是几号"摆到模型眼前。少了这一行，它会把原文里最晚的那个日期
    # 当成今天，于是"上周的调课通知"被算成几周后；也会把三个月前的
    # "明天军训"照抄成未来时。原文里的日期一律是发送时间，参照系只能是这台机器。
    wk = "一二三四五六日"[now.weekday()]
    stamp = (f"当前时间：{now.year}-{now.month:02d}-{now.day:02d} "
             f"{now.hour:02d}:{now.minute:02d} 星期{wk}。"
             f"问题里的「今天/明天/昨天/上周/这周」都以这个时间为基准；"
             f"原文里的「今天」指的是它自己的发送日期，不是现在。\n\n")
    return [{"role": "system", "content": _SYS},
            {"role": "user", "content": stamp + user}]


def answer_stream(conf: dict[str, Any] | None, q: str, hits: list[dict[str, Any]],
                  intent: dict[str, bool] | None = None, timeout: int = 90,
                  ana: dict[str, Any] | None = None,
                  confl: dict[str, Any] | None = None,
                  cover: float = 1.0, relaxed: bool = False,
                  top_score: float = 0.0,
                  docs: list[dict[str, Any]] | None = None,
                  imgs: list[dict[str, Any]] | None = None,
                  facts: dict[str, Any] | None = None,
                  pics: list[dict[str, Any]] | None = None):
    """流式归纳。yield ("delta", 文本)；最后 yield ("done", 解析后的答案)。

    中途没配模型、没有原文、网络断了，都 yield ("error", 人话)。
    模型答完了但结论里的日期在原文里找不到，也走 error —— 上层会退回原文关键句，
    这比把一句编造的日期原样展示给用户强。

    `docs` 是资料库那一路的证据：只有文件命中、消息一条没有时，也该让模型答，
    不能因为"聊天记录为空"就当作没找到。`imgs` 是用户附的图，`facts` 是库里
    其他表（待办/事件/接龙/成员/文件/图片），同理。
    """
    ca = clock_answer(q)
    if ca:
        yield ("done", {"ok": True, "conclusion": ca, "points": [], "text": ca,
                        "used": 0, "clock": True})
        return
    docs = docs or []
    imgs = imgs or []
    has_facts = bool((facts or {}).get("groups"))
    if not hits and not docs and not imgs and not has_facts:
        yield ("error", "没有可供回答的原文片段")
        return
    from .agent import is_ready, stream_chat

    if not conf or not is_ready(conf):
        yield ("error", "还没配置模型（去「设置」里填 API Key）")
        return

    buf: list[str] = []
    for kind, payload in stream_chat(
            conf, prompt_of(q, hits, intent, ana, confl, docs, imgs, facts, pics),
            timeout=timeout):
        if kind == "delta":
            buf.append(payload)
            yield ("delta", payload)
        else:
            yield ("error", payload)
            return
    text = "".join(buf)
    if not text.strip():
        yield ("error", "模型什么也没说（可能是额度或网络问题），再问一次试试")
        return
    out = parse_answer(text)
    v = qa.validate(out, _ev_of(hits, docs, imgs, facts, pics), coverage=cover, conflicts=confl,
                    relaxed=relaxed, top_score=top_score,
                    scope=(ana or {}).get("scope"))
    if len(v["ungrounded"]) >= 2:
        yield ("error", qa.low_note(v))
        return
    out.update({"ok": True, "detail": "", "text": text,
                "used": len(evidence(hits)) + len(docs) + len(imgs), **v})
    if v["low"]:
        out["caveat"] = (out.get("caveat") + " " if out.get("caveat") else "") + \
            qa.low_note(v)
    yield ("done", out)


def ask_ai(conf: dict[str, Any] | None, q: str, hits: list[dict[str, Any]],
           timeout: int = 60, intent: dict[str, bool] | None = None,
           ana: dict[str, Any] | None = None,
           confl: dict[str, Any] | None = None,
           cover: float = 1.0, relaxed: bool = False,
           top_score: float = 0.0,
           docs: list[dict[str, Any]] | None = None,
           imgs: list[dict[str, Any]] | None = None,
           facts: dict[str, Any] | None = None,
           pics: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """让模型归纳成一句能直接用的答案。没配模型就返回失败，调用方用 compose() 兜底。"""
    ca = clock_answer(q)
    if ca:
        return {"ok": True, "conclusion": ca, "points": [], "text": ca,
                "used": 0, "clock": True}
    docs = docs or []
    imgs = imgs or []
    pics = pics or []
    if (not hits and not docs and not imgs and not pics
            and not (facts or {}).get("groups")):
        return {"ok": False, "detail": "没有可供回答的原文片段", "text": ""}
    if not conf:
        return {"ok": False, "detail": "还没配置模型", "text": ""}

    from .agent import chat as agent_chat, is_ready

    if not is_ready(conf):
        return {"ok": False, "detail": "还没配置模型（去「设置」里填 API Key）", "text": ""}

    msgs = prompt_of(q, hits, intent, ana, confl, docs, imgs, facts, pics)
    text, err = agent_chat(conf, msgs, timeout=timeout)
    if err:
        return {"ok": False, "detail": err, "text": ""}
    out = parse_answer(text)
    v = qa.validate(out, _ev_of(hits, docs, imgs, facts, pics), coverage=cover, conflicts=confl,
                    relaxed=relaxed, top_score=top_score,
                    scope=(ana or {}).get("scope"))
    if len(v["ungrounded"]) >= 2:
        # 编得太明显：不当答案用，交给 extractive 退回原文关键句
        return {"ok": False, "detail": qa.low_note(v), "text": "",
                "ungrounded": v["ungrounded"], "confidence": v["confidence"]}
    out.update({"ok": True, "detail": "", "text": text,
                "used": len(evidence(hits)) + len(docs) + len(imgs), **v})
    if v["low"]:
        out["caveat"] = (out.get("caveat") + " " if out.get("caveat") else "") + \
            qa.low_note(v)
    return out


def ask(store, conf: dict[str, Any] | None, q: str, limit: int = 8,
        chat_key: str | None = None, mode: str = "search",
        now: int | None = None, timeout: int = 60,
        prev: str | None = None,
        images: list[int] | None = None) -> dict[str, Any]:
    """问答的总入口：先检索，模式是 ai 才归纳。

    放在这里而不是 server 里，是因为"给模型看几条""要不要放宽"都是检索策略，
    换一个入口（CLI、定时任务）时不该再实现一遍。

    `images` 是图库里选中的图。它们不改检索（图不是关键词），只作为额外的
    证据一路，和资料库并列：`res["imgs"]` 一路带下去给提示词和界面。
    """
    # 时间基准问题直答，别去翻聊天记录（见 clock_answer 的说明）。
    ca = clock_answer(q)
    if ca:
        return {"ok": True, "q": q, "answer": ca, "hits": [], "terms": [],
                "scanned": 0, "chats": 0, "clock": True,
                "ai": {"ok": True, "conclusion": ca, "points": [], "text": ca,
                       "used": 0, "clock": True}}
    # 是不是让我**做**件事（加日程、加待办、查空档、导日历、从消息提日程）。
    # 这类问题交给检索永远答不上来：群里没人说过"帮我加个日程"，
    # 检索只会回一句"没有找到相关记录"——用户要的是这件事被做掉。
    # 认不出来（返回 handled=False）就原样往下走，不影响普通问答。
    try:
        from . import actions as _act
        got = _act.run(store, q, now)
        if got.get("handled"):
            msg = got.get("message") or ""
            ok = bool(got.get("ok"))
            return {"ok": ok, "q": q, "answer": msg, "hits": [], "docs": [],
                    "terms": [], "chats": 0, "intent": {}, "relaxed": False,
                    "blocks_used": 0, "blocks_total": 0, "scanned": 0,
                    "analysis": {}, "time_scope": None, "entities": [],
                    "miss_entities": [], "coverage": 1.0, "conflicts": {},
                    "confidence": 1.0 if ok else 0.3,
                    "action": got.get("action"), "acted": got,
                    "ai": {"ok": ok, "conclusion": msg, "points": [], "text": msg,
                           "used": 0, "direct": True, "action": got.get("action"),
                           "confidence": 1.0 if ok else 0.3}}
    except Exception:                              # noqa: BLE001
        pass                                       # 动作层坏了不该拖垮问答
    # 图先取出来：就算检索一条都没命中，只要用户附了图，也得答得出来。
    imgs: list[dict[str, Any]] = []
    if images:
        try:
            from . import gallery
            imgs = gallery.evidence(store, images)
        except Exception:                                  # noqa: BLE001
            imgs = []
    # 附了图时把"这张图""图片里"剥掉再检索：那几个字是**指针**，不是内容。
    # 留着它们，问"这张图是哪个群发的"会把群里所有说过"这张图"的消息捞上来，
    # 和这次提问毫无关系；而真正的"缴费码""截止"反而被稀释。
    q_search = q
    skip_search = False
    if imgs:
        q2 = qa.strip_image_refs(q)
        # 剥完只剩虚词（"是哪个群发的"）：这句问的就是图本身，
        # 答案在图片的元信息里，检索只会往提示词里灌噪声。
        skip_search = qa.is_scaffold(q2)
        if not skip_search and len(re.sub(r"[\s\W_]+", "", q2)) >= 2:
            q_search = q2
    if skip_search:
        res = {"ok": True, "q": q, "terms": [], "hits": [], "docs": [],
               "answer": "", "chats": 0, "intent": {}, "relaxed": False,
               "blocks_used": 0, "blocks_total": 0, "scanned": 0,
               "analysis": {}, "time_scope": None, "entities": [],
               "miss_entities": [], "coverage": 0.0, "conflicts": {},
               "confidence": 0.0}
    else:
        res = search(store, q_search, limit=max(limit, 12) if mode == "ai" else limit,
                     chat_key=chat_key, now=now, prev=prev)
    # 检索这一层没跑通（问题里没有可检索的词、检索式写错）不该连累图片：
    # 用户附了图，问的又是图本身，那就照图片答，别回一句"这句话里没有可检索的词"。
    if imgs and not res.get("ok"):
        res = {"ok": True, "q": q, "terms": [], "hits": [], "docs": [],
               "answer": "", "chats": 0, "intent": {}, "relaxed": False,
               "blocks_used": 0, "blocks_total": 0, "scanned": 0,
               "analysis": {}, "time_scope": None, "entities": [],
               "miss_entities": [], "coverage": 0.0, "conflicts": {},
               "confidence": 0.0}
    res["imgs"] = imgs
    # 问的就是图本身（"这张图是哪来的"）时，答案在元信息里，直接答。
    # 交给模型只会得到"没有找到相关记录"——它看不到图，手里只有这几行字。
    if imgs and skip_search:
        from . import gallery
        line = gallery.answer_of(imgs)
        res["answer"] = line
        res["ai"] = {"ok": True, "conclusion": line, "points": [], "text": line,
                     "used": 0, "direct": True, "confidence": 0.9,
                     "reasons": [], "low": False}
        return res
    if mode == "ai" and (res.get("ok") or imgs) and not res.get("clarify"):
        try:
            res["ai"] = ask_ai(conf, q, res.get("hits") or [],
                               timeout=timeout, intent=res.get("intent"),
                               ana=res.get("analysis"), confl=res.get("conflicts"),
                               cover=res.get("coverage") or 0.0,
                               relaxed=bool(res.get("relaxed")),
                               docs=res.get("docs") or [], imgs=imgs,
                               facts=res.get("facts") or {},
                               pics=res.get("pics") or {},
                               top_score=max((h["score"] for h in res.get("hits") or []),
                                             default=0.0))
        except Exception as exc:                       # noqa: BLE001
            from .agent import human_error
            res["ai"] = {"ok": False, "detail": human_error(str(exc)), "text": ""}
        # 断网 / 没配 / 额度用完 / 编得太明显 → 走抽取式摘要（C10）。
        # 不弹"请求失败"是因为：原文其实已经检索到了，答案就在那几条里，
        # 只是没有模型帮忙归纳。把关键句挑出来，比让用户以为软件坏了有用。
        # 资料库那一路也要算进来：只命中文件时，抽取式摘要得从文件正文里挑句子，
        # 否则"检索到了却给一段空的"。
        if not (res.get("ai") or {}).get("ok"):
            # 图里的文字也算原文：没模型时如果答案只写在截图里，
            # 不并进来就会给一段空摘要，而图里明明写着。
            ex = extractive((res.get("hits") or []) + (res.get("docs") or [])
                            + (res.get("pics") or []) + imgs, q,
                            why=(res.get("ai") or {}).get("detail") or "",
                            scope=(res.get("time_scope") or None))
            # `ok=False` 保留"没用上模型"这个事实（测试与界面都靠它区分），
            # 但 text/conclusion 照样给：原文已经检索到了，不该因为没模型就空着。
            ex["ok"] = False
            res["ai"] = ex
    return res


def extractive(hits: list[dict[str, Any]], q: str, why: str = "",
               scope: dict[str, Any] | None = None) -> dict[str, Any]:
    """离线摘要：按句打分取关键句。不假装用了模型。

    `scope` 是问的时间范围。有它的时候，"说的是这几天"的句子要往前排：
    问"昨天有没有补课"，11-25 那条《军训冲掉 16-17 周》的旧调课通知
    关键词全中、句子又长，不打这个分就会被当成结论——而它跟昨天无关。
    """
    terms = [t for t in re.split(r"[\s，。！？、,.!?]+", q or "") if len(t) >= 2]
    cands: list[tuple[float, str, dict[str, Any]]] = []
    for h in hits[:16]:
        body = re.sub(r"\s+", " ", h.get("text") or "").strip()
        for sent in re.split(r"(?<=[。！？；;])", body):
            sent = sent.strip(" 。；;")
            if len(sent) < 6:
                continue
            score = sum(2 for t in terms if t in sent)
            if any(k in sent for k in ("截止", "之前", "点", "月", "日", "楼", "教室")):
                score += 0.6
            # 整段（不只是这一句）说的是不是问的那几天：日期可能写在别的句子里
            if scope and qa.content_time_hit(body, h.get("sent_at") or 0, scope):
                score += 4.0
            if score > 0:
                cands.append((score, sent[:160], h))
    cands.sort(key=lambda x: -x[0])
    picked = []
    for _s, sent, h in cands:
        if any(sent[:20] in p[0] for p in picked):
            continue
        picked.append((sent, h))
        if len(picked) >= 4:
            break
    if not picked:
        return {"ok": False, "offline": True, "detail": why or "没有可归纳的原文",
                "text": "", "conclusion": "", "points": [], "caveat": ""}
    concl = picked[0][0]
    points = [f"{s}（{h.get('filename') or h.get('chat_name') or ''} · "
              f"{time.strftime('%m-%d %H:%M', time.localtime(int(h.get('sent_at') or 0)))}）"
              for s, h in picked[1:]]
    note = "离线摘要：没有调用模型，以下是原文里最相关的几句。"
    if why:
        note += f"（{why}）"
    return {"ok": True, "offline": True, "detail": why, "text": "\n".join(
        [concl] + points), "conclusion": concl, "points": points,
        "caveat": note, "used": len(picked)}


def blocks_of(text: str) -> list[dict[str, Any]]:
    """把答案拆成可渲染的块（C06）：表格 / 清单 / 段落。

    优先认模型按要求给出的 ```json {"blocks":[...]}```；没有就退化成
    Markdown 清单与表格解析，再不行整段当段落。**永不因为解析失败而丢内容。**
    """
    import json
    raw = (text or "").strip()
    if not raw:
        return []
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            blocks = data.get("blocks")
            if isinstance(blocks, list) and blocks:
                out = []
                for b in blocks[:12]:
                    if not isinstance(b, dict):
                        continue
                    t = b.get("type")
                    if t == "table" and isinstance(b.get("rows"), list):
                        out.append({"type": "table", "head": b.get("head") or [],
                                    "rows": b["rows"][:30]})
                    elif t in ("list", "timeline") and isinstance(b.get("items"), list):
                        out.append({"type": t, "items": [str(x)[:200] for x in b["items"]][:20]})
                    elif t == "text" and b.get("text"):
                        out.append({"type": "text", "text": str(b["text"])[:600]})
                if out:
                    return out
        except (ValueError, TypeError):
            pass
    # Markdown 表格
    lines = raw.splitlines()
    table = [ln for ln in lines if ln.strip().startswith("|")]
    if len(table) >= 3:
        rows = []
        for ln in table:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            rows.append(cells[:8])
        if rows:
            return [{"type": "table", "head": rows[0], "rows": rows[1:21]}]
    # 清单
    items = [re.sub(r"^[-·•*—\d.、)\s]+", "", ln).strip()
             for ln in lines if re.match(r"^\s*(?:[-·•*—]|\d+[.、)])", ln)]
    items = [x for x in items if x]
    if len(items) >= 2:
        return [{"type": "list", "items": items[:20]}]
    return [{"type": "text", "text": raw[:1200]}]


def digest(store, days: int = 7, chat_key: str | None = None,
           conf: dict[str, Any] | None = None, now: int | None = None) -> dict[str, Any]:
    """群摘要（C01）：这周群里发生了什么，按「要交什么 / 谁负责 / 时间点」三段。

    抽样而不是全量：一周几千条消息塞不进提示词，也没必要——每天每群取
    最有信息量的 12 条（带日期、带"截止/请/务必"字样的优先）。
    """
    now = int(now or time.time())
    since = now - max(1, days) * 86400
    c = store.conn()
    args: list[Any] = [since]
    where = "m.sent_at>=? AND m.is_noise=0"
    if chat_key:
        where += " AND ch.chat_key=?"
        args.append(chat_key)
    rows = c.execute(
        "SELECT m.id, m.text, m.sent_at, ch.name AS chat_name, p.display_name AS sender"
        "  FROM message m JOIN chat ch ON ch.id=m.chat_id"
        "  LEFT JOIN participant p ON p.id=m.participant_id"
        f" WHERE {where} ORDER BY m.sent_at DESC LIMIT 3000", args).fetchall()
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        day = time.strftime("%m-%d", time.localtime(r["sent_at"]))
        buckets.setdefault((r["chat_name"] or "", day), []).append(dict(r))
    picked: list[dict[str, Any]] = []
    for (chat, day), items in buckets.items():
        items.sort(key=lambda x: -sum(1 for k in ("截止", "请", "务必", "之前", "报名", "交")
                                      if k in (x["text"] or "")))
        picked.extend(items[:12])
    picked.sort(key=lambda x: x["sent_at"])
    if not picked:
        return {"ok": False, "detail": "这段时间没有消息"}
    ev = "\n".join(
        f"[{time.strftime('%m-%d %H:%M', time.localtime(x['sent_at']))}]"
        f"《{x['chat_name']}》{x['sender'] or ''}：{x['text'][:300]}" for x in picked[:240])
    text = ""
    if conf:
        try:
            from .agent import chat as agent_chat, is_ready
            if is_ready(conf):
                out, err = agent_chat(conf, [
                    {"role": "system", "content": "你是班级群务助理。只根据给定消息作答，"
                                                  "不要编造。输出三段：要交什么 / 谁负责 / 时间点；"
                                                  "每段用「- 」列表，没有的写「暂无」。"},
                    {"role": "user", "content": f"时间范围：最近 {days} 天\n\n{ev}"}],
                    timeout=90)
                if not err:
                    text = out or ""
        except Exception:                            # noqa: BLE001
            text = ""
    offline = False
    if not text:
        offline = True
        # 没有模型：按关键词挑出"要交/时间"的句子，仍然给三段
        def pick(keys, n=6):
            got = []
            for x in picked[::-1]:
                t = x["text"] or ""
                if any(k in t for k in keys) and len(t) > 6:
                    got.append(f"- [{time.strftime('%m-%d', time.localtime(x['sent_at']))}] {t[:90]}")
                if len(got) >= n:
                    break
            return got or ["- 暂无"]
        text = ("要交什么\n" + "\n".join(pick(("交", "提交", "材料", "表")))
                + "\n\n谁负责\n" + "\n".join(pick(("负责", "请", "班委", "@")))
                + "\n\n时间点\n" + "\n".join(pick(("截止", "之前", "点", "月", "日"))))
    return {"ok": True, "text": text, "offline": offline,
            "days": days, "messages": len(picked), "scanned": len(rows),
            "blocks": blocks_of(text)}
