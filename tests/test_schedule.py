"""日程抽取的回归测试。

规则型抽取最容易"改一个词崩一片"，所以每条规则钉一个用例：
时间算错 12 小时、把吐槽当截止、把整段通知当标题，都是真实踩过的坑。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.enrich import Enricher
from qunyu.schedule import DEFAULT_PERIODS, extract_events
from qunyu.store import RawMessage, Store
from qunyu.todo import parse_due

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


def one(text: str, ts: int = BASE_TS, periods=None):
    evs = extract_events(text, "text", ts, periods=periods)
    return evs[0] if evs else None


def hm(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


class TestExtractEvents(unittest.TestCase):
    def test_afternoon_meeting(self):
        e = one("明天下午3点在教三201开会，请准时参加")
        self.assertIsNotNone(e)
        self.assertEqual(e.kind, "meeting")
        self.assertEqual(hm(e.start_at), "12-09 15:00")
        self.assertEqual(e.place, "教三201")

    def test_period_becomes_clock(self):
        e = one("周三 1-2 节 大学英语，教一301")
        self.assertEqual(e.kind, "class")
        self.assertEqual(hm(e.start_at), "12-09 08:00")
        self.assertEqual(datetime.datetime.fromtimestamp(e.end_at).strftime("%H:%M"), "09:40")

    def test_period_table_is_configurable(self):
        periods = dict(DEFAULT_PERIODS)
        periods[1] = ("09:30", "10:15")
        e = one("周三第1节 班会", periods=periods)
        self.assertEqual(hm(e.start_at), "12-09 09:30")

    def test_weekly_repeat(self):
        e = one("每周二 3-4 节 高等数学 教二205")
        self.assertEqual(e.repeat, "weekly")
        self.assertEqual(e.weekday, 1)
        self.assertEqual(hm(e.start_at), "12-15 10:00")

    def test_exam_range(self):
        e = one("考试时间：12月20日 9:00-11:00，考场待定")
        self.assertEqual(e.kind, "exam")
        self.assertEqual(hm(e.start_at), "12-20 09:00")
        self.assertEqual(datetime.datetime.fromtimestamp(e.end_at).strftime("%H:%M"), "11:00")

    def test_deadline_is_all_day(self):
        e = one("报名截止：12月10日")
        self.assertEqual(e.kind, "deadline")
        self.assertEqual(e.all_day, 1)

    def test_evening_is_21_not_9(self):
        # 曾经把"晚 9 点"算成上午 9 点，日程直接错 12 小时
        e = one("今晚9点开组会")
        self.assertEqual(hm(e.start_at), "12-08 21:00")
        self.assertEqual(parse_due("今晚9点", BASE_TS) and
                         datetime.datetime.fromtimestamp(
                             parse_due("今晚9点", BASE_TS)).strftime("%H:%M"), "21:00")

    def test_morning_stays_am(self):
        e = one("明天上午9点开会")
        self.assertEqual(hm(e.start_at), "12-09 09:00")

    def test_rejects_chatter(self):
        for text in ("明天见", "昨天吃了火锅", "哈哈哈哈哈", "收到"):
            self.assertIsNone(one(text), text)

    def test_rejects_ddl_venting(self):
        # "ddl 的视频没剪完"是焦虑，不是日程
        self.assertIsNone(one("ddl的视频没剪完,感觉要死了"))

    def test_ignores_system_kind(self):
        self.assertEqual(extract_events("明天下午3点开会", "system", BASE_TS), [])

    def test_ignores_forwarded_history(self):
        self.assertEqual(
            extract_events("群聊的聊天记录 张三: 明天下午3点开会", "text", BASE_TS), [])

    def test_title_drops_time_words(self):
        e = one("【通知】2026年12月12日（周五）14:30-16:30 在图书馆报告厅举办就业宣讲会")
        self.assertEqual(e.kind, "activity")
        self.assertEqual(e.place, "图书馆报告厅")
        self.assertNotIn("14:30", e.title)
        self.assertNotIn("12月12日", e.title)
        self.assertIn("宣讲会", e.title)

    def test_title_does_not_swallow_whole_notice(self):
        body = ("【讲座报名通知】\n各位副班:\n大家好!\n"
                "时间：12月9日9:00\n地点：图书馆报告厅")
        evs = extract_events(body, "text", BASE_TS)
        self.assertTrue(evs)
        # 标题只取第一行，不能是整段正文
        self.assertLessEqual(len(evs[0].title), 40)
        self.assertNotIn("\n", evs[0].title)

    def test_dedupes_same_event_in_one_message(self):
        text = "12月10日9:00开会。12月10日9:00开会。"
        self.assertEqual(len(extract_events(text, "text", BASE_TS)), 1)


class TestScheduleMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.cfg = Config.load()
        self.en = Enricher(self.store, self.cfg)

    def _msg(self, text, ts=BASE_TS, chat="测试群"):
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=ts,
            sender_key="user:a", sender_name="甲", source="test")])

    def test_enrich_writes_events(self):
        self._msg("明天下午3点在教三201开会")
        self.en.run(limit=100, files_limit=0)
        rows = self.store.schedule(BASE_TS, BASE_TS + 7 * 86400)
        self.assertTrue(any(r["kind"] == "meeting" for r in rows))

    def test_same_message_not_twice(self):
        # 一条"晚 9 点开班会"不该既算截止又算会议
        self._msg("请大家注意，明晚9点整将在腾讯会议开展一次线上班会")
        self.en.run(limit=100, files_limit=0)
        rows = self.store.schedule(BASE_TS, BASE_TS + 7 * 86400)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["kind"], "meeting")
        self.assertEqual(hm(rows[0]["start_at"]), "12-09 21:00")

    def test_weekly_expands_in_window(self):
        self._msg("每周二 3-4 节 高等数学")
        self.en.run(limit=100, files_limit=0)
        rows = self.store.schedule(BASE_TS, BASE_TS + 30 * 86400)
        weekly = [r for r in rows if r["repeat"] == "weekly"]
        self.assertGreaterEqual(len(weekly), 3)

    def test_reset_events_clears(self):
        self._msg("明天下午3点开会")
        self.en.run(limit=100, files_limit=0)
        self.en.reset("events")
        self.assertEqual(
            self.store.conn().execute("SELECT COUNT(*) FROM event").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
