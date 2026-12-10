"""提前提醒的回归测试。

三件事必须钉住：
  1. 有时刻的事提前半小时，全天/截止改到当天早上 9 点；
  2. 同一件事只弹一次——重启程序、重复扫描都不能再弹；
  3. 关掉开关就一条都不弹。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.enrich import Enricher
from qunyu.remind import Reminder, remind_at
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


def at(y, m, d, hh, mm=0) -> int:
    return int(datetime.datetime(y, m, d, hh, mm).timestamp())


class FakeTray:
    """记下弹了什么，不真的画图标。"""

    def __init__(self):
        self.pops: list[tuple[str, str]] = []
        self.tip = ""

    def notify(self, title, message, *a):
        self.pops.append((title, message))

    def set_tooltip(self, text):
        self.tip = text


class TestRemindAt(unittest.TestCase):
    def test_timed_item_leads_by_half_hour(self):
        self.assertEqual(remind_at({"start_at": BASE, "all_day": 0}), BASE - 1800)

    def test_lead_is_configurable(self):
        self.assertEqual(remind_at({"start_at": BASE, "all_day": 0}, lead=600), BASE - 600)

    def test_all_day_reminds_at_nine(self):
        # 截止日存在 23:59，"提前半小时"是半夜，没意义
        ts = at(2026, 12, 10, 23, 59)
        self.assertEqual(remind_at({"start_at": ts, "all_day": 1}), at(2026, 12, 10, 9))

    def test_no_time_no_reminder(self):
        self.assertIsNone(remind_at({"start_at": 0}))


class TestReminderTick(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.en = Enricher(self.store, Config.load())
        self.tray = FakeTray()
        self.rem = Reminder(self.store, tray=self.tray)

    def _msg(self, text, ts=BASE, chat="测试群"):
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=ts,
            sender_key="user:a", sender_name="甲", source="test")])
        self.en.run(limit=100, files_limit=0)

    def test_fires_once_half_hour_before(self):
        self._msg("明天下午3点在教三201开会")
        self.assertEqual(self.rem.tick(now=at(2026, 12, 9, 14, 0)), [])   # 太早
        fired = self.rem.tick(now=at(2026, 12, 9, 14, 30))
        self.assertEqual(len(fired), 1)
        self.assertEqual(len(self.tray.pops), 1)
        title, body = self.tray.pops[0]
        self.assertIn("30 分钟", title)
        self.assertIn("15:00", body)
        self.assertIn("教三201", body)
        # 再扫一遍不能重复弹
        self.assertEqual(self.rem.tick(now=at(2026, 12, 9, 14, 31)), [])
        self.assertEqual(len(self.tray.pops), 1)

    def test_dedupe_survives_restart(self):
        self._msg("明天下午3点在教三201开会")
        self.rem.tick(now=at(2026, 12, 9, 14, 30))
        other = Reminder(self.store, tray=self.tray)
        self.assertEqual(other.tick(now=at(2026, 12, 9, 14, 40)), [])

    def test_late_tick_still_fires(self):
        # 机器休眠回来，迟到两分钟也要弹，别把提醒吞掉
        self._msg("明天下午3点在教三201开会")
        self.assertEqual(len(self.rem.tick(now=at(2026, 12, 9, 14, 32))), 1)

    def test_switch_off(self):
        self._msg("明天下午3点在教三201开会")
        self.rem.set_enabled(False)
        self.assertEqual(self.rem.tick(now=at(2026, 12, 9, 14, 30)), [])
        self.rem.set_enabled(True)
        self.assertEqual(len(self.rem.tick(now=at(2026, 12, 9, 14, 30))), 1)

    def test_tooltip_shows_next(self):
        self._msg("明天下午3点在教三201开会")
        self.rem.tick(now=at(2026, 12, 9, 10, 0))
        self.assertIn("15:00", self.tray.tip)
        self.assertIn("开会", self.tray.tip)

    def test_no_tray_does_not_crash(self):
        self._msg("明天下午3点在教三201开会")
        quiet = Reminder(self.store, tray=None)
        self.assertEqual(len(quiet.tick(now=at(2026, 12, 9, 14, 30))), 1)


class TestTermStart(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def test_monday_of_first_event(self):
        # 2026-12-09 是周三，学期第一周应该从 12-07（周一）起算
        self.store.insert_messages([RawMessage(
            chat_key="chat:a", chat_name="甲群", text="明天下午3点开会",
            sent_at=BASE, sender_key="u:a", sender_name="甲", source="test")])
        Enricher(self.store, Config.load()).run(limit=100, files_limit=0)
        term = self.store.term_start()
        self.assertEqual(datetime.datetime.fromtimestamp(term).strftime("%Y-%m-%d %H:%M"),
                         "2026-12-07 00:00")

    def test_empty_db_falls_back_to_this_week(self):
        term = self.store.term_start(now=at(2026, 12, 9, 10))
        self.assertEqual(datetime.datetime.fromtimestamp(term).strftime("%Y-%m-%d"),
                         "2026-12-07")


if __name__ == "__main__":
    unittest.main()
