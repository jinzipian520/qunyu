"""资料库归类的单元测试。

归类只看扩展名，所以边界全在"名字长什么样"上：大写、没扩展名、
名字里带点、微信偶尔会把文件名截断。这些都要钉住。
"""

from __future__ import annotations

import ctypes
import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.files import CATS, CAT_LABEL, FileLibrary, category_of
from qunyu.store import RawMessage, Store

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class TestCategoryOf(unittest.TestCase):
    def test_common_types(self):
        cases = {
            "期末试卷.pdf": "pdf",
            "通知.docx": "doc",
            "名单.xlsx": "sheet",
            "答辩.pptx": "slide",
            "合照.JPG": "image",
            "宣传片.mp4": "video",
            "录音.m4a": "audio",
            "资料包.rar": "archive",
            "安装程序.exe": "app",
            "脚本.py": "code",
            "说明.txt": "doc",
            "sheet.csv": "sheet",
        }
        for name, want in cases.items():
            self.assertEqual(category_of(name), want, name)

    def test_uppercase_and_spaces(self):
        self.assertEqual(category_of("  报告  .PDF  "), "pdf")
        self.assertEqual(category_of("A.DocX"), "doc")

    def test_no_extension_is_other(self):
        for name in ("README", "", None, "文件夹", "结尾有点.", ".gitignore"):
            self.assertEqual(category_of(name), "other", name)

    def test_dot_inside_name_only(self):
        # 名字里有多个点时只看最后一段
        self.assertEqual(category_of("2026.12.08 会议纪要.docx"), "doc")
        self.assertEqual(category_of("v1.2.tar.gz"), "archive")

    def test_unknown_extension_is_other(self):
        self.assertEqual(category_of("怪东西.xyzq"), "other")

    def test_every_category_has_label(self):
        for key, label, _ in CATS:
            self.assertEqual(CAT_LABEL[key], label)
            self.assertTrue(label)


class TestCategoryListing(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.acct = self.tmp / "acct"
        (self.acct / "db_storage").mkdir(parents=True)
        self.lib = FileLibrary(self.store, self.tmp / "资料库", account_root=self.acct)

    def _add(self, name, ts=BASE_TS):
        src = self.acct / "msg" / "file" / "2026-12" / name
        src.parent.mkdir(parents=True, exist_ok=True)
        # 内容按文件名区分：几个不同的文件不可能是同一份字节，
        # 写成一模一样会被去重逻辑正确地判为重复，那就测不到列表了。
        src.write_bytes(("内容:" + name).encode())
        self.store.insert_messages([RawMessage(
            chat_key="chat:群A", chat_name="群A", text=f"[文件] {name}",
            sent_at=ts, sender_key="user:甲", sender_name="甲", source="test")])

    def _fill(self):
        for i, name in enumerate(["a.pdf", "b.docx", "c.xlsx", "d.pdf", "e.mp4", "f.zip"]):
            self._add(name, BASE_TS + i)
        self.lib.run(limit=50)

    def test_listing_carries_category(self):
        self._fill()
        rows = self.lib.listing(limit=50)
        self.assertEqual(len(rows), 6)
        got = {r["filename"]: r["cat"] for r in rows}
        self.assertEqual(got["a.pdf"], "pdf")
        self.assertEqual(got["c.xlsx"], "sheet")
        self.assertEqual(got["e.mp4"], "video")

    def test_filter_by_category(self):
        self._fill()
        pdfs = self.lib.listing(limit=50, cat="pdf")
        self.assertEqual([r["filename"] for r in pdfs], ["d.pdf", "a.pdf"])  # 时间倒序
        self.assertEqual(len(self.lib.listing(limit=50, cat="sheet")), 1)
        self.assertEqual(self.lib.listing(limit=50, cat="image"), [])

    def test_filter_by_content_topic(self):
        """内容分类来自 file_topic 表，和扩展名分类互不干扰。"""
        self._fill()
        c = self.store.conn()
        c.execute("INSERT INTO file_topic(att_id, topic, score, hits, at)"
                  " VALUES((SELECT id FROM attachment WHERE filename='a.pdf'),"
                  "        'list', 3, '名单', '2026-12-08T00:00:00')")
        c.commit()
        rows = self.lib.listing(limit=50, topic="list")
        self.assertEqual([r["filename"] for r in rows], ["a.pdf"])
        self.assertEqual(rows[0]["topic"], "list")
        # 没分类的按"其他"算，不然筛选时它们会凭空消失
        self.assertEqual(len(self.lib.listing(limit=50, topic="other")), 5)
        # 两个维度可以叠加
        self.assertEqual(len(self.lib.listing(limit=50, cat="pdf", topic="list")), 1)
        self.assertEqual(len(self.lib.listing(limit=50, cat="sheet", topic="list")), 0)

    def test_filter_respects_limit(self):
        self._fill()
        self.assertEqual(len(self.lib.listing(limit=1, cat="pdf")), 1)

    def test_filter_combines_with_chat(self):
        self._fill()
        self.assertEqual(len(self.lib.listing(limit=50, chat="chat:群A", cat="pdf")), 2)
        self.assertEqual(len(self.lib.listing(limit=50, chat="chat:别的群", cat="pdf")), 0)

    def test_summary_counts_every_category(self):
        self._fill()
        s = self.lib.summary()
        self.assertEqual(s["files"], 6)
        self.assertEqual(s["live"], 6)
        self.assertEqual(s["missing"], 0)
        self.assertEqual(s["kinds"]["pdf"], 2)
        self.assertEqual(s["kinds"]["doc"], 1)
        self.assertEqual(sum(s["kinds"].values()), 6)

    def test_expired_rows_still_counted_as_records(self):
        """源文件被微信清理后，记录还在列表里，分类计数也要对得上。"""
        self._add("gone.pdf")
        self.lib.run(limit=50)
        self.store.conn().execute("UPDATE attachment SET is_expired=1, local_path=''")
        s = self.lib.summary()
        self.assertEqual(s["files"], 1)
        self.assertEqual(s["live"], 0)
        self.assertEqual(s["missing"], 1)
        self.assertEqual(s["kinds"]["pdf"], 1)
        self.assertEqual(len(self.lib.listing(limit=10, cat="pdf")), 1)


class TestTrayShape(unittest.TestCase):
    """托盘结构体一旦写错，Windows 会直接读越界或干脆不认图标。

    这里只校验布局与导入，不真的去加图标（那会在用户托盘里闪一下）。
    """

    def test_struct_size_matches_windows(self):
        from qunyu.tray import NOTIFYICONDATA
        size = ctypes.sizeof(NOTIFYICONDATA)
        # 64 位 Windows 上这个结构体是 976 字节，32 位是 956
        self.assertIn(size, (956, 976), size)

    def test_tray_is_noop_off_windows(self):
        from qunyu.tray import Tray
        tray = Tray(tooltip="群语", on_open=lambda: None)
        self.assertFalse(tray.alive)


if __name__ == "__main__":
    unittest.main()
