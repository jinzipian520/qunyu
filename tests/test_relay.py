"""接龙聚合的单元测试。

这个功能最容易被"看起来对"骗过去：把 29 条快照里的条目加起来得到 800 人，
界面上照样能显示一个数字。所以测试盯的是**数字的来源**：

1. **并集，不是相加**。微信接龙每加一个人就整份重发，同一份名单会出现几十次。
2. **条款不是人名**。带编号的通知混进来，会凭空多出三个"报名的人"。
3. **用户的判断不被重扫覆盖**。关掉的接龙、手工补的人，重扫之后还在。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import relay
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class RelayBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def say(self, text: str, at: int = BASE, chat: str = "26广电2班") -> None:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=at,
            sender_key="user:班长", sender_name="班长")])

    def roster(self, names: list[tuple[str, str]], chat: str = "26广电2班") -> None:
        chat_id = self.store.ensure_chat(f"chat:{chat}", chat)
        aid = self.store.ensure_account()
        c = self.store.conn()
        for wxid, nick in names:
            pid = self.store.ensure_participant(f"wxid:{wxid}", nick, BASE)
            c.execute(
                "INSERT INTO chat_member(chat_id, participant_id, group_nick, is_owner,"
                " last_seen, updated_at) VALUES(?,?,?,0,0,'')"
                " ON CONFLICT(chat_id, participant_id) DO UPDATE SET group_nick=excluded.group_nick",
                (chat_id, pid, nick))
        c.commit()
        del aid


class ParseTest(RelayBase):
    def test_template_row_dropped(self):
        snap = relay.parse("#接龙\n到校的同学接龙\n例 xxx\n\n1. xxx\n2. 温斯冰")
        self.assertIsNotNone(snap)
        self.assertEqual([e["name"] for e in snap["entries"]], ["温斯冰"])

    def test_notice_with_numbered_clauses_is_not_relay(self):
        """一条带编号注意事项的通知，不能被当成接龙。

        真实样本：讲座通知里"1. 23—25级学生入场须携带听讲证 2. 名额共10个"。
        这些是条款，不是报名的人。
        """
        text = ("【讲座通知】\n各位副班:\n本次讲座欢迎报名参加\n"
                "1. 23—25级学生入场须携带听讲证\n"
                "2. 名额共10个\n"
                "3. 请勿无故请假；确需请假须提前报备")
        self.assertIsNone(relay.parse(text))

    def test_signup_without_word_jielong(self):
        snap = relay.parse("报名：\n1. 张三\n2. 李四（13800138000）")
        self.assertIsNotNone(snap)
        self.assertEqual(snap["kind"], "signup")
        self.assertEqual(snap["entries"][1]["name"], "李四")
        self.assertIn("13800138000", snap["entries"][1]["note"])

    def test_single_entry_needs_explicit_marker(self):
        """没有"#接龙"标记时，一条编号不足以断定是接龙。

        "报名：1. 见附件"这种通知只有一条，硬当接龙会生成一份假名单。
        但带 `#接龙` 的可以只有一条——真实数据里第一版常常只有群主自己。
        """
        self.assertIsNone(relay.parse("报名：\n1. 见附件"))
        self.assertIsNotNone(relay.parse("#接龙\n1. 张三"))

    def test_title_strips_prefix(self):
        snap = relay.parse("#接龙确认学生证没有问题\n\n1. 赵雪鸥\n2. 卓紫炫")
        self.assertEqual(snap["title"], "确认学生证没有问题")


class ThreadTest(RelayBase):
    def test_union_not_sum(self):
        """三版快照 → 3 个人，不是 3+2+1=6。"""
        self.say("#接龙\n确认学生证\n\n1. 赵雪鸥", BASE)
        self.say("#接龙\n确认学生证\n\n1. 赵雪鸥\n2. 卓紫炫", BASE + 60)
        self.say("#接龙\n确认学生证\n\n1. 赵雪鸥\n2. 卓紫炫\n3. 唐铭", BASE + 120)
        got = relay.threads(self.store, since_days=30, now=BASE + 3600)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["count"], 3)
        self.assertEqual(got[0]["msgs"], 3)

    def test_concurrent_snapshot_keeps_both(self):
        """同一分钟的两版快照，一版有 A 一版有 B：两个人都要留下。

        只取"最后一条"会丢掉其中一个人——这是并发发送的真实结果。
        """
        self.say("#接龙\n报名\n\n1. 赵雪鸥\n2. 林子涵", BASE)
        self.say("#接龙\n报名\n\n1. 赵雪鸥\n2. 曾冠杰", BASE + 5)
        got = relay.threads(self.store, since_days=30, now=BASE + 3600)
        names = {e["name"] for e in got[0]["entries"]}
        self.assertEqual(names, {"赵雪鸥", "林子涵", "曾冠杰"})

    def test_gap_splits_rounds(self):
        """中断 12 小时以上算新的一轮，不能把两个月前的名单并进来。"""
        self.say("#接龙\n确认学生证\n\n1. 赵雪鸥", BASE)
        self.say("#接龙\n确认学生证\n\n1. 赵雪鸥\n2. 卓紫炫", BASE + 3600)
        self.say("#接龙\n确认学生证\n\n1. 陈语", BASE + 3 * 86400)
        got = relay.threads(self.store, since_days=30, now=BASE + 4 * 86400)
        self.assertEqual(len(got), 2)
        self.assertEqual(sorted(g["count"] for g in got), [1, 2])

    def test_dedupe_stable(self):
        self.say("#接龙\n确认\n\n1. 赵雪鸥", BASE)
        a = relay.threads(self.store, since_days=30, now=BASE + 3600)[0]
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE + 600)
        b = relay.threads(self.store, since_days=30, now=BASE + 3600)[0]
        self.assertEqual(a["dedupe"], b["dedupe"])


class SyncTest(RelayBase):
    def test_sync_is_idempotent(self):
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE)
        first = relay.sync(self.store, force=True, now=BASE + 60)
        self.assertEqual(first["added"], 1)
        second = relay.sync(self.store, force=True, now=BASE + 120)
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["updated"], 0)
        self.assertEqual(relay.listing(self.store)["total"], 1)

    def test_user_changes_survive_rescan(self):
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE)
        relay.sync(self.store, force=True, now=BASE + 60)
        rid = relay.listing(self.store)["rows"][0]["id"]
        relay.set_status(self.store, rid, "closed")
        relay.add_extra(self.store, rid, "王五", "线下报的")
        # 名单又长了一版，重扫
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫\n3. 唐铭", BASE + 120)
        relay.sync(self.store, force=True, now=BASE + 180)
        row = relay.listing(self.store, status="all")["rows"][0]
        self.assertEqual(row["status"], "closed")
        self.assertEqual(row["count"], 4)          # 3 个抽的 + 1 个手工的

    def test_false_positive_dropped_on_rescan(self):
        """识别规则改好之后，上一版误判的接龙要能消失。

        只删没被动过的；关掉或补过人的不算——那是用户的判断。
        """
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE)
        relay.sync(self.store, force=True, now=BASE + 60)
        self.assertEqual(relay.listing(self.store)["total"], 1)
        c = self.store.conn()
        c.execute("DELETE FROM message")           # 消息被清掉
        c.commit()
        out = relay.sync(self.store, force=True, now=BASE + 120)
        self.assertEqual(out["dropped"], 1)
        self.assertEqual(relay.listing(self.store)["total"], 0)

    def test_manual_only_relay_survives(self):
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE)
        relay.sync(self.store, force=True, now=BASE + 60)
        rid = relay.listing(self.store)["rows"][0]["id"]
        relay.add_extra(self.store, rid, "王五")
        self.store.conn().execute("DELETE FROM message")
        self.store.conn().commit()
        out = relay.sync(self.store, force=True, now=BASE + 120)
        self.assertEqual(out["dropped"], 0)


class DetailTest(RelayBase):
    def _one(self) -> int:
        for i, n in enumerate(["赵雪鸥", "卓紫炫", "唐铭"]):
            body = "\n".join(f"{j+1}. {m}" for j, m in
                             enumerate(["赵雪鸥", "卓紫炫", "唐铭"][:i + 1]))
            self.say(f"#接龙\n确认学生证\n\n{body}", BASE + i * 60)
        relay.sync(self.store, force=True, now=BASE + 600)
        return relay.listing(self.store)["rows"][0]["id"]

    def test_missing_uses_roster(self):
        self.roster([("zxy", "20计科3班-赵雪鸥"), ("zzx", "卓紫炫"),
                     ("tm", "唐铭"), ("lh", "李华")])
        d = relay.detail(self.store, self._one())
        self.assertTrue(d["trust"])
        self.assertEqual(d["count"], 3)
        self.assertEqual([m["name"] for m in d["missing"]], ["李华"])
        # 群昵称带班级前缀也要能对上人
        self.assertTrue(any(e["person_id"] for e in d["entries"]))

    def test_missing_not_claimed_without_evidence(self):
        """只有一版快照时不算"谁没报"——证据不足就不猜。"""
        self.say("#接龙\n确认\n\n1. 赵雪鸥\n2. 卓紫炫", BASE)
        relay.sync(self.store, force=True, now=BASE + 60)
        rid = relay.listing(self.store)["rows"][0]["id"]
        self.roster([("a", "赵雪鸥"), ("b", "卓紫炫"), ("c", "李华")])
        d = relay.detail(self.store, rid)
        self.assertFalse(d["trust"])
        self.assertEqual(d["missing"], [])

    def test_extra_add_remove(self):
        rid = self._one()
        self.assertTrue(relay.add_extra(self.store, rid, "王五")["ok"])
        self.assertFalse(relay.add_extra(self.store, rid, "王五")["ok"])
        d = relay.detail(self.store, rid)
        self.assertTrue(any(e["manual"] for e in d["entries"]))
        relay.remove_extra(self.store, rid, "王五")
        d = relay.detail(self.store, rid)
        self.assertFalse(any(e["manual"] for e in d["entries"]))


if __name__ == "__main__":
    unittest.main()
