"""问答质量：问题理解 / 证据检查 / 答案校验 / 低置信兜底。

这些用例覆盖的是"答错"的几种典型来源，不是"检索到几条"：

1. **没读懂问题** —— "上周"没解析成区间、"地点呢"没接上上一问；
2. **证据不对** —— 问"张三的申请"，结果里一条都没提到张三；
3. **证据冲突** —— 两条通知给了两个不同的日期；
4. **编造** —— 结论里的日期在原文里根本不存在（最要命的一种）；
5. **该说不知道** —— 只找到一条、关键词还被放宽过，却答得很肯定。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qunyu import kb, qa
from qunyu.store import RawMessage, Store

NOW = int(datetime.datetime(2026, 12, 10, 11, 0).timestamp())
BASE = NOW - 3600


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "26广电2班",
            sender: str = "班长") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender)])
        return int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])


# ── 1. 时间范围 ─────────────────────────────────────────────
class TimeWindowTest(unittest.TestCase):
    def win(self, q):
        return qa.time_window(q, NOW)

    def test_today(self):
        w = self.win("今天有课吗")
        self.assertEqual(datetime.datetime.fromtimestamp(w["since"]).strftime("%m-%d"), "12-10")

    def test_yesterday(self):
        w = self.win("昨天补课了吗")
        self.assertEqual(datetime.datetime.fromtimestamp(w["since"]).strftime("%m-%d"), "12-09")
        # 昨天是闭区间的一天，until 是次日零点
        self.assertEqual(w["until"] - w["since"], 86400)

    def test_last_week_is_seven_days(self):
        w = self.win("上周的调课通知")
        self.assertEqual(w["until"] - w["since"], 7 * 86400)

    def test_last_month(self):
        w = self.win("上个月的通知")
        a = datetime.datetime.fromtimestamp(w["since"])
        b = datetime.datetime.fromtimestamp(w["until"])
        self.assertEqual((a.month, a.day), (11, 1))
        self.assertEqual((b.month, b.day), (12, 1))

    def test_recent_chinese_numeral(self):
        # "最近三天"里的"三"是中文数字，早先只认阿拉伯数字，整条规则失效
        w = self.win("最近三天群里说了什么")
        self.assertIsNotNone(w)
        self.assertIn("3天", w["label"])

    def test_abs_date_picks_past_year(self):
        # 12 月 9 日已经过去，就是今年的；说 12 月 25 日（还没到）通常是去年的
        self.assertEqual(self.win("12月9日几点集合")["label"], "12月9日")
        w = self.win("12月25日的事")
        self.assertEqual(datetime.datetime.fromtimestamp(w["since"]).year, 2025)

    def test_no_time_word(self):
        for q in ("军训什么时候开始", "转专业要什么条件", "谁负责收材料"):
            self.assertIsNone(self.win(q), q)

    def test_in_window(self):
        w = self.win("昨天")
        self.assertTrue(qa.in_window(NOW - 86400, w))
        self.assertFalse(qa.in_window(NOW, w))
        self.assertFalse(qa.in_window(NOW, None))


# ── 2. 追问 ─────────────────────────────────────────────────
# ── 2b. 时间范围怎么用 ─────────────────────────────────────
class TimeScopeTest(unittest.TestCase):
    def scope(self, q):
        return qa.scope_of(qa.time_window(q, NOW))

    def test_narrow_window_is_strong(self):
        for q in ("昨天有补课吗", "12月9日几点集合", "大前天"):
            s = self.scope(q)
            self.assertEqual(s["strength"], "strong", q)
            self.assertTrue(s["strict"], q)

    def test_week_window_is_medium(self):
        self.assertEqual(self.scope("上周的调课通知")["strength"], "medium")
        self.assertEqual(self.scope("最近三天")["strength"], "medium")

    def test_year_window_is_weak_and_never_trims(self):
        s = self.scope("今年的通知")
        self.assertEqual(s["strength"], "weak")
        self.assertFalse(s["strict"])

    def test_no_time_expression_means_no_scope(self):
        for q in ("军训什么时候开始", "奖学金怎么申请", "几点上课"):
            self.assertIsNone(self.scope(q), q)

    def test_bonus_tiers(self):
        s = self.scope("昨天有补课吗")
        self.assertEqual(qa.time_bonus(NOW - 86400, s)[1], "A")
        # 前一天发的"明天补课"是预告，得留住
        self.assertEqual(qa.time_bonus(NOW - 2 * 86400, s)[1], "B")
        # 今天早上那句"昨晚取消了"是余波
        self.assertEqual(qa.time_bonus(NOW - 3600, s)[1], "B")
        self.assertEqual(qa.time_bonus(NOW - 60 * 86400, s)[1], "C")

    def test_bonus_without_scope_is_zero(self):
        self.assertEqual(qa.time_bonus(NOW, None), (0.0, "none"))

    def test_weak_scope_does_not_punish_outside(self):
        s = self.scope("今年的通知")
        # 去年的一条：在窗口外，但宽窗口不该扣分（扣了等于没裁，还添乱）
        self.assertEqual(qa.time_bonus(NOW - 400 * 86400, s)[0], 0.0)

    def test_strip_time_keeps_content(self):
        s, gone = qa.strip_time("昨天晚上有补课吗")
        self.assertEqual(s, "有补课吗")
        self.assertIn("昨天", gone)
        # 时间词留在检索词里，半年前那句"今天晚上有空吗"就能命中
        self.assertNotIn("晚上", kb.terms_of(s)[0])

    def test_strip_time_handles_ranges(self):
        s, _ = qa.strip_time("12月1日到12月9日的通知")
        self.assertNotIn("12月", s)
        self.assertIn("通知", s)

    def test_strip_time_leaves_plain_question_alone(self):
        s, gone = qa.strip_time("军训什么时候开始")
        self.assertEqual(s, "军训什么时候开始")
        self.assertEqual(gone, [])


class FollowupTest(unittest.TestCase):
    def test_pronoun_followup(self):
        self.assertTrue(qa.is_followup("那地点呢", "军训什么时候开始"))

    def test_bare_followup(self):
        for q in ("地点", "几点", "还有呢"):
            self.assertTrue(qa.is_followup(q, "转专业申请"), q)

    def test_standalone_question_not_merged(self):
        self.assertFalse(qa.is_followup("转专业要什么条件", "昨天补课"))

    def test_no_prev(self):
        self.assertFalse(qa.is_followup("地点呢", None))
        self.assertEqual(qa.merge_followup("地点呢", None), "地点呢")

    def test_merge_keeps_topic(self):
        m = qa.merge_followup("地点呢", "军训什么时候开始")
        self.assertIn("军训", m)
        self.assertIn("地点", m)

    def test_analyze_marks_followup(self):
        a = qa.analyze("那时间呢", NOW, prev="军训在哪集合")
        self.assertTrue(a["followup"])
        self.assertEqual(a["raw"], "那时间呢")


# ── 3. 意图与实体 ───────────────────────────────────────────
class IntentEntityTest(unittest.TestCase):
    def test_intents(self):
        self.assertTrue(qa.intent_of("军训什么时候开始")["time"])
        self.assertTrue(qa.intent_of("在哪集合")["place"])
        self.assertTrue(qa.intent_of("谁负责收材料")["person"])
        self.assertTrue(qa.intent_of("报名费多少钱")["amount"])
        self.assertTrue(qa.intent_of("转专业流程是什么")["how"])

    def test_quoted_entity(self):
        self.assertIn("转专业申请表", qa.entities_of("“转专业申请表”交了吗"))

    def test_generic_name_ignored(self):
        # "大家"这种词不能当成人名，否则每条消息都"提到了实体"
        self.assertEqual(qa.entities_of("大家什么时候交"), [])


# ── 4. 证据检查 ─────────────────────────────────────────────
HITS = [
    {"id": 1, "chat_id": 1, "chat_name": "26广电2班", "sender": "班长",
     "sent_at": BASE, "text": "军训动员大会定于12月9日上午11:00在大讲堂举行",
     "next": {"text": "收到", "sender": "同学", "sent_at": BASE + 60}},
    {"id": 2, "chat_id": 2, "chat_name": "社团群", "sender": "社长",
     "sent_at": BASE, "text": "明天记得带学生证", "next": None},
]


class CoverageTest(unittest.TestCase):
    def test_all_entities_found(self):
        self.assertEqual(qa.coverage_of(["大讲堂"], HITS), 1.0)

    def test_missing_entity(self):
        self.assertEqual(qa.coverage_of(["张三"], HITS), 0.0)

    def test_partial(self):
        self.assertEqual(qa.coverage_of(["大讲堂", "张三"], HITS), 0.5)

    def test_no_entity_is_full(self):
        self.assertEqual(qa.coverage_of([], HITS), 1.0)

    def test_empty_hits(self):
        self.assertEqual(qa.coverage_of(["张三"], []), 0.0)


class ConflictTest(unittest.TestCase):
    def test_single_date_no_conflict(self):
        c = qa.conflicts_of(HITS, {"time": True})
        self.assertFalse(c["conflict"])
        self.assertIn("12月9日", c["dates"])

    def test_two_dates_conflict(self):
        hits = HITS + [{"id": 3, "chat_id": 1, "chat_name": "26广电2班",
                        "sender": "班长", "sent_at": BASE,
                        "text": "通知：军训改为12月12日上午9点"}]
        c = qa.conflicts_of(hits, {"time": True})
        self.assertTrue(c["conflict"])
        self.assertIn("12月12日", c["dates"])

    def test_ignored_when_not_asking_time(self):
        hits = HITS + [{"id": 3, "chat_id": 1, "chat_name": "g", "sender": "s",
                        "sent_at": BASE, "text": "通知：改为12月12日"}]
        self.assertFalse(qa.conflicts_of(hits, {"place": True})["conflict"])

    def test_other_topic_is_not_a_conflict(self):
        # 军训定 12 月 9 日、补课改到 12 月 12 日，是两件事，不是矛盾。
        # 早先只按"两个不同日期"就报冲突，问什么都会让模型去解释一个不存在的矛盾。
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：军训定于12月9日上午11点"},
                {"id": 2, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：中国电影史补课改为12月12日"}]
        c = qa.conflicts_of(hits, {"time": True}, "军训什么时候")
        self.assertFalse(c["conflict"])

    def test_same_topic_change_is_conflict(self):
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：军训定于12月9日上午11点"},
                {"id": 2, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：军训改为12月12日上午9点"}]
        c = qa.conflicts_of(hits, {"time": True}, "军训什么时候")
        self.assertTrue(c["conflict"])


# ── 5. 答案校验 ─────────────────────────────────────────────
class ValidateTest(unittest.TestCase):
    def test_grounded_answer_passes(self):
        v = qa.validate({"conclusion": "12 月 9 日上午 11:00 在大讲堂。"},
                        HITS, coverage=1.0, top_score=20)
        self.assertEqual(v["ungrounded"], [])
        self.assertFalse(v["low"])
        self.assertGreater(v["confidence"], 0.6)

    def test_fabricated_date_flagged(self):
        v = qa.validate({"conclusion": "军训改到 6 月 8 日下午 3 点。"},
                        HITS, coverage=1.0, top_score=20)
        self.assertIn("6月8日", v["ungrounded"])
        self.assertIn("3点", v["ungrounded"])

    def test_fabrication_forces_low(self):
        # 编了日期，别的项再好也不能算"有把握"
        v = qa.validate({"conclusion": "6 月 8 日见。"}, HITS,
                        coverage=1.0, top_score=40)
        self.assertTrue(v["low"])
        self.assertLess(v["confidence"], 0.45)

    def test_honest_no_answer_not_penalized(self):
        v = qa.validate({"conclusion": "聊天记录里没有明确说明。"}, HITS,
                        coverage=1.0, top_score=20)
        self.assertEqual(v["ungrounded"], [])

    def test_low_coverage_lowers_confidence(self):
        a = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=1.0, top_score=20)
        b = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=0.0, top_score=20)
        self.assertLess(b["confidence"], a["confidence"])

    def test_date_inside_time_scope_is_not_fabrication(self):
        """问"昨天"时，答案写"2026年12月9日"是从系统时钟推的，不是编的。

        原文里当然没有这个日期（消息都是 12-07、12-08 发的）。只拿原文比对，
        就会把正确答案判成编造，再挂一句"这个日期在原文里没找到"。
        """
        scope = qa.scope_of(qa.time_window("昨天", NOW))
        v = qa.validate({"conclusion": "昨天（2026年12月9日）上午11:00 开了军训动员大会。"},
                        HITS, coverage=1.0, top_score=20, scope=scope)
        self.assertEqual(v["ungrounded"], [])
        self.assertFalse(v["low"])

    def test_wide_scope_does_not_whitelist_dates(self):
        # 问"今年"时整年都放开，等于不校验，编造就检不出来了
        scope = qa.scope_of(qa.time_window("今年", NOW))
        v = qa.validate({"conclusion": "改到 6 月 8 日。"}, HITS,
                        coverage=1.0, top_score=20, scope=scope)
        self.assertIn("6月8日", v["ungrounded"])

    def test_no_scope_keeps_old_behaviour(self):
        v = qa.validate({"conclusion": "6 月 8 日。"}, HITS, coverage=1.0, top_score=20)
        self.assertIn("6月8日", v["ungrounded"])

    def test_conflict_lowers_confidence(self):
        a = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=1.0, top_score=20)
        b = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=1.0, top_score=20,
                        conflicts={"conflict": True, "dates": ["12月9日", "12月12日"]})
        self.assertLess(b["confidence"], a["confidence"])
        self.assertTrue(any("不同说法" in r for r in b["reasons"]))

    def test_relaxed_lowers_confidence(self):
        a = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=1.0, top_score=20)
        b = qa.validate({"conclusion": "12 月 9 日。"}, HITS, coverage=1.0, top_score=20,
                        relaxed=True)
        self.assertLess(b["confidence"], a["confidence"])

    def test_low_note_is_human(self):
        v = qa.validate({"conclusion": "6 月 8 日。"}, HITS, coverage=1.0, top_score=20)
        note = qa.low_note(v)
        self.assertIn("原文里没找到", note)
        self.assertNotIn("{", note)


# ── 5b. 答案里不该出现"说给模型听的话" ──────────────────────
class TidyTest(unittest.TestCase):
    """提示词里的要求被模型复述进答案，界面上就成了它跟自己的对话。

    下面每一条都是真实出现过的原句（2026-12-10 的截图），不是编的。
    """

    def test_drop_self_instruction(self):
        for s in (
            "提示明确说明在“昨天（2026-12-09）”范围内检索不到任何消息记录。",
            "提示说明用户问的“昨天”范围内一条消息都没有，无法确认当天是否开会。",
            "提供的材料中不包含 2026-12-09（昨天）的相关记录，请勿将 12月8日的班会当作昨天的会议。",
            "检索范围内（昨天）无消息记录，不能依据范围外消息推断昨天情况。",
            "所给记录仅覆盖 2026-12-08 等日期，不能据此推断昨天开会。",
        ):
            self.assertEqual(qa.tidy(s, fallback=False), "", s)

    def test_keep_real_caveat(self):
        """真话不能跟着一起删：日期变更、地点没写，正是「注意」该说的。"""
        for s in ("原定 12月8日晚开会，后改为 12月9日上午 11:00。",
                  "通知里没有写具体教室，报到地点只在手册第7页。",
                  "去年那份手册和今年写的时间不一样，以今年为准。"):
            self.assertEqual(qa.tidy_caveat(s), s)

    def test_citation_marker_only_dropped_where_useless(self):
        # 结论/要点里的 [6] 是界面上能点的出处，必须留
        self.assertIn("[6]", qa.tidy("12月9日上午11:00 开会 [6]"))
        # 「注意」那段是纯文本，编号点不动，去掉
        self.assertNotIn("[", qa.tidy("12月9日上午11:00 开会 [6]", keep_cite=False))
        # [F1] 是给模型看的文件编号，界面上只认 [数字]
        self.assertNotIn("F1", qa.tidy("文件《手册》写了时间 [F1]"))

    def test_caveat_kept_when_it_carries_a_change(self):
        """带编号的真冲突不能被"去编号"顺手删掉。"""
        s = qa.tidy_caveat("原定 12月8日晚开会，后改为 12月9日上午 11:00 [3]。")
        self.assertIn("12月9日", s)
        self.assertNotIn("[3]", s)

    def test_caveat_repeating_empty_scope_is_dropped(self):
        self.assertEqual(qa.tidy_caveat("昨天没有任何消息记录。"), "")

    def test_drop_process_talk(self):
        """第二版泄漏：模型不说"提示里说"，改成描述"我查到了什么/材料里写了什么"。

        这三句都是 2026-12-10 第二次截图里的原文——第一版规则没拦住，
        因为里面没有"提示""请勿""以[3]为准"这些词。
        """
        for s in ("手册[F1]仅提及基地设施，未涉及具体会议时间，故以群消息为准。",
                  "聊天记录中无任何关于2026年12月9日开会的信息，"
                  "资料库文件F1也是9月份的旧会议，无法证明昨天有会。",
                  "检索到的消息发生在12月8日及之前，均不是昨天（12月9日）的安排。",
                  "会议实际举办日期（12月9日）与提问中的“昨天”（12月9日）相符，"
                  "通知是提前一天于12月8日发布的。"):
            self.assertEqual(qa.tidy_caveat(s), "", s)

    def test_process_talk_in_points_too(self):
        """要点里也要拦：不然"检索到的消息显示…"就跟着要点一起显示。"""
        raw = ("结论：昨天有军训动员大会。\n"
               "- 检索到的消息显示 12月9日上午 11:00 开会 [2]\n"
               "- 会议地点在大讲堂202 [3]")
        out = kb.parse_answer(raw)
        self.assertEqual(len(out["points"]), 1)
        self.assertIn("大讲堂202", out["points"][0])

    def test_parse_answer_scrubs_every_field(self):
        raw = ("结论：聊天记录和资料库里都没有明确说明昨天有会议。\n"
               "- 提示说明用户问的“昨天”范围内一条消息都没有。\n"
               "- 会议多在 2026-12-08 晚间，通知“进入会议” [1]。\n"
               "注意：所给记录仅覆盖 2026-12-08，不能据此推断昨天开会。")
        out = kb.parse_answer(raw)
        # 结论整句是过程自述 → 清空后拿第一条要点顶上（并把它从要点里去掉，
        # 不然加粗结论和第一条要点会一模一样）
        self.assertIn("2026-12-08", out["conclusion"])
        self.assertIn("[1]", out["conclusion"])
        self.assertEqual(out["points"], [])
        self.assertEqual(out["caveat"], "")

    def test_parse_answer_never_returns_leak_as_conclusion(self):
        out = kb.parse_answer("结论：提示里说范围外只能当背景，不能依据范围外消息推断。")
        self.assertNotIn("提示", out["conclusion"])
        self.assertIn("没有找到", out["conclusion"])

    def test_conclusion_falls_back_to_first_point(self):
        """结论被清空、但要点里有答案时，不能塞一句"都没有明确说明"。

        真实事故：结论写"聊天记录和资料库里都没有明确说明"，下面第一条却是
        "明确定于12月9日上午11:00在大讲堂举行"——两句话当场打架。
        """
        raw = ("结论：聊天记录和资料库里都没有明确说明昨天（12月9日）有会议。\n"
               "- 12月8日发布的军训动员大会通知，明确定于12月9日上午11:00在大讲堂举行 [1]")
        out = kb.parse_answer(raw)
        self.assertNotIn("都没有明确说明", out["conclusion"])
        self.assertIn("12月9日上午11:00", out["conclusion"])

    def test_parse_answer_keeps_empty_empty(self):
        self.assertEqual(kb.parse_answer("")["conclusion"], "")

    def test_prompt_tells_model_not_to_leak(self):
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s",
                 "sent_at": BASE, "text": "军训动员大会定于12月9日上午11点", "next": None}]
        msgs = kb.prompt_of("军训什么时候", hits, {"time": True})
        self.assertIn("给用户看的答案", msgs[0]["content"])
        self.assertIn("请勿", msgs[0]["content"])

    def test_prompt_says_docs_may_not_answer(self):
        """资料库命中了文件，就要告诉模型"命中不等于回答了"，否则它会说
        "资料库里什么都没有"——而界面上正列着那份文件。"""
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s",
                 "sent_at": BASE, "text": "军训动员大会定于12月9日上午11点", "next": None}]
        docs = [{"att_id": 9, "filename": "手册.pdf", "page": 7, "score": 3,
                 "sent_at": BASE, "chat_name": "g", "snippet": "后勤保障", "text": "后勤保障"}]
        msgs = kb.prompt_of("昨天有会议吗", hits, {"time": True}, None, None, docs)
        self.assertIn("资料库文件", msgs[1]["content"])
        self.assertIn("不要说成", msgs[1]["content"])


# ── 6. 检索接入 ─────────────────────────────────────────────
class SearchIntegrationTest(Base):
    def test_window_boosts_matching_day(self):
        old = self.say("调课通知：周三的课改到周五", at=NOW - 20 * 86400)
        new = self.say("调课通知：本周的课改到周五", at=NOW - 3600)
        res = kb.search(self.store, "调课通知", now=NOW)
        ids = [h["id"] for h in res["hits"]]
        self.assertIn(new, ids)
        self.assertIn(old, ids)
        # 问"本周"时，本周发的那条要排在更早那条前面
        res2 = kb.search(self.store, "本周的调课通知", now=NOW)
        self.assertEqual(res2["hits"][0]["id"], new)

    def test_followup_finds_previous_topic(self):
        mid = self.say("军训动员大会定于12月9日上午11:00在大讲堂举行")
        res = kb.search(self.store, "地点呢", now=NOW, prev="军训什么时候开始")
        self.assertTrue(res["ok"])
        self.assertEqual(res["hits"][0]["id"], mid)

    def test_followup_without_prev_goes_elsewhere(self):
        self.say("军训动员大会定于12月9日在大讲堂举行")
        res = kb.search(self.store, "地点呢", now=NOW)
        # 没有上一问，"地点呢"没有话题，检索不到那条军训通知
        self.assertFalse([h for h in res["hits"] if "军训" in h["text"]])

    def test_vague_question_asks_back(self):
        res = kb.search(self.store, "那个什么时候", now=NOW)
        self.assertTrue(res.get("clarify"))
        self.assertIn("指哪件事", res["answer"])

    def test_result_carries_confidence(self):
        self.say("军训动员大会定于12月9日上午11:00在大讲堂举行")
        res = kb.search(self.store, "军训在哪集合", now=NOW)
        self.assertIn("confidence", res)
        self.assertIn("coverage", res)
        self.assertIn("analysis", res)
        self.assertTrue(0.0 <= res["confidence"] <= 1.0)

    def test_entity_not_in_evidence_drops_coverage(self):
        self.say("军训动员大会定于12月9日在大讲堂举行")
        res = kb.search(self.store, "「张三」的申请表交了吗", now=NOW)
        self.assertLess(res["coverage"], 1.0)

    def test_missing_entity_caps_confidence(self):
        # 问的人一条原文都没提到：这些命中只是"词碰上了"，不能算有把握
        self.say("周六要交了")
        res = kb.search(self.store, "「张三」的申请表交了吗", now=NOW)
        self.assertEqual(res["miss_entities"], ["张三"])
        self.assertLessEqual(res["confidence"], 0.30)

    def test_known_participant_is_an_entity(self):
        # 群里真有其人：不写引号也认得出，因为参与者表里有这个名字
        self.say("申请表我收齐了", sender="李四")
        self.say("军训动员大会定于12月9日")
        res = kb.search(self.store, "李四收齐了吗", now=NOW)
        self.assertIn("李四", res["entities"])

    def test_followup_keeps_time_intent(self):
        # "地点呢"本身只有"地点"，但话题是上一问的"什么时候"。
        # 早先合并意图时用了 setdefault，time 已存在（False）就补不进来，
        # 带日期的通知排不到前面。
        self.say("军训动员大会定于12月9日上午11:00在大讲堂举行")
        res = kb.search(self.store, "地点呢", now=NOW, prev="军训什么时候开始")
        self.assertTrue(res["intent"]["time"])
        self.assertTrue(res["intent"]["place"])


# ── 6b. 时间范围用在检索上 ─────────────────────────────────
class TimeRetrievalTest(Base):
    def test_in_window_wins_and_older_is_trimmed(self):
        # 昨天有 3 条相关，更早有 5 条同样相关：昨天的排前面，更早的只留一两条件背景
        for k in range(3):
            self.say(f"补课通知：昨晚{k + 1}班补课", at=NOW - 86400 + k * 600)
        for k in range(5):
            self.say(f"补课通知：上个月{k + 1}号补课", at=NOW - (30 + k) * 86400)
        res = kb.search(self.store, "昨天有补课吗", now=NOW)
        ts = res["time_scope"]
        self.assertEqual(ts["in_window"], 3)
        self.assertGreater(ts["dropped"], 0)
        # 排在前面的必须是昨天那几条
        for h in res["hits"][:3]:
            self.assertGreaterEqual(h["sent_at"], NOW - 86400)

    def test_empty_window_explains_data_gap(self):
        # 库里最新只到 20 天前：要说"可能没同步"，而不是含糊的"没找到"
        self.say("补课通知：下周补课", at=NOW - 20 * 86400)
        res = kb.search(self.store, "昨天有补课吗", now=NOW)
        ts = res["time_scope"]
        self.assertTrue(ts["empty"])
        self.assertIn("没有消息记录", ts["note"])
        self.assertIn("同步", ts["note"])
        # 证据都在范围外，把握不能算高
        self.assertLessEqual(res["confidence"], 0.25)
        self.assertIn(ts["note"], res["answer"])

    def test_empty_window_with_fresh_data_has_no_sync_hint(self):
        self.say("今天的通知", at=NOW - 600)
        self.say("补课通知：下周补课", at=NOW - 20 * 86400)
        res = kb.search(self.store, "昨天有补课吗", now=NOW)
        ts = res["time_scope"]
        self.assertTrue(ts["empty"])
        self.assertNotIn("同步", ts["note"])

    def test_no_time_expression_falls_back_to_keyword_order(self):
        # 没有时间表达：time_scope 为空，结果与"只按关键词"一致，不做任何裁剪
        old = self.say("调课通知：周三的课改到周五", at=NOW - 30 * 86400)
        new = self.say("调课通知：本周的课改到周五", at=NOW - 3600)
        res = kb.search(self.store, "调课通知", now=NOW)
        self.assertIsNone(res["time_scope"])
        ids = [h["id"] for h in res["hits"]]
        self.assertIn(old, ids)
        self.assertIn(new, ids)

    def test_weak_window_does_not_trim(self):
        for k in range(3):
            self.say(f"今年的通知{k}", at=NOW - 86400 - k * 60)
        for k in range(3):
            self.say(f"去年的通知{k}", at=NOW - (400 + k) * 86400)
        res = kb.search(self.store, "今年的通知", now=NOW)
        self.assertEqual(res["time_scope"]["dropped"], 0)
        self.assertFalse(res["time_scope"]["empty"])

    def test_preview_message_before_window_is_kept(self):
        # 通知是提前一天发的："明天补课" —— 问昨天时它在 B 档，不能被裁掉
        prev_day = self.say("通知：明天晚上补课", at=NOW - 2 * 86400 + 3600)
        res = kb.search(self.store, "昨天有补课吗", now=NOW)
        self.assertIn(prev_day, [h["id"] for h in res["hits"]])

    def test_prompt_tells_model_when_window_is_empty(self):
        self.say("补课通知：下周补课", at=NOW - 20 * 86400)
        res = kb.search(self.store, "昨天有补课吗", now=NOW)
        msgs = kb.prompt_of("昨天有补课吗", res["hits"], res["intent"],
                            res["analysis"], res["conflicts"])
        body = msgs[-1]["content"]
        self.assertIn("一条消息都没有", body)
        self.assertIn("昨天", body)


# ── 7. 归纳与兜底 ───────────────────────────────────────────
class AnswerPathTest(Base):
    def conf(self):
        return {"api_key": "k", "base_url": "http://example.invalid/v1", "model": "m"}

    def test_fabricated_answer_falls_back_to_quotes(self):
        self.say("军训动员大会定于12月9日上午11:00在大讲堂举行")
        reply = "结论：军训改到 6 月 8 日下午 3 点。\n- 地点另行通知"
        with mock.patch("qunyu.agent.chat", return_value=(reply, "")):
            r = kb.ask(self.store, self.conf(), "军训什么时候", mode="ai", now=NOW)
        # 编的日期不能当答案：退回原文关键句，并说明原因
        self.assertFalse(r["ai"]["ok"])
        self.assertTrue(r["ai"].get("offline"))
        self.assertIn("原文", r["ai"].get("caveat") or "")
        self.assertNotIn("6 月 8 日", r["ai"].get("conclusion") or "")

    def test_grounded_answer_keeps_confidence(self):
        self.say("军训动员大会定于12月9日上午11:00在大讲堂举行")
        reply = "结论：12 月 9 日上午 11:00 在大讲堂。\n- 全体参加 [1]"
        with mock.patch("qunyu.agent.chat", return_value=(reply, "")):
            r = kb.ask(self.store, self.conf(), "军训什么时候", mode="ai", now=NOW)
        ai = r["ai"]
        self.assertTrue(ai["ok"])
        self.assertFalse(ai["low"])
        self.assertEqual(ai["ungrounded"], [])
        self.assertGreater(ai["confidence"], 0.5)

    def test_low_confidence_gets_caveat(self):
        self.say("明天记得带学生证")
        reply = "结论：12 月 9 日带学生证。"
        with mock.patch("qunyu.agent.chat", return_value=(reply, "")):
            r = kb.ask(self.store, self.conf(), "要带什么", mode="ai", now=NOW)
        ai = r["ai"]
        if ai.get("ok"):
            # 日期不在原文里 → 要么被拦下，要么带一句"核对原文"
            self.assertTrue(ai.get("low") or ai.get("ungrounded"))
            if ai.get("caveat"):
                self.assertIn("原文", ai["caveat"])

    def test_conflict_reaches_prompt(self):
        self.say("通知：军训定于12月9日上午11点")
        self.say("通知：军训改为12月12日上午9点")
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：军训定于12月9日上午11点", "next": None},
                {"id": 2, "chat_id": 1, "chat_name": "g", "sender": "s", "sent_at": BASE,
                 "text": "通知：军训改为12月12日上午9点", "next": None}]
        ana = qa.analyze("军训什么时候", NOW)
        confl = qa.conflicts_of(hits, {"time": True})
        msgs = kb.prompt_of("军训什么时候", hits, {"time": True}, ana, confl)
        self.assertIn("不同日期", msgs[1]["content"])
        self.assertIn("当前时间", msgs[1]["content"])

    def test_followup_prompt_says_it_is_followup(self):
        hits = [{"id": 1, "chat_id": 1, "chat_name": "g", "sender": "s",
                 "sent_at": BASE, "text": "军训在大讲堂集合", "next": None}]
        ana = qa.analyze("地点呢", NOW, prev="军训什么时候开始")
        msgs = kb.prompt_of("地点呢", hits, {"place": True}, ana, None)
        self.assertIn("接着上一问", msgs[1]["content"])

    def test_no_hits_mentions_missing_entity(self):
        r = kb.ask(self.store, {}, "张三的申请表交了吗", now=NOW)
        self.assertEqual(r["hits"], [])


if __name__ == "__main__":
    def test_wednesday_from_monday_screenshot(self):
        """12-07（周一）发的图写着「周三晚上大讲堂104」，问 12-09（周三）。"""
        self.assertTrue(qa.content_time_hit(
            "提醒下同学们明晚周二晚上大讲堂 104 上课，周三晚上大讲堂 104",
            self._sent(2026, 12, 7), self._win(2026, 12, 9)))

    def test_next_wednesday_not_this_wednesday(self):
        """「下周三」不能被当成本周三——长的写法要先匹配。"""
        # 12-07 周一发的「下周三」是 12-16，不是 12-09
        self.assertFalse(qa.weekday_hit("下周三交表", self._sent(2026, 12, 7),
                                        self._win(2026, 12, 9)))
        self.assertTrue(qa.weekday_hit("下周三交表", self._sent(2026, 12, 7),
                                       self._win(2026, 12, 16)))

    def test_no_weekday_word(self):
        self.assertFalse(qa.weekday_hit("交作业", self._sent(2026, 12, 7),
                                        self._win(2026, 12, 9)))


class SynonymTest(unittest.TestCase):
    """截图里写「上课」，用户问「补课」——字面不重合，不补同义词就搜不到。"""

    def test_buke_expands_to_shangke(self):
        self.assertIn("上课", qa.expand_terms(["补课"]))


if __name__ == "__main__":
    unittest.main()
