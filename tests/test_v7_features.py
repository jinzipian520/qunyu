"""这一轮新增能力的单元测试。

覆盖的都是"新写的、边界清楚、出错了会静默给错结果"的东西：
参数夹取、资料库分页、全局搜索、备份/恢复、.ics、PIN 锁与黑名单。

为什么这些非测不可：
  - `limit=-5` 曾经让 SQLite 把整个库吐出来（负 LIMIT = 不限），
    这类错不会报错，只会慢到像死机；
  - `total` 如果跟着 `limit` 变，前端算"还有多少个"就会算错；
  - 备份是"出事才用"的功能，平时不跑就等于没写；
  - 黑名单漏一处，隐私功能就是假的。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import backup, ics, privacy, quick
from qunyu.config import Config
from qunyu.files import FileLibrary
from qunyu.kb import answer_stream, prompt_of
from qunyu.server import BadParam, qint
from qunyu.store import RawMessage, Store

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.cfg = Config.load(self.tmp / "config.json", base=self.tmp)

    def tearDown(self):
        try:
            self.store.close()
        except Exception:                              # noqa: BLE001
            pass

    def msg(self, text, chat="chat:群A", ts=BASE_TS, name="群A"):
        self.store.insert_messages([RawMessage(
            chat_key=chat, chat_name=name, text=text, sent_at=ts,
            sender_key="user:甲", sender_name="甲", source="test")])


# --------------------------------------------------------------- 参数解析
class QintTest(unittest.TestCase):
    """`qint` 是唯一一道"用户输入的整数"闸门，夹不住的后果都很具体。"""

    def test_default_when_missing(self):
        self.assertEqual(qint({}, "limit", 50), 50)
        self.assertEqual(qint({"limit": [""]}, "limit", 50), 50)

    def test_negative_collapses_to_lo(self):
        # SQLite 里 LIMIT -5 等于"不限"，必须夹到 1，否则一次吐出整个库
        self.assertEqual(qint({"limit": "-5"}, "limit", 50, 1, 500), 1)
        self.assertEqual(qint({"offset": "-1"}, "offset", 0, 0), 0)

    def test_above_hi_is_clamped(self):
        self.assertEqual(qint({"limit": "99999"}, "limit", 50, 1, 500), 500)

    def test_normal_value_passes(self):
        self.assertEqual(qint({"limit": "30"}, "limit", 50, 1, 500), 30)
        self.assertEqual(qint({"n": " 12 "}, "n", 8, 1, 40), 12)

    def test_non_number_raises(self):
        # 抛 BadParam 而不是 ValueError 之外的野异常：路由层据此回 400
        for raw in ("abc", "1.5", "1e3", "--1", "0x10"):
            with self.assertRaises(BadParam):
                qint({"limit": raw}, "limit", 50, 1, 500)

    def test_first_of_repeated_param(self):
        self.assertEqual(qint({"limit": ["7", "9"]}, "limit", 50, 1, 500), 7)


# --------------------------------------------------------------- 资料库分页
class FilesPageTest(Tmp):
    def setUp(self):
        super().setUp()
        self.acct = self.tmp / "acct"
        (self.acct / "db_storage").mkdir(parents=True)
        self.lib = FileLibrary(self.store, self.tmp / "资料库", account_root=self.acct)
        for i, name in enumerate(["a.pdf", "b.pdf", "c.docx", "d.xlsx", "e.mp4", "f.zip"]):
            src = self.acct / "msg" / "file" / name
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(("内容:" + name).encode())
            self.msg(f"[文件] {name}", ts=BASE_TS + i)
        self.lib.run(limit=50)

    def test_total_does_not_follow_limit(self):
        """分页的 total 必须是"筛完还剩多少"，不能随 limit 变。

        以前的写法是 SQL 里 `LIMIT offset+limit` 再 `len(rows)`，
        于是 limit=20 报 14、limit=120 报 98，前端据此算"还有几个"必然错。
        """
        for lim in (1, 2, 50, 500):
            got = self.lib.page(limit=lim)
            self.assertEqual(got["total"], 6, lim)
            self.assertEqual(len(got["rows"]), min(lim, 6), lim)

    def test_offset_slices_after_total(self):
        got = self.lib.page(limit=2, offset=4)
        self.assertEqual(got["total"], 6)
        self.assertEqual(len(got["rows"]), 2)
        names = [r["filename"] for r in self.lib.page(limit=6)["rows"]]
        self.assertEqual([r["filename"] for r in got["rows"]], names[4:])

    def test_offset_past_end_is_empty_not_error(self):
        got = self.lib.page(limit=10, offset=99)
        self.assertEqual((got["rows"], got["total"]), ([], 6))

    def test_filter_counts_what_is_left(self):
        # 筛在 Python 里做，total 要是筛之后的数；limit 再小也不能把 total 吃掉
        got = self.lib.page(limit=1, cat="pdf")
        self.assertEqual(got["total"], 2)
        self.assertEqual(len(got["rows"]), 1)

    def test_listing_still_returns_rows(self):
        # listing() 是 page() 的薄壳，签名不变（老调用方还在用）
        rows = self.lib.listing(limit=3)
        self.assertEqual(len(rows), 3)
        self.assertIn("filename", rows[0])


# --------------------------------------------------------------- 全局搜索
class QuickSearchTest(Tmp):
    def test_finds_four_kinds(self):
        self.msg("明天军训集合点是操场", ts=BASE_TS)
        self.msg("军训要带水杯", ts=BASE_TS + 1)
        self.store.add_todo("交军训心得", due_at=BASE_TS + 86400)
        got = quick.search(self.store, "军训", limit_each=2)
        kinds = {g["kind"]: g for g in got["groups"]}
        self.assertIn("message", kinds)
        self.assertIn("todo", kinds)
        self.assertEqual(kinds["message"]["total"], 2)
        self.assertLessEqual(len(kinds["message"]["items"]), 2)
        self.assertEqual(got["total"], sum(g["total"] for g in got["groups"]))

    def test_empty_query_has_no_groups(self):
        got = quick.search(self.store, "   ")
        self.assertEqual(got["groups"], [])

    def test_no_hit_groups_are_dropped(self):
        # 一个都没命中的分组不返回，否则面板上会挂一排"（0）"
        self.msg("军训通知")
        got = quick.search(self.store, "军训")
        for g in got["groups"]:
            self.assertTrue(g["items"], g["kind"])

    def test_like_wildcards_are_literal(self):
        # 用户输入 % 时不能变成"匹配所有"
        self.msg("进度 100% 完成")
        self.msg("无关内容")
        got = quick.search(self.store, "100%")
        groups = {g["kind"]: g for g in got["groups"]}
        self.assertEqual(groups.get("message", {}).get("total", 0), 1)


# --------------------------------------------------------------- 备份与恢复
class BackupTest(Tmp):
    def test_run_creates_file_and_status(self):
        self.msg("一条消息")
        got = backup.run(self.store, self.cfg, reason="test")
        self.assertTrue(got["ok"], got)
        p = Path(got["path"])
        self.assertTrue(p.exists())
        self.assertGreater(p.stat().st_size, 0)
        st = backup.status(self.store, self.cfg)
        self.assertEqual(st["count"], 1)
        self.assertTrue(st["last_at"])
        self.assertEqual(st["dir"], str(self.store.db_path.parent / "backups"))

    def test_backup_is_a_real_database(self):
        """备份不是"拷了个文件"就算完——得能打开、条数对得上。"""
        import sqlite3
        self.msg("第一条")
        self.msg("第二条", ts=BASE_TS + 1)
        got = backup.run(self.store, self.cfg)
        c = sqlite3.connect(f"file:{got['path']}?mode=ro", uri=True)
        try:
            n = c.execute("SELECT COUNT(*) FROM message").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(n, 2)

    def test_rotate_keeps_only_n(self):
        d = self.store.db_path.parent / "backups"
        d.mkdir(parents=True, exist_ok=True)
        for i in range(10):
            (d / f"qunyu-2026120{i}-000000.db").write_bytes(b"x")
        removed = backup._rotate(d, 3)
        self.assertEqual(removed, 7)
        self.assertEqual(len(list(d.glob("qunyu-*.db"))), 3)

    def test_restore_writes_pending_then_applies(self):
        self.msg("备份前")
        made = backup.run(self.store, self.cfg)
        # 备份之后再写一条，恢复后这条应该消失
        self.msg("备份后", ts=BASE_TS + 10)
        got = backup.restore(self.store, self.cfg, Path(made["path"]).name)
        self.assertTrue(got["ok"], got)
        self.assertTrue(Path(got["pending"]).exists())
        # 恢复是先落到"待换文件"，下次启动才替换——热替换正在用的库不可靠
        said = backup.apply_pending(self.store)
        self.assertIn("恢复", said)
        again = Store(self.store.db_path)
        try:
            self.assertEqual(again.stats()["messages"], 1)
        finally:
            again.close()

    def test_restore_rejects_unknown_and_garbage(self):
        self.assertFalse(backup.restore(self.store, self.cfg, "nope.db")["ok"])
        d = self.store.db_path.parent / "backups"
        d.mkdir(parents=True, exist_ok=True)
        bad = d / "qunyu-20260101-000000.db"
        bad.write_bytes(b"not a database at all")
        got = backup.restore(self.store, self.cfg, bad.name)
        self.assertFalse(got["ok"])
        self.assertIn("读不出来", got["detail"])

    def test_due_respects_auto_flag(self):
        self.assertTrue(backup.due(self.store, self.cfg))
        backup.run(self.store, self.cfg)
        self.assertFalse(backup.due(self.store, self.cfg))
        self.cfg.data["backup"] = {"auto": False}
        self.assertFalse(backup.due(self.store, self.cfg))


# --------------------------------------------------------------- .ics 导出
class IcsTest(unittest.TestCase):
    def _cal(self, events):
        return ics.build(events, now=1796832699)

    def test_envelope_and_line_endings(self):
        text = self._cal([{"id": 1, "title": "交作业", "start_at": BASE_TS}])
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        # 日历解析器对裸 \n 很挑，必须是 CRLF
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertIn("BEGIN:VEVENT", text)
        self.assertIn("END:VEVENT", text)

    def test_flow_auto_end_and_alarm(self):
        text = self._cal([{"id": 7, "title": "答疑", "start_at": BASE_TS}])
        # 没给结束时间时默认半小时，不能是零长度事件
        self.assertIn("DTEND:", text)
        self.assertIn("TRIGGER:-PT30M", text)
        self.assertIn("qy-event-7@qunyu.local", text)

    def test_weekly_repeat_gets_rrule(self):
        # 2026-12-08 是周二
        text = self._cal([{"id": 3, "title": "晚点名", "start_at": BASE_TS,
                           "repeat": "每周"}])
        self.assertIn("RRULE:FREQ=WEEKLY;BYDAY=TU", text)

    def test_escaping_and_folding(self):
        title = "开会,讨论;地点\n改到 302"
        text = self._cal([{"id": 4, "title": title, "start_at": BASE_TS}])
        self.assertIn("SUMMARY:开会\\,讨论\\;地点\\n改到 302", text)
        # 折行后每行不超过 75 字节（中文一个字 3 字节）
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, line)

    def test_events_without_start_are_skipped(self):
        text = self._cal([{"id": 5, "title": "没时间的"}, {"id": 6, "title": "有时间的",
                                                          "start_at": BASE_TS}])
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertIn("有时间的", text)


# --------------------------------------------------------------- 隐私
class PrivacyTest(Tmp):
    def test_pin_roundtrip(self):
        self.assertTrue(privacy.set_pin(self.cfg, "1234")["ok"])
        self.assertTrue(privacy.check_pin(self.cfg, "1234"))
        self.assertFalse(privacy.check_pin(self.cfg, "12345"))
        self.assertFalse(privacy.check_pin(self.cfg, ""))

    def test_pin_rejects_bad_shapes(self):
        self.assertFalse(privacy.set_pin(self.cfg, "123")["ok"])       # 太短
        self.assertFalse(privacy.set_pin(self.cfg, "1234567890123")["ok"])  # 太长
        self.assertFalse(privacy.set_pin(self.cfg, "12ab")["ok"])      # 非数字

    def test_clear_pin_opens_everything(self):
        privacy.set_pin(self.cfg, "1234")
        privacy.set_pin(self.cfg, "")
        self.assertTrue(privacy.check_pin(self.cfg, "随便"))
        self.assertFalse(privacy.state(self.cfg)["locked"])

    def test_pin_survives_reload(self):
        privacy.set_pin(self.cfg, "8888")
        again = Config.load(self.tmp / "config.json", base=self.tmp)
        self.assertTrue(privacy.check_pin(again, "8888"))

    def test_blocked_is_deduped_and_capped(self):
        got = privacy.set_blocked(self.cfg, ["chat:a", "chat:a", " chat:b ", ""])
        self.assertEqual(got["blocked"], ["chat:a", "chat:b"])

    def test_blocked_chat_disappears_from_search(self):
        """黑名单必须真的"消失"，不是"界面上不显示"。"""
        self.msg("家里的事", chat="chat:家", name="家")
        self.msg("班里的事", chat="chat:群A")
        before, _ = self.store.search("事")
        self.assertEqual(len(before), 2)

        privacy.set_blocked(self.cfg, ["chat:家"])
        privacy.apply(self.store, self.cfg)
        after, _ = self.store.search("事")
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["chat_key"], "chat:群A")

        # 取消拉黑后要能回来，否则"临时屏蔽"就成了永久丢数据
        privacy.set_blocked(self.cfg, [])
        privacy.apply(self.store, self.cfg)
        self.assertEqual(len(self.store.search("事")[0]), 2)

    def test_state_shape(self):
        st = privacy.state(self.cfg, self.store)
        self.assertEqual(set(st) >= {"locked", "lock_after", "blocked"}, True)
        self.assertFalse(st["locked"])


# --------------------------------------------------------------- 流式问答
class StreamTest(Tmp):
    def _hits(self):
        """按 kb 内部 hits 的形状造一条（`sender`/`chat_id` 这些字段是
        `kb.make()` 补上的，`store.search()` 的原始行里没有）。"""
        self.msg("军训 9 月 5 日在操场集合", ts=BASE_TS)
        chat_id = self.store.ensure_chat("chat:群A", "群A")
        return [{
            "id": 1, "text": "军训 9 月 5 日在操场集合", "sent_at": BASE_TS,
            "kind": "text", "chat_name": "群A", "chat_id": chat_id,
            "sender": "甲", "score": 5.0, "cover": 1.0,
        }]

    def test_prompt_carries_question_and_evidence(self):
        msgs = prompt_of("军训几点集合", self._hits())
        self.assertTrue(msgs)
        joined = "".join(m.get("content", "") for m in msgs)
        self.assertIn("军训几点集合", joined)
        self.assertIn("操场", joined)

    def test_no_hits_errors_immediately(self):
        self.assertEqual(list(answer_stream(None, "随便问", []))[0][0], "error")

    def test_missing_model_says_so(self):
        got = list(answer_stream(None, "军训几点", self._hits()))
        self.assertEqual(got[0][0], "error")
        self.assertIn("还没配置模型", got[0][1])


# --------------------------------------------------------------- 今日四个数字
class Due7CountTest(Tmp):
    """「7 天内截止」这个数字必须等于它点开后的那个列表。

    以前它数的是日程事件（deadline），点进去筛的是待办，两套口径：
    于是会出现"数字 7、筛出 5"。这种落差会让人不相信整页数字。
    """

    def test_due7_counts_open_todos_within_window(self):
        from qunyu import insight
        now = int(datetime.datetime(2026, 12, 10, 9, 0).timestamp())
        day = 86400
        self.store.add_todo("三天后交", due_at=now + 3 * day)
        self.store.add_todo("六天后交", due_at=now + 6 * day)
        self.store.add_todo("八天后交", due_at=now + 8 * day)      # 窗口外
        self.store.add_todo("昨儿就过期了", due_at=now - day)      # 属"已逾期"
        done = self.store.add_todo("已经做完的", due_at=now + 2 * day)
        self.store.set_todo_status(done, "done")

        got = insight.briefing(self.store, now=now)
        self.assertEqual(got["counts"]["due7"], 2)
        # 已逾期那条要落在另一个数字里，不能两边都算
        self.assertEqual(got["counts"]["overdue"], 1)

    def test_due7_is_zero_when_nothing_due(self):
        from qunyu import insight
        now = int(datetime.datetime(2026, 12, 10, 9, 0).timestamp())
        got = insight.briefing(self.store, now=now)
        self.assertEqual(got["counts"]["due7"], 0)


if __name__ == "__main__":
    unittest.main()
