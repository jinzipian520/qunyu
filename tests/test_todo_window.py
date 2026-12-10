"""待办时间窗：只看近一周时按什么时间筛。"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.store import RawMessage, Store


def iso(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


class TestTodoWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(data={"db_path": str(self.tmp / "t.db")}, base=self.tmp)
        self.store = Store(self.tmp / "t.db")
        self.now = int(datetime.datetime.now().timestamp())
        self.store.insert_messages([
            RawMessage(chat_key="chat:A", chat_name="A群", text="新消息",
                       sent_at=self.now - 2 * 86400, sender_key="u:1", sender_name="甲",
                       source="test"),
            RawMessage(chat_key="chat:A", chat_name="A群", text="老消息",
                       sent_at=self.now - 40 * 86400, sender_key="u:1", sender_name="甲",
                       source="test"),
        ])
        rows = {r["text"]: r["id"] for r in
                self.store.conn().execute("SELECT id, text FROM message")}
        c = self.store.conn()
        # 没 due_at 的待办：未完成的按消息时间算新旧
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at) VALUES(?,?,?,?,?,?,'open',?,?,?)",
            (self._chat_id(), rows["新消息"], "新待办", "", None, "normal",
             "d1", "", iso(self.now - 2 * 86400)))
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at) VALUES(?,?,?,?,?,?,'open',?,?,?)",
            (self._chat_id(), rows["老消息"], "老待办", "", None, "normal",
             "d2", "", iso(self.now - 40 * 86400)))
        # 40 天前的消息、但今天才做完：按完成时间算，应进"近一周"
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, done_at)"
            " VALUES(?,?,?,?,?,?,'done',?,?,?,?)",
            (self._chat_id(), rows["老消息"], "今天完成的老待办", "", None, "normal",
             "d3", "", iso(self.now - 40 * 86400), iso(self.now - 3600)))
        # 40 天前就做完的：不该进"近一周"
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, done_at)"
            " VALUES(?,?,?,?,?,?,'done',?,?,?,?)",
            (self._chat_id(), rows["老消息"], "一个月前完成的", "", None, "normal",
             "d4", "", iso(self.now - 40 * 86400), iso(self.now - 35 * 86400)))
        c.commit()

    def _chat_id(self) -> int:
        row = self.store.conn().execute(
            "SELECT id FROM chat WHERE chat_key='chat:A'").fetchone()
        return int(row["id"])

    def texts(self, **kw) -> list[str]:
        return [t["text"] for t in self.store.list_todos(**kw)]

    def test_open_filtered_by_message_time(self):
        self.assertEqual(self.texts(status="open", since=self.now - 7 * 86400),
                         ["新待办"])
        self.assertEqual(sorted(self.texts(status="open")), ["新待办", "老待办"])

    def test_done_filtered_by_done_time(self):
        got = self.texts(status="done", since=self.now - 7 * 86400)
        self.assertEqual(got, ["今天完成的老待办"])
        self.assertEqual(sorted(self.texts(status="done")),
                         ["一个月前完成的", "今天完成的老待办"])

    def test_all_status_respects_window(self):
        got = sorted(self.texts(status="all", since=self.now - 7 * 86400))
        self.assertEqual(got, ["今天完成的老待办", "新待办"])

    def test_counts_match_window(self):
        win = self.store.todo_counts(since=self.now - 7 * 86400)
        self.assertEqual(win.get("open"), 1)
        self.assertEqual(win.get("done"), 1)
        whole = self.store.todo_counts()
        self.assertEqual(whole.get("open"), 2)
        self.assertEqual(whole.get("done"), 2)

    def test_no_since_means_everything(self):
        self.assertEqual(len(self.texts(status="all")), 4)
        self.assertEqual(len(self.texts(status="all", since=0)), 4)

    def test_todo_without_message_falls_back_to_created_at(self):
        c = self.store.conn()
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at) VALUES(?,?,?,? ,?,?,'open',?,?,?)",
            (self._chat_id(), None, "没消息的待办", "", None, "normal",
             "d5", "", iso(self.now - 3 * 86400)))
        c.commit()
        self.assertIn("没消息的待办",
                      self.texts(status="open", since=self.now - 7 * 86400))


if __name__ == "__main__":
    unittest.main()
