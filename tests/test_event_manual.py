"""手工添加日程的测试。

自动抽取靠规则，手工添加靠用户——两者的坑完全不同：
抽取错在"认错时间"，手工错在"输入没校验"。这里钉住后者：
空标题、倒着的时间、跨零点、删错东西。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.schedule import parse_when, span_of
from qunyu.store import MANUAL_CHAT_NAME, Store


def hm(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


class TestParseWhen(unittest.TestCase):
    def test_date_and_time(self):
        self.assertEqual(hm(parse_when("2026-12-09", "14:30")), "12-09 14:30")

    def test_date_only_is_midnight(self):
        # 只填日期时落到当天 00:00，界面按"全天"显示，而不是报错拒收
        self.assertEqual(hm(parse_when("2026-12-09")), "12-09 00:00")

    def test_bad_input_raises(self):
        for bad in ("", "   ", "12月9日", "2026/12/09"):
            with self.assertRaises(ValueError):
                parse_when(bad, "14:30")


class TestSpan(unittest.TestCase):
    def test_normal(self):
        s = parse_when("2026-12-09", "14:30")
        self.assertEqual(hm(span_of(s, "16:00")), "12-09 16:00")

    def test_cross_midnight(self):
        # 22:00–01:00 的通宵活动，结束要落到次日
        s = parse_when("2026-12-09", "22:00")
        self.assertEqual(hm(span_of(s, "01:00")), "12-10 01:00")

    def test_empty_and_allday(self):
        s = parse_when("2026-12-09", "14:30")
        self.assertIsNone(span_of(s, ""))
        self.assertIsNone(span_of(s, "16:00", all_day=1))

    def test_garbage(self):
        s = parse_when("2026-12-09", "14:30")
        self.assertIsNone(span_of(s, "下午四点"))


class TestManualEvent(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def _win(self, days=7):
        start = parse_when("2026-12-08")
        return self.store.schedule(start, start + days * 86400)

    def test_add_and_read_back(self):
        eid = self.store.add_event(
            "meeting", "课题组例会", parse_when("2026-12-09", "14:30"),
            end_at=parse_when("2026-12-09", "16:00"), place="教三201")
        rows = self._win()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["event_id"], eid)
        self.assertEqual(r["title"], "课题组例会")
        self.assertEqual(r["place"], "教三201")
        self.assertEqual(r["kind"], "meeting")
        self.assertEqual(r["label"], "会议")
        self.assertEqual(r["manual"], 1)
        self.assertEqual(hm(r["start_at"]), "12-09 14:30")
        self.assertEqual(hm(r["end_at"]), "12-09 16:00")
        # 来源显示成"我添加的"，和从群里抽出来的分得开
        self.assertEqual(r["chat_name"], MANUAL_CHAT_NAME)

    def test_all_day(self):
        self.store.add_event("other", "运动会", parse_when("2026-12-10"), all_day=1)
        r = self._win()[0]
        self.assertEqual(r["all_day"], 1)
        self.assertEqual(hm(r["start_at"]), "12-10 00:00")
        self.assertIsNone(r["end_at"])

    def test_end_before_start_is_dropped(self):
        # 同一天里结束早于开始：不是跨天场景，当没填，别造出一个负时长的块
        s = parse_when("2026-12-09", "14:30")
        self.store.add_event("other", "写反了", s, end_at=s - 3600)
        self.assertIsNone(self._win()[0]["end_at"])

    def test_empty_title_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add_event("other", "   ", parse_when("2026-12-09", "10:00"))

    def test_missing_start_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add_event("other", "没时间", 0)

    def test_unknown_kind_falls_back(self):
        self.store.add_event("nonsense", "随便", parse_when("2026-12-09", "10:00"))
        self.assertEqual(self._win()[0]["kind"], "other")

    def test_same_title_twice_both_kept(self):
        # 同一天上下午各一场同名课是常事，按内容去重会静默吞掉一条
        s = parse_when("2026-12-09", "09:00")
        self.store.add_event("class", "高数", s)
        self.store.add_event("class", "高数", s + 6 * 3600)
        self.assertEqual(len(self._win()), 2)

    def test_weekly_repeats(self):
        self.store.add_event("class", "每周例会", parse_when("2026-12-08", "10:00"),
                             repeat="weekly")
        rows = self._win(28)
        self.assertGreaterEqual(len(rows), 4)
        self.assertTrue(all(r["repeat"] == "weekly" for r in rows))

    def test_delete_manual(self):
        eid = self.store.add_event("other", "要删的", parse_when("2026-12-09", "10:00"))
        self.assertTrue(self.store.delete_event(eid))
        self.assertEqual(self._win(), [])

    def test_delete_missing_is_false(self):
        self.assertFalse(self.store.delete_event(9999))

    def test_delete_extracted_leaves_tombstone(self):
        # 自动抽的现在也能删：删了记墓碑，重扫不会又抽回来
        c = self.store.conn()
        chat_id = self.store.ensure_chat("chat:x", "某群")
        c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,NULL,'meeting','抽出来的会',?,NULL,0,'','',NULL,'auto:9',?,0)",
            (chat_id, parse_when("2026-12-09", "15:00"), "2026-12-08T10:00:00+08:00"))
        c.commit()
        eid = c.execute("SELECT id FROM event").fetchone()["id"]
        self.assertTrue(self.store.delete_event(eid))
        self.assertEqual(self._win(), [])
        # 墓碑记下了它的 dedupe
        self.assertEqual(
            c.execute("SELECT COUNT(*) AS n FROM event_tomb WHERE dedupe='auto:9'")
             .fetchone()["n"], 1)

    def test_tombstone_blocks_reinsert(self):
        # 删掉后，用同样的 dedupe 重扫（INSERT OR IGNORE）不会回来
        chat_id = self.store.ensure_chat("chat:x", "某群")
        row = (chat_id, None, "meeting", "抽出来的会", parse_when("2026-12-09", "15:00"),
               None, 0, "", "", None, "auto:9", "2026-12-08T10:00:00+08:00")
        self.store.insert_events([row])
        self.assertEqual(len(self._win()), 1)
        # 删
        eid = self.store.conn().execute("SELECT id FROM event").fetchone()["id"]
        self.store.delete_event(eid)
        # 再重扫同样的行：被墓碑挡住
        self.store.insert_events([row])
        self.assertEqual(len(self._win()), 0)

    def test_manual_and_todo_share_window(self):
        # 手工日程要和待办截止一起出现在同一个窗口里，不能各算一套
        chat_id = self.store.ensure_chat("chat:y", "另一个群")
        c = self.store.conn()
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at)"
            " VALUES(?,NULL,'交材料','',?,'normal','open','t1','',?)",
            (chat_id, parse_when("2026-12-09", "18:00"), "2026-12-08T10:00:00+08:00"))
        c.commit()
        self.store.add_event("meeting", "开会", parse_when("2026-12-09", "10:00"))
        rows = self._win()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["source"] for r in rows], ["event", "todo"])


class TestUpdateEvent(unittest.TestCase):
    """右键「修改时间等细节」：改完要留住，别被下次重扫冲掉。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def _win(self, days=7):
        start = parse_when("2026-12-08")
        return self.store.schedule(start, start + days * 86400)

    def test_update_time_and_title(self):
        eid = self.store.add_event("meeting", "课题组例会", parse_when("2026-12-09", "14:00"),
                                  place="教三201")
        ok = self.store.update_event(
            eid, title="课题组例会（改到下午）",
            start_at=parse_when("2026-12-09", "15:30"),
            end_at=parse_when("2026-12-09", "17:00"),
            place="教三305")
        self.assertTrue(ok)
        r = self._win()[0]
        self.assertEqual(r["title"], "课题组例会（改到下午）")
        self.assertEqual(hm(r["start_at"]), "12-09 15:30")
        self.assertEqual(hm(r["end_at"]), "12-09 17:00")
        self.assertEqual(r["place"], "教三305")

    def test_update_partial_keeps_rest(self):
        # 只改时间，标题/地点不能被抹成空
        eid = self.store.add_event("class", "高数", parse_when("2026-12-09", "08:00"),
                                  place="教一301")
        self.store.update_event(eid, start_at=parse_when("2026-12-09", "09:00"),
                                end_at=parse_when("2026-12-09", "10:40"))
        r = self._win()[0]
        self.assertEqual(r["title"], "高数")
        self.assertEqual(r["place"], "教一301")
        self.assertEqual(hm(r["start_at"]), "12-09 09:00")

    def test_update_missing_is_false(self):
        self.assertFalse(self.store.update_event(9999, title="幽灵"))

    def test_update_empty_title_rejected(self):
        eid = self.store.add_event("other", "原题", parse_when("2026-12-09", "10:00"))
        with self.assertRaises(ValueError):
            self.store.update_event(eid, title="   ")

    def test_update_end_before_start_dropped(self):
        eid = self.store.add_event("other", "写反了", parse_when("2026-12-09", "14:00"))
        self.store.update_event(eid, start_at=parse_when("2026-12-09", "14:00"),
                                end_at=parse_when("2026-12-09", "13:00"))
        self.assertIsNone(self._win()[0]["end_at"])

    def test_update_extracted_becomes_manual_and_survives(self):
        """自动抽的改完标成 manual：下次重扫 INSERT OR IGNORE 撞 dedupe 跳过，
        用户改的时间不会被原样冲回去。"""
        c = self.store.conn()
        chat_id = self.store.ensure_chat("chat:x", "某群")
        c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,NULL,'meeting','抽错的会',?,NULL,0,'','',NULL,'auto:9',?,0)",
            (chat_id, parse_when("2026-12-09", "15:00"), "2026-12-08T10:00:00+08:00"))
        c.commit()
        eid = c.execute("SELECT id FROM event").fetchone()["id"]
        self.assertTrue(self.store.update_event(
            eid, start_at=parse_when("2026-12-09", "16:00"), title="抽错的会（改）"))
        row = c.execute("SELECT manual, start_at, title FROM event WHERE id=?",
                        (eid,)).fetchone()
        self.assertEqual(row["manual"], 1)
        self.assertEqual(row["title"], "抽错的会（改）")
        # 改过的现在可删（和手工一致）
        self.assertTrue(self.store.delete_event(eid))

    def test_update_unknown_kind_falls_back(self):
        eid = self.store.add_event("other", "随便", parse_when("2026-12-09", "10:00"))
        self.store.update_event(eid, kind="nonsense")
        self.assertEqual(self._win()[0]["kind"], "other")

    def test_base_start_at_is_series_anchor(self):
        # 每周重复的行是展开出来的，编辑要写回系列锚点，不是某一occurrence
        self.store.add_event("class", "每周例会", parse_when("2026-12-08", "10:00"),
                             repeat="weekly")
        rows = self._win(28)
        self.assertGreaterEqual(len(rows), 3)
        bases = {r["base_start_at"] for r in rows}
        self.assertEqual(len(bases), 1)
        self.assertEqual(hm(list(bases)[0]), "12-08 10:00")
        # 每一行的 start_at 是各自的那一周，base_start_at 是共同锚点
        self.assertEqual(hm(rows[0]["start_at"]), "12-08 10:00")
        self.assertEqual(hm(rows[1]["start_at"]), "12-15 10:00")


class TestResetKeepsManual(unittest.TestCase):
    def test_recompute_events_keeps_hand_made(self):
        # "重新整理"不该把人自己排的日程抹掉
        from qunyu.config import Config
        from qunyu.enrich import Enricher

        tmp = Path(tempfile.mkdtemp())
        store = Store(tmp / "t.db")
        cfg = Config(data={"db_path": str(tmp / "t.db")}, base=tmp)
        eid = store.add_event("meeting", "我排的", parse_when("2026-12-09", "10:00"))
        Enricher(store, cfg).reset("events")
        rows = store.schedule(parse_when("2026-12-08"), parse_when("2026-12-15"))
        self.assertEqual([r["event_id"] for r in rows], [eid])
        self.assertEqual(rows[0]["title"], "我排的")


if __name__ == "__main__":
    unittest.main()
