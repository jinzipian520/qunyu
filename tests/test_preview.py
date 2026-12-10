"""预览解析的单元测试：都是临时造文件，不碰用户的真实资料库。"""

import tempfile
import unittest
import zipfile
from pathlib import Path

from qunyu.preview import describe, kind_of, pdf_pages, render_pdf, _doc_text, _xls_text


def _zip(path: Path, parts: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return path


DOC_XML = (
    '<?xml version="1.0" encoding="UTF-8"?><w:document><w:body>'
    "<w:p><w:r><w:t>关于开会的通知</w:t></w:r></w:p>"
    "<w:p><w:r><w:t>时间：周四 14:00</w:t></w:r></w:p>"
    "<w:tbl><w:tr><w:tc><w:p><w:t>地点</w:t></w:p></w:tc>"
    "<w:tc><w:p><w:t>行政楼</w:t></w:p></w:tc></w:tr></w:tbl>"
    "</w:body></w:document>"
)


class TestKindOf(unittest.TestCase):
    def test_by_extension(self):
        cases = {
            "a.png": "image", "a.JPG": "image", "a.pdf": "pdf", "a.mp4": "video",
            "a.m4a": "audio", "a.docx": "office", "a.xlsx": "office",
            "a.pptx": "office", "a.md": "text", "a.zip": "binary", "无扩展名": "binary",
        }
        for name, want in cases.items():
            self.assertEqual(kind_of(Path(name)), want, name)


class TestTextFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_utf8(self):
        p = self.tmp / "a.md"
        p.write_text("# 标题\n正文", encoding="utf-8")
        d = describe(p)
        self.assertEqual(d["kind"], "text")
        self.assertIn("标题", d["text"])

    def test_gbk_fallback(self):
        p = self.tmp / "b.txt"
        p.write_bytes("中文内容".encode("gb18030"))
        d = describe(p)
        self.assertIn("中文内容", d["text"])

    def test_csv_becomes_sheet(self):
        p = self.tmp / "c.csv"
        p.write_text("姓名,学号\n张三,2026001\n李四,2026002\n", encoding="utf-8")
        d = describe(p)
        self.assertEqual(d["kind"], "sheet")
        rows = d["sheets"][0]["rows"]
        self.assertEqual(rows[0], ["姓名", "学号"])
        self.assertEqual(rows[1], ["张三", "2026001"])


class TestOffice(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_docx_text_and_table(self):
        p = _zip(self.tmp / "t.docx", {"word/document.xml": DOC_XML})
        d = describe(p)
        self.assertEqual(d["kind"], "text")
        self.assertEqual(d["format"], "docx")
        self.assertIn("关于开会的通知", d["text"])
        self.assertIn("时间：周四 14:00", d["text"])
        # 表格单元格用制表符分开，至少能读出行列关系
        self.assertIn("地点", d["text"])
        self.assertIn("行政楼", d["text"])

    def test_xlsx_shared_strings_and_numbers(self):
        p = _zip(self.tmp / "t.xlsx", {
            "xl/workbook.xml": '<workbook><sheets><sheet name="名单" sheetId="1"/></sheets></workbook>',
            "xl/sharedStrings.xml": "<sst><si><t>姓名</t></si><si><t>张三</t></si></sst>",
            "xl/worksheets/sheet1.xml": (
                '<worksheet><sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>1</v></c>'
                '<c r="B2"><v>42</v></c></row>'
                "</sheetData></worksheet>"
            ),
        })
        d = describe(p)
        self.assertEqual(d["kind"], "sheet")
        sheet = d["sheets"][0]
        self.assertEqual(sheet["name"], "名单")
        self.assertEqual(sheet["rows"][0], ["姓名"])
        self.assertEqual(sheet["rows"][1], ["张三", "42"])

    def test_pptx_slides(self):
        p = _zip(self.tmp / "t.pptx", {
            "ppt/slides/slide1.xml": "<p:sld><a:t>第一页标题</a:t></p:sld>",
            "ppt/slides/slide2.xml": "<p:sld><a:t>第二页标题</a:t></p:sld>",
        })
        d = describe(p)
        self.assertEqual(d["kind"], "text")
        self.assertIn("第 1 页", d["text"])
        self.assertIn("第二页标题", d["text"])

    def test_legacy_office_explains_itself(self):
        p = self.tmp / "old.doc"
        p.write_bytes(b"\xd0\xcf\x11\xe0")  # OLE 头，但内容不完整，读不出文字
        d = describe(p)
        self.assertEqual(d["kind"], "binary")
        self.assertTrue(d["note"])  # 读不出时也要给一句说明

    def test_broken_zip_does_not_raise(self):
        p = self.tmp / "bad.docx"
        p.write_bytes(b"not a zip")
        d = describe(p)
        self.assertEqual(d["kind"], "binary")
        self.assertTrue(d["note"])


class TestLegacyText(unittest.TestCase):
    """.doc/.xls 旧版 Office 的文本提取：造最小 OLE 文件，验证入口的容错。"""

    def test_doc_text_returns_empty_for_non_ole(self):
        p = Path(tempfile.mkdtemp()) / "x.doc"
        p.write_bytes(b"not an ole file")
        self.assertEqual(_doc_text(p), "")

    def test_xls_text_returns_empty_for_non_ole(self):
        p = Path(tempfile.mkdtemp()) / "x.xls"
        p.write_bytes(b"not an ole file")
        self.assertEqual(_xls_text(p), "")

    def test_doc_text_returns_empty_for_truncated_ole(self):
        p = Path(tempfile.mkdtemp()) / "x.doc"
        p.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 20)
        self.assertEqual(_doc_text(p), "")


class TestPdf(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_pdf_without_renderer_reports_iframe(self):
        """没有渲染器时也要给出可用结论，而不是抛异常。"""
        p = self.tmp / "a.pdf"
        p.write_bytes(b"%PDF-1.4\n%fake\n")
        d = describe(p)
        self.assertEqual(d["kind"], "pdf")
        self.assertEqual(d["render"], "iframe")

    def test_render_page_when_pymupdf_present(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("没有 PyMuPDF")
        doc = pymupdf.open()
        doc.new_page()
        doc.new_page()
        path = self.tmp / "two.pdf"
        doc.save(str(path))
        doc.close()
        self.assertEqual(pdf_pages(path), 2)
        png, total = render_pdf(path, page=2, width=400)
        self.assertEqual(total, 2)
        self.assertTrue(png.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
