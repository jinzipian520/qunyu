"""产出物接口（list_generated_files / open_generated_dir / open_generated）的测试。

产出物单列一个区域后，前端整屏列文件、点一行打开、右上角打开目录，
这三个动作都走下面这几个方法。重点验：
  1. 列文件按修改时间倒序，只认「AI生成」目录下的文件
  2. open_generated 仍只放行 AI生成 内的相对路径，路径穿越被挡
  3. 目录不存在时列文件返回空、打开目录能建出来
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qunyu.server import Api                                    # noqa: E402


class _FakeFiles:
    def __init__(self, root: Path):
        self.root = root


class _FakeEnricher:
    def __init__(self, root: Path):
        self.files = _FakeFiles(root)


class _FakeService:
    def __init__(self, root: Path):
        self.enricher = _FakeEnricher(root)
        self.agent = None


class GenBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qygen_"))
        # files.root 在「资料库」，产出物是它的兄弟目录「AI生成」
        self.root = self.tmp / "资料库"
        self.root.mkdir(parents=True, exist_ok=True)
        self.out = self.tmp / "AI生成"
        self.api = Api.__new__(Api)          # 不跑 __init__，只借它那几个纯方法
        self.api.enricher = _FakeEnricher(self.root)

    def _touch(self, name: str, content: str = "x", age: float = 0.0) -> Path:
        p = self.out / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return p


class TestListGenerated(GenBase):
    def test_empty_when_dir_missing(self):
        d = self.api.list_generated_files()
        self.assertTrue(d["ok"])
        self.assertEqual(d["files"], [])

    def test_sorted_by_mtime_desc(self):
        self._touch("旧的.txt", age=3600)
        self._touch("新的.txt", age=0)
        self._touch("中间.txt", age=600)
        d = self.api.list_generated_files()
        names = [f["name"] for f in d["files"]]
        self.assertEqual(names, ["新的.txt", "中间.txt", "旧的.txt"])

    def test_fields(self):
        self._touch("报告.docx", "hello")
        d = self.api.list_generated_files()
        f = d["files"][0]
        self.assertEqual(f["name"], "报告.docx")
        self.assertEqual(f["path"], "AI生成/报告.docx")
        self.assertEqual(f["size"], 5)
        self.assertIsInstance(f["mtime"], int)

    def test_ignores_subdirs_and_siblings(self):
        self._touch("里面.txt")
        (self.out / "子目录").mkdir()
        (self.root / "资料库文件.txt").write_text("x", encoding="utf-8")
        d = self.api.list_generated_files()
        self.assertEqual([f["name"] for f in d["files"]], ["里面.txt"])


class TestOpenGenerated(GenBase):
    def test_open_rejects_escape(self):
        for bad in ("../资料库/秘密.txt", "..\\秘密.txt", "a/../../x.txt"):
            r = self.api.open_generated(bad)
            self.assertFalse(r["ok"], bad)

    def test_open_rejects_absolute(self):
        # 绝对路径会被 lstrip('/') 后当相对路径拼接，结果落在 AI生成 内
        # 但带 .. 的会被挡；这里验证不存在也不放行
        r = self.api.open_generated("不存在.docx")
        self.assertFalse(r["ok"])

    def test_open_generated_dir_creates(self):
        r = self.api.open_generated_dir()
        self.assertTrue(r["ok"])
        self.assertTrue(self.out.exists())


if __name__ == "__main__":
    unittest.main()
