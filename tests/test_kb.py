"""本地知识库问答的单元测试。

没有模型时的问答 = 检索。所以测试的重点是**检索式**：

1. 疑问词要摘掉，否则"学分怎么算"里留下的"算"会把结果筛没。
2. 用户输入里的引号/OR 不能改掉查询语义（FTS5 语法注入）。
3. 整句都命中的要排在"只命中一个词"的前面。
4. 噪音消息不进结果。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import kb, qa
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class KbBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "26广电2班",
            sender: str = "班长", noise: bool = False) -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender)])
        mid = int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])
        if noise:
            c = self.store.conn()
            c.execute("UPDATE message SET is_noise=1 WHERE id=?", (mid,))
            c.commit()
        return mid


class TermsTest(unittest.TestCase):
    def test_question_words_removed(self):
        blocks = kb.terms_of("请问学分怎么算")
        self.assertEqual(blocks, [["学分"]])

    def test_blocks_are_anded(self):
        blocks = kb.terms_of("转专业 条件")
        self.assertEqual(len(blocks), 2)
        self.assertIn("转专", blocks[0])
        self.assertEqual(blocks[1], ["条件"])

    def test_single_char_block_dropped(self):
        # "算"整块只有一个字，留着只会把结果筛没
        self.assertNotIn(["算"], kb.terms_of("学分怎么算"))

    def test_terms_are_always_quoted(self):
        """词一律加引号，用户输入里的 OR / 引号改不掉查询语义。"""
        expr = kb.match_expr(kb.terms_of('学分" OR 1=1'))
        self.assertTrue(all(p.startswith('("') for p in expr.split(" AND ")))
        # 用户打的 OR 变成了一个普通词，不是运算符
        self.assertIn('"or"', expr)

    def test_empty_after_stopwords(self):
        self.assertEqual(kb.terms_of("请问怎么样"), [])


class SearchTest(KbBase):
    def test_finds_chinese_by_bigram(self):
        mid = self.say("关于学生证确认的通知：请大家核对信息")
        r = kb.search(self.store, "学生证")
        self.assertTrue(r["ok"])
        self.assertEqual(r["hits"][0]["id"], mid)

    def test_exact_phrase_first(self):
        self.say("学分绩点怎么算我也不清楚，反正每学期都有")
        exact = self.say("学分绩点按必修课的学时计算")
        r = kb.search(self.store, "学分绩点")
        self.assertEqual(r["hits"][0]["id"], exact)

    def test_versions_collapsed(self):
        """接龙的多个快照是同一件事，不能当成多条不同答案。"""
        self.say("#接龙 确认学生证\n\n1. 赵雪鸥")
        self.say("#接龙 确认学生证\n\n1. 赵雪鸥\n2. 卓紫炫")
        self.say("#接龙 确认学生证\n\n1. 赵雪鸥\n2. 卓紫炫\n3. 唐铭")
        r = kb.search(self.store, "学生证确认")
        self.assertEqual(len(r["hits"]), 1)
        self.assertEqual(r["hits"][0].get("also"), 2)
        self.assertIn("唐铭", r["hits"][0]["text"])     # 留的是最完整的那版
        self.assertIn("另有 2 版", r["answer"])

    def test_noise_excluded(self):
        self.say("学生证确认 学生证确认 学生证确认", noise=True)
        r = kb.search(self.store, "学生证")
        self.assertEqual(r["hits"], [])

    def test_short_query_rejected(self):
        self.assertFalse(kb.search(self.store, "学")["ok"])

    def test_weird_input_does_not_crash(self):
        self.say("宿舍几点关门")
        for q in ['"', "OR", "NEAR(", "a*b", "()"]:
            r = kb.search(self.store, q)      # 不抛异常即可
            self.assertIn("ok", r)

    def test_sender_and_chat_in_result(self):
        self.say("宿舍 23 点关门", chat="南苑五栋", sender="宿管亚姨")
        h = kb.search(self.store, "宿舍关门")["hits"][0]
        self.assertEqual(h["chat_name"], "南苑五栋")
        self.assertEqual(h["sender"], "宿管亚姨")

    def test_answer_lists_evidence(self):
        self.say("宿舍 23 点关门", chat="南苑五栋")
        r = kb.search(self.store, "宿舍关门")
        self.assertIn("找到 1 条", r["answer"])
        self.assertIn("南苑五栋", r["answer"])

    def test_empty_answer(self):
        self.assertIn("没有找到", kb.compose("x", []))


class IntentTest(unittest.TestCase):
    """口语疑问词只说明"问的是哪类信息"，不该当成检索词。"""

    def test_time_word_is_not_a_term(self):
        flat = [t for b in kb.terms_of("军训啥时候开始") for t in b]
        self.assertNotIn("啥时", flat)
        self.assertNotIn("时候", flat)
        self.assertIn("军训", flat)

    def test_time_intent_detected(self):
        for q in ("军训啥时候开始", "什么时候交表", "几号考试", "截止时间是多少"):
            self.assertTrue(kb.intents_of(q)["time"], q)

    def test_plain_question_has_no_intent(self):
        self.assertFalse(kb.intents_of("学生证怎么确认")["time"])
        self.assertFalse(kb.intents_of("学生证怎么确认")["place"])

    def test_place_intent(self):
        self.assertTrue(kb.intents_of("动员大会在哪开")["place"])


class RecallTest(KbBase):
    def test_time_notice_ranks_first(self):
        """问"啥时候"时，写着"定于 12 月 9 日"的通知要排到闲聊前面。"""
        self.say("军训真累啊")
        notice = self.say("军训动员大会通知：学院定于12月9日上午11:00在大讲堂召开")
        r = kb.search(self.store, "军训啥时候开始")
        self.assertEqual(r["hits"][0]["id"], notice)
        self.assertTrue(r["intent"]["time"])

    def test_relax_when_and_is_too_strict(self):
        """两个词块 AND 只剩一条时，放宽到最关键的块，别让答案被筛掉。"""
        self.say("奖学金申请条件见附件")
        self.say("奖学金名单公示了")
        r = kb.search(self.store, "奖学金 申请")
        self.assertTrue(r["relaxed"])
        self.assertLess(r["blocks_used"], r["blocks_total"])
        self.assertGreaterEqual(len(r["hits"]), 2)

    def test_reply_after_question_is_attached(self):
        """问"几点关门"的人会有一堆，答案在下面那句回话里。"""
        ask = self.say("阿姨，宿舍几点关门", chat="南苑五栋", sender="小李")
        self.say("11点半", at=BASE + 120, chat="南苑五栋", sender="宿管亚姨")
        h = kb.search(self.store, "宿舍关门")["hits"][0]
        self.assertEqual(h["id"], ask)
        self.assertEqual(h["next"]["text"], "11点半")
        self.assertEqual(h["next"]["sender"], "宿管亚姨")

    def test_reply_too_far_is_not_attached(self):
        self.say("阿姨，宿舍几点关门", chat="南苑五栋")
        self.say("11点半", at=BASE + 7200, chat="南苑五栋")     # 两小时后，早换话题了
        h = kb.search(self.store, "宿舍关门")["hits"][0]
        self.assertNotIn("next", h)

    def test_scanned_reported(self):
        self.say("宿舍几点关门")
        self.assertGreaterEqual(kb.search(self.store, "宿舍关门")["scanned"], 1)


class ParseAnswerTest(unittest.TestCase):
    def test_markers_split(self):
        out = kb.parse_answer(
            "结论：12 月 9 日上午 11:00 开动员大会。\n"
            "- 地点在大讲堂 [1]\n- 中文类在 202 [2]\n"
            "注意：原定 12 月 8 日，已改期 [3]")
        self.assertIn("12 月 9 日", out["conclusion"])
        self.assertEqual(len(out["points"]), 2)
        self.assertIn("改期", out["caveat"])

    def test_plain_text_falls_back(self):
        out = kb.parse_answer("9 月 5 日开始")
        self.assertEqual(out["conclusion"], "9 月 5 日开始")

    def test_empty(self):
        self.assertEqual(kb.parse_answer("")["conclusion"], "")

    def test_citation_kept_in_points(self):
        out = kb.parse_answer("- 在大讲堂 [1]")
        self.assertIn("[1]", out["points"][0])

    def test_caveat_written_as_bullet_still_a_caveat(self):
        """模型常写成「- 注意：…」，不能当普通要点显示。"""
        out = kb.parse_answer("结论：12 月 9 日。\n- 注意：原定 12 月 8 日，已改期 [2]")
        self.assertIn("改期", out["caveat"])
        self.assertEqual(out["points"], [])

    def test_markdown_bold_stripped(self):
        out = kb.parse_answer("**结论：** 12 月 9 日")
        self.assertTrue(out["conclusion"].startswith("12 月 9 日"))


class EvidenceTest(unittest.TestCase):
    def test_per_chat_cap(self):
        """一个热闹的群不能替所有群说话。"""
        hits = [{"chat_id": 1, "text": "x" * 10} for _ in range(10)]
        hits.append({"chat_id": 2, "text": "y" * 10})
        ev = kb.evidence(hits, limit=20, per_chat=4)
        self.assertEqual(len([h for h in ev if h["chat_id"] == 1]), 4)
        self.assertEqual(len(ev), 5)

    def test_budget_limits_size(self):
        hits = [{"chat_id": i, "text": "x" * 4000} for i in range(5)]
        self.assertEqual(len(kb.evidence(hits, limit=20, per_chat=5, budget=6000)), 1)

    def test_next_survives(self):
        hits = [{"chat_id": 1, "text": "q", "next": {"text": "a", "sender": "s"}}]
        self.assertEqual(kb.evidence(hits)[0]["next"]["text"], "a")


class AskAiTest(KbBase):
    def test_without_model_says_so(self):
        out = kb.ask_ai({}, "q", [{"sent_at": BASE, "chat_name": "群",
                                   "sender": "甲", "text": "内容"}])
        self.assertFalse(out["ok"])
        self.assertIn("模型", out["detail"])

    def test_summary_is_parsed(self):
        from unittest import mock
        self.say("军训动员大会通知：定于12月9日上午11:00在大讲堂")
        conf = {"api_key": "k", "base_url": "http://example.invalid/v1", "model": "m"}
        reply = ("结论：12 月 9 日上午 11:00 开动员大会。\n"
                 "- 地点在大讲堂 [1]")
        with mock.patch("qunyu.agent.chat", return_value=(reply, "")):
            r = kb.ask(self.store, conf, "军训啥时候开始", mode="ai")
        self.assertTrue(r["ai"]["ok"])
        self.assertIn("12 月 9 日", r["ai"]["conclusion"])
        self.assertEqual(len(r["ai"]["points"]), 1)
        self.assertGreaterEqual(r["ai"]["used"], 1)

    def test_model_error_keeps_hits(self):
        from unittest import mock
        self.say("军训动员大会通知：定于12月9日上午11:00")
        conf = {"api_key": "k", "base_url": "http://example.invalid/v1", "model": "m"}
        with mock.patch("qunyu.agent.chat", return_value=("", "连接超时")):
            r = kb.ask(self.store, conf, "军训", mode="ai")
        self.assertFalse(r["ai"]["ok"])
        self.assertIn("超时", r["ai"]["detail"])
        self.assertTrue(r["hits"])                # 归纳失败不影响检索结果


class ClockTest(KbBase):
    """回归：问「今天是几号」曾去翻聊天记录，模型照着旧消息里的日期答，
    把 12 月 10 日答成「2026 年 6 月 8 日，星期一」。时间基准不该检索。"""

    def test_today_answer_from_clock(self):
        import datetime
        out = kb.ask(self.store, {}, "今天是几号")
        self.assertTrue(out["ok"])
        self.assertTrue(out.get("clock"))
        self.assertEqual(out["hits"], [])
        now = datetime.datetime.now()
        self.assertIn(f"{now.year}年{now.month}月{now.day}日", out["answer"])

    def test_ai_mode_also_short_circuits(self):
        out = kb.ask(self.store, {}, "今天是几号", mode="ai")
        self.assertTrue(out["ai"]["ok"])
        self.assertTrue(out["ai"].get("clock"))
        self.assertIn("星期", out["ai"]["conclusion"])

    def test_what_time(self):
        import datetime
        s = kb.clock_answer("现在几点")
        self.assertIn(datetime.datetime.now().strftime("%H:%M"), s or "")

    def test_not_clock_question(self):
        # 带别的内容就不该直答，否则「今天几号考试」会被吃掉答案
        for q in ("今天几号考试", "今天有什么作业", "军训什么时候开始", "上课时间"):
            self.assertIsNone(kb.clock_answer(q), q)

    def test_prompt_carries_current_date(self):
        import datetime
        msgs = kb.prompt_of("上周的调课通知", [
            {"id": 1, "chat_id": 1, "sent_at": BASE, "chat_name": "群",
             "sender": "甲", "text": "内容"}])
        now = datetime.datetime.now()
        self.assertIn(f"{now.year}-{now.month:02d}-{now.day:02d}", msgs[1]["content"])

    def test_agent_system_has_date(self):
        from qunyu import agent
        line = agent.now_line()
        self.assertIn("当前时间", line)
        self.assertIn("星期", line)


class ApiKbTest(KbBase):
    """回归：`agent.conf` 是 property，早先写成 `conf()` 每次勾 AI 都报
    `'dict' object is not callable`，功能一直是坏的。"""

    def api(self, conf):
        from types import SimpleNamespace

        from qunyu.server import Api
        svc = SimpleNamespace(enricher=None, agent=SimpleNamespace(conf=conf))
        return Api(self.store, svc)

    def test_search_mode_works(self):
        self.say("关于学生证确认的通知")
        out = self.api({}).kb_ask({"q": "学生证", "mode": "search"})
        self.assertTrue(out["ok"])
        self.assertNotIn("ai", out)

    def test_ai_mode_reaches_model(self):
        from unittest import mock
        self.say("军训动员大会通知：定于12月9日上午11:00")
        conf = {"api_key": "k", "base_url": "http://example.invalid/v1", "model": "m"}
        with mock.patch("qunyu.agent.chat", return_value=("结论：12 月 9 日 [1]", "")):
            out = self.api(conf).kb_ask({"q": "军训啥时候开始", "mode": "ai"})
        self.assertTrue(out["ai"]["ok"], out.get("ai"))
        self.assertIn("12 月 9 日", out["ai"]["conclusion"])


if __name__ == "__main__":
    unittest.main()

class SynTest(KbBase):
    """问"会议"要能搜到"动员大会"。

    真实场景（2026-12-10 截图）：问"昨天有什么关于军训的会议"答得出 11:00 的
    动员大会，问"昨天有什么会议"却答"没有会议"——因为那条通知写的是"大会"，
    FTS 按字面匹配，一个"会议"都没有。同一件事两个答案，比答错更伤信任。
    """

    def test_original_term_stays_first(self):
        toks = qa.expand_terms(["会议"])
        self.assertEqual(toks[0], "会议")
        self.assertIn("大会", toks)

    def test_unknown_word_untouched(self):
        # 不在表里的词不能凭空扩，否则等于把检索放宽成"什么都算命中"
        self.assertEqual(qa.expand_terms(["张三"]), ["张三"])

    def test_verb_form_not_expanded(self):
        """只补名词形。"开会"试过，会把"到205开会!"这种闲聊顶到最前面。"""
        self.assertNotIn("开会", qa.expand_terms(["会议"]))

    def test_meeting_query_finds_assembly_notice(self):
        mid = self.say("军训动员大会通知：学院定于12月9日上午11:00在大讲堂开展")
        self.say("今晚的班会推迟到9:20")
        r = kb.search(self.store, "昨天有什么会议", now=BASE)
        ids = [h["id"] for h in r["hits"]]
        self.assertIn(mid, ids)

    def test_notice_about_the_day_ranks_first(self):
        """通知常常是前一天发的：按发送时间它在范围外，可它才是答案。

        不补这一条，短句"这里不是选美大会"靠 bm25 会排在真通知前面。
        """
        notice = self.say("军训动员大会通知：学院定于12月9日上午11:00在大讲堂开展")
        self.say("这里不是选美大会", at=BASE - 86400 * 5)
        r = kb.search(self.store, "昨天有什么会议", now=BASE + 86400 * 2)
        self.assertEqual(r["hits"][0]["id"], notice)
