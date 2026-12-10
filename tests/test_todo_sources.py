"""待办来源屏蔽的测试。

待办和日程各有一份屏蔽名单：只发作业不排日程的群、只排日程不发作业的群
都真实存在，用一份名单管两件事会互相误伤。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu.config import Config
from qunyu.enrich import Enricher
from qunyu.store import RawMessage, Store


def _mk(tmp: Path, enrich: dict) -> tuple[Store, Enricher]:
    cfg = Config(data={"db_path": str(tmp / "t.db")}, base=tmp)
    cfg.data["enrich"] = {"enabled": True, "batch": 100, "todo_max_age_days": 60,
                          "files": {"enabled": False}, **enrich}
    store = Store(tmp / "t.db")
    return store, Enricher(store, cfg)


class TestTodoMuted(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.now = int(datetime.datetime.now().timestamp())

    def _seed(self, store: Store):
        store.insert_messages([
            # A群：既有日程也有待办
            RawMessage(chat_key="chat:A", chat_name="A群",
                       text="明天下午3点开会，地点教三201。作业周五前提交，截止时间为23:59",
                       sent_at=self.now - 3600, sender_key="u:1", sender_name="甲", source="t"),
            # 作业群：只有待办（"作业"这类词本身不构成日程）
            RawMessage(chat_key="chat:B", chat_name="作业群",
                       text="本周五前交作业，截止时间为23:59",
                       sent_at=self.now - 3500, sender_key="u:2", sender_name="乙", source="t"),
        ])

    def test_todo_muted_only_affects_todos(self):
        """屏蔽某群的待办，不该把它连带从日程里摘掉。"""
        store, en = _mk(self.tmp, {"todo": {"muted_chats": ["A群"]}})
        self._seed(store)
        en.run(limit=100, files_limit=0)
        # 待办：A群被屏蔽，一条都不该有
        todos = store.list_todos(status=None, limit=50)
        self.assertFalse([t for t in todos if t["chat_name"] == "A群"], todos)
        # 日程：不受待办名单影响，开会还在
        rows = store.schedule(self.now - 86400, self.now + 7 * 86400)
        self.assertTrue(any("开会" in r["title"] for r in rows), rows)

    def test_schedule_muted_only_affects_events(self):
        """屏蔽某群的日程，不该把它的待办一起清掉。

        这里显式写 `todo.muted_chats: []`——不写的话会走"老配置继承日程
        名单"的兼容分支，那是另一条测试的事。
        """
        store, en = _mk(self.tmp, {"schedule": {"muted_chats": ["A群"]},
                                   "todo": {"muted_chats": []}})
        self._seed(store)
        en.run(limit=100, files_limit=0)
        rows = store.schedule(self.now - 86400, self.now + 7 * 86400)
        self.assertFalse([r for r in rows if "开会" in r["title"]], rows)
        todos = store.list_todos(status=None, limit=50)
        self.assertTrue([t for t in todos if t["chat_name"] == "A群"], todos)

    def test_legacy_inherit_blocks_both(self):
        """老配置没单独配过待办：沿用日程那份，两样一起屏蔽（升级不改行为）。"""
        store, en = _mk(self.tmp, {"schedule": {"muted_chats": ["A群"]}})
        self._seed(store)
        en.run(limit=100, files_limit=0)
        rows = store.schedule(self.now - 86400, self.now + 7 * 86400)
        self.assertFalse([r for r in rows if "开会" in r["title"]], rows)
        self.assertFalse([t for t in store.list_todos(status=None, limit=50)
                          if t["chat_name"] == "A群"], "老配置下待办也应被屏蔽")

    def test_legacy_config_inherits_schedule_list(self):
        """老配置里没有 todo.muted_chats，应沿用日程那份，升级后行为不变。"""
        store, en = _mk(self.tmp, {"schedule": {"muted_chats": ["广告群"]}})
        self.assertEqual(en.todo_muted, {"广告群"})
        self.assertEqual(en.muted_chats, {"广告群"})

    def test_explicit_empty_todo_list_is_respected(self):
        """显式写了空列表就是"不屏蔽"，不能再回头继承日程的。"""
        store, en = _mk(self.tmp, {"schedule": {"muted_chats": ["广告群"]},
                                   "todo": {"muted_chats": []}})
        self.assertEqual(en.todo_muted, set())
        self.assertEqual(en.muted_chats, {"广告群"})

    def test_blank_names_ignored(self):
        store, en = _mk(self.tmp, {"todo": {"muted_chats": ["", "  ", "真群"]}})
        self.assertEqual(en.todo_muted, {"真群"})


class TestTodoSourcesQuery(unittest.TestCase):
    def test_sources_grouped_by_chat(self):
        tmp = Path(tempfile.mkdtemp())
        store = Store(tmp / "t.db")
        cid_a = store.ensure_chat("chat:A", "A群")
        cid_b = store.ensure_chat("chat:B", "广告群")
        c = store.conn()
        for i, (cid, status) in enumerate([(cid_a, "open"), (cid_a, "done"), (cid_b, "open")]):
            c.execute(
                "INSERT INTO todo(chat_id,message_id,text,dedupe,created_at,status)"
                " VALUES(?,NULL,?,?,?,'" + status + "')",
                (cid, f"任务{i}", f"td{i}", "2026-12-08T10:00:00+08:00"))
        c.commit()
        by_name = {s["chat_name"]: s for s in store.todo_sources()}
        self.assertEqual(by_name["A群"]["n"], 2)
        self.assertEqual(by_name["A群"]["open_n"], 1)
        self.assertEqual(by_name["广告群"]["n"], 1)


class TestSetTodoSources(unittest.TestCase):
    """保存屏蔽名单：配置落盘 + 运行中的 enricher 立即生效 + 清掉已抽的待办。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.now = int(datetime.datetime.now().timestamp())
        self.store = Store(self.tmp / "t.db")
        self.store.insert_messages([
            RawMessage(chat_key="chat:B", chat_name="广告群",
                       text="本周五前交作业，截止时间为23:59",
                       sent_at=self.now - 3600, sender_key="u:2", sender_name="乙", source="t"),
        ])

    def _api(self, data: dict):
        from qunyu.server import Api

        class _Cfg:
            def __init__(self, d):
                self.data = d
                self.saved = 0

            def save(self):
                self.saved += 1

        class _En:
            def __init__(self):
                self.todo_muted = set()
                self.muted_chats = set()

            def pending(self):
                return 0

        class _Svc:
            def __init__(self, cfg, en):
                self.cfg = cfg
                self.enricher = en

        api = Api.__new__(Api)
        cfg = _Cfg(data)
        en = _En()
        api.service = _Svc(cfg, en)
        api.enricher = en
        api.store = self.store
        api._prev_muted = set()
        api._prev_todo_muted = set()
        return api, cfg, en

    def test_save_persists_and_applies(self):
        api, cfg, en = self._api({"enrich": {"schedule": {"muted_chats": ["别的群"]}}})
        en.todo_muted = {"广告群"}
        r = api.set_todo_sources({"muted": ["广告群"]})
        self.assertTrue(r["ok"])
        self.assertEqual(cfg.data["enrich"]["todo"]["muted_chats"], ["广告群"])
        self.assertEqual(cfg.saved, 1)
        self.assertEqual(en.todo_muted, {"广告群"})
        # 日程那份不能被顺手改掉
        self.assertEqual(cfg.data["enrich"]["schedule"]["muted_chats"], ["别的群"])

    def test_save_clears_open_todos_of_muted_chat(self):
        # 先让这个群有一条未完成待办
        c = self.store.conn()
        cid = self.store.ensure_chat("chat:B", "广告群")
        c.execute("INSERT INTO todo(chat_id,message_id,text,dedupe,created_at,status)"
                  " VALUES(?,NULL,'交作业','tdX','2026-12-08T10:00:00+08:00','open')", (cid,))
        c.commit()
        api, cfg, en = self._api({"enrich": {}})
        api.set_todo_sources({"muted": ["广告群"]})
        left = self.store.conn().execute(
            "SELECT COUNT(*) n FROM todo WHERE chat_id=?", (cid,)).fetchone()["n"]
        self.assertEqual(left, 0)

    def test_unmute_marks_messages_for_rescan(self):
        api, cfg, en = self._api({"enrich": {"todo": {"muted_chats": ["广告群"]}}})
        api._prev_todo_muted = {"广告群"}
        api.set_todo_sources({"muted": []})
        n = self.store.conn().execute(
            "SELECT COUNT(*) n FROM message WHERE enriched=0").fetchone()["n"]
        self.assertGreaterEqual(n, 1)

    def test_reading_falls_back_to_schedule_list(self):
        api, cfg, en = self._api({"enrich": {"schedule": {"muted_chats": ["广告群"]}}})
        d = api.todo_sources()
        self.assertEqual(d["muted"], ["广告群"])


if __name__ == "__main__":
    unittest.main()
