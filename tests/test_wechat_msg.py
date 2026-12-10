"""采集器解析规则的回归测试。

这些用例都来自真实微信库里抽出来的样本。踩过的坑按类型列在下面，
改解析逻辑时它们是唯一能防止"又变回去"的东西：

- 群消息正文带 `wxid_xxx:` 前缀，不清掉会污染检索与摘要；
- 图片/语音/视频/链接的正文是 zstd 压过的 XML，压缩标志在旁列；
- 语音时长、视频时长、位置名、名片昵称在**属性**里，不在子标签；
- 撤回提示是 `<sysmsg><revokemsg><content>` 三层嵌套，通用配对正则会漏；
- `local_type` 高 32 位是子类型标记，只看等值会漏掉一大片链接消息；
- 系统提示的 real_sender_id 指向空名，不收敛就会出现几千条"未知"发言人。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import zstandard

from qunyu.collectors.wechat_msg import (
    WechatMessageCollector,
    render,
    strip_group_prefix,
    zstd_decompress,
)
from qunyu.normalize import classify

REVOKE = ('<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
          '<content>"黄梓shuo" 撤回了一条消息</content><revoketime>0</revoketime>'
          '</revokemsg></sysmsg>')
PAT = '<msg><appmsg><title>"范宇轩" 拍了拍 "韩朗润"</title><des></des><type>62</type></appmsg></msg>'
LINK = ('<?xml version="1.0"?><msg><appmsg><title>一篇好文章</title><des>摘要在这</des>'
        '<type>5</type><url>https://mp.weixin.qq.com/s/x</url></appmsg></msg>')
FILE = ('<?xml version="1.0"?><msg><appmsg><title>IMG_2744.MP4</title><type>6</type>'
        '<appattach><fileext>mp4</fileext></appattach></appmsg></msg>')


class RenderTest(unittest.TestCase):
    def test_text_passthrough(self):
        self.assertEqual(render(1, "今天开会", 0), ("今天开会", None))

    def test_high_bits_are_subtype_not_type(self):
        """266287972401 的低 32 位才是 49；按等值判断会把拍一拍当成未知类型。"""
        text, _ = render(266287972401, PAT, 0)
        self.assertIn("拍了拍", text)
        self.assertEqual(classify(text)[0], "system")

    def test_image_voice_video_placeholders(self):
        self.assertEqual(render(3, "<msg><img aeskey='x'/></msg>", 0)[0], "[图片]")
        self.assertEqual(render(34, '<msg><voicemsg voicelength="8958"/></msg>', 0)[0], "[语音 8″]")
        self.assertEqual(render(43, '<msg><videomsg playlength="8"/></msg>', 0)[0], "[视频 8″]")

    def test_placeholders_are_classified(self):
        """占位符必须能被归类，否则一百张图全算成"文字"。"""
        self.assertEqual(classify("[图片]")[0], "image")
        self.assertEqual(classify("[语音 3″]")[0], "voice")
        self.assertEqual(classify("[视频 8″]")[0], "video")
        self.assertEqual(classify("[文件] a.pdf")[0], "file")
        self.assertEqual(classify("[链接] 标题")[0], "link")

    def test_appmsg_title_and_des(self):
        text, name = render(49, LINK, 0)
        self.assertEqual(text, "一篇好文章 摘要在这")
        self.assertIsNone(name)

    def test_file_message_keeps_filename(self):
        text, name = render(25769803825, FILE, 0)      # 49 的高位子类型
        self.assertEqual(name, "IMG_2744.MP4")
        self.assertIn("IMG_2744.MP4", text)

    def test_revoke_is_recall(self):
        text, _ = render(10000, REVOKE, 0)
        self.assertIn("撤回了一条消息", text)
        self.assertEqual(classify(text)[0], "recall")

    def test_location_and_card_use_attributes(self):
        self.assertEqual(render(48, '<msg><location poiname="腾讯大厦"/></msg>', 0)[0],
                         "[位置] 腾讯大厦")
        self.assertEqual(render(42, '<msg nickname="张三"/>', 0)[0], "[名片] 张三")

    def test_zstd_content(self):
        raw = zstandard.ZstdCompressor().compress(LINK.encode())
        text, _ = render(49, raw, 4)
        self.assertIn("一篇好文章", text)
        self.assertEqual(zstd_decompress(raw), LINK.encode())

    def test_unknown_binary_does_not_crash(self):
        text, _ = render(49, b"\x00\x01\x02", 0)
        self.assertTrue(text)


class PrefixTest(unittest.TestCase):
    def test_strip_when_prefix_matches_sender(self):
        self.assertEqual(strip_group_prefix("wxid_abc:\n今天开会", "wxid_abc"), "今天开会")
        self.assertEqual(strip_group_prefix("wxid_abc: <msg/>", "wxid_abc"), "<msg/>")

    def test_keep_prefix_when_it_is_content(self):
        """别人正文里就写了 "注意:" 时不能当发言人前缀吃掉。"""
        self.assertEqual(strip_group_prefix("注意:\n别迟到", "wxid_abc"), "注意:\n别迟到")


def _build_fake_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER);
        INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (1,'wxid_me',''),(2,'wxid_friend','');
    """)
    con.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT)")
    con.execute("INSERT INTO contact VALUES('wxid_friend','小范','范范')")
    con.commit()
    con.close()


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "message_0.db"
        _build_fake_db(self.db)
        import hashlib
        self.table = "Msg_" + hashlib.md5(b"123@chatroom").hexdigest()
        con = sqlite3.connect(self.db)
        con.execute(f'''CREATE TABLE "{self.table}"(
            local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER,
            real_sender_id INTEGER, create_time INTEGER, sort_seq INTEGER,
            message_content BLOB, WCDB_CT_message_content INTEGER)''')
        rows = [
            (1, "1001", 1, 2, 1700000000, 1, "wxid_friend:\n今天开会", 0),
            (2, "1002", 3, 2, 1700000060, 2, "<msg><img/></msg>", 0),
            (3, "1003", 10000, 0, 1700000120, 3, REVOKE, 0),
        ]
        for r in rows:
            con.execute(f'INSERT INTO "{self.table}" VALUES(?,?,?,?,?,?,?,?)', r)
        con.commit()
        con.close()

    def _collector(self) -> WechatMessageCollector:
        c = WechatMessageCollector({"data_dir": str(self.tmp), "batch": 10,
                                    "chat_allowlist": ["123@chatroom"],
                                    "keys_file": "none.json", "_base": str(self.tmp)})
        # 跳过解密：直接把明文库伪装成快照
        c._snapshot = lambda: c.__class__.__dict__  # type: ignore[assignment]
        from qunyu.collectors.wechat_msg import Snapshot
        c._snapshot = lambda: Snapshot(message_db=self.db, contact_db=None,
                                       own_wxid="wxid_me",
                                       tables={self.table: "123@chatroom"},
                                       names={"123@chatroom": "测试群"},
                                       sender_names={"wxid_friend": "小范"},
                                       senders={2: "wxid_friend"})  # type: ignore[assignment]
        return c

    def test_pull_normalizes_group_messages(self):
        msgs, cur = self._collector().pull({})
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[0].text, "今天开会")
        self.assertEqual(msgs[0].sender_name, "小范")
        self.assertEqual(msgs[0].chat_name, "测试群")
        self.assertEqual(msgs[0].server_id, "1001")
        self.assertEqual(msgs[2].sender_key, "system")
        self.assertEqual(msgs[2].sender_name, "系统消息")
        self.assertEqual(cur["extra"]["tables"][self.table], 3)

    def test_cursor_does_not_replay(self):
        c = self._collector()
        msgs, cur = c.pull({})
        self.assertEqual(len(msgs), 3)
        again, cur2 = c.pull({"extra": cur["extra"]})
        self.assertEqual(again, [])
        self.assertEqual(cur2["extra"]["tables"][self.table], 3)

    def test_allowlist_filters_other_chats(self):
        c = self._collector()
        c.allow = ["别的群"]
        msgs, _ = c.pull({})
        self.assertEqual(msgs, [])


class TestNoConsoleFlash(unittest.TestCase):
    """探测通道不能起控制台子进程。

    曾经的实现是 `subprocess.run(["tasklist", ...])`：窗口化的 exe 没有控制台，
    Windows 会给每个控制台子进程新建一个控制台窗口，表现成"打开程序后
    每隔几秒闪一次黑框"。这个用例把行为钉死——要么不起子进程，
    要么起的时候必须带 CREATE_NO_WINDOW。
    """

    def test_probe_spawns_no_console_process(self):
        import subprocess
        from qunyu.collectors import wechat_local

        spawned: list[tuple] = []
        real = subprocess.run

        def spy(*a, **k):
            spawned.append((a[0] if a else k.get("args"), k.get("creationflags", 0)))
            return real(*a, **k)

        wechat_local._running_cache[0] = 0.0          # 强制真实探测一次
        subprocess.run = spy
        try:
            wechat_local.WeChatLocalCollector._probe_process()
        finally:
            subprocess.run = real

        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        for args, flags in spawned:
            self.assertTrue(flags & no_window, f"{args} 未禁止创建控制台窗口")

    def test_probe_result_is_shared_across_instances(self):
        """同步每 20 秒重建采集器，缓存必须活过实例，否则等于每轮重扫一次盘。"""
        from qunyu.collectors import wechat_local

        wechat_local._probe_cache.clear()
        a = wechat_local.WeChatLocalCollector({"probe_ttl": 30})
        first = a.probe()
        b = wechat_local.WeChatLocalCollector({"probe_ttl": 30})
        second = b.probe()
        self.assertIs(first, second)                   # 同一个对象 = 真的没重算

    def test_probe_ttl_zero_always_recomputes(self):
        """ttl=0 关掉共享缓存（测试与排障用），换实例就必须重新探测。"""
        from qunyu.collectors import wechat_local

        wechat_local._probe_cache.clear()
        a = wechat_local.WeChatLocalCollector({"probe_ttl": 0})
        b = wechat_local.WeChatLocalCollector({"probe_ttl": 0})
        self.assertIsNot(a.probe(), b.probe())


if __name__ == "__main__":
    unittest.main(verbosity=2)
