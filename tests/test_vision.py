"""图片识别：`vision.py` 的测试。

这一层有三件事容易悄悄坏掉，测试就盯这三件：

1. **引擎优先级**。`winsdk` > `pytesseract` > `winps`。顺序错了不会报错，
   只是慢（每张图起一个 PowerShell 进程），而"慢"在本地应用里等于"坏了"。
2. **一次进程识别整批**。`_run_winps` 被调用几次，直接决定 30 张图是 1 秒还是
   10 秒。`test_batch_runs_in_one_process` 用 mock 数调用次数。
3. **文字清洗**。系统 OCR 输出"今 日 待 办"，不清成"今日待办"就搜不到——
   界面上看着是连着的，检索却命中不了，最难向用户解释。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qunyu import vision


class CleanTest(unittest.TestCase):
    def test_removes_spaces_between_chinese(self):
        self.assertEqual(vision.clean("今 日 待 办"), "今日待办")
        self.assertEqual(vision.clean("缴费 截止 日期"), "缴费截止日期")

    def test_keeps_latin_word_spacing(self):
        self.assertEqual(vision.clean("YuanShen.exe started"), "YuanShen.exe started")

    def test_tightens_chinese_punctuation(self):
        self.assertEqual(vision.clean("请 注 意 ， 明 天 停 水"), "请注意，明天停水")
        self.assertEqual(vision.clean("（ 通 知 ）"), "（通知）")

    def test_joins_lines_between_chinese(self):
        """汉字之间的换行也要合并。

        窄截图里 OCR 常把一个词拆到两行（"缴" / "费"），保留换行就让"缴费"
        这个两字词搜不到。合并之后检索才通，代价是原文分行没了——这段文字
        主要给检索和提示词用，先保证搜得到。
        """
        self.assertEqual(vision.clean("甲\n\n\n\n乙"), "甲乙")
        self.assertEqual(vision.clean("缴\n费"), "缴费")

    def test_keeps_lines_around_latin(self):
        """英文/数字行不能粘成一句，否则课表、日志这类截图读起来全乱。"""
        self.assertEqual(vision.clean("YuanShen.exe\nstarted"), "YuanShen.exe\nstarted")
        self.assertEqual(vision.clean("开始时间\n2026-08-12"), "开始时间\n2026-08-12")
        self.assertEqual(vision.clean(""), "")


class UsableTest(unittest.TestCase):
    def test_rejects_thumbnail_noise(self):
        """210px 缩略图常只认出一两个字，存进去会污染检索。"""
        self.assertFalse(vision.usable("色"))
        self.assertFalse(vision.usable("元 元"))
        self.assertFalse(vision.usable(""))
        self.assertFalse(vision.usable("!!,,"))

    def test_accepts_real_text(self):
        self.assertTrue(vision.usable("缴费截止日期"))
        self.assertTrue(vision.usable("ok 收到"))          # 4 个有效字符


class EngineTest(unittest.TestCase):
    def test_priority_order(self):
        """winsdk 装了就不该走 pytesseract，更不该起 PowerShell。"""
        with mock.patch.object(vision, "_has", return_value=True):
            self.assertEqual(vision.engine(), "winsdk")
        with mock.patch.object(vision, "_has",
                               side_effect=lambda m: m == "pytesseract"):
            self.assertEqual(vision.engine(), "pytesseract")
        with mock.patch.object(vision, "_has", return_value=False), \
                mock.patch.object(vision, "_winps_ok", return_value=True):
            self.assertEqual(vision.engine(), "winps")
        with mock.patch.object(vision, "_has", return_value=False), \
                mock.patch.object(vision, "_winps_ok", return_value=False):
            self.assertEqual(vision.engine(), "")

    def test_available_shape(self):
        got = vision.available()
        for k in ("ok", "engine", "hint", "scale", "vision"):
            self.assertIn(k, got)
        self.assertEqual(got["ok"], bool(got["engine"]))
        if not got["ok"]:
            self.assertTrue(got["hint"])                    # 不可用必须给原因

    def test_ps_script_ships_with_package(self):
        """脚本不在包内，打包后就认不出字——源码运行却一切正常。"""
        p = vision._ps_script()
        self.assertTrue(p.exists(), p)
        self.assertIn("Media.Ocr", p.read_text(encoding="utf-8-sig"))


class OcrTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.a = self.tmp / "a.png"
        self.b = self.tmp / "b.jpg"
        self.a.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.b.write_bytes(b"\xff\xd8\xff")

    def test_batch_runs_in_one_process(self):
        """批量识别只能起一个进程。逐张起的话 30 张图要十几秒。"""
        fake = {str(self.a): {"ok": True, "text": "缴 费 通 知", "ms": 40},
                str(self.b): {"ok": True, "text": "课 表", "ms": 35}}
        with mock.patch.object(vision, "engine", return_value="winps"), \
                mock.patch.object(vision, "_run_winps", return_value=fake) as run:
            got = vision.ocr_paths([self.a, self.b])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(len(run.call_args[0][0]), 2)
        self.assertEqual(got[str(self.a)]["text"], "缴费通知")
        self.assertEqual(got[str(self.a)]["engine"], "winps")
        self.assertEqual(got[str(self.b)]["text"], "课表")

    def test_missing_result_becomes_error(self):
        """脚本漏了某张图，不能让它静默消失——上层要能标成"识别失败"。"""
        with mock.patch.object(vision, "engine", return_value="winps"), \
                mock.patch.object(vision, "_run_winps", return_value={}):
            got = vision.ocr_paths([self.a])
        self.assertFalse(got[str(self.a)]["ok"])
        self.assertTrue(got[str(self.a)]["err"])

    def test_no_engine_reports_why(self):
        with mock.patch.object(vision, "engine", return_value=""):
            got = vision.ocr_paths([self.a])
        self.assertFalse(got[str(self.a)]["ok"])
        self.assertIn("OCR", got[str(self.a)]["err"])

    def test_skips_nonexistent_paths(self):
        self.assertEqual(vision.ocr_paths([self.tmp / "nope.png"]), {})

    def test_empty_bytes(self):
        self.assertFalse(vision.ocr_bytes(b"")["ok"])

    def test_ocr_bytes_writes_temp_file_and_cleans_up(self):
        seen = {}

        def fake(files, scale):
            seen["paths"] = [str(f) for f in files]
            seen["exists"] = all(f.exists() for f in files)
            return {str(f): {"ok": True, "text": "临时图", "ms": 1} for f in files}

        with mock.patch.object(vision, "engine", return_value="winps"), \
                mock.patch.object(vision, "_run_winps", side_effect=fake):
            got = vision.ocr_bytes(b"\x89PNG\r\n\x1a\n", suffix=".png")
        self.assertTrue(seen["exists"])                     # 写盘后才交给脚本
        self.assertEqual(got["text"], "临时图")


class DescribeTest(unittest.TestCase):
    def test_without_config_says_so(self):
        with mock.patch.object(vision, "_vision_conf",
                               return_value={"ready": False, "api_key": ""}):
            got = vision.describe(b"\x89PNG")
        self.assertFalse(got["ok"])
        self.assertIn("没有配置", got["err"])

    def test_payload_carries_image_as_data_url(self):
        """视觉模型要的是 data URL，不是裸 base64——发错了模型只会说"没看到图"。"""
        sent = {}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            sent["url"] = req.full_url
            sent["auth"] = req.get_header("Authorization")
            sent["body"] = json.loads(req.data.decode("utf-8"))
            payload = {"choices": [{"message": {"content": " 图里是一张缴费通知 "}}]}
            return Resp(json.dumps(payload).encode())

        conf = {"base_url": "https://api.example.com/v1", "api_key": "sk-x",
                "model": "gpt-4o-mini", "ready": True}
        with mock.patch.object(vision, "_vision_conf", return_value=conf), \
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            got = vision.describe(b"\xff\xd8\xffjpeg", "image/jpeg")
        self.assertTrue(got["ok"])
        self.assertEqual(got["text"], "图里是一张缴费通知")
        self.assertEqual(sent["url"], "https://api.example.com/v1/chat/completions")
        self.assertEqual(sent["auth"], "Bearer sk-x")
        parts = sent["body"]["messages"][0]["content"]
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))


class ChildEnvTest(unittest.TestCase):
    """打包后起子进程必须摘掉 `_MEIPASS`。

    这条守的是本项目踩过最深的坑：PyInstaller 把解包目录插到 PATH 最前面，
    `powershell.exe` 会优先加载包里的 VCRUNTIME140/MSVCP140/api-ms-win-*，
    .NET 宿主初始化失败后**直接退出、不写 stderr、不产出文件**——现象只是
    "识别进程没有产出结果（退出码 5）"，源码模式却一切正常。
    """

    def test_source_mode_leaves_env_alone(self):
        from qunyu import paths
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(paths.child_env())

    def test_frozen_mode_drops_meipass_from_path(self):
        import os

        from qunyu import paths
        mei = os.path.join(os.sep, "tmp", "_MEI123")
        env = {"PATH": os.pathsep.join([mei, os.path.join(os.sep, "win")]),
               "PYTHONHOME": mei, "KEEP": "1"}
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", mei, create=True), \
                mock.patch.dict(os.environ, env, clear=True):
            got = paths.child_env()
        self.assertIsNotNone(got)
        self.assertNotIn("_MEI", got["PATH"])
        self.assertIn("win", got["PATH"])
        self.assertNotIn("PYTHONHOME", got)
        self.assertEqual(got["KEEP"], "1")          # 其余变量原样保留


if __name__ == "__main__":
    unittest.main()
