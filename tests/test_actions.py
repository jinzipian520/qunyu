"""动作层：助手要能"做"，不只是"查"。

这些用例守的是两条底线：

1. **该做的要做** —— "帮我加个日程"必须真的写进库，不能回一句"没找到"；
2. **不该动的绝不能动** —— 问句（"明天有什么日程"）一个字都不能写进库。
   把查询当成写操作，比不做更糟：用户会莫名其妙多出一条日程。
"""
from __future__ import annotations

import datetime
import tempfile
import time
import unittest
from pathlib import Path

from qunyu import actions
from qunyu.store import Store


class DetectTest(unittest.TestCase):
    """认动作：宁漏不错。"""

    def test_add_event(self):
        self.assertEqual(
            actions.detect("帮我加一个明天下午5点到6点的校园跑日程"), "add_event")

    def test_add_todo(self):
        self.assertEqual(actions.detect("帮我加个待办：周五前交实验报告"), "add_todo")

    def test_add_todo_typo_daiban(self):
        """「代办」是大量用户分不清的写法。只认「待办」的话，
        他们会得到"没有找到相关记录"，看着就是"助手不会加待办"。"""
        for q in ("帮我加个代办：周五前交实验报告", "帮我添加一条代办", "添加自定义代办"):
            self.assertEqual(actions.detect(q), "add_todo", q)

    def test_free_time(self):
        self.assertEqual(actions.detect("我明天下午有空吗"), "free_time")

    def test_export(self):
        self.assertEqual(actions.detect("导出这周的日历"), "export_ics")

    def test_extract_from_image(self):
        self.assertEqual(actions.detect("把这张图里的安排加到日程"), "extract_schedule")

    def test_question_never_writes(self):
        """问句没有祈使动词，不能被当成写操作。"""
        for q in ("明天有什么日程", "昨天的日程是哪些", "我这周有几个会"):
            self.assertIsNone(actions.detect(q), q)

    def test_plain_query_untouched(self):
        """普通检索问题不该被动作层拦走。"""
        for q in ("昨天有补课吗", "奖学金怎么申请", "谁发的缴费码"):
            self.assertIsNone(actions.detect(q), q)

    def test_short_input_ignored(self):
        self.assertIsNone(actions.detect("日程"))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.td.name) / "t.db"))
        self.now = int(time.time())

    def tearDown(self):
        self.store.close()
        self.td.cleanup()

    def test_add_event_writes_row(self):
        got = actions.run(self.store, "帮我加一个明天下午5点到6点的校园跑日程", self.now)
        self.assertTrue(got["ok"], got.get("message"))
        rows = self.store.conn().execute(
            "SELECT title, start_at, end_at FROM event").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "校园跑")
        start = datetime.datetime.fromtimestamp(rows[0]["start_at"])
        end = datetime.datetime.fromtimestamp(rows[0]["end_at"])
        self.assertEqual((start.hour, start.minute), (17, 0))
        self.assertEqual((end.hour, end.minute), (18, 0))
        # 必须是明天，不是今天
        tomorrow = datetime.date.today() + datetime.timedelta(days=1)
        self.assertEqual(start.date(), tomorrow)

    def test_add_event_without_time_refuses(self):
        """没看出时刻就不写，并告诉用户缺什么——不能瞎猜一个时间。"""
        got = actions.run(self.store, "帮我加个日程", self.now)
        self.assertFalse(got["ok"])
        self.assertEqual(
            self.store.conn().execute("SELECT count(*) FROM event").fetchone()[0], 0)

    def test_add_todo_writes_row(self):
        got = actions.run(self.store, "帮我加个待办：周五前交实验报告", self.now)
        self.assertTrue(got["ok"], got.get("message"))
        row = self.store.conn().execute("SELECT text, due_at FROM todo").fetchone()
        self.assertIn("交实验报告", row["text"])
        self.assertNotIn("：", row["text"][:1])       # 冒号不能留在标题开头
        self.assertTrue(row["due_at"])

    def test_free_time_excludes_busy(self):
        """先占掉 17–18 点，空档里就不该再出现这一段。"""
        actions.run(self.store, "帮我加一个明天下午5点到6点的校园跑日程", self.now)
        got = actions.run(self.store, "我明天下午有空吗", self.now)
        self.assertTrue(got["ok"], got.get("message"))
        day = datetime.date.today() + datetime.timedelta(days=1)
        for g in got["gaps"]:
            s = datetime.datetime.fromtimestamp(g["from"])
            e = datetime.datetime.fromtimestamp(g["to"])
            self.assertEqual(s.date(), day)
            # 空档不能和 17:00–18:00 重叠
            self.assertFalse(s.hour < 18 and e.hour > 17,
                             f"空档 {s:%H:%M}-{e:%H:%M} 和已占用的 17–18 重叠了")

    def test_export_ics(self):
        actions.run(self.store, "帮我加一个明天下午5点到6点的校园跑日程", self.now)
        got = actions.run(self.store, "导出这周的日历", self.now)
        self.assertTrue(got["ok"], got.get("message"))
        self.assertIn("BEGIN:VCALENDAR", got["ics"])

    def test_unhandled_falls_through(self):
        got = actions.run(self.store, "昨天有补课吗", self.now)
        self.assertFalse(got.get("handled"))
