"""问答的图片证据 + "内容时间"。

这一组守的是用户实际撞上的那个错：群里 12-08 发了一张截图写着「12月9日补课」，
12-09 那天没人说话，问「昨天有没有补课」，程序答"没有"。

错在两处，各有用例：

1. **图片根本没进检索**。消息正文只有 `[图片]`，字在图里，搜"补课"搜不到。
   `test_pic_joins_search` / `test_pic_goes_into_prompt` 守这一条。
2. **"那天没人说话"被当成"那天没这件事"**。时间范围只按消息**发送时间**
   过滤，而通知往往是提前发的。`test_pic_content_time_counts` /
   `test_msg_content_time_counts` / `test_event_in_window_counts` 守这一条。
"""

from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qunyu import gallery, kb
from qunyu.store import RawMessage, Store

D9 = int(datetime.datetime(2026, 12, 9, 9, 0).timestamp())     # 问的"昨天"
D10 = int(datetime.datetime(2026, 12, 10, 10, 0).timestamp())  # "现在"
D8 = int(datetime.datetime(2026, 12, 8, 20, 0).timestamp())    # 截图发出来的时间
D7 = int(datetime.datetime(2026, 12, 7, 10, 0).timestamp())


class PicBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.inbox = self.tmp / "图片"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.c = self.store.conn()
        self._mid = 0
        self._ref = 0

    def tearDown(self):
        self.store.close()

    def chat(self, name: str = "26广电2班") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{name}", chat_name=name, text="（占位）",
            sent_at=D7, sender_key="user:x", sender_name="某人")])
        self._mid = int(self.c.execute(
            "SELECT max(id) i FROM message").fetchone()["i"])
        return int(self.c.execute("SELECT id FROM chat WHERE name=?",
                                  (name,)).fetchone()["id"])

    def say(self, text: str, at: int = D8, chat: str = "26广电2班",
            sender: str = "辅导员", kind: str = "text") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender, kind=kind)])
        return int(self.c.execute("SELECT MAX(id) i FROM message").fetchone()["i"])

    def pic(self, text: str, at: int = D8, chat: str = "26广电2班",
            sender: str = "辅导员", state: str = "done") -> int:
        """造一张"已经识别过"的图。真实流程里这行由 gallery.scan 写入。"""
        cid = self.chat(chat)
        self._ref += 1
        cur = self.c.execute(
            "INSERT INTO gallery_img(source, ref_id, chat_id, chat_key, chat_name,"
            " sender, sent_at, path, filename, bytes, md5, ocr_text, ocr_state,"
            " note, at, fmt, w, h, wx_kind)"
            " VALUES('msg', ?, ?, ?, ?, ?, ?, ?, '', 0, ?, ?, ?, '', '', 'png',"
            " 1080, 1920, 'high')",
            (self._ref, cid, f"chat:{chat}", chat, sender, at,
             # 路径必须有值：原图不在本机的行识别不了，ocr_near 会跳过它
             f"E:/fake/{at}-{self._ref}.png", f"m{at}{text[:4]}", text, state))
        self.c.commit()
        return int(cur.lastrowid)

    def event(self, title: str, start: int, place: str = "") -> int:
        cid = self.chat()
        cur = self.c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,?,'class',?,?,NULL,0,?,'',NULL,?,'2026-12-08 10:00:00',0)",
            (cid, self._mid, title, start, place, f"e{title}"))
        self.c.commit()
        return int(cur.lastrowid)


class PicSearchTest(PicBase):
    def test_pic_joins_search(self):
        """消息只有 `[图片]`，字在图里——搜"补课"必须能找到这张图。"""
        self.say("[图片]", kind="image")
        self.pic("补课通知 12月9日上午8:00 唯实楼203")
        res = kb.search(self.store, "补课", now=D10, with_ocr=False)
        self.assertTrue(res["pics"], "图片里的文字没有被检索到")
        self.assertIn("补课", res["pics"][0]["text"])
        self.assertIn("图片", res["answer"])

    def test_pic_answer_marked_as_ocr(self):
        """答案里必须写明这是识别出来的文字，不能混成"谁说过的话"。"""
        self.pic("补课通知 12月9日上午8:00")
        res = kb.search(self.store, "补课", now=D10, with_ocr=False)
        self.assertIn("识别", res["answer"])

    def test_pic_goes_into_prompt(self):
        self.pic("补课通知 12月9日上午8:00 唯实楼203")
        res = kb.search(self.store, "补课", now=D10, with_ocr=False)
        msgs = kb.prompt_of("补课", res["hits"], None, None, None,
                            res.get("docs"), res.get("imgs"), res.get("facts"),
                            res["pics"])
        body = msgs[1]["content"]
        self.assertIn("[P1]", body)
        self.assertIn("唯实楼203", body)
        self.assertIn("OCR", body)              # 必须说清是识别结果

    def test_empty_ocr_rows_are_skipped(self):
        """没识别过的图不能被当成"没有提到"——它只是还没看。"""
        self.pic("", state="")                  # 待识别
        res = kb.search(self.store, "补课", now=D10, with_ocr=False)
        self.assertEqual(res["pics"], [])


class ContentTimeTest(PicBase):
    def test_pic_content_time_counts(self):
        """核心用例：12-08 的截图写着「12月9日补课」，问"昨天"要算有。"""
        self.pic("关于补课的通知：12月9日上午8:00 唯实楼203", at=D8)
        res = kb.search(self.store, "昨天有没有补课", now=D10, with_ocr=False)
        ts = res["time_scope"]
        self.assertEqual(ts["in_window"], 0)     # 12-09 确实没人说话
        self.assertEqual(ts["pic_in"], 1)        # 但图指向这一天
        self.assertFalse(ts["empty"], "截图明明写着 12-09，不该判成没有")
        self.assertIn("图片", ts["note"])

    def test_relative_word_counts_by_its_own_date(self):
        """「明天补课」发在 12-08，指的就是 12-09——基准是它自己的发送日期。"""
        self.pic("明天上午补课，唯实楼203", at=D8)
        res = kb.search(self.store, "昨天有补课吗", now=D10, with_ocr=False)
        self.assertEqual(res["time_scope"]["pic_in"], 1)

    def test_msg_content_time_counts(self):
        self.say("明天上午补课，唯实楼203", at=D8)
        res = kb.search(self.store, "昨天有没有补课", now=D10, with_ocr=False)
        ts = res["time_scope"]
        self.assertEqual(ts["in_window"], 0)
        self.assertGreaterEqual(ts["msg_content"], 1)
        self.assertFalse(ts["empty"])
        self.assertNotIn("没有找到", res["answer"])

    def test_event_in_window_counts(self):
        """日程的 start_at 就落在昨天——这是最硬的"那天有这件事"。"""
        self.event("补课", D9 + 3600, place="唯实楼203")
        res = kb.search(self.store, "昨天有没有补课", now=D10, with_ocr=False)
        ts = res["time_scope"]
        self.assertEqual(ts["fact_in"], 1)
        self.assertFalse(ts["empty"])
        self.assertIn("日程", ts["note"])

    def test_nothing_at_all_still_says_no(self):
        """真的什么都没有时，还得老实说"没有"——不能为了不误报就永远说有。"""
        self.say("明天上午补课", at=D8)
        res = kb.search(self.store, "昨天有没有军训", now=D10, with_ocr=False)
        self.assertTrue(res["time_scope"]["empty"])
        self.assertIn("没有", res["answer"])

    def test_other_day_does_not_count(self):
        """12-07 发的「12月7日补课」跟"昨天"无关，不能算进来。"""
        self.pic("补课通知：12月7日下午2:00", at=D7)
        res = kb.search(self.store, "昨天有没有补课", now=D10, with_ocr=False)
        self.assertEqual(res["time_scope"]["pic_in"], 0)


class OcrNearTest(PicBase):
    """没识别的图要能"现场看一眼"——否则图片进检索只是句空话。"""

    def test_scans_only_window_neighbours(self):
        near = self.pic("", at=D8, state="")          # 窗口前 2 天内
        far = self.pic("", at=D7 - 86400 * 10, state="")   # 太远
        with mock.patch("qunyu.vision.engine", return_value="winps"), \
                mock.patch("qunyu.vision.ocr_paths") as run, \
                mock.patch("qunyu.gallery.load_image") as load:
            load.return_value = {"ok": True, "data": b"\x89PNG", "mime": "image/png"}
            run.return_value = {str(Path(str(near))): {"ok": True, "text": "补课"}}
            got = gallery.ocr_near(self.store, D9, D10, limit=5)
        self.assertGreaterEqual(got["tried"], 1)
        picked = {r["id"] for r in self.store.conn().execute(
            "SELECT id FROM gallery_img WHERE ocr_state<>''")}
        self.assertIn(near, picked)
        self.assertNotIn(far, picked)

    def test_no_engine_is_not_an_error(self):
        self.pic("", at=D8, state="")
        with mock.patch("qunyu.vision.engine", return_value=""):
            got = gallery.ocr_near(self.store, D9, D10)
        self.assertFalse(got["ok"])
        self.assertIn("OCR", got["err"])

    def test_search_triggers_ocr_when_nothing_found(self):
        """一张图都没搜到、问的又是某段时间 → 现场识别后再搜一次。"""
        self.pic("", at=D8, state="")
        calls = {"n": 0}

        def fake_near(store, since, until, limit=8, **kw):
            calls["n"] += 1
            store.conn().execute(
                "UPDATE gallery_img SET ocr_text='12月9日补课 唯实楼203',"
                " ocr_state='done'")
            store.conn().commit()
            return {"ok": True, "done": 1, "tried": 1, "err": ""}

        with mock.patch("qunyu.gallery.ocr_near", side_effect=fake_near):
            res = kb.search(self.store, "昨天有没有补课", now=D10)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(res["pics"], "现场识别之后应该能搜到")
        self.assertTrue(res["ocr_note"])


if __name__ == "__main__":
    unittest.main()
