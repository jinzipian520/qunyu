"""自己加的待办 + 待办排序。

两条容易出事的地方：
1. 手工待办没有来源群，重抽/屏蔽来源时最容易被顺手清掉——它是用户自己写的，不能丢。
2. 排序口径是"离今天多远"，逾期的和将来的是同一条时间轴上的两端，
   不能一个放最前一个放最后。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.schedule import parse_when
from qunyu.server import Api
from qunyu.store import MANUAL_CHAT_NAME, Store

DAY = 86400


def ymd(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "t.db"
        self.store = Store(self.path)
        self.now = parse_when("2026-12-08", "12:00")

    def _add_auto(self, text: str, due_at: int | None = None) -> int:
        """模拟自动抽取写进来的一条（manual=0）。"""
        cid = self.store.ensure_chat("wxid_g1", "计科2301", "group")
        c = self.store.conn()
        cur = c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, done_at, manual)"
            " VALUES(?, NULL, ?, '', ?, 'normal', 'open', ?, '', '2026-12-08T10:00:00',"
            " NULL, 0)",
            (cid, text, due_at, f"auto:{text}"),
        )
        c.commit()
        return int(cur.lastrowid)

    def _titles(self, **kw):
        kw.setdefault("status", "all")
        kw.setdefault("now", self.now)
        return [r["text"] for r in self.store.list_todos(limit=50, **kw)]


class TestAddManual(_Base):
    def test_add_and_read_back(self):
        due = parse_when("2026-12-09", "23:59")
        tid = self.store.add_todo("交实验报告", due_at=due, owner="班长", priority="high")
        rows = self.store.list_todos(status="all", now=self.now)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["id"], tid)
        self.assertEqual(r["text"], "交实验报告")
        self.assertEqual(r["owner"], "班长")
        self.assertEqual(r["priority"], "high")
        self.assertEqual(r["status"], "open")
        self.assertEqual(r["manual"], 1)
        self.assertEqual(ymd(r["due_at"]), "12-09 23:59")
        # 来源显示成"我添加的"，和从群里抽出来的分得开
        self.assertEqual(r["chat_name"], MANUAL_CHAT_NAME)
        self.assertIsNone(r["message_id"])

    def test_blank_text_rejected(self):
        for bad in ("", "   ", "\n"):
            with self.assertRaises(ValueError):
                self.store.add_todo(bad)

    def test_no_due_allowed(self):
        self.store.add_todo("有空再看讲义")
        self.assertIsNone(self.store.list_todos(status="all", now=self.now)[0]["due_at"])

    def test_unknown_priority_falls_back(self):
        self.store.add_todo("随便", priority="urgent!!")
        self.assertEqual(self.store.list_todos(status="all")[0]["priority"], "normal")

    def test_same_text_twice_both_kept(self):
        # 同一天写两条一样的"交报告"是正常的，按内容去重会吞掉第二条
        self.store.add_todo("交报告")
        self.store.add_todo("交报告")
        self.assertEqual(len(self.store.list_todos(status="all")), 2)

    def test_counts_include_manual(self):
        self.store.add_todo("写周报")
        self.assertEqual(self.store.todo_counts()["open"], 1)

    def test_sources_show_manual_group(self):
        self.store.add_todo("写周报")
        self.store.add_todo("交表格")
        rows = self.store.todo_sources()
        mine = [r for r in rows if r["chat_name"] == MANUAL_CHAT_NAME]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["n"], 2)
        self.assertEqual(mine[0]["open_n"], 2)

    def test_toggle_done(self):
        tid = self.store.add_todo("跑腿")
        self.assertTrue(self.store.set_todo_status(tid, "done"))
        r = self.store.list_todos(status="done", now=self.now)[0]
        self.assertEqual(r["status"], "done")
        self.assertIsNotNone(r["done_at"])


class TestSortByDistance(_Base):
    def test_far_to_near(self):
        # 离今天越远越靠上：40 天后 > 5 天前 > 3 天后 > 今天
        self.store.add_todo("期末交论文", due_at=self.now + 40 * DAY)
        self.store.add_todo("逾期五天", due_at=self.now - 5 * DAY)
        self.store.add_todo("三天后交表", due_at=self.now + 3 * DAY)
        self.store.add_todo("今天买菜", due_at=self.now + 2 * 3600)
        self.assertEqual(self._titles(),
                         ["期末交论文", "逾期五天", "三天后交表", "今天买菜"])

    def test_no_due_last(self):
        self.store.add_todo("没截止的事")
        self.store.add_todo("今天的事", due_at=self.now + 3600)
        self.assertEqual(self._titles(), ["今天的事", "没截止的事"])

    def test_mixed_with_auto(self):
        self._add_auto("群里派的活", self.now + 7 * DAY)
        self.store.add_todo("自己写的活", due_at=self.now + 30 * DAY)
        self.assertEqual(self._titles(), ["自己写的活", "群里派的活"])

    def test_same_distance_later_first(self):
        # 距离相同（前后各一天）时将来的在前：时间轴从远到近才是连续的
        self.store.add_todo("一天后", due_at=self.now + DAY)
        self.store.add_todo("一天前", due_at=self.now - DAY)
        self.assertEqual(self._titles(), ["一天后", "一天前"])

    def test_done_list_also_sorted(self):
        a = self.store.add_todo("远期", due_at=self.now + 20 * DAY)
        b = self.store.add_todo("近期", due_at=self.now + DAY)
        for tid in (a, b):
            self.store.set_todo_status(tid, "done")
        self.assertEqual(self._titles(status="done"), ["远期", "近期"])


class TestEditOnlyManual(_Base):
    def test_update_manual(self):
        tid = self.store.add_todo("旧内容", due_at=self.now + DAY)
        new_due = self.now + 2 * DAY
        self.assertTrue(self.store.update_todo(
            tid, "新内容", due_at=new_due, owner="我", priority="high"))
        r = self.store.list_todos(status="all")[0]
        self.assertEqual(r["text"], "新内容")
        self.assertEqual(r["owner"], "我")
        self.assertEqual(r["priority"], "high")
        self.assertEqual(r["due_at"], new_due)

    def test_update_clears_due(self):
        tid = self.store.add_todo("有截止", due_at=self.now + DAY)
        self.assertTrue(self.store.update_todo(tid, "改成没截止"))
        self.assertIsNone(self.store.list_todos(status="all")[0]["due_at"])

    def test_update_auto_refused(self):
        aid = self._add_auto("群里抽的", self.now + DAY)
        self.assertFalse(self.store.update_todo(aid, "偷偷改掉"))
        self.assertEqual(self.store.list_todos(status="all")[0]["text"], "群里抽的")

    def test_update_blank_rejected(self):
        tid = self.store.add_todo("有内容")
        with self.assertRaises(ValueError):
            self.store.update_todo(tid, "  ")

    def test_delete_manual(self):
        tid = self.store.add_todo("删掉我")
        self.assertTrue(self.store.delete_todo(tid))
        self.assertEqual(self.store.list_todos(status="all"), [])

    def test_delete_auto_refused(self):
        # 自动抽的删了下一轮还会被扫回来，干脆不给删
        aid = self._add_auto("群里的活")
        self.assertFalse(self.store.delete_todo(aid))
        self.assertEqual(len(self.store.list_todos(status="all")), 1)


class TestSurvivesReprocess(_Base):
    def test_manual_todo_kept_when_enrich_version_bumps(self):
        """整理规则升级会清掉未完成的自动待办重抽——自己写的那条不能跟着消失。"""
        self.store.add_todo("我自己写的")
        self._add_auto("群里抽的")
        self.store.meta_set("enrich_version", "0")
        # 重新打开库会跑 _migrate，里面就是那段 DELETE
        again = Store(self.path)
        titles = [r["text"] for r in again.list_todos(status="all", now=self.now)]
        self.assertEqual(titles, ["我自己写的"])


class TestDueParse(unittest.TestCase):
    def test_date_only_means_end_of_day(self):
        # 只填日期 = 当天 23:59，和自动抽取一个口径；
        # 落到 00:00 的话，一整个白天都会显示成已过期
        due = Api._todo_due(None, {"date": "2026-12-09"})
        self.assertEqual(ymd(due), "12-09 23:59")

    def test_date_and_time(self):
        due = Api._todo_due(None, {"date": "2026-12-09", "time": "16:30"})
        self.assertEqual(ymd(due), "12-09 16:30")

    def test_no_date_means_no_due(self):
        self.assertIsNone(Api._todo_due(None, {}))
        self.assertIsNone(Api._todo_due(None, {"date": "  "}))


if __name__ == "__main__":
    unittest.main()
