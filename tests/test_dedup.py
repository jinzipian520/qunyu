"""附件去重的单元测试。

这个功能会动用户的文件，所以测试的重点不是"能不能合并"，而是
**"判断错了会不会丢东西"**。三条底线必须钉住：

1. 只搬不删——重复文件进回收目录，不是 unlink。
2. 不碰资料库以外的文件——指向微信缓存的记录只改指向，不动磁盘。
3. 内容不同就不合并——同名不同 md5 只提示，绝不并成一条。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import dedup
from qunyu.files import FileLibrary, md5_of
from qunyu.store import RawMessage, Store

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class DedupBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.root = self.tmp / "资料库"
        self.lib = FileLibrary(self.store, self.root)
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.store.close()

    def _attach(self, filename: str, content: bytes, ts: int = BASE_TS,
                chat: str = "群A", path: Path | None = None) -> int:
        """塞一条消息 + 一条附件记录，返回 attachment.id。"""
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=f"[文件] {filename}",
            sent_at=ts, sender_key="user:甲", sender_name="甲", source="test")])
        mid = self.store.conn().execute("SELECT MAX(id) FROM message").fetchone()[0]
        if path is None:
            path = self.root / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        c = self.store.conn()
        c.execute(
            "INSERT INTO attachment(message_id, type, filename, size, md5, local_path, is_expired)"
            " VALUES(?,?,?,?,?,?,0)",
            (mid, "file", filename, len(content), md5_of(path) if path.is_file() else "", str(path)))
        c.commit()
        return c.execute("SELECT MAX(id) FROM attachment").fetchone()[0]


class TestNormName(DedupBase):
    def test_strips_noise(self):
        same = ["报名表.xlsx", "报名表(1).xlsx", "报名表（2）.xlsx", "报名表 副本.xlsx",
                "报名表-最终版.xlsx", "报名表_v2.xlsx", "报名表 final.xlsx",
                "2026-12-09 报名表.xlsx"]
        keys = {dedup.norm_name(n) for n in same}
        self.assertEqual(len(keys), 1, keys)

    def test_keeps_different_names_apart(self):
        # 语义不同不能被归一掉：报名表和申请表是两份东西
        self.assertNotEqual(dedup.norm_name("报名表.xlsx"), dedup.norm_name("申请表.xlsx"))

    def test_keeps_extension(self):
        self.assertNotEqual(dedup.norm_name("名单.xlsx"), dedup.norm_name("名单.docx"))

    def test_empty(self):
        self.assertEqual(dedup.norm_name(""), "")
        self.assertEqual(dedup.norm_name(None), "")


class TestBackfill(DedupBase):
    def test_fills_missing_md5(self):
        aid = self._attach("a.pdf", b"hello")
        c = self.store.conn()
        c.execute("UPDATE attachment SET md5 = '' WHERE id = ?", (aid,))
        c.commit()

        out = dedup.backfill_md5(self.store)
        self.assertEqual(out["filled"], 1)
        got = c.execute("SELECT md5 FROM attachment WHERE id = ?", (aid,)).fetchone()[0]
        self.assertEqual(got, md5_of(self.root / "a.pdf"))

    def test_missing_file_counted_not_raised(self):
        aid = self._attach("gone.pdf", b"x")
        c = self.store.conn()
        c.execute("UPDATE attachment SET md5 = '', local_path = ? WHERE id = ?",
                  (str(self.root / "nope.pdf"), aid))
        c.commit()
        out = dedup.backfill_md5(self.store)
        self.assertEqual(out["filled"], 0)
        self.assertEqual(out["missing"], 1)

    def test_keeps_existing_md5(self):
        aid = self._attach("a.pdf", b"hello")
        dedup.backfill_md5(self.store)
        out = dedup.backfill_md5(self.store)
        self.assertEqual(out["total"], 0)      # 没有要补的了
        self.assertEqual(
            self.store.conn().execute(
                "SELECT md5 FROM attachment WHERE id=?", (aid,)).fetchone()[0],
            md5_of(self.root / "a.pdf"))


class TestGroups(DedupBase):
    def test_same_content_groups(self):
        a = self._attach("报名表.xlsx", b"same", ts=BASE_TS)
        b = self._attach("报名表(1).xlsx", b"same", ts=BASE_TS + 60, chat="群B")
        c = self._attach("别的.pdf", b"other", ts=BASE_TS + 120)

        gs = dedup.groups(self.store, self.root)
        self.assertEqual(len(gs), 1)
        g = gs[0]
        self.assertEqual(g["count"], 2)
        self.assertEqual({r["id"] for r in g["rows"]}, {a, b})
        self.assertNotIn(c, {r["id"] for r in g["rows"]})

    def test_different_content_not_grouped(self):
        self._attach("报名表.xlsx", b"v1")
        self._attach("报名表-最终.xlsx", b"v2")
        self.assertEqual(dedup.groups(self.store, self.root), [])

    def test_no_md5_ignored(self):
        aid = self._attach("a.pdf", b"x")
        c = self.store.conn()
        c.execute("UPDATE attachment SET md5='' WHERE id=?", (aid,))
        c.commit()
        self.assertEqual(dedup.groups(self.store, self.root), [])

    def test_keeper_prefers_library_path(self):
        inside = self.root / "报名表.xlsx"
        inside.write_bytes(b"same")
        outside = self.tmp / "cache" / "报名表.xlsx"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(b"same")
        a = self._attach("报名表.xlsx", b"same", ts=BASE_TS, path=outside)   # 更早，但在库外
        b = self._attach("报名表.xlsx", b"same", ts=BASE_TS + 60, path=inside)
        g = dedup.groups(self.store, self.root)[0]
        self.assertEqual(g["keeper_id"], b, "应该保留库内的那份")

    def test_waste_only_counts_real_files(self):
        # 两条记录指向同一个物理文件：不占额外磁盘
        p = self.root / "a.pdf"
        p.write_bytes(b"12345")
        self._attach("a.pdf", b"12345", ts=BASE_TS, path=p)
        self._attach("a.pdf", b"12345", ts=BASE_TS + 10, path=p)
        g = dedup.groups(self.store, self.root)[0]
        self.assertEqual(g["count"], 2)
        self.assertEqual(g["paths"], 1)
        self.assertEqual(g["waste"], 0)

    def test_stats(self):
        self._attach("a.pdf", b"same", ts=BASE_TS)
        self._attach("a2.pdf", b"same", ts=BASE_TS + 1)
        self._attach("a3.pdf", b"same", ts=BASE_TS + 2)
        s = dedup.stats(self.store, self.root)
        self.assertEqual(s["groups"], 1)
        self.assertEqual(s["dup_rows"], 2)
        self.assertGreater(s["waste"], 0)


class TestVersionHints(DedupBase):
    def test_same_name_diff_content_flagged(self):
        self._attach("报名表.xlsx", b"v1", ts=BASE_TS)
        self._attach("报名表-最终.xlsx", b"v2", ts=BASE_TS + 100)
        hints = dedup.version_hints(self.store)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["count"], 2)

    def test_same_content_not_a_version(self):
        self._attach("报名表.xlsx", b"same", ts=BASE_TS)
        self._attach("报名表(1).xlsx", b"same", ts=BASE_TS + 10)
        self.assertEqual(dedup.version_hints(self.store), [])

    def test_never_merges(self):
        """提示归提示，数据库里两条记录必须都还在。"""
        a = self._attach("报名表.xlsx", b"v1")
        b = self._attach("报名表-最终.xlsx", b"v2")
        dedup.version_hints(self.store)
        ids = {r[0] for r in self.store.conn().execute("SELECT id FROM attachment")}
        self.assertEqual(ids, {a, b})


class TestClean(DedupBase):
    def test_moves_duplicates_to_trash_not_delete(self):
        keep = self._attach("报名表.xlsx", b"same", ts=BASE_TS)
        dup = self._attach("报名表(1).xlsx", b"same", ts=BASE_TS + 60)

        out = dedup.clean(self.store, self.root)
        self.assertEqual(out["moved"], 1)
        self.assertGreater(out["bytes"], 0)

        trash = self.tmp / dedup.TRASH_NAME
        self.assertTrue(trash.exists())
        self.assertEqual(len(list(trash.iterdir())), 1, "重复文件应进回收目录")

        # 两条记录都还在，且都指向保留下来的那份
        rows = {r["id"]: r for r in self.store.conn().execute(
            "SELECT id, local_path FROM attachment")}
        self.assertEqual(set(rows), {keep, dup})
        self.assertEqual(rows[keep]["local_path"], rows[dup]["local_path"])
        self.assertTrue(Path(rows[keep]["local_path"]).is_file())

    def test_never_touches_files_outside_library(self):
        outside = self.tmp / "wechat_cache" / "报名表.xlsx"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(b"same")
        inside = self.root / "报名表.xlsx"
        inside.write_bytes(b"same")

        a = self._attach("报名表.xlsx", b"same", ts=BASE_TS, path=outside)
        b = self._attach("报名表.xlsx", b"same", ts=BASE_TS + 60, path=inside)

        out = dedup.clean(self.store, self.root)
        self.assertTrue(outside.is_file(), "库外文件绝不能被搬走")
        self.assertTrue(inside.is_file())
        self.assertEqual(out["moved"], 0)
        self.assertGreaterEqual(out["repointed"], 1)

        rows = {r["id"]: r["local_path"] for r in self.store.conn().execute(
            "SELECT id, local_path FROM attachment")}
        self.assertEqual(rows[a], rows[b])

    def test_same_path_only_repoints(self):
        p = self.root / "a.pdf"
        p.write_bytes(b"12345")
        a = self._attach("a.pdf", b"12345", ts=BASE_TS, path=p)
        b = self._attach("a.pdf", b"12345", ts=BASE_TS + 10, path=p)

        out = dedup.clean(self.store, self.root)
        self.assertEqual(out["moved"], 0)
        self.assertTrue(p.is_file(), "不能把自己搬走")
        rows = {r["id"]: r["local_path"] for r in self.store.conn().execute(
            "SELECT id, local_path FROM attachment")}
        self.assertEqual(rows[a], rows[b])

    def test_keep_newest(self):
        old = self._attach("a.pdf", b"same", ts=BASE_TS)
        new = self._attach("b.pdf", b"same", ts=BASE_TS + 500)
        dedup.clean(self.store, self.root, keep="newest")
        rows = {r["id"]: r["local_path"] for r in self.store.conn().execute(
            "SELECT id, local_path FROM attachment")}
        self.assertEqual(rows[old], rows[new])
        self.assertEqual(Path(rows[new]).name, "b.pdf")

    def test_three_paths_same_name_no_collision(self):
        """一组里三个实体路径、同一个文件名——第三个不能撞上第二个的名字。

        这是真机上撞到的 bug：备用名"文件名+md5 前缀"在同一组内是相同的，
        所以只有前两个能搬，第三个直接 PermissionError。
        """
        made = []
        for i in range(3):
            p = self.root / f"d{i}" / "课表.zip"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"same")
            made.append(self._attach("课表.zip", b"same", ts=BASE_TS + i, path=p))

        out = dedup.clean(self.store, self.root)
        self.assertEqual(out["moved"], 2, out.get("problems"))
        self.assertEqual(out["problems"], [])
        trash = self.tmp / dedup.TRASH_NAME
        names = sorted(f.name for f in trash.iterdir())
        self.assertEqual(len(names), 2, names)
        self.assertEqual(len(set(names)), 2, "回收目录里不能重名")

    def test_keeper_falls_back_when_file_missing(self):
        """排在最前的那条文件不在了，要退到下一个存在的，而不是整组跳过。"""
        gone = self.root / "课表.zip"
        gone.write_bytes(b"same")
        live = self.root / "2026-08" / "课表.zip"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_bytes(b"same")

        a = self._attach("课表.zip", b"same", ts=BASE_TS, path=gone)       # 最早，但等下删掉
        b = self._attach("课表.zip", b"same", ts=BASE_TS + 60, path=live)
        gone.unlink()

        out = dedup.clean(self.store, self.root)
        self.assertEqual(out["problems"], [])
        rows = {r["id"]: r["local_path"] for r in self.store.conn().execute(
            "SELECT id, local_path FROM attachment")}
        self.assertEqual(Path(rows[a]), live, "应退到还存在的那个文件")
        self.assertEqual(Path(rows[b]), live)

    def test_idempotent(self):
        self._attach("a.pdf", b"same", ts=BASE_TS)
        self._attach("a(1).pdf", b"same", ts=BASE_TS + 60)
        first = dedup.clean(self.store, self.root)
        self.assertEqual(first["moved"], 1)
        second = dedup.clean(self.store, self.root)
        self.assertEqual(second["moved"], 0, "重复清理不该再搬东西")

    def test_trash_name_collision(self):
        """两个不同 md5 但同名的文件先后进回收目录，不能互相覆盖。"""
        # 四条记录都叫 x.pdf，但物理文件在不同目录——回收目录里会撞名
        made = []
        for i, content in enumerate([b"same1", b"same1", b"same2", b"same2"]):
            p = self.root / f"d{i}" / "x.pdf"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
            made.append(self._attach("x.pdf", content, ts=BASE_TS + i, path=p))
        dedup.clean(self.store, self.root)
        trash = self.tmp / dedup.TRASH_NAME
        self.assertEqual(len(list(trash.iterdir())), 2, "两个组各搬一份，不能互相盖掉")


class TestListingCollapse(DedupBase):
    def test_same_md5_collapsed(self):
        self._attach("报名表.xlsx", b"same", ts=BASE_TS, chat="群A")
        self._attach("报名表.xlsx", b"same", ts=BASE_TS + 60, chat="群B")
        rows = self.lib.listing(limit=50)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["dup_count"], 2)
        self.assertEqual(len(rows[0]["dup_ids"]), 2)
        self.assertIn("群A", rows[0]["dup_chats"])
        self.assertIn("群B", rows[0]["dup_chats"])

    def test_different_md5_kept_apart(self):
        self._attach("报名表.xlsx", b"v1", ts=BASE_TS)
        self._attach("报名表-最终.xlsx", b"v2", ts=BASE_TS + 60)
        rows = self.lib.listing(limit=50)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["dup_count"] == 1 for r in rows))

    def test_collapse_can_be_disabled(self):
        self._attach("a.pdf", b"same", ts=BASE_TS)
        self._attach("a.pdf", b"same", ts=BASE_TS + 60)
        self.assertEqual(len(self.lib.listing(limit=50, collapse=False)), 2)

    def test_no_md5_passes_through(self):
        aid = self._attach("a.pdf", b"x")
        self.store.conn().execute("UPDATE attachment SET md5='' WHERE id=?", (aid,))
        self.store.conn().commit()
        rows = self.lib.listing(limit=50)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("dup_count", rows[0])


if __name__ == "__main__":
    unittest.main()
