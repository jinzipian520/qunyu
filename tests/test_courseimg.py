"""courseimg：课程表图片识别结果的解析与排期。"""

from __future__ import annotations

import unittest

from qunyu.courseimg import (
    DEFAULT_WEEKS,
    _json_reply,
    norm_course,
    norm_courses,
    plan_rows,
)


class TestJsonReply(unittest.TestCase):
    def test_bare_json(self):
        self.assertEqual(_json_reply('{"courses":[]}'), {"courses": []})

    def test_fenced(self):
        t = '```json\n{"a":1}\n```'
        self.assertEqual(_json_reply(t), {"a": 1})

    def test_fenced_no_lang(self):
        self.assertEqual(_json_reply('```\n{"a":2}\n```'), {"a": 2})

    def test_wrapped_in_chatter(self):
        t = '好的，识别如下：\n{"a":3}\n以上。'
        self.assertEqual(_json_reply(t), {"a": 3})

    def test_garbage(self):
        self.assertIsNone(_json_reply('完全不是 JSON'))
        self.assertIsNone(_json_reply(''))
        self.assertIsNone(_json_reply('{坏的'))


class TestNormCourse(unittest.TestCase):
    def test_basic(self):
        c = norm_course({"title": "高数", "day": 3, "weeks": [1, 2],
                         "start": "08:00", "end": "09:40", "place": "教一301"})
        self.assertEqual(c["title"], "高数")
        self.assertEqual(c["day"], 3)
        self.assertEqual(c["weeks"], [1, 2])
        self.assertEqual(c["start"], "08:00")
        self.assertEqual(c["end"], "09:40")

    def test_weeks_range_string(self):
        c = norm_course({"title": "x", "day": 1, "weeks": "1-4"})
        self.assertEqual(c["weeks"], [1, 2, 3, 4])

    def test_weeks_multi_range(self):
        c = norm_course({"title": "x", "day": 1, "weeks": "1-2,5-6"})
        self.assertEqual(c["weeks"], [1, 2, 5, 6])

    def test_weeks_odd_even(self):
        # "单周" 之类模型应已展开；只给文字时兜底为空，由 plan_rows 按 1..16 铺
        c = norm_course({"title": "x", "day": 1, "weeks": "单周"})
        self.assertEqual(c["weeks"], [])

    def test_periods_variants(self):
        self.assertEqual(norm_course({"title": "x", "day": 1,
                                      "periods": [3, 4]})["periods"], [3, 4])
        self.assertEqual(norm_course({"title": "x", "day": 1,
                                      "periods": "3-4"})["periods"], [3, 4])

    def test_hhmm_flex(self):
        self.assertEqual(norm_course({"title": "x", "day": 1,
                                      "start": "8:5"})["start"], "08:05")
        self.assertEqual(norm_course({"title": "x", "day": 1,
                                      "start": "8点30"})["start"], "08:30")
        self.assertEqual(norm_course({"title": "x", "day": 1,
                                      "start": "乱写"})["start"], "")

    def test_invalid(self):
        self.assertIsNone(norm_course({"title": "", "day": 1}))
        self.assertIsNone(norm_course({"title": "x", "day": 9}))
        self.assertIsNone(norm_course({"title": "x"}))
        self.assertIsNone(norm_course("不是字典"))

    def test_norm_courses_filters(self):
        out = norm_courses([{"title": "a", "day": 1}, {"bad": 1}, "x"])
        self.assertEqual(len(out), 1)


# 2024-01-01 是周一 → 用它当第 1 周周一，算术最好核对
TERM = 1704038400


def ts_of(week, day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return TERM + (week - 1) * 7 * 86400 + (day - 1) * 86400 + h * 3600 + m * 60


PERIODS = [[1, "08:00", "08:45"], [2, "08:55", "09:40"],
           [3, "10:00", "10:45"], [4, "10:55", "11:40"]]


class TestPlanRows(unittest.TestCase):
    def test_clock_times(self):
        c = norm_course({"title": "高数", "day": 3, "weeks": [1, 2],
                         "start": "08:00", "end": "09:40", "place": "教一301"})
        rows, warns = plan_rows([c], TERM, PERIODS)
        self.assertEqual(warns, [])
        self.assertEqual(len(rows), 2)          # 两周各一条
        self.assertEqual(rows[0]["start_at"], ts_of(1, 3, "08:00"))
        self.assertEqual(rows[0]["end_at"], ts_of(1, 3, "09:40"))
        self.assertEqual(rows[1]["start_at"], ts_of(2, 3, "08:00"))
        self.assertEqual(rows[0]["kind"], "class")
        self.assertEqual(rows[0]["place"], "教一301")

    def test_periods_mapped(self):
        c = norm_course({"title": "英语", "day": 1, "weeks": [5],
                         "periods": [3, 4]})
        rows, _ = plan_rows([c], TERM, PERIODS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["start_at"], ts_of(5, 1, "10:00"))
        self.assertEqual(rows[0]["end_at"], ts_of(5, 1, "11:40"))

    def test_no_weeks_defaults(self):
        c = norm_course({"title": "体育", "day": 5, "start": "14:00", "end": "15:40"})
        rows, _ = plan_rows([c], TERM, PERIODS)
        self.assertEqual(len(rows), DEFAULT_WEEKS)
        self.assertEqual(rows[0]["start_at"], ts_of(1, 5, "14:00"))
        self.assertEqual(rows[-1]["start_at"], ts_of(DEFAULT_WEEKS, 5, "14:00"))

    def test_missing_time_skipped(self):
        c = norm_course({"title": "看不懂的", "day": 2})
        rows, warns = plan_rows([c], TERM, PERIODS)
        self.assertEqual(rows, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("看不懂的", warns[0])

    def test_end_only_start_plus_45(self):
        c = norm_course({"title": "x", "day": 1, "weeks": [1],
                         "start": "19:00"})
        rows, _ = plan_rows([c], TERM, PERIODS)
        self.assertEqual(rows[0]["end_at"] - rows[0]["start_at"], 45 * 60)

    def test_bad_end_treated_as_missing(self):
        c = norm_course({"title": "x", "day": 1, "weeks": [1],
                         "start": "19:00", "end": "18:00"})
        rows, _ = plan_rows([c], TERM, PERIODS)
        self.assertEqual(rows[0]["end_at"] - rows[0]["start_at"], 45 * 60)


if __name__ == "__main__":
    unittest.main()
