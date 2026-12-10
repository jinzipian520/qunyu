"""写入工具（write_file / create_docx / edit_file / list_generated）的测试。

重点验三件事：
  1. 只能写到 AI生成/，路径穿越被挡
  2. 生成的 .docx 能被 preview 读回来（格式合法）
  3. edit_file 的替换是精准的，不会误伤
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qunyu.aitools import LibraryTools, TOOLS, _make_docx     # noqa: E402
from qunyu.preview import describe                            # noqa: E402


class _FakeFiles:
    """最小 FileLibrary 桩，只给 root 就够了。"""
    def __init__(self, root: Path):
        self.root = root


class WriteToolsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qywrite_"))
        self.out = self.tmp / "AI生成"
        self.out.mkdir(parents=True, exist_ok=True)
        self.tools = LibraryTools(store=None, files=_FakeFiles(self.tmp / "资料库"))


class TestWriteFile(WriteToolsBase):
    def test_write_txt(self):
        txt, refs = self.tools.run("write_file", {
            "name": "笔记", "content": "第一行\n第二行", "format": "txt"})
        self.assertIn("已写入", txt)
        self.assertEqual(refs[0]["generated"], True)
        p = self.out / "笔记.txt"
        self.assertTrue(p.exists())
        self.assertEqual(p.read_text(encoding="utf-8"), "第一行\n第二行")

    def test_write_md_and_csv(self):
        self.tools.run("write_file", {"name": "a", "content": "x", "format": "md"})
        self.tools.run("write_file", {"name": "b", "content": "y", "format": "csv"})
        self.assertTrue((self.out / "a.md").exists())
        self.assertTrue((self.out / "b.csv").exists())

    def test_empty_content_refused(self):
        txt, refs = self.tools.run("write_file", {"name": "x", "content": "  "})
        self.assertIn("空", txt)
        self.assertEqual(refs, [])

    def test_path_traversal_blocked(self):
        self.tools.run("write_file", {
            "name": "../../etc/passwd", "content": "hack", "format": "txt"})
        # 文件名里的 / 和 .. 被替换成 _，不会跑到目录外面
        self.assertFalse(Path("/etc/passwd").exists())
        leaked = list(self.tmp.rglob("*passwd*"))
        self.assertTrue(all("AI生成" in str(p) or self.out in p.parents for p in leaked))

    def test_auto_extension(self):
        self.tools.run("write_file", {"name": "草稿", "content": "x"})
        self.assertTrue((self.out / "草稿.txt").exists())


class TestCreateDocx(WriteToolsBase):
    def test_basic_docx(self):
        paras = [
            {"text": "标题", "style": "title"},
            {"text": "正文内容", "style": "body"},
        ]
        txt, refs = self.tools.run("create_docx", {"name": "测试", "paragraphs": paras})
        self.assertIn("已生成", txt)
        p = self.out / "测试.docx"
        self.assertTrue(p.exists())
        # 生成的 .docx 能被 preview 读回来
        d = describe(p)
        self.assertEqual(d["kind"], "text")
        self.assertIn("标题", d["text"])
        self.assertIn("正文内容", d["text"])

    def test_formatting_survives(self):
        paras = [{"text": "黑体加粗", "font": "黑体", "size": 18,
                  "bold": True, "align": "center", "spacing": 1.25}]
        self.tools.run("create_docx", {"name": "格式", "paragraphs": paras})
        raw = (self.out / "格式.docx").read_bytes()
        # zip 里应该有 document.xml
        import zipfile, io
        z = zipfile.ZipFile(io.BytesIO(raw))
        doc = z.read("word/document.xml").decode()
        self.assertIn("黑体", doc)
        self.assertIn("36", doc)   # 18磅 × 2 = 36 半点
        self.assertIn("center", doc)
        self.assertIn("w:b", doc)

    def test_empty_paragraphs_refused(self):
        txt, refs = self.tools.run("create_docx", {"name": "x", "paragraphs": []})
        self.assertIn("空", txt)

    def test_empty_text_paragraph_kept(self):
        """空段落（用来分段）不能被丢掉。"""
        paras = [{"text": "A"}, {"text": ""}, {"text": "B"}]
        self.tools.run("create_docx", {"name": "空行", "paragraphs": paras})
        d = describe(self.out / "空行.docx")
        self.assertIn("A", d["text"])
        self.assertIn("B", d["text"])


class TestEditFile(WriteToolsBase):
    def test_replace(self):
        self.tools.run("write_file", {
            "name": "a.txt", "content": "原文AAA要改BBB", "format": "txt"})
        txt, _ = self.tools.run("edit_file", {
            "name": "a.txt", "old_text": "AAA", "new_text": "XXX"})
        self.assertIn("已修改", txt)
        self.assertIn("XXX", (self.out / "a.txt").read_text(encoding="utf-8"))
        self.assertNotIn("AAA", (self.out / "a.txt").read_text(encoding="utf-8"))

    def test_not_found(self):
        self.tools.run("write_file", {"name": "b.txt", "content": "hello"})
        txt, _ = self.tools.run("edit_file", {
            "name": "b.txt", "old_text": "不存在的", "new_text": "x"})
        self.assertIn("没找到", txt)

    def test_cannot_edit_library_file(self):
        """不能改 AI生成 目录之外的文件。"""
        outside = self.tmp / "资料库" / "重要文件.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("不许改", encoding="utf-8")
        txt, _ = self.tools.run("edit_file", {
            "name": "重要文件.txt", "old_text": "不许改", "new_text": "被改了"})
        self.assertIn("不在", txt)
        self.assertEqual(outside.read_text(encoding="utf-8"), "不许改")


class TestListGenerated(WriteToolsBase):
    def test_empty(self):
        txt, refs = self.tools.run("list_generated", {})
        self.assertIn("没有文件", txt)

    def test_lists_files(self):
        self.tools.run("write_file", {"name": "a.txt", "content": "x"})
        self.tools.run("write_file", {"name": "b.txt", "content": "y"})
        txt, refs = self.tools.run("list_generated", {})
        self.assertIn("a.txt", txt)
        self.assertIn("b.txt", txt)
        self.assertEqual(len(refs), 2)
        self.assertTrue(all(r["generated"] for r in refs))


class TestToolDefs(unittest.TestCase):
    def test_tool_count(self):
        # 读：search_files / search_messages / read_file / list_library
        # 写：write_file / create_docx / edit_file / list_generated
        self.assertEqual(len(TOOLS), 8)

    def test_both_sources_searchable(self):
        # 资料库模式也要能查聊天记录：附件里没有的口头通知只在消息里
        names = [t["function"]["name"] for t in TOOLS]
        self.assertIn("search_files", names)
        self.assertIn("search_messages", names)

    def test_write_tools_have_descriptions(self):
        names = [t["function"]["name"] for t in TOOLS]
        for n in ("write_file", "create_docx", "edit_file", "list_generated"):
            self.assertIn(n, names)
        for t in TOOLS:
            fn = t["function"]
            self.assertTrue(fn.get("description"), f"{fn['name']} 缺描述")
            self.assertTrue(fn.get("parameters"), f"{fn['name']} 缺参数定义")


class TestMakeDocx(WriteToolsBase):
    def test_direct_call(self):
        out = self.out / "direct.docx"
        _make_docx([{"text": "你好"}], out)
        self.assertTrue(out.exists())
        d = describe(out)
        self.assertIn("你好", d["text"])


if __name__ == "__main__":
    unittest.main()
