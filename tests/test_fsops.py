"""文件动作的测试：重命名、回收站删除、路径越界防护。

删除是不可逆动作里最需要防的一种，所以这里重点验三件事：
  1. 路径只能落在「AI生成」/资料库目录里，`..` 和绝对路径一律拒绝
  2. 重名不会覆盖已有文件
  3. 删除走的是回收站函数，删完记录要跟着变
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qunyu.fsops import safe_name                        # noqa: E402
from qunyu.server import Api                             # noqa: E402


class _FakeFiles:
    """只实现 server 用到的那两个方法。"""

    def __init__(self, root: Path):
        self.root = root

    def path_of(self, att_id: int):
        # 库内路径才放行，等价于真实实现的安全闸门
        p = self.root / f"a{att_id}.pdf"
        return p if p.exists() else None


class _FakeEnricher:
    def __init__(self, root: Path):
        self.files = _FakeFiles(root)


class _FakeService:
    def __init__(self, root: Path):
        self.enricher = _FakeEnricher(root)
        self.agent = None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qyops_"))
        self.lib = self.tmp / "资料库"
        self.lib.mkdir(parents=True)
        self.out = self.tmp / "AI生成"
        self.out.mkdir(parents=True)
        self.api = Api.__new__(Api)
        self.api.service = _FakeService(self.lib)
        self.api.enricher = self.api.service.enricher

    def touch(self, name: str, data: bytes = b"x") -> Path:
        p = self.out / name
        p.write_bytes(data)
        return p


class TestSafeName(unittest.TestCase):
    def test_strips_illegal_chars(self):
        self.assertEqual(safe_name('a/b:c*.docx'), 'a_b_c_.docx')

    def test_reserved_device_name(self):
        self.assertTrue(safe_name('CON.txt').startswith('_'))

    def test_blank_rejected(self):
        self.assertEqual(safe_name('   '), '')
        self.assertEqual(safe_name('...'), '')

    def test_trailing_dot_space_trimmed(self):
        self.assertEqual(safe_name('报告 .'), '报告')


class TestGenPath(Base):
    def test_normal_relative_ok(self):
        p = self.touch("a.docx")
        self.assertEqual(self.api._gen_file("AI生成/a.docx"), p.resolve())
        self.assertEqual(self.api._gen_file("a.docx"), p.resolve())

    def test_traversal_rejected(self):
        self.assertIsNone(self.api._gen_file("../secret.txt"))
        self.assertIsNone(self.api._gen_file("AI生成/../../secret.txt"))

    def test_absolute_inside_is_rebased_not_trusted(self):
        # 绝对路径会被 lstrip("/") 之后拼到目录下，仍然落在目录内
        got = self.api._gen_file(str(self.tmp / "elsewhere.txt"))
        self.assertIsNone(got)      # 目录不存在 -> resolve 后越界

    def test_empty_rejected(self):
        self.assertIsNone(self.api._gen_file(""))
        self.assertIsNone(self.api._gen_file("AI生成/"))


class TestRename(Base):
    def test_rename_ok(self):
        self.touch("旧名.docx")
        r = self.api.rename_generated({"path": "AI生成/旧名.docx", "name": "新名"})
        self.assertTrue(r["ok"], r)
        # 没写扩展名就沿用原来的
        self.assertEqual(r["name"], "新名.docx")
        self.assertTrue((self.out / "新名.docx").exists())
        self.assertFalse((self.out / "旧名.docx").exists())

    def test_rename_with_ext_kept(self):
        self.touch("a.docx")
        r = self.api.rename_generated({"path": "AI生成/a.docx", "name": "b.txt"})
        self.assertTrue(r["ok"], r)
        self.assertTrue((self.out / "b.txt").exists())

    def test_rename_collision_rejected(self):
        self.touch("a.docx")
        self.touch("b.docx")
        r = self.api.rename_generated({"path": "AI生成/a.docx", "name": "b.docx"})
        self.assertFalse(r["ok"])
        self.assertIn("已经有", r["detail"])
        self.assertTrue((self.out / "a.docx").exists())

    def test_rename_blank_rejected(self):
        self.touch("a.docx")
        r = self.api.rename_generated({"path": "AI生成/a.docx", "name": "  "})
        self.assertFalse(r["ok"])

    def test_rename_missing_file(self):
        r = self.api.rename_generated({"path": "AI生成/nope.docx", "name": "x"})
        self.assertFalse(r["ok"])

    def test_rename_traversal_rejected(self):
        r = self.api.rename_generated({"path": "../x.docx", "name": "y"})
        self.assertFalse(r["ok"])


class TestDeleteGenerated(Base):
    def test_batch_delete(self):
        self.touch("a.docx")
        self.touch("b.pdf")
        with patch("qunyu.fsops.recycle", return_value=(True, "")) as rec:
            r = self.api.delete_generated({"paths": ["AI生成/a.docx", "AI生成/b.pdf"]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(sorted(r["deleted"]), ["a.docx", "b.pdf"])
        self.assertEqual(rec.call_count, 2)

    def test_missing_reported_not_fatal(self):
        self.touch("a.docx")
        with patch("qunyu.fsops.recycle", return_value=(True, "")):
            r = self.api.delete_generated({"paths": ["AI生成/a.docx", "AI生成/ghost.docx"]})
        self.assertFalse(r["ok"])          # 有失败项就整体不算成功
        self.assertEqual(r["deleted"], ["a.docx"])
        self.assertEqual(len(r["failed"]), 1)

    def test_recycle_failure_reported(self):
        self.touch("a.docx")
        with patch("qunyu.fsops.recycle", return_value=(False, "回收站满了")):
            r = self.api.delete_generated({"paths": ["AI生成/a.docx"]})
        self.assertFalse(r["ok"])
        self.assertIn("回收站满了", r["failed"][0]["detail"])

    def test_traversal_never_recycled(self):
        with patch("qunyu.fsops.recycle") as rec:
            r = self.api.delete_generated({"paths": ["../evil.txt"]})
        self.assertFalse(r["ok"])
        rec.assert_not_called()

    def test_too_many_rejected(self):
        r = self.api.delete_generated({"paths": [f"f{i}.txt" for i in range(300)]})
        self.assertFalse(r["ok"])


class TestDeleteLibraryFiles(Base):
    def setUp(self):
        super().setUp()
        from qunyu.store import Store
        self.store = Store(self.tmp / "t.db")
        self.api.store = self.store
        (self.lib / "a1.pdf").write_bytes(b"pdf")
        c = self.store.conn()
        cid = self.store.ensure_chat("chat:A", "A群")
        c.execute("INSERT INTO message(chat_id,sent_at,kind,text,dedupe_key,created_at)"
                  " VALUES(?,1,'file','','m1','2026-12-08T10:00:00+08:00')", (cid,))
        mid = c.execute("SELECT id FROM message").fetchone()["id"]
        c.execute("INSERT INTO attachment(id,message_id,type,filename,size,local_path,is_expired)"
                  " VALUES(1,?,'file','a1.pdf',3,?,0)", (mid, str(self.lib / "a1.pdf")))
        c.commit()

    def test_delete_marks_record_invalid(self):
        with patch("qunyu.fsops.recycle", return_value=(True, "")):
            r = self.api.delete_files({"ids": [1]})
        self.assertTrue(r["ok"], r)
        row = self.store.conn().execute(
            "SELECT local_path, is_expired FROM attachment WHERE id=1").fetchone()
        self.assertIsNone(row["local_path"])
        self.assertEqual(row["is_expired"], 1)

    def test_recycle_failure_keeps_record(self):
        with patch("qunyu.fsops.recycle", return_value=(False, "拒绝")):
            r = self.api.delete_files({"ids": [1]})
        self.assertFalse(r["ok"])
        row = self.store.conn().execute(
            "SELECT local_path FROM attachment WHERE id=1").fetchone()
        self.assertIsNotNone(row["local_path"])

    def test_unknown_id_rejected(self):
        with patch("qunyu.fsops.recycle") as rec:
            r = self.api.delete_files({"ids": [999]})
        self.assertFalse(r["ok"])
        rec.assert_not_called()

    def test_empty_ids(self):
        self.assertFalse(self.api.delete_files({"ids": []})["ok"])


if __name__ == "__main__":
    unittest.main()
