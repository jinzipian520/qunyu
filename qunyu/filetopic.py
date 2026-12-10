"""按**内容**给资料库文件归类：名单、报名表、证明、通知、流程手册、课程资料……

和 `files.category_of()` 是两件事：
  - `category_of` 看扩展名，回答"这是什么格式"（PDF / 表格 / 视频）；
  - 这里读正文，回答"这份文件是干什么用的"。

群文件九成是行政事务，光看名字就知道大半了，所以判断依据是
「文件名 + 正文第一行（标题）+ 正文关键词」，三处按 3 / 2 / 1 加权。
第一行权重高，是因为 Word 文档的标题几乎总在第一行；文件名常常就是标题的
截断版（微信会把长文件名截短），两者互相印证。

宁可归到"其他"也不硬凑：分不到 3 分就认输，错分类比不分类更误导人。
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

from .store import Store, _now_iso

# 顺序即优先级：同分时靠前的赢。名单在证明前面，是因为"获奖名单"比
# "获奖证明"常见得多，两者同分时应该落到名单里。
PRIORITY = ("list", "proof", "form", "notice", "guide", "study", "script", "event", "other")

# 两类词的分工：
#   文种（doc）回答"这是一份什么文件"——名单、报名表、证明、通知、手册；
#   题材（subject）回答"它讲什么事"——课程、活动、剧本。
# 标题里只要出现文种词，就只在文种里选。"XX大赛决赛选手信息汇总表"是名单，
# 不能因为"大赛""决赛"出现两次就归到活动去。
DOC_KINDS = ("proof", "list", "form", "notice", "guide")
SUBJECT_KINDS = ("study", "event", "script")

LABELS: dict[str, str] = {
    "list": "名单名册",
    "form": "报名表单",
    "proof": "证明凭证",
    "notice": "通知文件",
    "guide": "流程指引",
    "study": "课程学习",
    "event": "活动策划",
    "script": "创作剧本",
    "other": "其他",
}

# 只放有区分度的词。像"要求""内容""同学"这种到处都有的词，放进来只会
# 把"其他"吸走一片，宁缺勿滥。
WORDS: dict[str, tuple[str, ...]] = {
    "proof": (
        "证明", "兹证明", "特此证明", "凭证", "证书", "奖状", "荣誉证书",
        "公假条", "回执", "收据", "发票", "盖章", "综测", "获奖",
    ),
    "list": (
        "名单", "名册", "花名册", "公示", "汇总表", "统计表", "一览表",
        "签到表", "考勤", "旷课", "排班表", "节目表", "抽签", "人员表",
        "信息表", "情况表", "入围", "录取", "分班", "座次", "座位", "岗位",
    ),
    "form": (
        "报名表", "申请表", "登记表", "记录表", "信息登记", "填写", "模板",
        "个人简历", "自荐", "申报书", "申报表", "推荐表", "承诺书", "勘误表",
    ),
    "notice": (
        "通知", "公告", "通报", "办法", "规定", "条例", "实施细则", "意见",
        "决定", "函", "各二级学院", "各有关单位", "现将", "特此通知", "印发",
        "工作安排", "细则", "温馨提示",
    ),
    "guide": (
        "流程", "手册", "指南", "操作", "步骤", "教程", "说明", "如何",
        "指引", "须知", "注意事项", "说明书",
    ),
    "study": (
        "课表", "课程", "课件", "复习", "考试", "试卷", "作业", "论文",
        "教材", "学分", "教学", "教学内容", "讲稿", "习题", "真题", "大纲",
        "笔记", "必修", "选修", "期中", "期末", "参考文献", "摘要", "关键词",
        "导读", "培养方案", "上课", "听课", "本章", "思考题", "学习目标",
        "格式要求",
    ),
    "event": (
        "策划", "方案", "活动", "讲座", "比赛", "大赛", "招新", "晚会",
        "汇演", "主办", "承办", "议程", "节目", "会议", "论坛",
        "沙龙", "培训", "选拔", "初赛", "决赛", "彩排",
    ),
    "script": (
        "剧本", "分镜", "故事线", "场景", "人物", "角色", "台词", "对白",
        "微电影", "短剧", "心理剧", "镜头", "稿本", "片名", "旁白", "第一幕",
        "演员", "剧情",
    ),
}

THRESHOLD = 3          # 低于这个分就认输，归"其他"
MAX_BODY = 1500        # 只看正文前 1500 字，够判断了，也够快

# 全部关键词拉平，按长度从长到短排。见 _title_hits 的说明。
_ALL_WORDS: tuple[tuple[str, str], ...] = tuple(sorted(
    ((w, k) for k, ws in WORDS.items() for w in ws),
    key=lambda wk: -len(wk[0]),
))

_WS = re.compile(r"\s+")
_LEAD_NO = re.compile(r"^[\s\d一二三四五六七八九十._\-、（）()【】\[\]]+")
_MAX_READ = 2 * 1024 * 1024


def label_of(topic: str) -> str:
    return LABELS.get(topic or "", LABELS["other"])


def _stem(name: str) -> str:
    """文件名 → 用来比对的标题串：去扩展名、去开头序号、转小写。"""
    s = (name or "").strip()
    dot = s.rfind(".")
    if dot > 0:
        s = s[:dot]
    s = _LEAD_NO.sub("", s)
    return s.lower()


def _head_lines(text: str) -> str:
    """取开头几行当"标题区"。

    只取第一行不够：PDF 和公文的第一行常常是"文学与传媒学院"这种抬头，
    真正的标题在第二三行。取三行、每行不超过 60 字，既不漏标题，
    也不会把一整段正文当标题。
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if len(line) < 2 or len(line) > 60:
            continue
        out.append(line)
        if len(out) >= 3:
            break
    return " ".join(out)[:150].lower()


def _clean(text: str) -> str:
    return _WS.sub(" ", (text or "")[:MAX_BODY]).lower()


def _title_hits(title: str) -> dict[str, list[str]]:
    """按词长从长到短匹配标题，命中后把这段抹掉。

    "招新报名表"里同时含"报名表"和"报名"。不抹掉的话两类都会加分，
    而"报名表"才是真正的文种——长词先吃，短词就抢不到了。
    """
    rest = title
    out: dict[str, list[str]] = {}
    for word, key in _ALL_WORDS:
        if word in rest:
            out.setdefault(key, []).append(word)
            rest = rest.replace(word, " ")
    return out


def text_of(path: Path | None) -> str:
    """抽正文前若干字。抽不出来（图片/压缩包/旧版 Office）就返回空串。"""
    if path is None:
        return ""
    try:
        if not path.is_file() or path.stat().st_size > 200 * 1024 * 1024:
            return ""
    except OSError:
        return ""
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            return _pdf_text(path)
        from .preview import describe

        d = describe(path)
        if d.get("kind") == "sheet":
            parts: list[str] = []
            for sh in (d.get("sheets") or [])[:2]:
                parts.append(str(sh.get("name") or ""))
                for row in (sh.get("rows") or [])[:12]:
                    parts.append(" ".join(c for c in row if c))
            return "\n".join(parts)[:MAX_BODY]
        return str(d.get("text") or "")[:MAX_BODY]
    except Exception:
        return ""


def _pdf_text(path: Path) -> str:
    """PDF 只取前 2 页文字。渲染成图太重，取文字就够判类了。"""
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf
        except ImportError:
            return ""
    try:
        doc = pymupdf.open(str(path))
    except Exception:
        return ""
    try:
        if getattr(doc, "needs_pass", False):
            return ""
        out = []
        for i in range(min(2, doc.page_count)):
            out.append(doc.load_page(i).get_text() or "")
        return "\n".join(out)[:MAX_BODY]
    except Exception:
        return ""
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _body_scores(first: str, body: str) -> tuple[dict[str, int], dict[str, list[str]]]:
    """看正文打分：首行当标题算（权重 3），其余正文命中算 1 分。"""
    scores: dict[str, int] = {}
    hits: dict[str, list[str]] = {}
    for key, words in WORDS.items():
        score = 0
        hit: list[str] = []
        for w in words:
            if w in first:
                score += 3
                hit.append(w)
            elif w in body:
                score += 1
        # 三个以上特征词同时出现，说明这一类特征很集中，给一点加成，
        # 否则"摘要 + 关键词 + 参考文献"这种论文会卡在 2 分掉进"其他"
        if len(hit) >= 3:
            score += 2
        scores[key] = score
        hits[key] = hit

    # 结构特征：一眼能认出来的版式，比关键词更可靠。
    # "姓名 + 学号/序号/班级"三列同时出现，基本就是一张名单，
    # 文件名没写"名单"也认得出（"XX认定情况.xlsx"这种）。
    if "姓名" in body and ("学号" in body or "序号" in body or "班级" in body):
        scores["list"] = scores.get("list", 0) + 3
        hits.setdefault("list", []).append("姓名+学号")
    if "姓名" in body and "性别" in body and ("照片" in body or "出生" in body):
        scores["form"] = scores.get("form", 0) + 2
        hits.setdefault("form", []).append("姓名+性别+照片")
    # 讲义/教材的行文特征
    if any(w in body for w in ("教学内容", "学习目标", "复习思考题", "本章")):
        scores["study"] = scores.get("study", 0) + 3
        hits.setdefault("study", []).append("教学内容")
    return scores, hits


def classify(name: str, text: str = "") -> tuple[str, int, list[str]]:
    """返回 (主题, 得分, 命中的词)。分不到 3 分时主题是 other。

    判断顺序，每一步都压住后一步：
      1. 文件名里有**文种**词（名单/报名表/证明/通知/指南…）→ 就是它。
         文件名是发文件的人自己起的，比正文里随便冒出来的"活动""比赛"可信。
      2. 文件名没有文种，但正文有 → 用正文的文种（微信常把长文件名截断，
         正文第一行往往还留着完整的标题）。
      3. 都没有文种，才看**题材**（课程/活动/剧本），文件名优先于正文。
      4. 还是分不出来就归"其他"——错分类比不分类更误导人。
    """
    title = _stem(name)
    first = _head_lines(text)
    body = _clean(text)

    th = _title_hits(title)
    doc = {k: v for k, v in th.items() if k in DOC_KINDS}
    if doc:
        scores = {k: 3 * len(v) for k, v in doc.items()}
        key = max(scores, key=lambda k: (scores[k], -PRIORITY.index(k)))
        return key, scores[key], th[key][:6]

    scores, hits = _body_scores(first, body)

    doc_body = {k: v for k, v in scores.items() if k in DOC_KINDS and v >= THRESHOLD}
    if doc_body:
        key = max(doc_body, key=lambda k: (doc_body[k], -PRIORITY.index(k)))
        return key, doc_body[key], hits.get(key, [])[:6]

    # 题材：文件名里已经点到题了（"XX大赛""XX课程"），就以文件名为准
    subj = {k: max(3 * len(th.get(k, [])), scores.get(k, 0)) for k in SUBJECT_KINDS}
    key = max(subj, key=lambda k: (subj[k], -PRIORITY.index(k)))
    if subj[key] < THRESHOLD:
        return "other", subj[key], []
    return key, subj[key], (th.get(key) or hits.get(key, []))[:6]


class FileTopics:
    """批量给附件打内容分类，结果写 file_topic 表（增量、可重放）。"""

    def __init__(self, store: Store):
        self.store = store
        self._by_md5: dict[str, tuple[str, int, list[str]]] = {}
        # 启动时的预热线程和同步线程里的整理会同时想跑，串起来就行
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 查询
    def pending(self) -> int:
        row = self.store.conn().execute(
            "SELECT COUNT(*) n FROM attachment a"
            "  LEFT JOIN file_topic t ON t.att_id = a.id"
            " WHERE t.att_id IS NULL").fetchone()
        return int(row["n"])

    def counts(self) -> dict[str, int]:
        out = {k: 0 for k in PRIORITY}
        for r in self.store.conn().execute(
                "SELECT topic, COUNT(*) n FROM file_topic GROUP BY topic"):
            key = r["topic"] or "other"
            out[key] = out.get(key, 0) + int(r["n"])
        # 还没分类的，先算进"其他"，否则数字加起来对不上列表
        out["other"] += self.pending()
        return out

    # ------------------------------------------------------------ 执行
    def run(self, limit: int = 60, log=None) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return {"ok": True, "scanned": 0, "left": self.pending(), "busy": True}
        try:
            return self._run(limit, log)
        finally:
            self._lock.release()

    def _run(self, limit: int, log=None) -> dict[str, Any]:
        say = log or (lambda _s: None)
        c = self.store.conn()
        rows = c.execute(
            "SELECT a.id, a.filename, a.local_path, a.md5, a.is_expired"
            "  FROM attachment a"
            "  LEFT JOIN file_topic t ON t.att_id = a.id"
            " WHERE t.att_id IS NULL"
            " ORDER BY a.id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        if not rows:
            return {"ok": True, "scanned": 0, "left": 0}

        now = _now_iso()
        out_rows: list[tuple] = []
        for r in rows:
            name = r["filename"] or ""
            key = (r["md5"] or "").strip()
            # 同一个文件常被转发到多个群，md5 一样就没必要再读一遍
            if key and key in self._by_md5:
                topic, score, hits = self._by_md5[key]
            else:
                text = ""
                if not r["is_expired"] and r["local_path"]:
                    text = text_of(Path(r["local_path"]))
                topic, score, hits = classify(name, text)
                if key:
                    self._by_md5[key] = (topic, score, hits)
            out_rows.append((r["id"], topic, score, ",".join(hits), now))

        c.executemany(
            "INSERT OR REPLACE INTO file_topic(att_id, topic, score, hits, at)"
            " VALUES(?,?,?,?,?)", out_rows)
        c.commit()
        left = self.pending()
        say(f"按内容分类 {len(out_rows)} 个文件 · 还剩 {left}")
        return {"ok": True, "scanned": len(out_rows), "left": left}

    def drain(self, rounds: int = 40, per_round: int = 80, log=None) -> dict[str, Any]:
        total = 0
        for _ in range(max(1, rounds)):
            res = self.run(per_round, log)
            total += res["scanned"]
            if not res["scanned"] or not res["left"]:
                break
        return {"ok": True, "scanned": total, "left": self.pending()}

    def reset(self) -> None:
        """词表改了就清空重算。分类结果没有任何人工输入，删掉不心疼。"""
        c = self.store.conn()
        c.execute("DELETE FROM file_topic")
        c.commit()
        self._by_md5.clear()
