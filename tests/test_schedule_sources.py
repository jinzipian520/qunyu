"""日程来源屏蔽的测试。

「来源」= 抽出日程/待办的群。广告群、通知轰炸群抽出来的都是垃圾，
屏蔽后这些群的消息不再参与抽取，界面上可勾选管理。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.enrich import Enricher
from qunyu.store import RawMessage, Store


class TestMutedChats(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(data={"db_path": str(self.tmp / "t.db")}, base=self.tmp)
        self.cfg.data["enrich"] = {
            "enabled": True, "batch": 100, "todo_max_age_days": 60,
            "files": {"enabled": False},
            "schedule": {"muted_chats": ["广告群"]},
        }
        self.store = Store(self.tmp / "t.db")
        now = int(datetime.datetime.now().timestamp())
        self.now = now
        self.store.insert_messages([
            RawMessage(chat_key="chat:A", chat_name="A群",
                       text="明天下午3点开会，地点教三201",
                       sent_at=now - 3600, sender_key="u:1", sender_name="甲", source="t"),
            RawMessage(chat_key="chat:B", chat_name="广告群",
                       text="限时秒杀，明天下午3点开抢，错过再等一年",
                       sent_at=now - 3500, sender_key="u:2", sender_name="乙", source="t"),
        ])
        self.en = Enricher(self.store, self.cfg)

    def test_muted_chat_not_extracted(self):
        self.en.run(limit=100, files_limit=0)
        rows = self.store.schedule(self.now - 86400, self.now + 7 * 86400)
        # 只有 A群 的会抽出来，广告群的"明天下午3点"不该进日程
        titles = [r["title"] for r in rows]
        self.assertTrue(any("开会" in t for t in titles), titles)
        self.assertFalse(any("秒杀" in t or "开抢" in t for t in titles), titles)

    def test_muted_config_loaded(self):
        self.assertIn("广告群", self.en.muted_chats)

    def test_empty_muted_strings_ignored(self):
        cfg = Config(data={"db_path": str(self.tmp / "t2.db")}, base=self.tmp)
        cfg.data["enrich"] = {"schedule": {"muted_chats": ["", "   ", "真实群"]}}
        en = Enricher(self.store, cfg)
        self.assertEqual(en.muted_chats, {"真实群"})


class TestScheduleSourcesQuery(unittest.TestCase):
    def test_sources_grouped_by_chat(self):
        tmp = Path(tempfile.mkdtemp())
        store = Store(tmp / "t.db")
        cid_a = store.ensure_chat("chat:A", "A群")
        cid_b = store.ensure_chat("chat:B", "广告群")
        c = store.conn()
        # 两条事件分别来自两个群
        c.execute(
            "INSERT INTO event(chat_id,message_id,kind,title,start_at,dedupe,created_at,manual)"
            " VALUES(?,NULL,'meeting','会1',100,'d1','2026-12-08T10:00:00+08:00',0)", (cid_a,))
        c.execute(
            "INSERT INTO event(chat_id,message_id,kind,title,start_at,dedupe,created_at,manual)"
            " VALUES(?,NULL,'meeting','会2',200,'d2','2026-12-08T10:00:00+08:00',0)", (cid_a,))
        c.execute(
            "INSERT INTO event(chat_id,message_id,kind,title,start_at,dedupe,created_at,manual)"
            " VALUES(?,NULL,'meeting','会3',300,'d3','2026-12-08T10:00:00+08:00',0)", (cid_b,))
        c.commit()
        srcs = store.schedule_sources()
        by_name = {s["chat_name"]: s["n"] for s in srcs}
        self.assertEqual(by_name["A群"], 2)
        self.assertEqual(by_name["广告群"], 1)


if __name__ == "__main__":
    unittest.main()
