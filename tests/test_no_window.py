"""起子进程不许弹黑窗口。

用户报的 bug：一打开图库就不停弹 cmd。原因是打包后的 exe 是**窗口程序**
（没有控制台），这时启动 `ffmpeg` 这类控制台程序，Windows 会给它单开一个
黑窗口。图库一屏几十张图，每张都要解密 + 转码，看起来就是"一直弹"。

源码用 python 跑时父进程本来就有控制台，子进程复用它，所以本地一点都
看不出来——这类问题只有打包后才会暴露，必须靠测试守。

两层守：
1. `paths.child_flags()` 在 Windows 上必须返回非 0；
2. **静态扫描**：`qunyu/` 里每一处 `subprocess.run/Popen` 都要带
   `creationflags`（或 `startupinfo`）。第 2 条是关键——以后新增一处忘了带，
   本地测不出来，用户那边又开始弹。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from qunyu import paths, wxpic

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "qunyu"

# 允许不带 creationflags 的例外：这类调用本来就不创建控制台，或者
# 已经用 startupinfo 达到了同样效果（wechat_local 里跑 tasklist）。
# 键是 "文件:行号所在函数"，值是理由。宁可写清楚，也不要放宽成"整个文件跳过"。
_ALLOWED = {
    "collectors/wechat_local.py": "用 STARTUPINFO 的 wShowWindow=0 隐藏窗口",
}


def _calls(text: str):
    """找出每个 subprocess.run/Popen 调用的完整参数块（括号配平）。"""
    for m in re.finditer(r"subprocess\.(?:run|Popen)\s*\(", text):
        i = m.end() - 1
        depth = 0
        for j in range(i, min(len(text), i + 2000)):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    yield text[i:j + 1]
                    break


class ChildFlagsTest(unittest.TestCase):
    def test_windows_returns_no_window(self):
        with mock.patch.object(paths.sys, "platform", "win32"):
            self.assertTrue(paths.child_flags(), "Windows 上必须禁止弹控制台")

    def test_other_platforms_return_zero(self):
        with mock.patch.object(paths.sys, "platform", "linux"):
            self.assertEqual(paths.child_flags(), 0)


class EveryCallIsSilentTest(unittest.TestCase):
    """静态扫描：`qunyu/` 里每个子进程调用都要挡住控制台窗口。"""

    def test_all_subprocess_calls_hide_window(self):
        bad: list[str] = []
        for f in sorted(PKG.rglob("*.py")):
            rel = f.relative_to(PKG).as_posix()
            text = f.read_text(encoding="utf-8", errors="replace")
            for block in _calls(text):
                if "creationflags" in block or "startupinfo" in block:
                    continue
                if rel in _ALLOWED:
                    continue
                line = text[:text.index(block)].count("\n") + 1
                bad.append(f"{rel}:{line}  {block.splitlines()[0].strip()}")
        self.assertEqual(bad, [], "这些子进程调用没带 creationflags，打包后会弹黑窗口：\n"
                                  + "\n".join(bad))


class WxgfFlagsTest(unittest.TestCase):
    """ffmpeg 转码这一处是图库弹窗的直接来源，单独盯一遍。"""

    def test_ffmpeg_call_passes_flags(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return mock.Mock(returncode=0, stdout=b"\xff\xd8jpeg", stderr=b"")

        data = b"wxgf" + b"\x00\x00\x00\x01" + b"\x00" * 64
        with mock.patch.object(wxpic, "ffmpeg", return_value="ffmpeg"), \
                mock.patch("subprocess.run", side_effect=fake_run):
            got = wxpic.wxgf_to_jpeg(data)
        self.assertTrue(got["ok"], got["err"])
        self.assertIn("creationflags", seen, "ffmpeg 调用没带 creationflags")
        with mock.patch.object(paths.sys, "platform", "win32"):
            self.assertTrue(seen["creationflags"])


if __name__ == "__main__":
    unittest.main()
