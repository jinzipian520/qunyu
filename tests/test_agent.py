"""AI 助手的测试。

这块的风险和抽取不一样：抽取错在"认错内容"，助手错在
"没配也装能跑"、"把密钥回传给前端"、"自动化重复触发"。
所以这里钉的是边界，不是措辞。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qunyu.agent import Agent, config_of, is_ready, todo_prompt
from qunyu.config import Config
from qunyu.store import Store


def make(tmp: Path, key: str = "sk-test") -> tuple[Store, Config]:
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({
        "agent": {"base_url": "https://example.com/v1", "api_key": key,
                  "model": "test-model"},
    }), encoding="utf-8")
    return Store(tmp / "t.db"), Config.load(cfg_path)


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        conf = config_of(Config(data={}))
        self.assertTrue(conf["base_url"].startswith("https://"))
        self.assertEqual(conf["api_key"], "")

    def test_ready_needs_key(self):
        self.assertFalse(is_ready({"base_url": "u", "api_key": "", "model": "m"}))
        self.assertTrue(is_ready({"base_url": "u", "api_key": "k", "model": "m"}))

    def test_save_writes_back_to_same_file(self):
        # 不写回原路径的话，exe 目录下的配置会被 ROOT/config.json 盖掉
        tmp = Path(tempfile.mkdtemp())
        store, cfg = make(tmp)
        ag = Agent(store, cfg)
        ag.save_config({"api_key": "sk-new"})
        saved = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["agent"]["api_key"], "sk-new")

    def test_key_never_returned(self):
        tmp = Path(tempfile.mkdtemp())
        store, cfg = make(tmp, key="sk-secret-9876")
        st = Agent(store, cfg).status()
        self.assertTrue(st["configured"])
        self.assertNotIn("secret", json.dumps(st))
        self.assertIn("9876", st["key_hint"])       # 只给尾巴，方便确认是哪把


class TestPrompt(unittest.TestCase):
    def test_single_todo_has_due_and_chat(self):
        p = todo_prompt([{"text": "交思政小论文", "due_at": 1796745540,
                          "chat_name": "26广电2班", "owner": "所有人"}], "do")
        self.assertIn("交思政小论文", p)
        self.assertIn("截止", p)
        self.assertIn("26广电2班", p)
        self.assertIn("帮我完成", p)

    def test_many_todos_numbered(self):
        p = todo_prompt([{"text": "甲"}, {"text": "乙"}, {"text": "丙"}], "plan")
        self.assertIn("一共 3 件", p)
        self.assertIn("1. 甲", p)
        self.assertIn("3. 丙", p)
        self.assertIn("排个先后", p)

    def test_context_appended_and_capped(self):
        p = todo_prompt([{"text": "甲"}], "do", "原文" * 2000)
        self.assertIn("原消息", p)
        self.assertLess(len(p), 3000)

    def test_unknown_mode_falls_back(self):
        p = todo_prompt([{"text": "甲"}], "nonsense")
        self.assertIn("帮我完成", p)


class TestRun(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store, self.cfg = make(self.tmp)
        self.agent = Agent(self.store, self.cfg)
        c = self.store.conn()
        self.chat_id = self.store.ensure_chat("chat:a", "某群")
        c.execute("INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
                  " status, dedupe, evidence, created_at)"
                  " VALUES(?,NULL,'交材料','',?,'normal','open','d1','',?)",
                  (self.chat_id, int(time.time()) + 3600, "2026-12-08T10:00:00+08:00"))
        c.commit()
        self.tid = int(c.execute("SELECT id FROM todo").fetchone()["id"])

    def _wait(self, run_id, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            r = self.agent.get_run(run_id)
            if r and r["status"] != "running":
                return r
            time.sleep(0.02)
        return self.agent.get_run(run_id)

    def test_no_key_refuses(self):
        self.cfg.data["agent"]["api_key"] = ""
        r = self.agent.run_todos([self.tid])
        self.assertFalse(r["ok"])
        self.assertIn("API Key", r["detail"])

    def test_run_records_prompt_and_output(self):
        with patch("qunyu.agent.chat", return_value=("先写提纲，再补数据。", "")):
            r = self.agent.run_todos([self.tid], "plan")
            self.assertTrue(r["ok"])
            row = self._wait(r["run_id"])
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["output"], "先写提纲，再补数据。")
        self.assertIn("交材料", row["prompt"])       # 提示词留痕，能复现
        self.assertEqual(row["model"], "test-model")

    def test_error_is_stored(self):
        with patch("qunyu.agent.chat", return_value=("", "密钥不对或已失效（401）。")):
            r = self.agent.run_todos([self.tid])
            row = self._wait(r["run_id"])
        self.assertEqual(row["status"], "error")
        self.assertIn("401", row["error"])

    def test_missing_todo(self):
        r = self.agent.run_todos([999999])
        self.assertFalse(r["ok"])

    def test_caps_batch_size_at_http_layer(self):
        # 20 条上限在 server 层，这里只确认 20 条以内都能拼出来
        c = self.store.conn()
        for i in range(3):
            c.execute("INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
                      " status, dedupe, evidence, created_at)"
                      " VALUES(?,NULL,?,'',NULL,'normal','open',?,'',?)",
                      (self.chat_id, f"第{i}件", f"x{i}", "2026-12-08T10:00:00+08:00"))
        c.commit()
        ids = [int(r["id"]) for r in c.execute("SELECT id FROM todo")]
        with patch("qunyu.agent.chat", return_value=("好", "")):
            r = self.agent.run_todos(ids, "brief")
            self.assertTrue(r["ok"])
            row = self._wait(r["run_id"])
        self.assertIn("4 件", row["prompt"])


class TestRules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store, self.cfg = make(self.tmp)
        self.agent = Agent(self.store, self.cfg)

    def test_create_and_list(self):
        r = self.agent.save_rule({"name": "早八", "prompt": "列清单",
                                  "trigger": "daily", "at_hour": 8, "scope": "today"})
        self.assertTrue(r["ok"])
        rules = self.agent.rules()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["name"], "早八")

    def test_prompt_required(self):
        self.assertFalse(self.agent.save_rule({"name": "空", "prompt": "  "})["ok"])

    def test_bad_values_clamped(self):
        self.agent.save_rule({"name": "x", "prompt": "y", "trigger": "nope",
                              "at_hour": 99, "scope": "nope"})
        r = self.agent.rules()[0]
        self.assertEqual(r["trigger"], "daily")
        self.assertEqual(r["at_hour"], 23)
        self.assertEqual(r["scope"], "today")

    def test_update_and_delete(self):
        rid = self.agent.save_rule({"name": "a", "prompt": "b"})["id"]
        self.agent.save_rule({"id": rid, "name": "改过", "prompt": "b2"})
        self.assertEqual(self.agent.rules()[0]["name"], "改过")
        self.assertTrue(self.agent.delete_rule(rid)["ok"])
        self.assertEqual(self.agent.rules(), [])

    def test_due_rules_only_at_hour(self):
        import datetime
        self.agent.save_rule({"name": "早八", "prompt": "x", "trigger": "daily",
                              "at_hour": 8})
        eight = datetime.datetime(2026, 12, 9, 8, 5).timestamp()
        nine = datetime.datetime(2026, 12, 9, 9, 5).timestamp()
        self.assertEqual(len(self.agent.due_rules(eight)), 1)
        self.assertEqual(len(self.agent.due_rules(nine)), 0)

    def test_due_rules_not_twice_in_same_hour(self):
        # 同步循环 20 秒醒一次，不记"这小时跑过了"就会连发三遍
        import datetime
        rid = self.agent.save_rule({"name": "早八", "prompt": "x",
                                    "trigger": "daily", "at_hour": 8})["id"]
        t = datetime.datetime(2026, 12, 9, 8, 1).timestamp()
        self.assertEqual(len(self.agent.due_rules(t)), 1)
        self.agent.mark_ran(rid, t)
        self.assertEqual(len(self.agent.due_rules(t + 1200)), 0)
        # 第二天同一时刻要能再跑
        self.assertEqual(len(self.agent.due_rules(t + 86400)), 1)

    def test_manual_rules_never_auto_run(self):
        import datetime
        self.agent.save_rule({"name": "手动", "prompt": "x", "trigger": "manual",
                              "at_hour": 8})
        t = datetime.datetime(2026, 12, 9, 8, 5).timestamp()
        self.assertEqual(self.agent.due_rules(t), [])

    def test_disabled_rules_skipped(self):
        import datetime
        rid = self.agent.save_rule({"name": "停", "prompt": "x",
                                    "trigger": "daily", "at_hour": 8})["id"]
        self.agent.save_rule({"id": rid, "name": "停", "prompt": "x",
                              "trigger": "daily", "at_hour": 8, "enabled": False})
        t = datetime.datetime(2026, 12, 9, 8, 5).timestamp()
        self.assertEqual(self.agent.due_rules(t), [])


class TestProbe(unittest.TestCase):
    """「已保存」不等于「能用」。这个按钮存在的意义就是别让人猜。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.cfg = make(Path(self.tmp.name))
        self.agent = Agent(self.store, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_ok_path_reports_latency_and_reply(self):
        with patch("qunyu.agent.chat", return_value=("可用", "")):
            r = self.agent.probe()
        self.assertTrue(r["ok"])
        self.assertEqual(r["reply"], "可用")
        self.assertGreaterEqual(r["ms"], 0)
        self.assertNotIn("hint", r)

    def test_error_path_carries_hint(self):
        with patch("qunyu.agent.chat",
                   return_value=("", "密钥不对或已失效（401）。检查一下 API Key。")):
            r = self.agent.probe()
        self.assertFalse(r["ok"])
        self.assertIn("Key", r["hint"])

    def test_form_values_override_saved_config(self):
        seen = {}

        def fake(conf, messages, timeout=90):
            seen.update(conf)
            return "可用", ""

        with patch("qunyu.agent.chat", side_effect=fake):
            self.agent.probe({"base_url": "https://apihub.agnes-ai.cn/v1",
                              "model": "agnes-3.0-flash"})
        self.assertEqual(seen["base_url"], "https://apihub.agnes-ai.cn/v1")
        self.assertEqual(seen["model"], "agnes-3.0-flash")
        # 表单没填密钥时沿用已存的，不能因为留空就变成"没配"
        self.assertEqual(seen["api_key"], "sk-test")

    def test_blocked_international_host_points_at_cn_mirror(self):
        with patch("qunyu.agent.chat",
                   return_value=("", "连不上 https://x/chat/completions。检查网络。")):
            r = self.agent.probe({"base_url": "https://apihub.agnes-ai.com/v1"})
        self.assertIn("api.agnes-ai.cn", r["hint"])

    def test_apihub_cn_is_international_gateway(self):
        """apihub.agnes-ai.cn 套着 .cn 域名，其实是国际站网关，不认国内站的 Key。"""
        with patch("qunyu.agent.chat",
                   return_value=("", "密钥不对或已失效（401）。检查一下 API Key。")):
            r = self.agent.probe({"base_url": "https://apihub.agnes-ai.cn/v1"})
        self.assertIn("api.agnes-ai.cn", r["hint"])
        self.assertIn("国际站", r["hint"])


if __name__ == "__main__":
    unittest.main()
