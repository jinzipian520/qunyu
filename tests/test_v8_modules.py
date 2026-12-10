"""v8 新模块的单元测试：正文抽取 / 检索增强 / 巡检 / 报告 / 承诺 / 成员。

这些模块的共同点是"只靠本地数据说话"，所以测试都建立在临时库上：
不联网、不依赖模型、不碰真实库。
"""

from __future__ import annotations

import datetime
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from qunyu import hygiene, kb, peoplex, promises, report, searchx, textract
from qunyu.store import RawMessage, Store, next_due

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())
DAY = 86400


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "信息群",
            sender: str = "班长") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender)])
        return int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])


# ─────────────────────────────────────────── 正文抽取
class TextractTest(Tmp):
    def test_txt_extract_and_chunks(self):
        p = self.tmp / "通知.txt"
        body = "关于奖学金评定的通知\n" + ("请各班于12月10日前提交材料。" * 120)
        p.write_text(body, encoding="utf-8")
        res = textract.extract(p)
        self.assertTrue(res["ok"])
        self.assertGreater(res["chars"], 1000)
        chs = textract.chunks(res["pages"], size=200, overlap=20)
        self.assertGreater(len(chs), 3)
        # 切片要带页码和序号，且相邻片有重叠
        self.assertEqual(chs[0]["page"], 1)
        self.assertEqual([c["ord"] for c in chs[:3]], [0, 1, 2])
        self.assertTrue(chs[0]["text"][-20:] != chs[1]["text"][-20:])

    def test_gbk_file_is_readable(self):
        p = self.tmp / "旧文件.txt"
        p.write_bytes("教务处的电话是12345678".encode("gb18030"))
        res = textract.extract(p)
        self.assertTrue(res["ok"])
        self.assertIn("教务处", res["pages"][0]["text"])

    def test_docx_via_zip(self):
        p = self.tmp / "材料.docx"
        xml = ('<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
               'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>报名表要交两份</w:t>'
               '</w:r></w:p></w:body></w:document>')
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("word/document.xml", xml)
        res = textract.extract(p)
        self.assertTrue(res["ok"])
        self.assertIn("报名表", res["pages"][0]["text"])

    def test_missing_file_reports_not_ok(self):
        res = textract.extract(self.tmp / "不存在.pdf")
        self.assertFalse(res["ok"])
        self.assertTrue(res["err"])


# ─────────────────────────────────────────── 检索增强
class SearchxTest(unittest.TestCase):
    def test_parse_query_splits_filters(self):
        p = searchx.parse_query("from:张三 in:信息群 after:11-01 before:2026-12-31 has:file 奖学金")
        self.assertEqual(p["text"], "奖学金")
        self.assertEqual(p["from_"], "张三")
        self.assertEqual(p["in_"], "信息群")
        self.assertEqual(p["has"], "file")
        self.assertIsNotNone(p["after"])
        # 缺年份按今年算
        d = time.localtime(p["after"])
        self.assertEqual((d.tm_mon, d.tm_mday), (11, 1))

    def test_parse_query_plain_text_untouched(self):
        p = searchx.parse_query("宿舍几点关门")
        self.assertEqual(p["text"], "宿舍几点关门")
        self.assertFalse(p["from_"] or p["in_"] or p["after"])

    def test_expand_keeps_original(self):
        out = searchx.expand("奖学金", {"奖学金": ["评奖", "助学金"]})
        self.assertEqual(out[0], "奖学金")
        self.assertIn("评奖", out)
        # 没有配置同义词时原样返回
        self.assertEqual(searchx.expand("随便", {}), ["随便"])

    def test_simhash_near_duplicates(self):
        a = searchx.simhash("关于2026年秋季学期奖学金评定的通知请各班于12月10日前提交材料")
        b = searchx.simhash("关于2026年秋季学期奖学金评定的通知，请各班于12月10日前提交材料！")
        c = searchx.simhash("今天晚上七点在一教302开会")
        self.assertLessEqual(searchx._hamming(a, b), 3)
        self.assertGreater(searchx._hamming(a, c), 3)

    def test_simhash_empty(self):
        self.assertEqual(searchx.simhash(""), 0)


# ─────────────────────────────────────────── 重复待办
class NextDueTest(unittest.TestCase):
    def test_daily(self):
        base = int(datetime.datetime(2026, 12, 8, 9, 0).timestamp())
        self.assertEqual(next_due("FREQ=DAILY", base), base + DAY)

    def test_weekly_keeps_hour(self):
        base = int(datetime.datetime(2026, 12, 8, 9, 0).timestamp())
        nxt = next_due("FREQ=WEEKLY;INTERVAL=1", base)
        self.assertEqual(nxt, base + 7 * DAY)

    def test_monthly_rolls_over(self):
        base = int(datetime.datetime(2026, 1, 31, 8, 0).timestamp())
        nxt = next_due("FREQ=MONTHLY", base)
        d = time.localtime(nxt)
        self.assertEqual((d.tm_mon, d.tm_mday), (2, 28))

    def test_unknown_rule_returns_none(self):
        self.assertIsNone(next_due("FREQ=HOURLY", BASE))
        self.assertIsNone(next_due("", BASE))


# ─────────────────────────────────────────── 巡检
class HygieneTest(Tmp):
    def test_gaps_flags_silent_chat(self):
        # 昨天下午说过话，今天一条都没有 → 该告警
        self.say("早上好", at=BASE - 20 * 3600)
        out = hygiene.gaps(self.store, now=BASE)
        self.assertIn("信息群", [c["name"] for c in out["warn"]])

    def test_gaps_ok_when_recent(self):
        self.say("刚说完", at=BASE - 600)
        out = hygiene.gaps(self.store, now=BASE)
        self.assertEqual(out["warn"], [])

    def test_audit_finds_orphan_file(self):
        mid = self.say("附件在这")
        c = self.store.conn()
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("INSERT INTO attachment(message_id, filename, local_path, size)"
                  " VALUES(?, '孤儿.pdf', '', 0)", (mid,))
        c.execute("UPDATE attachment SET message_id=999999 WHERE filename='孤儿.pdf'")
        c.commit()
        out = hygiene.audit(self.store)
        self.assertEqual(len(out["orphan_files"]), 1)
        self.assertGreaterEqual(out["total"], 1)


# ─────────────────────────────────────────── 报告
class ReportTest(Tmp):
    def test_xlsx_is_valid_zip(self):
        p = self.tmp / "台账.xlsx"
        res = report.write_xlsx(p, [("文件", [["名称", "大小"], ["a.pdf", "12 KB"]], [3, 20])])
        self.assertTrue(res.get("ok", True))
        with zipfile.ZipFile(p) as z:
            self.assertIn("[Content_Types].xml", z.namelist())
            sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertIn("a.pdf", sheet)

    def test_morning_html_has_size(self):
        self.say("明天下午三点开会", at=BASE)
        html = report.morning_html(self.store, now=BASE)
        self.assertIn("750", html)
        self.assertIn("1334", html)

    def test_vcard_skips_wxid(self):
        self.say("报名", sender="张三")
        out = report.vcard(self.store)
        self.assertIn("BEGIN:VCARD", out)
        self.assertIn("张三", out)
        self.assertNotIn("wxid_", out)


# ─────────────────────────────────────────── 口头承诺
class PromiseTest(Tmp):
    def test_future_action_is_promise(self):
        self.say("我明天把名单发给辅导员")
        rows = promises.scan(self.store, days=7, now=BASE)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["has_time"])

    def test_question_is_not_promise(self):
        self.say("我怎么把文件发给你啊")
        self.assertEqual(promises.scan(self.store, days=7, now=BASE), [])

    def test_soft_words_excluded(self):
        self.say("我明天再看看")
        self.assertEqual(promises.scan(self.store, days=7, now=BASE), [])

    def test_other_clause_verb_excluded(self):
        self.say("我靠,刚才不小心改了个文件夹名字")
        self.assertEqual(promises.scan(self.store, days=7, now=BASE), [])

    def test_adopt_creates_todo_linked(self):
        mid = self.say("我今晚把表整理好发群里")
        rows = promises.scan(self.store, days=7, now=BASE)
        self.assertEqual(len(rows), 1)
        res = promises.adopt(self.store, mid, rows[0]["text"])
        self.assertTrue(res["ok"])
        row = self.store.conn().execute(
            "SELECT promise, message_id FROM todo WHERE id=?", (res["id"],)).fetchone()
        self.assertEqual(int(row["promise"]), 1)
        self.assertEqual(int(row["message_id"]), mid)


# ─────────────────────────────────────────── 成员
class PeopleTest(Tmp):
    def test_candidates_find_same_name(self):
        self.say("我来", sender="胡静怡")
        self.say("我也来", sender="胡静怡2")
        rows = peoplex.candidates(self.store)
        names = {(r["a"]["name"], r["b"]["name"]) for r in rows}
        self.assertTrue(any("胡静怡" in a and "胡静怡" in b for a, b in names))


# ─────────────────────────────────────────── 回答编排
class KbExtraTest(unittest.TestCase):
    def test_blocks_table(self):
        md = "结论\n| 事项 | 负责人 |\n| --- | --- |\n| 交表 | 张三 |"
        blocks = kb.blocks_of(md)
        self.assertEqual(blocks[0]["type"], "table")
        self.assertEqual(blocks[0]["head"], ["事项", "负责人"])

    def test_blocks_list(self):
        blocks = kb.blocks_of("要做的：\n- 交表\n- 通知家长")
        self.assertEqual(blocks[0]["type"], "list")
        self.assertEqual(len(blocks[0]["items"]), 2)

    def test_blocks_never_loses_text(self):
        blocks = kb.blocks_of("就一句话")
        self.assertEqual(blocks[0]["type"], "text")
        self.assertIn("就一句话", blocks[0]["text"])

    def test_extractive_without_model(self):
        hits = [{"text": "奖学金材料请在12月10日前交到辅导员办公室。"},
                {"text": "今晚开班会。"}]
        res = kb.extractive(hits, "奖学金什么时候交", why="模型超时")
        self.assertIn("12月10日", res["text"])
        self.assertEqual(res["detail"], "模型超时")


if __name__ == "__main__":
    unittest.main()
