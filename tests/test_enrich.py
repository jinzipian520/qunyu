"""分类 / 待办 / 文件归档 / 整理器的回归测试。

这三块都是"规则型"功能，改一个词就可能把整类消息分错，
所以每个用例都钉住一条具体规则，而不是"大概能跑"。
"""

from __future__ import annotations

import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.enrich import Enricher
from qunyu.files import FileLibrary, file_name_of, safe_name
from qunyu.store import RawMessage, Store
from qunyu.todo import extract_todos, parse_due
from qunyu.topics import classify_topic, score_topics

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class TestTopics(unittest.TestCase):
    def test_notice_beats_plain_mention(self):
        self.assertEqual(classify_topic("关于期末考试安排的通知 https://x.cn/a"), "notice")
        self.assertEqual(classify_topic("【通知】明天下午3点在A101开会，请全体成员准时参加"), "notice")

    def test_task_needs_imperative(self):
        self.assertEqual(classify_topic("请各位在周五前提交材料到邮箱"), "task")
        self.assertEqual(classify_topic("麻烦大家把昵称改成班级+姓名"), "task")

    def test_question(self):
        self.assertEqual(classify_topic("谁有去年的期末试卷？"), "question")
        self.assertEqual(classify_topic("为什么我的才256"), "question")

    def test_decision(self):
        self.assertEqual(classify_topic("会议纪要：决定采用方案B"), "decision")

    def test_material(self):
        self.assertEqual(classify_topic("[文件] 名单.pdf", "file"), "material")
        self.assertEqual(classify_topic("这是一份参考资料 https://example.com/a"), "material")

    def test_casual_chat_stays_chat(self):
        # "确定""活动""时间"这类词到处都有，不能只靠它们定性
        for text in ("现在学校一点活动都没有 好无聊", "吃你家米了?", "哈哈哈哈哈", "收到"):
            self.assertEqual(classify_topic(text), "chat", text)

    def test_system_kind_short_circuits(self):
        self.assertEqual(classify_topic("xx 撤回了一条消息", "system"), "system")
        self.assertEqual(classify_topic("", "recall"), "system")

    def test_short_text_cannot_be_notice(self):
        # 六个字以内只能是语气，不承载主题
        self.assertEqual(classify_topic("好的收到"), "chat")

    def test_scores_explain_themselves(self):
        got = score_topics("请各位在周五前提交材料到邮箱")
        self.assertEqual(got["topic"], "task")
        self.assertIn("请各位", got["evidence"]["task"] + got["evidence"]["notice"])


class TestTodoExtraction(unittest.TestCase):
    def _one(self, text, kind="text"):
        res = extract_todos(text, kind, BASE_TS)
        return res[0] if res else None

    def test_imperative_with_deadline(self):
        t = self._one("请各位在周五前提交材料到邮箱")
        self.assertIsNotNone(t)
        self.assertEqual(datetime.datetime.fromtimestamp(t.due_at).date(),
                         datetime.date(2026, 12, 11))
        self.assertIn(t.priority, ("normal", "high"))

    def test_time_of_day(self):
        t = self._one("麻烦大家把昵称改成班级+姓名，明天中午12点前完成")
        self.assertIsNotNone(t)
        due = datetime.datetime.fromtimestamp(t.due_at)
        self.assertEqual((due.day, due.hour, due.minute), (9, 12, 0))

    def test_numbered_list_items(self):
        text = "各位同学：\n1. 周五前交实验报告\n2. 下周一下午3点开班会"
        todos = extract_todos(text, "text", BASE_TS)
        self.assertTrue(any("实验报告" in t.text for t in todos))

    def test_explicit_marker(self):
        t = self._one("#todo 联系印刷店确认海报")
        self.assertIsNotNone(t)
        self.assertNotIn("todo", t.text.lower())      # 标记本身不该留在正文里

    def test_owner(self):
        t = self._one("由李四负责统计各班人数")
        self.assertIsNotNone(t)
        self.assertEqual(t.owner, "李四")

    def test_rejects_noise(self):
        for text in ("收到请回复", "请问这个怎么弄？", "哈哈哈哈哈", "大家注意，明天补课"):
            self.assertEqual(extract_todos(text, "text", BASE_TS), [], text)

    def test_rejects_forwarded_history(self):
        self.assertEqual(extract_todos("群聊的聊天记录 黑米糊: 请大家提交材料", "text", BASE_TS), [])

    def test_ignores_system_kind(self):
        self.assertEqual(extract_todos("请于明天前提交", "system", BASE_TS), [])

    def test_parse_due_variants(self):
        cases = {
            "周五前": (12, 11),
            "12月10日": (12, 10),
            "明天": (12, 9),
            "后天": (12, 10),
            "月底": (12, 31),
            "没有时间": None,
        }
        for text, want in cases.items():
            got = parse_due(text, BASE_TS)
            if want is None:
                self.assertIsNone(got, text)
            else:
                d = datetime.datetime.fromtimestamp(got)
                self.assertEqual((d.month, d.day), want, text)


class TestFileLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.acct = self.tmp / "acct"
        (self.acct / "db_storage").mkdir(parents=True)
        self.lib = FileLibrary(self.store, self.tmp / "资料库", account_root=self.acct)

    def _msg(self, text, ts=BASE_TS, chat="测试群"):
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=ts,
            sender_key="user:甲", sender_name="甲", source="test")])

    def _put_source(self, name, data=b"hello", month="2026-12"):
        p = self.acct / "msg" / "file" / month / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_safe_name_strips_path_chars(self):
        self.assertEqual(safe_name('a/b:c*?.pdf'), "a_b_c__.pdf")
        self.assertLessEqual(len(safe_name("长" * 300)), 120)

    def test_file_name_of(self):
        self.assertEqual(file_name_of("[文件] 报告.pdf"), "报告.pdf")
        self.assertEqual(file_name_of("普通消息"), "")

    def test_export_organizes_by_chat_and_month(self):
        self._put_source("报告.pdf")
        self._msg("[文件] 报告.pdf")
        stat = self.lib.run(limit=10)
        self.assertEqual(stat["exported"], 1)
        dst = self.tmp / "资料库" / "测试群" / "2026-12" / "报告.pdf"
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_bytes(), b"hello")
        # 源文件必须原样保留：只复制，不搬走
        self.assertTrue((self.acct / "msg" / "file" / "2026-12" / "报告.pdf").exists())

    def test_same_name_different_content_does_not_overwrite(self):
        self._put_source("同名.pdf", b"aaaa")
        self._msg("[文件] 同名.pdf")
        self.lib.run(limit=10)
        self._put_source("同名.pdf", b"bbbb")
        self._msg("[文件] 同名.pdf", ts=BASE_TS + 60)
        self.lib.run(limit=10)
        files = sorted(p.name for p in (self.tmp / "资料库" / "测试群" / "2026-12").iterdir())
        self.assertEqual(files, ["同名 (2).pdf", "同名.pdf"])

    def test_missing_source_marked_once(self):
        self._msg("[文件] 不存在的文件.pdf")
        stat = self.lib.run(limit=10)
        self.assertEqual(stat["missing"], 1)
        # 第二次不该再反复找：已经记成"源文件已清理"
        again = self.lib.run(limit=10)
        self.assertEqual(again["scanned"], 0)

    def test_oversize_skipped(self):
        self._put_source("大文件.zip", b"x" * 2048)
        lib = FileLibrary(self.store, self.tmp / "资料库", account_root=self.acct, max_mb=0.001)
        self._msg("[文件] 大文件.zip")
        stat = lib.run(limit=10)
        self.assertEqual(stat["exported"], 0)
        self.assertEqual(stat["skipped"], 1)

    def test_no_account_root_is_reported(self):
        lib = FileLibrary(self.store, self.tmp / "资料库", account_root=None)
        self.assertFalse(lib.run(limit=5)["ok"])

    def test_path_of_only_serves_library_files(self):
        """预览接口会把文件内容吐给浏览器，路径必须限定在资料库里。"""
        self._put_source("报告.pdf")
        self._msg("[文件] 报告.pdf")
        self.lib.run(limit=10)
        att_id = self.store.conn().execute("SELECT id FROM attachment").fetchone()["id"]
        got = self.lib.path_of(att_id)
        self.assertIsNotNone(got)
        self.assertTrue(str(got).startswith(str((self.tmp / "资料库").resolve())))

        # 把 local_path 改成库外的文件：必须拒绝，而不是照读
        outside = self.tmp / "secret.txt"
        outside.write_text("不该被读到", encoding="utf-8")
        self.store.conn().execute("UPDATE attachment SET local_path=? WHERE id=?",
                                  (str(outside), att_id))
        self.assertIsNone(self.lib.path_of(att_id))

    def test_path_of_rejects_traversal(self):
        self._put_source("报告.pdf")
        self._msg("[文件] 报告.pdf")
        self.lib.run(limit=10)
        att_id = self.store.conn().execute("SELECT id FROM attachment").fetchone()["id"]
        evil = self.tmp / "资料库" / ".." / ".." / "windows" / "win.ini"
        self.store.conn().execute("UPDATE attachment SET local_path=? WHERE id=?",
                                  (str(evil), att_id))
        self.assertIsNone(self.lib.path_of(att_id))

    def test_reconcile_finds_moved_file_and_expires_lost_one(self):
        self._put_source("搬走了.pdf")
        self._put_source("丢了.pdf")
        self._msg("[文件] 搬走了.pdf")
        self._msg("[文件] 丢了.pdf", ts=BASE_TS + 10)
        self.lib.run(limit=10)
        c = self.store.conn()
        moved = c.execute("SELECT id, local_path FROM attachment WHERE filename='搬走了.pdf'").fetchone()
        # 模拟用户手动把文件挪到别处（库里还在）
        new_home = self.tmp / "资料库" / "别处" / "搬走了.pdf"
        new_home.parent.mkdir(parents=True, exist_ok=True)
        Path(moved["local_path"]).rename(new_home)
        lost = c.execute("SELECT local_path FROM attachment WHERE filename='丢了.pdf'").fetchone()
        Path(lost["local_path"]).unlink()                     # 资料库里的副本没了
        (self.acct / "msg" / "file" / "2026-12").mkdir(parents=True, exist_ok=True)
        for p in (self.acct / "msg" / "file").rglob("丢了.pdf"):
            p.unlink()                                        # 微信源目录也没了

        stat = self.lib.reconcile()
        self.assertEqual(stat["fixed"], 1)
        self.assertEqual(stat["expired"], 1)
        row = c.execute("SELECT local_path FROM attachment WHERE id=?", (moved["id"],)).fetchone()
        self.assertEqual(Path(row["local_path"]), new_home)
        gone = c.execute("SELECT is_expired FROM attachment WHERE filename='丢了.pdf'").fetchone()
        self.assertEqual(gone["is_expired"], 1)


class TestEnricher(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(data={"db_path": str(self.tmp / "t.db")}, base=self.tmp)
        self.cfg.data["enrich"] = {
            "enabled": True, "batch": 100, "todo_max_age_days": 60,
            "files": {"enabled": False},
        }
        self.store = Store(self.tmp / "t.db")
        now = int(datetime.datetime.now().timestamp())
        self.store.insert_messages([
            RawMessage(chat_key="chat:A", chat_name="A群", text="请各位在周五前提交材料到邮箱",
                       sent_at=now - 3600, sender_key="user:甲", sender_name="甲", source="test"),
            RawMessage(chat_key="chat:A", chat_name="A群", text="哈哈哈哈哈",
                       sent_at=now - 3500, sender_key="user:乙", sender_name="乙", source="test"),
            RawMessage(chat_key="chat:A", chat_name="A群", text="【通知】明天停电",
                       sent_at=now - 3400, sender_key="user:丙", sender_name="丙", source="test"),
        ])
        self.en = Enricher(self.store, self.cfg)

    def test_classifies_and_extracts(self):
        res = self.en.run(limit=100, files_limit=0)
        self.assertEqual(res["scanned"], 3)
        rows = {r["text"]: r["topic"] for r in
                self.store.conn().execute("SELECT text, topic FROM message")}
        self.assertEqual(rows["【通知】明天停电"], "notice")
        self.assertEqual(rows["哈哈哈哈哈"], "chat")
        todos = self.store.list_todos(status="open")
        self.assertEqual(len(todos), 1)
        self.assertIn("提交材料", todos[0]["text"])

    def test_idempotent(self):
        self.en.run(limit=100, files_limit=0)
        again = self.en.run(limit=100, files_limit=0)
        self.assertEqual(again["scanned"], 0)          # 没有新消息就不再重复处理
        self.assertEqual(len(self.store.list_todos()), 1)

    def test_old_messages_do_not_become_todos(self):
        old = int(datetime.datetime.now().timestamp()) - 200 * 86400
        self.store.insert_messages([RawMessage(
            chat_key="chat:A", chat_name="A群", text="请于周五前提交材料到邮箱",
            sent_at=old, sender_key="user:甲", sender_name="甲", source="test")])
        self.en.run(limit=100, files_limit=0)
        texts = [t["text"] for t in self.store.list_todos()]
        self.assertFalse(any("提交材料" in t and t not in ("请各位在周五前提交材料到邮箱",) for t in texts))
        # 老消息仍然会被分类，只是不产生待办
        row = self.store.conn().execute(
            "SELECT topic FROM message WHERE sent_at=?", (old,)).fetchone()
        self.assertEqual(row["topic"], "task")

    def test_todo_status_roundtrip(self):
        self.en.run(limit=100, files_limit=0)
        tid = self.store.list_todos()[0]["id"]
        self.assertTrue(self.store.set_todo_status(tid, "done"))
        self.assertEqual(self.store.list_todos(status="open"), [])
        self.assertEqual(self.store.todo_counts().get("done"), 1)
        with self.assertRaises(ValueError):
            self.store.set_todo_status(tid, "不存在的状态")

    def test_reset_replays_rules(self):
        self.en.run(limit=100, files_limit=0)
        self.assertEqual(self.en.pending(), 0)
        self.en.reset("todos")
        self.assertEqual(self.en.pending(), 3)          # 标记清零，等下一轮重算
        self.assertEqual(self.store.list_todos(), [])

    def test_reset_keeps_manual_todos(self):
        # 「重新整理」重算的是自动抽的那批；自己敲进去的待办不能跟着消失
        self.store.add_todo("自己写的活")
        self.en.run(limit=100, files_limit=0)
        self.en.reset("todos")
        self.assertEqual([t["text"] for t in self.store.list_todos()], ["自己写的活"])


class TestSearchByTopic(unittest.TestCase):
    def test_topic_filter(self):
        tmp = Path(tempfile.mkdtemp())
        store = Store(tmp / "t.db")
        now = int(datetime.datetime.now().timestamp())
        store.insert_messages([
            RawMessage(chat_key="c", chat_name="C", text="【通知】明天停电",
                       sent_at=now, sender_key="u:1", sender_name="甲", source="t"),
            RawMessage(chat_key="c", chat_name="C", text="哈哈",
                       sent_at=now - 10, sender_key="u:1", sender_name="甲", source="t"),
        ])
        store.conn().execute("UPDATE message SET topic='notice', enriched=1 WHERE text LIKE '%停电%'")
        store.conn().execute("UPDATE message SET topic='chat', enriched=1 WHERE text='哈哈'")
        rows, total = store.search(topic="notice")
        self.assertEqual(total, 1)
        self.assertIn("停电", rows[0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
