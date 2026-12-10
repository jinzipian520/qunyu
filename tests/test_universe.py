"""全库检索：问答要翻的不只是聊天记录。

这一层最容易做错的地方是**召回口径**，测试主要守它：

1. **OR 召回，不是 AND。** 问「接龙还差谁」，切出来的词块是
   `接龙 / 龙还 / 还差 / 差谁`；而库里那条待办只写了"接龙报名"。
   AND 的话一条都搜不到，可那条待办恰恰是答案。
2. **结构化字段要说成人话。** 接龙的 `entries` 是 JSON 数组、待办的 `evidence`
   是标签数组，原样塞进提示词模型就会照着抄花括号——那不是读懂，是搬运。
3. **一张表坏了不能拖垮整次检索。** 老库、迁移到一半、表被删，都很常见；
   用户问的答案可能在另一张好好的表里。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from qunyu import kb, universe
from qunyu.store import RawMessage, Store

BASE = int(__import__("datetime").datetime(2026, 12, 9, 10, 0).timestamp())


class UniBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.c = self.store.conn()
        self.mid = 0

    def tearDown(self):
        self.store.close()

    def chat(self, name: str = "26广电2班") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{name}", chat_name=name, text="打个招呼",
            sent_at=BASE, sender_key="user:x", sender_name="某人")])
        row = self.c.execute(
            "SELECT id, (SELECT max(id) FROM message) AS m FROM chat WHERE name=?",
            (name,)).fetchone()
        self.mid = int(row["m"])
        return int(row["id"])

    def todo(self, text: str, due: int = 0, status: str = "open",
             evidence: str = "", chat_id: int | None = None) -> int:
        cid = chat_id if chat_id is not None else self.chat()
        cur = self.c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, manual)"
            " VALUES(?,?,?,'',?,'normal',?,?,?,'2026-12-09 10:00:00',0)",
            (cid, self.mid, text, due, status, f"d{text}", evidence))
        self.c.commit()
        return int(cur.lastrowid)

    def relay(self, title: str, names: list[str], last_at: int = BASE,
              status: str = "open") -> int:
        cid = self.chat()
        entries = json.dumps([{"name": n, "at": last_at} for n in names],
                             ensure_ascii=False)
        cur = self.c.execute(
            "INSERT INTO relay(chat_id, dedupe, title, kind, first_at, last_at,"
            " msgs, entries, extra, status, created_at, updated_at)"
            " VALUES(?,?,?,'signup',?,?,1,?,'',?,'2026-12-09 10:00:00',"
            "'2026-12-09 10:00:00')",
            (cid, f"r{title}", title, last_at, last_at, entries, status))
        self.c.commit()
        return int(cur.lastrowid)

    def event(self, title: str, start: int = BASE, kind: str = "meeting",
              place: str = "") -> int:
        cid = self.chat()
        cur = self.c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,?,?,?,?,NULL,0,?,'',NULL,?,'2026-12-09 10:00:00',0)",
            (cid, self.mid, kind, title, start, place, f"e{title}"))
        self.c.commit()
        return int(cur.lastrowid)

    def person(self, name: str, role: str = "", pinyin: str = "") -> int:
        # account_id 有外键，先确保有账号行
        self.c.execute("INSERT OR IGNORE INTO account(id, wxid_hash, display_name,"
                       " is_disposable, created_at) VALUES(1,'acc','本机',0,'')")
        cur = self.c.execute(
            "INSERT INTO participant(account_id, wxid_hash, display_name, remark,"
            " alias_json, first_seen, last_seen, nick_name, pinyin, role)"
            " VALUES(1,?,?,'', '[]',?,?,'',?,?)",
            (f"h{name}", name, BASE, BASE, pinyin, role))
        self.c.commit()
        return int(cur.lastrowid)

    def kinds(self, res: dict) -> list[str]:
        return [g["kind"] for g in res["groups"]]


class RecallTest(UniBase):
    def test_or_recall_finds_partial_match(self):
        """核心用例：问句里的词块与库里的记录只重合一部分，也要能召回。"""
        self.todo("群里接龙报名，截止明晚")
        res = universe.search(self.store, "接龙还差谁")
        self.assertTrue(res["ok"])
        self.assertIn("todo", self.kinds(res))
        self.assertIn("接龙", res["groups"][0]["items"][0]["title"])

    def test_and_would_have_found_nothing(self):
        """反证：句子里没有任何一个词块整体出现在记录里时，OR 也不该硬凑。"""
        self.todo("明天交实验报告")
        res = universe.search(self.store, "接龙还差谁")
        self.assertEqual(self.kinds(res), [])

    def test_more_hits_rank_first(self):
        self.todo("缴费")                       # 只中"缴费"
        self.todo("缴费截止日期缴费")             # 中"缴费""费截""截止"…
        res = universe.search(self.store, "缴费截止日期")
        titles = [i["title"] for i in res["groups"][0]["items"]]
        self.assertEqual(titles[0], "缴费截止日期缴费")

    def test_per_source_limit(self):
        for i in range(6):
            self.todo(f"缴费通知第{i}条")
        res = universe.search(self.store, "缴费通知", per=2)
        self.assertEqual(len(res["groups"][0]["items"]), 2)
        self.assertEqual(res["groups"][0]["count"], 2)

    def test_empty_sources_are_omitted(self):
        """只有待办命中时，不能把空的事件/接龙/成员也列出来占地方。"""
        self.todo("缴费通知")
        res = universe.search(self.store, "缴费通知")
        self.assertEqual(self.kinds(res), ["todo"])

    def test_kinds_filter(self):
        self.todo("缴费通知")
        self.event("缴费通知会", kind="meeting")
        res = universe.search(self.store, "缴费通知", kinds=["event"])
        self.assertEqual(self.kinds(res), ["event"])

    def test_no_terms(self):
        self.assertFalse(universe.search(self.store, "")["ok"])
        self.assertFalse(universe.search(self.store, "。")["ok"])

    def test_broken_table_does_not_break_search(self):
        self.todo("缴费通知")
        self.c.execute("DROP TABLE term")
        self.c.commit()
        res = universe.search(self.store, "缴费通知")
        self.assertEqual(self.kinds(res), ["todo"])


class HumanizeTest(UniBase):
    def test_relay_entries_become_names(self):
        """接龙 entries 是 JSON 数组，进提示词前必须变成人话。"""
        self.relay("秋游报名", ["赵雪鸥", "盘明珠", "李四"])
        res = universe.search(self.store, "秋游报名")
        item = res["groups"][0]["items"][0]
        self.assertIn("赵雪鸥", item["body"])
        self.assertNotIn("{", item["body"])
        self.assertNotIn("name", item["body"])
        self.assertIn("3 人", item["body"])

    def test_todo_evidence_becomes_tags(self):
        self.todo("军训动员大会", evidence=json.dumps(["请", "参加"], ensure_ascii=False))
        res = universe.search(self.store, "军训动员大会")
        self.assertEqual(res["groups"][0]["items"][0]["body"], "标签：请、参加")

    def test_status_codes_are_translated(self):
        self.todo("缴费通知", status="open")
        self.event("缴费说明会", kind="meeting")
        self.relay("缴费接龙", ["甲"], status="closed")
        res = universe.search(self.store, "缴费")
        hints = {g["kind"]: g["items"][0]["hint"] for g in res["groups"]}
        self.assertEqual(hints["todo"], "未完成")
        self.assertEqual(hints["event"], "会议")
        self.assertEqual(hints["relay"], "已结束")

    def test_numeric_columns_do_not_crash(self):
        """成员数、文件大小、周数这些列是数字，`.strip()` 上去就崩。"""
        self.person("张三", role="班长")
        self.c.execute("INSERT INTO term(name, start_at, weeks, active, created_at)"
                       " VALUES('第16周', ?, 3, 1, '')", (BASE,))
        self.c.commit()
        res = universe.search(self.store, "张三")
        self.assertIn("people", self.kinds(res))
        self.assertEqual(res["groups"][0]["items"][0]["hint"], "班长")
        res = universe.search(self.store, "第16周")
        self.assertEqual(res["groups"][0]["items"][0]["hint"], "3 周")

    def test_when_is_readable(self):
        due = BASE + 3600
        self.todo("缴费通知", due=due)
        item = universe.search(self.store, "缴费通知")["groups"][0]["items"][0]
        self.assertRegex(item["when"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


class OutputTest(UniBase):
    def test_lines_have_source_label(self):
        self.todo("群里接龙报名")
        res = universe.search(self.store, "接龙")
        lines = universe.lines(res)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("[待办] "))
        self.assertIn("26广电2班", lines[0])

    def test_lines_cap_per_group(self):
        for i in range(5):
            self.todo(f"缴费通知第{i}条")
        res = universe.search(self.store, "缴费通知", per=5)
        self.assertEqual(len(universe.lines(res, per_group=2)[0].split("；")), 2)

    def test_text_of_feeds_answer_guard(self):
        self.todo("群里接龙报名")
        text = universe.text_of(universe.search(self.store, "接龙"))
        self.assertIn("待办", text)
        self.assertIn("接龙报名", text)

    def test_stats_counts_rows(self):
        self.todo("a")
        self.todo("b")
        self.person("张三")
        s = universe.stats(self.store)
        got = {i["kind"]: i["n"] for i in s["items"]}
        self.assertEqual(got["todo"], 2)
        # 成员表还会被发消息的人顺带写进去，所以不写死 1，只要求和表里一致
        n_people = self.c.execute("SELECT count(*) c FROM participant").fetchone()["c"]
        self.assertEqual(got["people"], n_people)
        self.assertGreaterEqual(n_people, 1)
        self.assertEqual(s["kinds"], len(universe.SOURCES))
        self.assertGreaterEqual(s["total"], 3)


class KbMergeTest(UniBase):
    """接进问答之后：库里其他记录要能进提示词、进答案，且和原话分开说。"""

    def test_search_returns_facts(self):
        self.todo("群里接龙报名，截止明晚")
        res = kb.search(self.store, "接龙还差谁", now=BASE)
        self.assertTrue(res["facts"]["groups"])
        self.assertEqual(res["facts"]["groups"][0]["kind"], "todo")

    def test_prompt_separates_facts_from_quotes(self):
        self.todo("群里接龙报名")
        res = kb.search(self.store, "接龙还差谁", now=BASE)
        msgs = kb.prompt_of("接龙还差谁", res["hits"], None, None, None,
                            res.get("docs"), res.get("imgs"), res["facts"])
        body = "\n".join(m["content"] for m in msgs)
        self.assertIn("库里其他记录", body)
        self.assertIn("接龙报名", body)
        # 必须说清"这不是原话"，否则模型会把待办当成某人说过的话引用
        self.assertIn("不是原话", body)

    def test_answer_mentions_facts_when_nothing_else(self):
        """一条消息都没命中、资料库也空，但库里有待办：不能回"没找到"。"""
        self.todo("群里接龙报名，截止明晚")
        res = kb.search(self.store, "接龙还差谁", now=BASE)
        self.assertEqual(res["hits"], [])
        self.assertIn("库里其他记录", res["answer"])
        self.assertNotIn("都没有找到", res["answer"])


if __name__ == "__main__":
    unittest.main()
