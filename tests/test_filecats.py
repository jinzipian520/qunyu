"""资料库分类与文件夹：新建、改名、移动、删除时文件怎么走。

这块的难点全在"删除"和"移动"上——分类和文件夹是用户自己划的，
删掉时文件不能跟着消失，得退回原来的群目录。所以重点验：
  1. 移动是真的搬文件（磁盘路径跟着变，local_path 同步）
  2. 删文件夹 / 删分类只退文件，不删文件
  3. 内置分类不能删，自定义分类可以
  4. 分类计数按"生效分类"算（手动改过的按改过的）
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qunyu.files import FileLibrary                  # noqa: E402
from qunyu.server import Api                         # noqa: E402
from qunyu.store import RawMessage, Store            # noqa: E402


class _FakeService:
    """Api 只需要 enricher.files / store，别的一概不碰。"""

    def __init__(self, store: Store, lib: FileLibrary):
        self.store = store
        self.enricher = type("E", (), {"files": lib})()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qycat_"))
        self.lib_root = self.tmp / "资料库"
        self.lib_root.mkdir(parents=True)
        self.store = Store(self.tmp / "t.db")
        self.lib = FileLibrary(self.store, self.lib_root, copy=True)
        self.api = Api.__new__(Api)                   # 不跑 __init__（会起线程）
        self.api.store = self.store
        self.api.enricher = type("E", (), {"files": self.lib})()

    def tearDown(self):
        self.store.close()

    def _file(self, name: str = "报名表.docx", chat: str = "测试群",
              sent_at: int = 1796700000) -> int:
        """造一条带真实文件的附件记录，返回 attachment id。"""
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=f"[文件] {name}",
            sent_at=sent_at, sender_key="u:1", sender_name="甲", source="t")])
        c = self.store.conn()
        mid = c.execute("SELECT MAX(id) m FROM message").fetchone()["m"]
        p = self.lib_root / chat / "2026-12" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        c.execute("INSERT INTO attachment(message_id,type,filename,size,md5,"
                  "local_path,is_expired) VALUES(?,?,?,?,?,?,0)",
                  (mid, "file", name, 1, "d" + name, str(p)))
        return int(c.execute("SELECT MAX(id) m FROM attachment").fetchone()["m"])


class CatTests(Base):
    def test_builtin_cats_seeded(self):
        cats = self.store.file_cats()
        self.assertEqual(len(cats), 9)
        self.assertTrue(all(c["builtin"] == 1 for c in cats))
        keys = [c["key"] for c in cats]
        self.assertIn("list", keys)
        self.assertIn("other", keys)

    def test_add_custom_cat(self):
        got = self.store.file_cat_add("班费材料")
        self.assertIsNotNone(got)
        self.assertTrue(got["key"].startswith("u_"))
        self.assertEqual(got["builtin"], 0)
        self.assertIn("班费材料", [c["label"] for c in self.store.file_cats()])

    def test_add_duplicate_label_rejected(self):
        self.store.file_cat_add("班费材料")
        self.assertIsNone(self.store.file_cat_add("班费材料"))
        self.assertIsNone(self.store.file_cat_add("班费材料  "))   # 去空格后同名

    def test_rename_builtin_allowed(self):
        self.assertTrue(self.store.file_cat_rename("list", "名单"))
        labels = {c["key"]: c["label"] for c in self.store.file_cats()}
        self.assertEqual(labels["list"], "名单")

    def test_rename_to_existing_rejected(self):
        self.assertFalse(self.store.file_cat_rename("list", "证明凭证"))

    def test_builtin_cannot_be_deleted(self):
        got = self.store.file_cat_delete("list")
        self.assertFalse(got["ok"])
        self.assertIn("内置", got["detail"])

    def test_counts_follow_override(self):
        """手动改过分类的，计数要算到新分类上。"""
        att = self._file()
        self.store.conn().execute("UPDATE attachment SET cat_override='proof' WHERE id=?",
                                  (att,))
        counts = {c["key"]: c["n"] for c in self.store.file_cats()}
        self.assertEqual(counts.get("proof"), 1)
        self.assertEqual(counts.get("list"), 0)


class FolderTests(Base):
    def test_create_folder_makes_dir(self):
        cat = self.store.file_cat_add("班费材料")
        rel = str(self.lib.folder_dir("九月").relative_to(self.lib_root)).replace("\\", "/")
        fol = self.store.folder_add(cat["key"], "九月", rel)
        (self.lib_root / rel).mkdir(parents=True)
        self.assertTrue((self.lib_root / rel).is_dir())
        self.assertEqual(fol["name"], "九月")

    def test_duplicate_folder_name_rejected(self):
        cat = self.store.file_cat_add("班费材料")
        self.store.folder_add(cat["key"], "九月", "分类/九月")
        self.assertIsNone(self.store.folder_add(cat["key"], "九月", "分类/九月2"))

    def test_same_name_in_different_cats_allowed(self):
        a = self.store.file_cat_add("甲类")
        b = self.store.file_cat_add("乙类")
        self.assertIsNotNone(self.store.folder_add(a["key"], "九月", "分类/九月"))
        self.assertIsNotNone(self.store.folder_add(b["key"], "九月", "分类/九月 (2)"))

    def test_move_into_folder_moves_file(self):
        att = self._file()
        cat = self.store.file_cat_add("班费材料")
        rel = str(self.lib.folder_dir("九月").relative_to(self.lib_root)).replace("\\", "/")
        fol = self.store.folder_add(cat["key"], "九月", rel)
        (self.lib_root / rel).mkdir(parents=True)

        got = self.lib.move([att], folder_id=fol["id"])
        self.assertEqual(got["moved"], 1)
        self.assertEqual(got["failed"], 0)

        row = self.store.conn().execute(
            "SELECT local_path, folder_id, cat_override FROM attachment WHERE id=?",
            (att,)).fetchone()
        self.assertEqual(Path(row["local_path"]).parent, (self.lib_root / rel).resolve())
        self.assertEqual(row["folder_id"], fol["id"])
        self.assertEqual(row["cat_override"], cat["key"])
        self.assertTrue(Path(row["local_path"]).is_file())

    def test_move_out_restores_group_dir(self):
        att = self._file()
        cat = self.store.file_cat_add("班费材料")
        rel = str(self.lib.folder_dir("九月").relative_to(self.lib_root)).replace("\\", "/")
        fol = self.store.folder_add(cat["key"], "九月", rel)
        (self.lib_root / rel).mkdir(parents=True)
        self.lib.move([att], folder_id=fol["id"])

        got = self.lib.move([att], to_root=True)
        self.assertEqual(got["moved"], 1)
        row = self.store.conn().execute(
            "SELECT local_path, folder_id FROM attachment WHERE id=?", (att,)).fetchone()
        self.assertIsNone(row["folder_id"])
        self.assertEqual(Path(row["local_path"]).parent.name, "2026-12")
        self.assertTrue(Path(row["local_path"]).is_file())

    def test_move_missing_file_only_updates_meta(self):
        """源文件早没了（微信清过），移动不该报错，只更新归属。"""
        att = self._file()
        self.store.conn().execute("UPDATE attachment SET local_path=? WHERE id=?",
                                  (str(self.tmp / "不存在.docx"), att))
        cat = self.store.file_cat_add("班费材料")
        fol = self.store.folder_add(cat["key"], "九月", "分类/九月")
        got = self.lib.move([att], folder_id=fol["id"])
        self.assertEqual(got["moved"], 1)
        row = self.store.conn().execute(
            "SELECT folder_id FROM attachment WHERE id=?", (att,)).fetchone()
        self.assertEqual(row["folder_id"], fol["id"])

    def test_listing_folder_filter(self):
        a = self._file("甲.docx")
        b = self._file("乙.docx")
        cat = self.store.file_cat_add("班费材料")
        rel = str(self.lib.folder_dir("九月").relative_to(self.lib_root)).replace("\\", "/")
        fol = self.store.folder_add(cat["key"], "九月", rel)
        (self.lib_root / rel).mkdir(parents=True)
        self.lib.move([a], folder_id=fol["id"])

        in_fol = [r["id"] for r in self.lib.listing(folder=fol["id"])]
        self.assertEqual(in_fol, [a])
        root_only = [r["id"] for r in self.lib.listing(folder="root")]
        self.assertIn(b, root_only)
        self.assertNotIn(a, root_only)
        # 不传 folder = 全部，两个都在
        self.assertEqual(len(self.lib.listing()), 2)

    def test_listing_topic_uses_override(self):
        att = self._file()
        cat = self.store.file_cat_add("班费材料")
        self.lib.set_cat([att], cat["key"])
        rows = self.lib.listing(topic=cat["key"])
        self.assertEqual([r["id"] for r in rows], [att])
        self.assertEqual(rows[0]["topic"], cat["key"])


class ApiTests(Base):
    """Api 层的删除/改名：文件要退出来，目录要清干净。"""

    def _mk(self, name="班费材料", folder="九月"):
        cat = self.api.file_cat_add({"label": name})["cat"]
        fol = self.api.folder_add({"cat": cat["key"], "name": folder})["folder"]
        return cat, fol

    def test_folder_delete_moves_files_out(self):
        att = self._file()
        cat, fol = self._mk()
        self.lib.move([att], folder_id=fol["id"])
        self.assertTrue(Path(self.lib_root / fol["rel"]).is_dir())

        got = self.api.folder_delete({"id": fol["id"]})
        self.assertTrue(got["ok"])
        self.assertEqual(got["moved"], 1)
        self.assertFalse((self.lib_root / fol["rel"]).exists())
        self.assertTrue(Path(self.store.conn().execute(
            "SELECT local_path FROM attachment WHERE id=?", (att,)).fetchone()["local_path"]
        ).is_file())

    def test_cat_delete_moves_files_out(self):
        att = self._file()
        cat, fol = self._mk()
        self.lib.move([att], folder_id=fol["id"])

        got = self.api.file_cat_delete({"key": cat["key"]})
        self.assertTrue(got["ok"])
        self.assertNotIn(cat["key"], [c["key"] for c in self.store.file_cats()])
        self.assertFalse((self.lib_root / fol["rel"]).exists())
        row = self.store.conn().execute(
            "SELECT local_path, folder_id, cat_override FROM attachment WHERE id=?",
            (att,)).fetchone()
        self.assertIsNone(row["folder_id"])
        self.assertEqual(row["cat_override"], "")
        self.assertTrue(Path(row["local_path"]).is_file())

    def test_cat_delete_rejects_builtin(self):
        got = self.api.file_cat_delete({"key": "list"})
        self.assertFalse(got["ok"])

    def test_folder_rename_changes_dir_and_paths(self):
        att = self._file()
        cat, fol = self._mk()
        self.lib.move([att], folder_id=fol["id"])
        old_dir = self.lib_root / fol["rel"]

        got = self.api.folder_rename({"id": fol["id"], "name": "十月"})
        self.assertTrue(got["ok"])
        self.assertFalse(old_dir.exists())
        new_rel = got["folders"][0]["rel"]
        self.assertTrue((self.lib_root / new_rel).is_dir())
        row = self.store.conn().execute(
            "SELECT local_path FROM attachment WHERE id=?", (att,)).fetchone()
        self.assertEqual(Path(row["local_path"]).parent.name, "十月")
        self.assertTrue(Path(row["local_path"]).is_file())

    def test_folder_add_rejects_unknown_cat(self):
        got = self.api.folder_add({"cat": "nope", "name": "九月"})
        self.assertFalse(got["ok"])

    def test_cat_add_rejects_blank_and_long(self):
        self.assertFalse(self.api.file_cat_add({"label": "  "})["ok"])
        self.assertFalse(self.api.file_cat_add({"label": "长" * 21})["ok"])

    def test_move_requires_ids(self):
        self.assertFalse(self.api.files_move({})["ok"])

    def test_move_sets_cat_without_folder(self):
        att = self._file()
        cat = self.api.file_cat_add({"label": "班费材料"})["cat"]
        got = self.api.files_move({"ids": [att], "cat": cat["key"]})
        self.assertTrue(got["ok"])
        row = self.store.conn().execute(
            "SELECT cat_override FROM attachment WHERE id=?", (att,)).fetchone()
        self.assertEqual(row["cat_override"], cat["key"])


if __name__ == "__main__":
    unittest.main()
