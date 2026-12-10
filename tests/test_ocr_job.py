"""按时间段批量识别图片。

三件事要守住：
1. 排任务不阻塞——几千张图不能在一个请求里跑完，只能交给后台线程分批做；
2. 新设备第一次启动**自动认近两周**，而且只做一次（否则每次开机都重认）；
3. 进度能查，界面才知道"认到哪儿了"。
"""

from __future__ import annotations

import datetime
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from qunyu import gallery
from qunyu.service import SyncService
from qunyu.store import Store

NOW = int(datetime.datetime(2026, 12, 10, 16, 0).timestamp())


class RangeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.c = self.store.conn()

    def tearDown(self):
        self.store.close()

    def pic(self, at: int, state: str = "") -> int:
        """造一张待识别的图（真实流程里由 gallery.scan 写入）。"""
        cur = self.c.execute(
            "INSERT INTO gallery_img(source, ref_id, chat_id, chat_key, chat_name,"
            " sender, sent_at, path, filename, bytes, md5, ocr_text, ocr_state,"
            " note, at, fmt, w, h, wx_kind)"
            " VALUES('wx', 0, 1, 'k', '群', '某人', ?, ?, '', 0, '', '', ?, '', '',"
            " 'png', 100, 100, 'high')",
            (at, f"E:/fake/{at}-{state or 'x'}.png", state))
        self.c.commit()
        return int(cur.lastrowid)


class OcrLeftTest(RangeBase):
    def test_counts_only_unrecognised_in_range(self):
        self.pic(NOW - 86400 * 3)                 # 范围内，待识别
        self.pic(NOW - 86400 * 5)
        self.pic(NOW - 86400 * 40)                # 范围外
        self.pic(NOW - 86400 * 2, state="done")   # 已识别
        self.assertEqual(gallery.ocr_left(self.store, NOW - 86400 * 30, NOW), 2)
        self.assertEqual(gallery.ocr_left(self.store), 3)   # 全库不分时间

    def test_ignores_rows_without_file(self):
        """原图不在本机的行认不了，不该算进任务总量。"""
        self.pic(NOW - 86400)
        self.c.execute("UPDATE gallery_img SET path=''")
        self.c.commit()
        self.assertEqual(gallery.ocr_left(self.store, NOW - 86400 * 30, NOW), 0)


class RequestJobTest(RangeBase):
    def _svc(self):
        svc = SyncService.__new__(SyncService)      # 不走 __init__：不启线程、不建 Enricher
        svc.store = self.store
        svc.ocr_job = {"state": "idle", "since": 0, "until": 0, "label": "",
                       "total": 0, "done": 0, "started": 0.0, "err": ""}
        svc._ocr_lock = threading.Lock()
        svc.log_lines = []
        svc.log = lambda line: svc.log_lines.append(line)
        return svc

    def test_request_starts_job(self):
        self.pic(NOW - 86400)
        self.pic(NOW - 86400 * 2)
        svc = self._svc()
        with mock.patch("qunyu.vision.engine", return_value="winps"):
            res = svc.request_ocr(NOW - 86400 * 30, NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 2)
        self.assertEqual(svc.ocr_status()["state"], "running")

    def test_no_engine_refuses(self):
        svc = self._svc()
        with mock.patch("qunyu.vision.engine", return_value=""):
            res = svc.request_ocr(NOW - 86400 * 30, NOW)
        self.assertFalse(res["ok"])
        self.assertIn("OCR", res["detail"])

    def test_second_request_is_rejected_while_running(self):
        """两个任务同时跑会互相抢 ffmpeg（那正是之前图片打不开的原因）。"""
        self.pic(NOW - 86400)
        svc = self._svc()
        with mock.patch("qunyu.vision.engine", return_value="winps"):
            self.assertTrue(svc.request_ocr(NOW - 86400 * 30, NOW)["ok"])
            second = svc.request_ocr(NOW - 86400 * 7, NOW)
        self.assertFalse(second["ok"])
        self.assertIn("在跑", second["detail"])

    def test_nothing_left_marks_done(self):
        svc = self._svc()
        with mock.patch("qunyu.vision.engine", return_value="winps"):
            res = svc.request_ocr(NOW - 86400 * 30, NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 0)
        self.assertEqual(svc.ocr_status()["state"], "done")


class FirstRunTest(unittest.TestCase):
    """新设备第一次跑，自动认近两周——只做一次。"""

    def _svc(self, meta: dict):
        svc = SyncService.__new__(SyncService)
        svc.store = mock.Mock()
        svc.store.meta_get = lambda k, d="": meta.get(k, d)
        svc.store.meta_set = lambda k, v: meta.__setitem__(k, v)
        svc.calls = []
        svc.log = lambda line: None
        svc.request_ocr = lambda since, until, label="": (
            svc.calls.append((since, until, label)) or {"ok": True})
        return svc

    def test_first_run_schedules_two_weeks(self):
        meta: dict = {}
        svc = self._svc(meta)
        with mock.patch("qunyu.service.time.time", return_value=NOW):
            svc._first_ocr()
        self.assertEqual(len(svc.calls), 1)
        since, until, label = svc.calls[0]
        self.assertEqual(until - since, 15 * 86400)      # 14 天 + 当天
        self.assertIn("两周", label)
        self.assertEqual(meta.get("ocr_warm_done"), str(NOW))

    def test_failed_request_does_not_mark_done(self):
        """没排上就不能打标记——否则以后每次启动都跳过，永远认不了。"""
        meta: dict = {}
        svc = self._svc(meta)
        svc.request_ocr = lambda since, until, label="": (
            {"ok": False, "detail": "本机没有 OCR 引擎"})
        svc._first_ocr()
        self.assertNotIn("ocr_warm_done", meta)

    def test_second_run_does_nothing(self):
        meta = {"ocr_warm_done": "1"}
        svc = self._svc(meta)
        svc._first_ocr()
        self.assertEqual(svc.calls, [])


class RangeArgsTest(unittest.TestCase):
    """接口把 "2026-11-10" 这种日期换成时间戳，且包含结束那一天。"""

    def test_end_day_is_inclusive(self):
        from qunyu.server import Api
        api = Api.__new__(Api)
        api.store = mock.Mock()
        api.service = mock.Mock()
        api.service.request_ocr.return_value = {"ok": True, "total": 0}
        with mock.patch("qunyu.gallery.stats", return_value={}):
            api.gallery_ocr_range({"since": "2026-11-10", "until": "2026-11-12"})
        since, until, _label = api.service.request_ocr.call_args[0]
        d0 = datetime.datetime.fromtimestamp(since)
        d1 = datetime.datetime.fromtimestamp(until)
        self.assertEqual((d0.year, d0.month, d0.day), (2026, 11, 10))
        # 结束日 11-12 整天都算，所以上界是 11-13 零点
        self.assertEqual((d1.year, d1.month, d1.day), (2026, 11, 13))

    def test_reversed_range_is_rejected(self):
        from qunyu.server import Api
        api = Api.__new__(Api)
        api.store = mock.Mock()
        api.service = mock.Mock()
        res = api.gallery_ocr_range({"since": "2026-12-10", "until": "2026-11-01"})
        self.assertFalse(res["ok"])
        self.assertIn("晚于", res["detail"])


if __name__ == "__main__":
    unittest.main()
