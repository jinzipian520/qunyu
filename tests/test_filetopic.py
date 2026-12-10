"""文件内容分类的单元测试。

规则型分类最怕"改一个词就把一整类分错"，所以每个用例都钉住一条真实场景：
文件名定调、文件名截断靠正文补、文种压过题材、分不清就归其他。
用例里的文件名全部来自真实资料库，不是编的。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from qunyu.filetopic import LABELS, FileTopics, classify, label_of
from qunyu.store import RawMessage, Store


class TestClassifyByTitle(unittest.TestCase):
    def test_list_beats_event(self):
        """文件名里的"名单"比正文里出现的"比赛"更可信。"""
        for name in (
            "11月29日辩论赛观众名单.xlsx",
            "1.第五届“厚德杯”主题征文比赛获奖名单.pdf",
            "2026广师大河源校区文传院校运会裁判名单.xlsx",
        ):
            topic, score, _ = classify(name, "比赛 活动 讲座 大赛 主办单位")
            self.assertEqual(topic, "list", name)
            self.assertGreaterEqual(score, 3)

    def test_form_beats_event(self):
        """"招新报名表"里既有"招新"也有"报名表"，文种是报名表。"""
        for name in (
            "2026年“艺·塑”创新实践中心招新报名表.zip",
            "国旗护卫队招新报名表.docx",
            "第五届“国风雅韵”中华古诗词音乐作品大赛报名表.docx",
        ):
            self.assertEqual(classify(name, "")[0], "form", name)

    def test_notice_beats_event(self):
        self.assertEqual(
            classify("关于举办第四届旅游院校旅游产品策划大赛的通知.pdf", "")[0], "notice")

    def test_proof(self):
        self.assertEqual(classify("第四届全国大学生职业规划大赛院赛获奖.pdf", "")[0], "proof")
        self.assertEqual(classify("公假条.pdf", "")[0], "proof")
        self.assertEqual(classify("2026文学与传媒学院院运会运动员参赛证明.docx", "")[0], "proof")

    def test_summary_table_is_list_not_event(self):
        """"XX大赛决赛选手信息汇总表"是名单，不能因为"大赛""决赛"就归活动。"""
        self.assertEqual(
            classify("心理科普短视频大赛决赛选手信息汇总表(动画赛道).xlsx", "")[0], "list")

    def test_long_word_wins_over_substring(self):
        # "报名表"先吃掉"报名表"这段，就不会再被"报名"二次计分
        self.assertEqual(classify("XX活动报名表.docx", "")[0], "form")

    def test_guide_and_study(self):
        self.assertEqual(classify("教务系统照片提交、修改和审核操作指引.pdf", "")[0], "guide")
        self.assertEqual(classify("2.2026-2027学年学生体育选项课课表(1).xlsx", "")[0], "study")
        self.assertEqual(classify("《个人自传》格式要求.docx", "")[0], "study")

    def test_script(self):
        self.assertEqual(classify("那扇门_分镜头脚本(1).docx", "")[0], "script")
        self.assertEqual(classify("明天八点-分镜表.docx", "")[0], "script")

    def test_event(self):
        self.assertEqual(classify("2026文学与传媒学院学生运动会策划书.pdf", "")[0], "event")
        self.assertEqual(classify("初见·同行·共成长——2026级新生团体心理辅导方案.pptx", "")[0],
                         "event")


class TestClassifyByBody(unittest.TestCase):
    def test_truncated_name_falls_back_to_body(self):
        """微信会把长文件名截断，正文第一行还留着完整标题。"""
        name = "第四届全国大学生职业规划大赛广东技术师范大学文学与传.pdf"
        text = "文学与传媒学院\n【第四届全国大学生职业规划大赛院赛】观众证明\n以下同学于……"
        self.assertEqual(classify(name, text)[0], "proof")

    def test_name_without_info(self):
        # 哈希文件名，只能靠正文
        self.assertEqual(
            classify("e32a2429f0d187ff5859d2c00bab829d_2327077568748329793",
                     "心阅梦航团队报名表\n个人信息\n姓名 性别")[0],
            "form")

    def test_list_by_table_shape(self):
        """没有"名单"两个字，但"姓名+学号"并排出现，就是名单。"""
        text = "姓名 院系 专业 学号\n陈小云 教育科学学院 应用心理学 2021085344"
        self.assertEqual(classify("2026-2027学年秋季学期家庭经济困难学生认定情况.xlsx", text)[0],
                         "list")

    def test_course_handout(self):
        self.assertEqual(
            classify("《中国电影史》第七周.pdf", "第四章\n教学内容\n新兴电影运动产生的背景")[0],
            "study")


class TestClassifyOther(unittest.TestCase):
    def test_no_signal_is_other(self):
        for name in ("IMG_2744.MP4", "附件.zip", "Radmin_LAN_2.0.4899.9.exe", "未命名"):
            self.assertEqual(classify(name, "")[0], "other", name)

    def test_blank_name(self):
        self.assertEqual(classify("", "")[0], "other")

    def test_every_label_exists(self):
        for key in LABELS:
            self.assertTrue(label_of(key))
        self.assertEqual(label_of("不存在的类"), "其他")


class TestFileTopicsStore(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.lib = FileTopics(self.store)

    def _msg(self, name, text="", ts=1796000000):
        self.store.insert_messages([RawMessage(
            chat_key="chat:群A", chat_name="群A", text=f"[文件] {name}", sent_at=ts,
            sender_key="user:甲", sender_name="甲", source="test")])
        return self.store.conn().execute(
            "SELECT id FROM attachment WHERE filename=?", (name,)).fetchone()

    def _attach(self, name, path=""):
        self.store.insert_messages([RawMessage(
            chat_key="chat:群A", chat_name="群A", text=f"[文件] {name}", sent_at=1796000000,
            sender_key="user:甲", sender_name="甲", source="test")])
        mid = self.store.conn().execute("SELECT MAX(id) m FROM message").fetchone()["m"]
        self.store.conn().execute(
            "INSERT INTO attachment(message_id, type, filename, size, md5, local_path, is_expired)"
            " VALUES(?,?,?,?,?,?,0)", (mid, "file", name, 10, f"md5-{name}", path))
        return self.store.conn().execute("SELECT MAX(id) i FROM attachment").fetchone()["i"]

    def test_run_writes_topics_and_counts(self):
        self._attach("辩论赛观众名单.xlsx")
        self._attach("新生报名表.docx")
        self._attach("IMG_1.mp4")
        self.assertEqual(self.lib.pending(), 3)

        res = self.lib.run(limit=10)
        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["left"], 0)

        counts = self.lib.counts()
        self.assertEqual(counts["list"], 1)
        self.assertEqual(counts["form"], 1)
        self.assertEqual(counts["other"], 1)

    def test_pending_is_incremental(self):
        self._attach("名单.xlsx")
        self.lib.run(limit=10)
        self.assertEqual(self.lib.pending(), 0)
        self.assertEqual(self.lib.run(limit=10)["scanned"], 0)

    def test_reset_recomputes(self):
        self._attach("名单.xlsx")
        self.lib.run(limit=10)
        self.lib.reset()
        self.assertEqual(self.lib.pending(), 1)

    def test_counts_include_unclassified_as_other(self):
        self._attach("名单.xlsx")
        self._attach("报名表.docx")
        # 还没跑：全部算"其他"，数字才不会和列表条数对不上
        counts = self.lib.counts()
        self.assertEqual(counts["other"], 2)
        self.assertEqual(counts["list"], 0)


if __name__ == "__main__":
    unittest.main()
