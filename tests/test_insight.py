"""察觉层的单元测试。

这一层的输出会直接变成"今天该干什么"的清单，所以错的方式很具体：
周次差一位、把没截止的算成欠账、把三个月前的事当紧急提醒。
测试就按这三件事写。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import insight
from qunyu.store import RawMessage, Store

DAY = 86400
# 2026-12-07 是周一，适合当学期起点
TERM = int(datetime.datetime(2026, 12, 7, 0, 0).timestamp())


class InsightBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.chat = self.store.ensure_chat("chat:A", "26广电2班")

    def tearDown(self):
        self.store.close()

    def todo(self, text: str, due: int | None, owner: str = "") -> int:
        return self.store.add_todo(text, due_at=due, owner=owner)

    def event(self, title: str, at: int, kind: str = "deadline") -> int:
        return self.store.add_event(kind=kind, title=title, start_at=at)


class WeekTest(InsightBase):
    def test_week_number(self):
        self.assertEqual(insight.week_no(TERM, TERM), 1)
        self.assertEqual(insight.week_no(TERM, TERM + 7 * DAY), 2)
        self.assertEqual(insight.week_no(TERM, TERM + 6 * DAY + 86399), 1)

    def test_before_term_is_zero_not_negative(self):
        """开学前显示"第 0 周"，不是"第 -2 周"。"""
        self.assertEqual(insight.week_no(TERM, TERM - 15 * DAY), 0)

    def test_term_manual_overrides_guess(self):
        self.assertFalse(self.store.term()["manual"])
        self.store.set_term(TERM, 18, "2026 秋季")
        t = self.store.term()
        self.assertTrue(t["manual"])
        self.assertEqual((t["start_at"], t["weeks"], t["name"]),
                         (TERM, 18, "2026 秋季"))
        # 推算值也不再被"最早一条日程"带偏
        self.event("很早的事", TERM - 40 * DAY)
        self.assertEqual(self.store.term_start(), TERM)


class BriefingTest(InsightBase):
    def test_today_only_future(self):
        now = TERM + 10 * 3600              # 周一 10:00
        self.event("下午的会", now + 3 * 3600, "meeting")
        self.event("已经开始的课", now - 3600, "class")
        b = insight.briefing(self.store, now)
        titles = [x["title"] for x in b["today"]]
        self.assertIn("下午的会", titles)
        self.assertNotIn("已经开始的课", titles)

    def test_overdue_sorted_oldest_first(self):
        now = TERM + 10 * 3600
        self.todo("昨天的事", now - DAY)
        self.todo("三天前的事", now - 3 * DAY)
        b = insight.briefing(self.store, now)
        self.assertEqual([x["text"] for x in b["overdue"]],
                         ["三天前的事", "昨天的事"])
        self.assertEqual(b["overdue"][0]["days"], 3)

    def test_deadline_within_week(self):
        now = TERM + 10 * 3600
        self.event("交实验报告", now + 2 * DAY)
        b = insight.briefing(self.store, now)
        self.assertEqual(b["counts"]["deadlines"], 1)
        self.assertAlmostEqual(b["deadlines"][0]["in_hours"], 48, delta=0.2)

    def test_tomorrow_skips_deadlines(self):
        """明天只列日程：截止已经在「截止守卫」里按紧迫度排过，不在这儿重复一遍。"""
        now = TERM + 10 * 3600              # 周一 10:00
        self.event("周二上午的课", now + DAY + 3600, "class")
        self.event("周二要交的报告", now + DAY + 2 * 3600, "deadline")
        b = insight.briefing(self.store, now)
        self.assertEqual([x["title"] for x in b["tomorrow"]], ["周二上午的课"])
        self.assertEqual(b["counts"]["tomorrow"], 1)
        self.assertEqual([x["title"] for x in b["today"]], [])

    def test_tomorrow_does_not_reach_day_after(self):
        """后天的事不进明天——不然"明天"会越列越长。"""
        now = TERM + 10 * 3600
        self.event("后天的课", now + 2 * DAY, "class")
        b = insight.briefing(self.store, now)
        self.assertEqual(b["tomorrow"], [])


class RhythmTest(InsightBase):
    def test_buckets_by_week(self):
        self.store.set_term(TERM, 20)
        self.event("第 1 周的截止", TERM + 3600)
        self.event("第 3 周的考试", TERM + 14 * DAY + 3600, "exam")
        r = insight.rhythm(self.store, TERM + 3600, 20)
        self.assertEqual(len(r["weeks"]), 20)
        self.assertEqual(r["weeks"][0]["total"], 1)
        self.assertEqual(r["weeks"][2]["counts"].get("exam"), 1)
        self.assertTrue(r["weeks"][0]["is_now"])
        self.assertTrue(r["weeks"][1]["past"] is False)

    def test_pattern_counts_weekday(self):
        self.store.set_term(TERM, 20)
        self.event("周一截止", TERM + 10 * 3600)
        self.event("又一个周一截止", TERM + 9 * 3600)
        self.event("周二考试", TERM + DAY + 10 * 3600, "exam")
        r = insight.rhythm(self.store, TERM, 20)
        self.assertEqual(r["pattern"]["weekday"][0], 2)   # 周一
        self.assertEqual(r["pattern"]["weekday"][1], 1)   # 周二
        self.assertEqual(r["pattern"]["busiest"][0]["no"], 1)

    def test_classes_do_not_pollute_pattern(self):
        self.store.set_term(TERM, 20)
        self.event("每周一的课", TERM + 3600, "class")
        r = insight.rhythm(self.store, TERM, 20)
        self.assertEqual(sum(r["pattern"]["weekday"]), 0)


class ArrearsTest(InsightBase):
    def test_no_due_date_is_not_debt(self):
        now = TERM + 10 * 3600
        self.todo("有空再做", None)
        self.assertEqual(insight.arrears(self.store, now)["mine_count"], 0)

    def test_future_due_is_not_debt(self):
        now = TERM + 10 * 3600
        self.todo("下周的事", now + 7 * DAY)
        self.assertEqual(insight.arrears(self.store, now)["mine_count"], 0)

    def test_unclaimed_grouped_by_chat(self):
        now = TERM + 10 * 3600
        self.todo("交表", now - DAY, "所有人")
        self.todo("填问卷", now - 2 * DAY, "大家")
        a = insight.arrears(self.store, now)
        self.assertEqual(a["mine_count"], 2)
        self.assertEqual(a["chats"][0]["count"], 2)
        self.assertEqual(a["chats"][0]["chat_name"], "我添加的")

    def test_named_owner_resolved_to_person(self):
        now = TERM + 10 * 3600
        pid = self.store.ensure_participant("wxid:lxy", "李心悦", now)
        self.todo("收材料", now - DAY, "李心悦")
        a = insight.arrears(self.store, now)
        self.assertEqual(len(a["people"]), 1)
        self.assertEqual(a["people"][0]["person_id"], pid)
        self.assertEqual(a["chats"], [])

    def test_unknown_owner_kept_as_text(self):
        """对不上通讯录就只留名字，不硬猜。"""
        now = TERM + 10 * 3600
        self.todo("收材料", now - DAY, "外校的谁")
        a = insight.arrears(self.store, now)
        self.assertEqual(a["people"][0]["owner"], "外校的谁")
        self.assertIsNone(a["people"][0]["person_id"])

    def test_unrecorded_deadline(self):
        now = TERM + 10 * 3600
        self.event("早就该交的", now - 5 * DAY)
        a = insight.arrears(self.store, now)
        self.assertEqual(len(a["unrecorded"]), 1)
        self.assertEqual(a["unrecorded"][0]["days"], 5)


class GuardTest(InsightBase):
    def test_levels(self):
        now = TERM + 12 * 3600
        self.todo("3 小时后", now + 3 * 3600)
        self.todo("12 小时后", now + 12 * 3600)
        self.todo("两天后", now + 48 * 3600)
        g = insight.guard(self.store, now, 72)
        by = {i["title"]: i["level"] for i in g["items"]}
        self.assertEqual(by["3 小时后"], "critical")
        self.assertEqual(by["12 小时后"], "soon")
        self.assertEqual(by["两天后"], "watch")

    def test_overdue_is_late(self):
        now = TERM + 12 * 3600
        self.todo("昨天", now - DAY)
        g = insight.guard(self.store, now, 72)
        self.assertEqual(g["items"][0]["level"], "late")

    def test_same_message_not_counted_twice(self):
        """同一件事既有事件又有待办截止时，只出现一次。

        走 store.schedule() 就是为了这层去重——否则"晚 9 点交表"会变成
        两条截止，一条 21:00 一条 23:59。
        """
        now = TERM + 12 * 3600
        due = now + 2 * 3600
        self.store.insert_messages([RawMessage(
            chat_key="chat:A", chat_name="26广电2班",
            text="请在今晚 9 点前交表", sent_at=now, sender_key="user:a",
            sender_name="班长")])
        mid = self.store.conn().execute("SELECT MAX(id) i FROM message").fetchone()["i"]
        c = self.store.conn()
        c.execute("INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
                  " status, dedupe, evidence, created_at, manual)"
                  " VALUES(?,?,?, '', ?, 'normal','open','d1','', '2026-12-09 10:00:00',0)",
                  (self.chat, mid, "交表", due))
        c.execute("INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
                  " all_day, place, repeat, weekday, dedupe, created_at, manual)"
                  " VALUES(?,?,'deadline','交表',?,NULL,0,'','',NULL,'d2','2026-12-09 10:00:00',0)",
                  (self.chat, mid, due))
        c.commit()
        g = insight.guard(self.store, now, 72)
        self.assertEqual(len(g["items"]), 1)


class AlertTest(InsightBase):
    def test_only_near_todo_deadlines(self):
        now = TERM + 12 * 3600
        self.todo("马上要交", now + 3600)
        self.todo("明天的事", now + 20 * 3600)
        self.event("日程里的截止", now + 3600)     # 事件自己的提醒管，不重复弹
        got = insight.alerts(self.store, now)
        self.assertEqual([i["title"] for i in got], ["马上要交"])

    def test_not_repeated(self):
        now = TERM + 12 * 3600
        self.todo("马上要交", now + 3600)
        self.assertEqual(len(insight.alerts(self.store, now)), 1)
        self.assertEqual(len(insight.alerts(self.store, now + 60)), 0)

    def test_stale_overdue_does_not_alert(self):
        """逾期超过 6 小时就不再弹窗——它已经在欠账清单里了。"""
        now = TERM + 12 * 3600
        self.todo("上周就该交", now - 7 * DAY)
        self.assertEqual(insight.alerts(self.store, now), [])

    def test_changed_due_alerts_again(self):
        now = TERM + 12 * 3600
        tid = self.todo("要交的东西", now + 3600)
        self.assertEqual(len(insight.alerts(self.store, now)), 1)
        self.store.update_todo(tid, "要交的东西", due_at=now + 2 * 3600)
        self.assertEqual(len(insight.alerts(self.store, now + 120)), 1)


class ApiSettingsTest(InsightBase):
    """设置页要的那一条：学期 + 基本盘 + 版本，一次拿全。

    单独抽出来是因为它以前挂在路由里（只在起 HTTP 时才跑得到），
    改坏了单元测试也看不见。
    """

    def api(self):
        from types import SimpleNamespace

        from qunyu.server import Api
        svc = SimpleNamespace(enricher=None, agent=SimpleNamespace(conf={}))
        return Api(self.store, svc)

    def test_term_stats_version(self):
        self.store.set_term(TERM, 18, "2026 秋")
        out = self.api().settings()
        self.assertEqual(out["term"]["start_at"], TERM)
        self.assertEqual(out["term"]["weeks"], 18)
        self.assertTrue(out["term"]["manual"], "手填过的学期要标出来")
        self.assertEqual(out["stats"]["chats"], 1)
        self.assertTrue(out["version"])

    def test_term_falls_back_to_guess(self):
        # 什么都没设过时也要给一个能用的周次起点，不能是 0
        out = self.api().settings()
        self.assertGreater(out["term"]["start_at"], 0)
        self.assertFalse(out["term"]["manual"])


if __name__ == "__main__":
    unittest.main()
