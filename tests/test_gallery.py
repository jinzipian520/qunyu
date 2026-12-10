"""图库：图片作为第三条信息来源。

这一层最容易出两种错，测试就盯着这两条：

1. **假装看懂了图**。本机没有 OCR 是常态（`media.ocr_engine()` 返回空），
   这时图片只能提供"谁在哪个群什么时候发的 + 前后群聊"。提示词里必须
   明说"你看不到图里的字"，否则模型会编一段"图片显示…"——用户没法
   从答案里看出它在猜。`test_prompt_says_it_cannot_see` 守这一条。
2. **扫描把同一张图收两遍**。图库会被反复扫（进页面、点重新扫描、
   上传后），`INSERT OR IGNORE` + 部分唯一索引保证幂等。
   `test_scan_is_idempotent` 守这一条。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import gallery, kb
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 9, 10, 0).timestamp())


class GalBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.inbox = self.tmp / "图片"
        self.inbox.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "军训通知群",
            sender: str = "辅导员", kind: str = "text") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender, kind=kind)])
        return int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])

    def photo(self, name: str = "缴费码.png", blob: bytes = b"\x89PNG\r\n\x1a\n") -> Path:
        p = self.inbox / name
        p.write_bytes(blob)
        return p


class ScanTest(GalBase):
    def test_image_messages_are_indexed(self):
        mid = self.say("[图片]", kind="image")
        res = gallery.scan(self.store, self.inbox, ocr_limit=0)
        self.assertEqual(res["msg"], 1)
        row = gallery.item(self.store, gallery.items(self.store)["rows"][0]["id"])
        self.assertEqual(row["source"], "msg")
        self.assertEqual(row["ref_id"], mid)
        self.assertEqual(row["chat_name"], "军训通知群")

    def test_scan_is_idempotent(self):
        """反复扫描不能把同一张图收两遍：进页面一次、点扫描一次就重复了。"""
        self.say("[图片]", kind="image")
        self.photo()
        first = gallery.scan(self.store, self.inbox, ocr_limit=0)
        second = gallery.scan(self.store, self.inbox, ocr_limit=0)
        self.assertEqual(first["msg"], 1)
        self.assertEqual(second["msg"], 0)
        self.assertEqual(first["file"], 1)
        self.assertEqual(second["file"], 0)
        self.assertEqual(gallery.stats(self.store)["n"], 2)

    def test_non_image_message_is_not_indexed(self):
        self.say("今天下午三点开会")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        self.assertEqual(gallery.stats(self.store)["n"], 0)

    def test_file_row_has_no_chat(self):
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        row = gallery.items(self.store)["rows"][0]
        self.assertEqual(row["source"], "file")
        self.assertEqual(row["chat_key"], "")
        self.assertTrue(row["has_file"])

    def test_missing_file_is_marked_not_hidden(self):
        """用户把图删了，图库里那行要留个记号，而不是给一张裂图。"""
        p = self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        p.unlink()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        row = gallery.items(self.store)["rows"][0]
        self.assertFalse(row["has_file"])
        self.assertIn("不在", row["note"])


class SearchTest(GalBase):
    def test_search_by_chat_name(self):
        self.say("[图片]", kind="image", chat="26广电2班")
        self.say("[图片]", kind="image", chat="心委群")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        d = gallery.items(self.store, q="心委")
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["rows"][0]["chat_name"], "心委群")

    def test_search_by_ocr_text(self):
        """识别出来的文字要能搜到——这是图片变成"可检索内容"的关键。"""
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        self.store.conn().execute(
            "UPDATE gallery_img SET ocr_text=?, ocr_state='done' WHERE id=?",
            ("请于周五前扫描下方二维码缴纳班费", gid))
        self.store.conn().commit()
        self.assertEqual(gallery.items(self.store, q="班费")["total"], 1)
        self.assertEqual(gallery.items(self.store, q="宿舍")["total"], 0)

    def test_filter_by_source(self):
        self.say("[图片]", kind="image")
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        self.assertEqual(gallery.items(self.store, source="msg")["total"], 1)
        self.assertEqual(gallery.items(self.store, source="file")["total"], 1)

    def test_filter_by_chat_key(self):
        self.say("[图片]", kind="image", chat="军训通知群")
        self.say("[图片]", kind="image", chat="心委群")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        d = gallery.items(self.store, chat="chat:心委群")
        self.assertEqual(d["total"], 1)

    def test_newest_first(self):
        self.say("[图片]", kind="image", at=BASE - 86400)
        self.say("[图片]", kind="image", at=BASE)
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        rows = gallery.items(self.store)["rows"]
        self.assertGreater(rows[0]["sent_at"], rows[1]["sent_at"])


class EvidenceTest(GalBase):
    def test_context_picks_up_nearby_chat(self):
        """发图的人往往紧接着补一句"周五前交"——那句话才是答案。"""
        self.say("[图片]", kind="image")
        self.say("这是缴费二维码，周五前交", at=BASE + 60)
        self.say("收到", at=BASE + 120)
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        ev = gallery.evidence(self.store, [gid])
        self.assertEqual(len(ev), 1)
        joined = " ".join(ev[0]["context"])
        self.assertIn("缴费二维码", joined)

    def test_context_ignores_far_away_chat(self):
        self.say("[图片]", kind="image")
        self.say("一周以后的事了", at=BASE + 86400 * 7)
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        ev = gallery.evidence(self.store, [gid])
        self.assertEqual(ev[0]["context"], [])

    def test_evidence_numbers_images(self):
        self.say("[图片]", kind="image", at=BASE)
        self.say("[图片]", kind="image", at=BASE + 10)
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        ids = [r["id"] for r in gallery.items(self.store)["rows"]]
        ev = gallery.evidence(self.store, ids)
        self.assertEqual([e["n"] for e in ev], [1, 2])

    def test_evidence_dedupes_and_skips_unknown(self):
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        ev = gallery.evidence(self.store, [gid, gid, 99999])
        self.assertEqual(len(ev), 1)

    def test_prompt_says_it_cannot_see(self):
        """没有 OCR 时必须明说"看不到图里的字"，否则模型会描述图片内容。"""
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        ev = gallery.evidence(self.store, [gid])
        lines = gallery.prompt_lines(ev)
        self.assertIn("看不到", lines[0])
        self.assertIn("不要描述", lines[0])

    def test_prompt_includes_ocr_when_present(self):
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        self.store.conn().execute(
            "UPDATE gallery_img SET ocr_text='缴费截止 12月12日' WHERE id=?", (gid,))
        self.store.conn().commit()
        lines = gallery.prompt_lines(gallery.evidence(self.store, [gid]))
        self.assertIn("缴费截止", lines[0])
        self.assertNotIn("看不到", lines[0])


class PromptTest(GalBase):
    def test_image_goes_into_prompt(self):
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        ev = gallery.evidence(self.store, [gid])
        msgs = kb.prompt_of("这张图是什么", [], None, None, None, [], ev)
        body = msgs[1]["content"]
        self.assertIn("用户附的图片", body)
        self.assertIn("[图1]", body)

    def test_ask_returns_imgs_even_without_hits(self):
        """只附了图、一个关键词都没命中时，也得把图带下去。"""
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        res = kb.ask(self.store, None, "这张图是哪个群发的", images=[gid])
        self.assertEqual(len(res.get("imgs") or []), 1)
        self.assertEqual(res["imgs"][0]["id"], gid)

    def test_ask_without_images_has_empty_imgs(self):
        res = kb.ask(self.store, None, "军训什么时候开始")
        self.assertEqual(res.get("imgs"), [])


class AddFileTest(GalBase):
    def test_add_copies_and_indexes(self):
        src = self.tmp / "screenshot.png"
        src.write_bytes(b"\x89PNG\r\n\x1a\n")
        res = gallery.add_file(self.store, src, self.inbox)
        self.assertTrue(res["ok"])
        self.assertTrue((self.inbox / "screenshot.png").exists())
        self.assertEqual(gallery.stats(self.store)["with_file"], 1)

    def test_add_same_name_does_not_overwrite(self):
        src = self.tmp / "a.png"
        src.write_bytes(b"1")
        gallery.add_file(self.store, src, self.inbox)
        src.write_bytes(b"2")
        res = gallery.add_file(self.store, src, self.inbox)
        self.assertTrue(res["ok"])
        self.assertTrue((self.inbox / "a-1.png").exists())
        self.assertEqual((self.inbox / "a.png").read_bytes(), b"1")

    def test_add_rejects_non_image(self):
        src = self.tmp / "a.txt"
        src.write_text("x")
        res = gallery.add_file(self.store, src, self.inbox)
        self.assertFalse(res["ok"])

    def test_add_missing_file(self):
        res = gallery.add_file(self.store, self.tmp / "nope.png", self.inbox)
        self.assertFalse(res["ok"])


class DegradeTest(GalBase):
    def test_no_ocr_marks_state_off(self):
        """本机没 OCR 时记成 off，而不是每轮重试几千次。

        必须把引擎打成空来测，不能靠"这台机器有没有装 OCR"来决定跑不跑：
        有 OCR 的机器上这条会永远跳过，等于没测。
        """
        from unittest import mock
        self.photo()
        with mock.patch("qunyu.vision.engine", return_value=""):
            gallery.scan(self.store, self.inbox, ocr_limit=10)
        row = gallery.items(self.store)["rows"][0]
        self.assertEqual(row["ocr_state"], "off")

    def test_broken_table_does_not_raise(self):
        """图库表坏了不该把问答拖下水：检索那一路照常返回。"""
        self.store.conn().execute("DROP TABLE gallery_img")
        self.store.conn().commit()
        res = kb.ask(self.store, None, "军训什么时候开始", images=[1])
        self.assertEqual(res.get("imgs"), [])


class MigrateTest(GalBase):
    """老库升级：`fmt/w/h/wx_kind` 是后加的列。

    用户装的是新版 exe、库里却是上一版的表结构，这是最常见的现场。
    漏了 `ensure()` 的入口会直接抛 `no such column: wx_kind`，
    而且只有"没先打开过图库页、直接点了识别文字"的人才会撞上——
    复现路径极窄，所以这里把老表结构原样造出来测。
    """

    def _old_table(self):
        c = self.store.conn()
        c.executescript(
            "DROP TABLE IF EXISTS gallery_img;"
            "CREATE TABLE gallery_img ("
            " id INTEGER PRIMARY KEY, source TEXT NOT NULL DEFAULT 'msg',"
            " ref_id INTEGER NOT NULL DEFAULT 0, chat_id INTEGER,"
            " chat_key TEXT NOT NULL DEFAULT '', chat_name TEXT NOT NULL DEFAULT '',"
            " sender TEXT NOT NULL DEFAULT '', sent_at INTEGER NOT NULL DEFAULT 0,"
            " path TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '',"
            " bytes INTEGER NOT NULL DEFAULT 0, md5 TEXT NOT NULL DEFAULT '',"
            " ocr_text TEXT NOT NULL DEFAULT '', ocr_state TEXT NOT NULL DEFAULT '',"
            " note TEXT NOT NULL DEFAULT '', at TEXT NOT NULL DEFAULT '');"
            "CREATE UNIQUE INDEX uq_gal_ref ON gallery_img(source, ref_id)"
            " WHERE source <> 'file';")
        c.commit()

    def test_ocr_on_old_table_adds_columns(self):
        from unittest import mock
        self._old_table()
        self.photo()
        with mock.patch("qunyu.vision.engine", return_value=""):
            n = gallery.ocr(self.store, limit=5)          # 不该抛 no such column
        self.assertEqual(n, 0)
        cols = {r[1] for r in self.store.conn().execute(
            "PRAGMA table_info(gallery_img)")}
        self.assertTrue({"fmt", "w", "h", "wx_kind"} <= cols, cols)

    def test_old_ref_index_is_rebuilt(self):
        """老的 uq_gal_ref 会把所有微信行判成重复，必须重建成排除 'wx'。"""
        self._old_table()
        gallery.ensure(self.store)
        sql = self.store.conn().execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_gal_ref'"
        ).fetchone()[0]
        self.assertIn("'wx'", sql)


class RefStripTest(unittest.TestCase):
    """「这张图」是指针，不是内容。

    不剥的话，问"这张图是哪个群发的"会把群里所有说过"这张图"的消息捞上来，
    真正的"缴费码""截止"反而被稀释。
    """

    def test_strip_image_reference(self):
        from qunyu import qa
        self.assertEqual(qa.strip_image_refs("这张图是哪个群发的"), "是哪个群发的")
        self.assertIn("缴费码", qa.strip_image_refs("这个截图里的缴费码什么时候截止"))

    def test_plain_words_untouched(self):
        from qunyu import qa
        self.assertEqual(qa.strip_image_refs("图书馆几点关门"), "图书馆几点关门")
        self.assertEqual(qa.strip_image_refs("图片展览在哪"), "图片展览在哪")

    def test_scaffold_detection(self):
        from qunyu import qa
        self.assertTrue(qa.is_scaffold("是哪个群发的"))
        self.assertTrue(qa.is_scaffold(""))
        self.assertFalse(qa.is_scaffold("缴费码什么时候截止"))
        self.assertFalse(qa.is_scaffold("军训什么时候开始"))


class ImageOnlyAskTest(GalBase):
    def test_pure_deictic_question_skips_search(self):
        """问"这张图是哪个群发的"时不该去搜"这张图"三个字。"""
        self.say("[图片]", kind="image")
        self.say("这张图你从哪弄的")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = [r["id"] for r in gallery.items(self.store)["rows"]
               if r["source"] == "msg"][0]
        res = kb.ask(self.store, None, "这张图是哪个群发的", images=[gid])
        self.assertEqual(res["hits"], [])
        self.assertEqual(len(res["imgs"]), 1)

    def test_question_with_content_still_searches(self):
        self.say("缴费码周五前交")
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store, source="file")["rows"][0]["id"]
        res = kb.ask(self.store, None, "这个截图里的缴费码什么时候截止",
                     images=[gid])
        self.assertTrue(res["hits"])

    def test_no_image_keeps_old_behaviour(self):
        """不带图时一个字都不能变：这是新功能，不该动老路径。"""
        self.say("这张图你从哪弄的")
        res = kb.ask(self.store, None, "这张图是哪个群发的")
        self.assertEqual(len(res["hits"]), 1)


class DirectAnswerTest(GalBase):
    """「这张图是哪来的」有确定答案，就该确定地回答，不送模型。

    模型看不到像素，手里只有群名、发送人、时间。让它"归纳"这几行，
    它要么复述（不如直接拼），要么答"没有找到相关记录"——而那明明就是答案。
    """

    def test_group_image_says_who_and_where(self):
        self.say("[图片]", kind="image", chat="军训通知群", sender="辅导员")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        res = kb.ask(self.store, None, "这张图是哪个群发的", images=[gid])
        line = res["answer"]
        self.assertIn("辅导员", line)
        self.assertIn("军训通知群", line)
        self.assertTrue((res.get("ai") or {}).get("direct"))

    def test_local_image_says_inbox(self):
        self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store, source="file")["rows"][0]["id"]
        line = kb.ask(self.store, None, "这张图是哪来的", images=[gid])["answer"]
        self.assertIn("本机", line)
        self.assertNotIn("发到《", line)

    def test_no_invented_filename(self):
        """群消息里的图没有文件名，别编一个"图片5640"出来。"""
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        line = kb.ask(self.store, None, "这张图是哪个群发的", images=[gid])["answer"]
        self.assertNotIn("图片%d" % gid, line)

    def test_multi_image_marks_numbers(self):
        self.say("[图片]", kind="image", at=BASE)
        self.say("[图片]", kind="image", at=BASE + 10)
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        ids = [r["id"] for r in gallery.items(self.store)["rows"]]
        line = kb.ask(self.store, None, "这两张图是哪来的", images=ids)["answer"]
        self.assertIn("图1", line)
        self.assertIn("图2", line)


class RemoveTest(GalBase):
    def test_remove_local_image_and_file(self):
        p = self.photo()
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store, source="file")["rows"][0]["id"]
        res = gallery.remove(self.store, [gid])
        self.assertEqual(res["removed"], 1)
        self.assertFalse(p.exists())
        self.assertEqual(gallery.stats(self.store)["n"], 0)

    def test_message_image_is_kept(self):
        """群消息里的图删了也会被下一轮扫描找回来，所以不删，如实说。"""
        self.say("[图片]", kind="image")
        gallery.scan(self.store, self.inbox, ocr_limit=0)
        gid = gallery.items(self.store)["rows"][0]["id"]
        res = gallery.remove(self.store, [gid])
        self.assertEqual(res["kept"], 1)
        self.assertEqual(gallery.stats(self.store)["n"], 1)
