"""界面层的静态检查：CSS 变量、面板、错误文案。

这些都是"看不出来但会坏"的东西：
  * 写了 var(--panel) 但主题里根本没这个变量 → 背景透明，面板叠在正文上糊成一片。
  * 面板没接"换页就收" → 点别的板块它还挂着。
  * 模型服务的报错原样铺到界面上 → 用户看到一整段 JSON。

不需要浏览器，纯文本检查，跑得很快。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "qunyu" / "web" / "index.html").read_text(encoding="utf-8")


class CssVarTest(unittest.TestCase):
    def test_every_var_is_defined(self):
        """所有 var(--x) 都要有定义，否则那个属性会静默失效。"""
        used = set(re.findall(r"var\((--[a-zA-Z0-9-]+)", HTML))
        defined = set(re.findall(r"(--[a-zA-Z0-9-]+)\s*:", HTML))
        missing = sorted(used - defined)
        self.assertEqual(missing, [], f"这些 CSS 变量没定义：{missing}")

    def test_panel_is_opaque(self):
        """.qx-panel 必须有背景色，且用的是真实存在的变量。"""
        m = re.search(r"\.qx-panel\{([^}]*)\}", HTML)
        self.assertIsNotNone(m)
        self.assertIn("background:var(--panel)", m.group(1))

    def test_panel_alias_points_at_card(self):
        """--panel 这套别名要挂在真实的 --card 上，深色主题才会跟着变。"""
        self.assertRegex(HTML, r"--panel:var\(--card\)")
        self.assertRegex(HTML, r"--panel2:var\(--card2\)")


class PanelTest(unittest.TestCase):
    def test_panel_closes_on_view_switch(self):
        self.assertIn("Q.closePanel();\n      return _setView.apply(this, arguments);", HTML)

    def test_panel_closes_on_escape(self):
        self.assertIn("if(window.QX && QX.closePanel) QX.closePanel();", HTML)

    def test_scrim_exists(self):
        self.assertIn(".qx-scrim{", HTML)
        self.assertIn("qxScrim", HTML)


class TimeBarTest(unittest.TestCase):
    """时间范围条：样式要对，别撞上全局类。"""

    def test_bar_has_style(self):
        self.assertIn(".ag-tbar{", HTML)
        self.assertIn(".ag-tbar.none{", HTML)

    def test_bar_does_not_reuse_global_empty(self):
        # 全局 .empty 是整屏空态（13vh 内边距 + 图标），拿来当修饰类会画成一个空盒子
        self.assertNotIn('class="ag-tbar empty"', HTML)
        self.assertNotIn(".ag-tbar.empty{", HTML)

    def test_stream_carries_time_scope(self):
        # 流式路径不带上，时间条永远不出现
        self.assertIn("time_scope: ev.time_scope || null", HTML)


class LeakGuardTest(unittest.TestCase):
    """答案里那段"说给模型听的话"必须在三个地方都挡住。

    只挡后端是不够的：流式是把模型原话逐字画上屏的，打字过程中
    仍然会闪出「请勿把 12月8日的班会当成昨天的」，用户正好这时截图，
    看到的还是同一个 bug。
    """

    def test_live_text_is_scrubbed(self):
        self.assertIn("function agScrubLive", HTML)
        # 两处渲染流式文本的地方都要过一遍
        self.assertIn("esc(agScrubLive(m.live))", HTML)
        self.assertIn("esc(agScrubLive(slot.live))", HTML)

    def test_live_scrub_drops_instruction_lines(self):
        self.assertIn("AG_LEAK", HTML)
        for w in ("请勿", "提示", "不能依据", "检索范围"):
            self.assertIn(w, HTML.split("const AG_LEAK")[1].split(";")[0])

    def test_fold_says_out_of_scope(self):
        # 上面写着"这段时间没有消息"、下面又写"依据 12 条"，读起来自相矛盾
        self.assertIn("范围外的 ${hits.length} 条", HTML)
        self.assertIn("只作背景", HTML)
        self.assertIn("const outOfScope", HTML)


class ErrorTextTest(unittest.TestCase):
    def test_human_error_strips_json(self):
        from qunyu.agent import human_error
        raw = '{"ok": false, "error": "Error -3 while decompressing data: incorrect header check"}'
        out = human_error(raw)
        self.assertNotIn("{", out)
        self.assertIn("坏数据", out)

    def test_human_error_disk_full(self):
        from qunyu.agent import human_error
        out = human_error('[Errno 28] No space left on device — snap = self._snapshot() File "a.py"')
        self.assertIn("磁盘", out)
        self.assertNotIn("File", out)

    def test_human_error_traceback_keeps_last_line(self):
        from qunyu.agent import human_error
        raw = 'Traceback (most recent call last):\n  File "a.py", line 1\nValueError: 坏了'
        out = human_error(raw)
        self.assertIn("坏了", out)
        self.assertNotIn("Traceback", out)

    def test_human_error_quota(self):
        from qunyu.agent import human_error
        self.assertIn("额度", human_error('{"error": {"message": "insufficient_quota"}}'))

    def test_frontend_has_human_err(self):
        self.assertIn("function humanErr(text)", HTML)
        self.assertIn("window.humanErr = humanErr;", HTML)


class ModelFallbackTest(unittest.TestCase):
    """模型这一层挂了，界面不该只看到一句报错。"""

    def _hits(self):
        import time
        now = int(time.time())
        return [{"id": 1, "chat_id": 7, "text": "明天下午三点在 26 号楼补课",
                 "sent_at": now - 3600, "chat_name": "26广电2班", "sender": "辅导员",
                 "kind": "text"}]

    def test_ask_ai_failure_is_human(self):
        from qunyu import kb
        # 端口 1 必然连不上，用来模拟"模型服务没接上"
        conf = {"base_url": "http://127.0.0.1:1/v1", "api_key": "x", "model": "m"}
        out = kb.ask_ai(conf, "补课", self._hits(), timeout=2)
        self.assertFalse(out["ok"])
        self.assertTrue(out["detail"])
        self.assertNotIn("{", out["detail"], "错误文案里不该带 JSON")

    def test_extractive_keeps_quotes(self):
        from qunyu import kb
        out = kb.extractive(self._hits(), "补课", why="模型没接上")
        self.assertIn("补课", out["text"])
        self.assertTrue(out["caveat"])

    def test_stream_error_is_human(self):
        from qunyu import kb
        conf = {"base_url": "http://127.0.0.1:1/v1", "api_key": "x", "model": "m"}
        kinds = []
        for kind, payload in kb.answer_stream(conf, "补课", self._hits(), timeout=2):
            kinds.append(kind)
            if kind == "error":
                self.assertNotIn("{", payload)
        self.assertIn("error", kinds)


class GalleryUiTest(unittest.TestCase):
    """图库页面的接线。这些断了不会报错，只会"点了没反应"。"""

    def test_nav_has_gallery_entry(self):
        self.assertIn('data-view="gallery"', HTML)

    def test_view_is_registered(self):
        # 只在导航里加按钮、忘了注册视图，点了会退回今日页
        self.assertRegex(HTML, r"gallery:'图库'")
        self.assertIn('id="v-gallery"', HTML)

    def test_view_switch_loads_gallery(self):
        self.assertIn("name === 'gallery'", HTML)
        self.assertIn("initGallery()", HTML)

    def test_selection_sends_images(self):
        """选了图却不在请求里带 images，图库等于摆设。"""
        self.assertIn("images: imgs.map(x => x.id)", HTML)
        self.assertIn("images: (slot.imgs || []).map(x => x.id)", HTML)

    def test_stream_keeps_imgs(self):
        self.assertIn("imgs: ev.imgs || []", HTML)

    def test_answer_renders_attached_images(self):
        self.assertIn("ag-imgs-ans", HTML)
        self.assertIn("d.imgs", HTML)

    def test_thumb_goes_through_token(self):
        # <img> 带不了请求头，只能把令牌放查询串，否则图全是 403
        self.assertRegex(HTML, r"/api/gallery/img\?id=\$\{[^}]+\}&t=")


class ScriptSyntaxTest(unittest.TestCase):
    """内联 JS 必须能被解析。

    这一条看着多余，但它的失败方式最惨：一个多余的右括号会让**整个 script 块**
    解析失败，页面不是"某个按钮没反应"，而是整页白屏、连侧栏都点不动。
    而 `index.html` 有 20 万字符的内联 JS，靠眼睛看括号是看不住的。

    用 node 检查，没装就跳过——项目本身零依赖，不该为了测试要求装 Node。
    """

    def _blocks(self) -> list[str]:
        return [b for b in re.findall(r"<script[^>]*>(.*?)</script>", HTML, re.S)
                if b.strip()]

    def test_scripts_parse(self):
        import os
        import shutil
        import subprocess
        import tempfile
        node = shutil.which("node")
        if not node:
            self.skipTest("没装 node，跳过 JS 语法检查")
        for i, block in enumerate(self._blocks()):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                             encoding="utf-8") as f:
                f.write(block)
                path = f.name
            try:
                r = subprocess.run([node, "--check", path],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0,
                                 f"第 {i} 个 script 块语法错误：\n{r.stderr[:800]}")
            finally:
                os.unlink(path)


class GalleryMoreTest(unittest.TestCase):
    """图库的"还有多少张"要说清楚。

    一页 60 张是故意的（每张都要解密 + 转码，8454 张一次全给会卡死），
    但界面上原来只有一句"（已加载 60）"——用户会以为图库里就 60 张。
    """

    def test_has_more_hint(self):
        self.assertIn("galMoreHtml", HTML)
        self.assertIn("继续下滑加载", HTML)
        self.assertIn("已经到底了", HTML)

    def test_hint_is_rendered_after_grid(self):
        """提示必须排在网格后面，不能插在格子里。"""
        self.assertRegex(HTML, r"\.join\(''\)\}</div>` \+ galMoreHtml\(\)")

    def test_gallery_tip_has_own_class(self):
        """说明条不能再用 .gbar：那个类名被"截止守卫"进度条占了（height:6px），
        会把这段文字压成一条、溢出压在图片上。"""
        self.assertIn('class="galtip" id="galNote"', HTML)
        self.assertNotIn('class="gbar" id="galNote"', HTML)
        self.assertIn(".galtip{", HTML)


if __name__ == "__main__":
    unittest.main()
