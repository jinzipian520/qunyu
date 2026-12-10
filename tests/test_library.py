"""资料库检索 + 两路证据合并的测试。

这一层的价值全在"会不会拿无关文件当证据"上，所以测试的重点不是"能搜到"，
而是这几条：

1. 正文命中要能搜到（file_fts 对中文整段成词，靠它是搜不到的）。
2. 只中一个词块、且文件名也不搭的文件，不能进结果——问"调课通知"时
   不能把《关于…的通知》全捞出来。
3. 拉黑的群、限定的群要生效，和聊天检索同一个口径。
4. 页码要指到真正写了答案的那一页，不能永远给第 1 页。
5. 资料库坏了（表被删、正文为空）不能让问答跟着挂。
"""

from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path

from qunyu import kb, library
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class LibBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "26广电2班",
            sender: str = "班长") -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key=f"user:{sender}", sender_name=sender)])
        return int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])

    def file(self, filename: str, pages: list[str], at: int = BASE,
             chat: str = "26广电2班", expired: bool = False) -> int:
        """塞一条消息 + 一份附件 + 正文，返回 attachment.id。

        正文按页给，`pages` 里第 n 项就是第 n+1 页——页码逻辑靠它验证。
        """
        mid = self.say(f"[文件] {filename}", at=at, chat=chat)
        c = self.store.conn()
        c.execute("INSERT INTO attachment(message_id, type, filename, size, md5,"
                  " local_path, is_expired) VALUES(?,?,?,?,?,?,?)",
                  (mid, "file", filename, 100, "", "/nowhere/x", 1 if expired else 0))
        aid = int(c.execute("SELECT MAX(id) i FROM attachment").fetchone()["i"])
        text = "\n".join(pages)
        c.execute("INSERT INTO file_text(att_id, text, pages, chars, engine, err, at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (aid, text, json.dumps([{"page": i + 1, "text": p}
                                          for i, p in enumerate(pages)], ensure_ascii=False),
                   len(text), "test", "", "2026-12-08"))
        c.commit()
        return aid


class LibrarySearchTest(LibBase):
    def test_body_text_is_searchable(self):
        # 这份文件的正文里写着"申请时间 11 月 1 日—11 月 30 日"，
        # 但文件名里只有"助学工程"——靠文件名是搜不到的。
        self.file("南粤扶残助学工程管理办法.pdf",
                  ["第一章 总则", "1.申请时间：2026年11月1日—11月30日，逾期视为放弃。"])
        docs = library.search(self.store, "助学金申请时间",
                              terms=["助学", "金申", "申请", "请时", "时间"])
        self.assertTrue(docs)
        self.assertEqual(docs[0]["filename"], "南粤扶残助学工程管理办法.pdf")
        # 命中的那一页是第 2 页，不能永远报第 1 页
        self.assertEqual(docs[0]["page"], 2)
        self.assertIn("11月1日", docs[0]["snippet"])

    def test_irrelevant_files_dropped(self):
        # 问"调课通知"，库里只有一堆"关于…的通知"：只中一个词块的不算证据
        for i in range(3):
            self.file(f"关于举办第{i}届大赛的通知.pdf", ["各学院：现将有关事项通知如下。"])
        self.assertEqual(library.search(self.store, "调课通知",
                                        terms=["调课", "课通", "通知"]), [])

    def test_filename_breaks_the_tie(self):
        # 正文里只出现一次"助学"，但文件名就叫《助学金评审办法》：算相关
        self.file("助学金评审办法.docx", ["第一条 为做好助学工作，制定本办法。"])
        self.file("关于举办大赛的通知.pdf", ["各学院：现将有关事项通知如下。"])
        docs = library.search(self.store, "助学金", terms=["助学", "学金"])
        self.assertEqual([d["filename"] for d in docs], ["助学金评审办法.docx"])

    def test_empty_query_returns_nothing(self):
        self.file("通知.pdf", ["内容"])
        self.assertEqual(library.search(self.store, "", terms=[]), [])

    def test_single_char_terms_ignored(self):
        self.file("通知.pdf", ["学"])
        self.assertEqual(library.search(self.store, "学", terms=["学"]), [])

    def test_blocked_chat_excluded(self):
        self.file("助学金名单.xlsx", ["助学金 名单 张三"], chat="家人群")
        docs = library.search(self.store, "助学金", terms=["助学", "学金"],
                              blocked={"chat:家人群"})
        self.assertEqual(docs, [])

    def test_chat_filter(self):
        self.file("助学金名单.xlsx", ["助学金 名单 张三"], chat="26广电2班")
        self.file("助学金名单2.xlsx", ["助学金 名单 李四"], chat="26新闻2班")
        docs = library.search(self.store, "助学金", terms=["助学", "学金"],
                              chat_key="chat:26广电2班")
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["filename"], "助学金名单.xlsx")

    def test_same_file_in_two_chats_listed_once(self):
        self.file("助学金名单.xlsx", ["助学金 名单 张三"], chat="26广电2班")
        self.file("助学金名单.xlsx", ["助学金 名单 张三"], chat="26新闻2班")
        docs = library.search(self.store, "助学金", terms=["助学", "学金"])
        self.assertEqual(len(docs), 1)

    def test_expired_file_still_quoted(self):
        # 源文件被清理了，但正文还在：照样能引用，只是标记 gone
        self.file("助学金名单.xlsx", ["助学金 名单 张三"], expired=True)
        docs = library.search(self.store, "助学金", terms=["助学", "学金"])
        self.assertTrue(docs)
        self.assertTrue(docs[0]["gone"])

    def test_broken_table_returns_empty(self):
        # 资料库表被删了（老库、迁移失败）：检索退化成"没有资料"，不能抛
        self.store.conn().execute("DROP TABLE file_text")
        self.store.conn().commit()
        self.assertEqual(library.search(self.store, "助学金", terms=["助学"]), [])

    def test_stats(self):
        self.file("a.pdf", ["正文"])
        s = library.stats(self.store)
        self.assertEqual(s["files"], 1)
        self.assertGreater(s["chars"], 0)


class MergeTest(LibBase):
    """kb.search 现在同时翻聊天记录和资料库。"""

    def test_search_returns_docs(self):
        self.file("助学金评审办法.docx",
                  ["第一条 申请条件：家庭经济困难，成绩合格。"], chat="26广电2班")
        res = kb.search(self.store, "助学金申请条件", now=BASE)
        self.assertTrue(res["ok"])
        self.assertTrue(res["docs"])
        self.assertEqual(res["docs"][0]["filename"], "助学金评审办法.docx")
        # 答案文本里要能看见文件，不能只写"找到 N 条消息"
        self.assertIn("助学金评审办法.docx", res["answer"])

    def test_docs_only_still_answers(self):
        # 一条相关消息都没有，只有文件：不能回"没找到"。
        # 文件名特意不含查询词，这样 [文件] 占位消息也不会命中聊天检索。
        self.file("附件1.pdf", ["申请条件：家庭经济困难，成绩合格。"])
        res = kb.search(self.store, "申请条件", now=BASE)
        self.assertEqual(res["hits"], [])
        self.assertTrue(res["docs"])
        self.assertIn("资料库", res["answer"])
        self.assertNotIn("都没有找到", res["answer"])

    def test_without_docs_behaves_as_before(self):
        # 显式关掉资料库那一路：行为和改造前完全一致
        self.file("助学金评审办法.docx", ["申请条件：家庭经济困难。"])
        res = kb.search(self.store, "助学金申请条件", now=BASE, with_docs=False)
        self.assertEqual(res["docs"], [])
        self.assertNotIn("资料库", res["answer"])

    def test_entity_in_file_counts_as_covered(self):
        # 点名的人在附件里出现，覆盖度就不能判成 0
        self.file("申请表.xlsx", ["张三 申请表 已交"], chat="26广电2班")
        res = kb.search(self.store, "「张三」的申请表交了吗", now=BASE)
        self.assertIn("张三", " ".join(d["snippet"] for d in res["docs"]))
        self.assertNotIn("张三", res["miss_entities"])

    def test_prompt_carries_files(self):
        self.file("助学金评审办法.docx", ["申请条件：家庭经济困难，成绩合格。"])
        res = kb.search(self.store, "助学金申请条件", now=BASE)
        msgs = kb.prompt_of(res["q"], res["hits"], res.get("intent"),
                            res.get("analysis"), res.get("conflicts"), res["docs"])
        user = msgs[1]["content"]
        self.assertIn("资料库原文", user)
        self.assertIn("[F1]", user)
        self.assertIn("助学金评审办法.docx", user)
        # 系统提示要说清"文件优先"的边界，否则模型会硬套无关文件
        self.assertIn("文件", msgs[0]["content"])

    def test_prompt_without_docs_says_so(self):
        self.say("军训定于12月9日上午11点")
        res = kb.search(self.store, "军训什么时候开始", now=BASE)
        msgs = kb.prompt_of(res["q"], res["hits"], res.get("intent"),
                            res.get("analysis"), res.get("conflicts"), res["docs"])
        self.assertNotIn("资料库原文", msgs[1]["content"])

    def test_validate_accepts_date_from_file(self):
        # 结论里的日期来自文件正文，体检要认，不能判成编造
        self.file("军训手册.pdf", ["军训报到时间：12月9日 11:00 大讲堂"])
        res = kb.search(self.store, "军训报到时间", now=BASE)
        self.assertTrue(res["docs"])
        from qunyu import qa
        v = qa.validate({"conclusion": "12月9日 11:00 在大讲堂报到"},
                        kb._ev_of(res["hits"], res["docs"]),
                        coverage=res["coverage"], conflicts=res["conflicts"],
                        relaxed=res["relaxed"], top_score=0)
        self.assertEqual(v["ungrounded"], [])


class MessageToolTest(LibBase):
    """资料库模式补的那个查聊天记录的工具。"""

    def tools(self):
        from qunyu.aitools import LibraryTools
        return LibraryTools(self.store, None)

    def test_finds_message(self):
        self.say("通知：调课改到周三下午三点")
        txt, refs = self.tools().run("search_messages", {"query": "调课"})
        self.assertIn("调课改到周三", txt)
        self.assertEqual(refs, [])          # 消息不产生文件引用

    def test_file_stubs_skipped(self):
        # [文件] 占位消息不算"聊天记录"，那是附件，走 search_files
        self.file("调课通知.pdf", ["调课安排"])
        txt, _ = self.tools().run("search_messages", {"query": "调课"})
        self.assertIn("没有", txt)

    def test_days_filter(self):
        self.say("去年的调课", at=BASE - 400 * 86400)
        txt, _ = self.tools().run("search_messages", {"query": "调课", "days": 30})
        self.assertIn("没有", txt)

    def test_empty_query(self):
        txt, _ = self.tools().run("search_messages", {"query": " "})
        self.assertIn("空", txt)


if __name__ == "__main__":
    unittest.main()
