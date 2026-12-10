"""通讯录的单元测试。

这个功能的价值全在"数据干净"上——名字错了、人数错了，后面接龙聚合、
欠账扫描全是错的。所以测试盯三件事：

1. **解析容错**：ext_buffer 是微信内部 protobuf，字节坏了只能少解出几个人，
   绝不能抛异常把整轮同步带崩。
2. **别名不覆盖**：一个人改过三次名，三个名字都要在，不能只剩最后一个。
3. **不误删人**：名册解析退化（少读一批成员）时不能把通讯录删空。
"""

from __future__ import annotations

import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path

from qunyu import people
from qunyu.collectors import wxe_people
from qunyu.store import RawMessage, Store

BASE_TS = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_str(field: int, s: str | bytes) -> bytes:
    raw = s.encode() if isinstance(s, str) else s
    return _pb_varint(field << 3 | 2) + _pb_varint(len(raw)) + raw


def _pb_int(field: int, v: int) -> bytes:
    return _pb_varint(field << 3 | 0) + _pb_varint(v)


def room_blob(members: list[tuple[str, str]]) -> bytes:
    """按微信的实际结构拼一个 ext_buffer：(wxid, 群昵称)。"""
    out = b""
    for wxid, nick in members:
        entry = _pb_str(1, wxid)
        if nick:
            entry += _pb_str(2, nick)
        entry += _pb_int(3, 1)
        entry += _pb_str(4, "wxid_owner")
        out += _pb_str(1, entry)
    return out


class ParseTest(unittest.TestCase):
    def test_normal(self):
        blob = room_blob([("wxid_a", "张三"), ("wxid_b", "3班-李四")])
        got = wxe_people.parse_room_members(blob)
        self.assertEqual([m["wxid"] for m in got], ["wxid_a", "wxid_b"])
        self.assertEqual([m["nick"] for m in got], ["张三", "3班-李四"])

    def test_no_nick_is_fine(self):
        """没设群昵称时 field 2 整个不存在，这是常态，不是坏数据。"""
        got = wxe_people.parse_room_members(room_blob([("wxid_a", "")]))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["nick"], "")

    def test_truncated_keeps_what_it_got(self):
        """半截字节：能解几个算几个，绝不抛异常。"""
        blob = room_blob([("wxid_a", "张三"), ("wxid_b", "李四")])
        for cut in range(1, len(blob)):
            got = wxe_people.parse_room_members(blob[:cut])
            self.assertIsInstance(got, list)
            self.assertLessEqual(len(got), 2)

    def test_garbage_returns_empty(self):
        for junk in (b"\xff\xff\xff", b"\x00\x00", b"not a protobuf"):
            self.assertIsInstance(wxe_people.parse_room_members(junk), list)
        self.assertEqual(wxe_people.parse_room_members(b""), [])

    def test_skips_entry_without_wxid(self):
        blob = _pb_str(1, _pb_str(2, "只有昵称没有号")) + room_blob([("wxid_a", "张三")])
        got = wxe_people.parse_room_members(blob)
        self.assertEqual([m["wxid"] for m in got], ["wxid_a"])

    def test_best_name_order(self):
        c = {"remark": "备注名", "nick": "微信昵称"}
        self.assertEqual(wxe_people.best_name(c, "群昵称"), "群昵称")
        self.assertEqual(wxe_people.best_name(c, ""), "备注名")
        self.assertEqual(wxe_people.best_name({"nick": "微信昵称"}, ""), "微信昵称")
        self.assertEqual(wxe_people.best_name(None, ""), "")


class PeopleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")

    def tearDown(self):
        self.store.close()

    def _say(self, name: str, text: str = "hi", chat: str = "群A",
             ts: int = BASE_TS, sender: str | None = None) -> int:
        self.store.insert_messages([RawMessage(
            chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=ts,
            sender_key=sender or f"wxid_{name}", sender_name=name, source="test")])
        row = self.store.conn().execute(
            "SELECT id FROM participant WHERE wxid_hash=?", (sender or f"wxid_{name}",)).fetchone()
        return int(row["id"]) if row else 0

    def _roster(self, members: list[tuple[str, str]], chat: str = "群A",
                owner: str = "") -> dict:
        return {
            "chat_key": f"chat:{chat}", "chat_name": chat, "owner_key": owner,
            "members": [{"wxid": w, "group_nick": n, "is_owner": 1 if w == owner else 0,
                         "remark": "", "nick": ""} for w, n in members],
        }


class PickNameTest(unittest.TestCase):
    """显示名怎么选，直接决定通讯录好不好用，规则要钉死。"""

    def _slot(self, remark="", nick="", nicks=()):
        return {"remark": remark, "nick": nick, "nicks": list(nicks)}

    def test_remark_wins(self):
        self.assertEqual(
            people._pick_name(self._slot("班长", "小张", ["3班-张三"])), "班长")

    def test_group_nick_beats_wechat_nick(self):
        """认的是群里那个名字，不是他改的微信昵称。"""
        self.assertEqual(
            people._pick_name(self._slot("", "红博堂红木（叶花）", ["宿管亚姨"])),
            "宿管亚姨")

    def test_longer_group_nick_wins(self):
        """带班级前缀的群昵称信息量更大。"""
        self.assertEqual(
            people._pick_name(self._slot("", "", ["张三", "20计科3班-张三"])),
            "20计科3班-张三")

    def test_pure_emoji_nick_skipped(self):
        self.assertEqual(people._pick_name(self._slot("", "小张", ["🍎"])), "小张")

    def test_fallback_to_wxid_when_nothing(self):
        self.assertEqual(people._pick_name(self._slot()), "")


class RosterTest(PeopleBase):
    def test_silent_members_are_added(self):
        """从没发过言的人也要进通讯录——这正是只看消息时漏掉的那批。"""
        people.upsert_roster(self.store, [self._roster(
            [("wxid_talk", "说话的"), ("wxid_quiet", "沉默的")])])
        got = people.listing(self.store, limit=50)
        names = {r["name"] for r in got["rows"]}
        self.assertIn("沉默的", names)
        self.assertEqual(people.stats(self.store)["silent"], 2)

    def test_alias_accumulates_across_renames(self):
        """改名三次，三个名字都要在，不能只剩最后一个。"""
        for nick in ("张三", "3班-张三", "🌸小张"):
            people.upsert_roster(self.store, [self._roster([("wxid_a", nick)])])
        d = people.detail(self.store, people.listing(self.store)["rows"][0]["id"])
        self.assertEqual(d["name"], "🌸小张")
        for old in ("张三", "3班-张三"):
            self.assertIn(old, d["alias"])

    def test_same_person_two_group_nicks(self):
        """同一个人在两个群用两个名字：一个实体，两个身份。"""
        people.upsert_roster(self.store, [
            self._roster([("wxid_a", "20计科3班-张三")], chat="班级群"),
            self._roster([("wxid_a", "三哥")], chat="宿舍群"),
        ])
        got = people.listing(self.store)
        self.assertEqual(got["total"], 1, "同 wxid 不能变成两个人")
        d = people.detail(self.store, got["rows"][0]["id"])
        self.assertEqual(len(d["groups"]), 2)
        nicks = {g["group_nick"] for g in d["groups"]}
        self.assertEqual(nicks, {"20计科3班-张三", "三哥"})

    def test_owner_flag(self):
        people.upsert_roster(self.store, [self._roster(
            [("wxid_a", "班长"), ("wxid_b", "同学")], owner="wxid_a")])
        d = people.detail(self.store, people.listing(self.store)["rows"][0]["id"])
        owner = [g for g in d["groups"] if g["is_owner"]]
        self.assertEqual(len(owner), 1)

    def test_leave_group_removes_link(self):
        people.upsert_roster(self.store, [self._roster(
            [("wxid_a", "甲"), ("wxid_b", "乙"), ("wxid_c", "丙")])])
        people.upsert_roster(self.store, [self._roster([("wxid_a", "甲"), ("wxid_b", "乙")])])
        d = people.detail(self.store, people.listing(self.store, q="丙")["rows"][0]["id"])
        self.assertEqual([g for g in d["groups"] if not g.get("left")], [])

    def test_parse_degradation_does_not_wipe_roster(self):
        """名册突然只剩两个人（解析退化），不能把其余 8 个删掉。

        这是最危险的场景：微信改版后 ext_buffer 少解出一批人，
        如果按差集无脑删，通讯录会一夜之间少一半。
        """
        full = [(f"wxid_{i}", f"成员{i}") for i in range(10)]
        people.upsert_roster(self.store, [self._roster(full)])
        before = people.stats(self.store)["links"]
        people.upsert_roster(self.store, [self._roster(full[:2])])
        after = people.stats(self.store)["links"]
        self.assertEqual(before, after, "人数掉太多时应判定为解析问题，不清理")

    def test_system_pseudo_not_a_person(self):
        people.upsert_roster(self.store, [self._roster(
            [("system", "系统消息"), ("unknown", "未知"), ("wxid_a", "甲")])])
        got = people.listing(self.store)
        names = {r["name"] for r in got["rows"]}
        self.assertEqual(names, {"甲"})

    def test_idempotent(self):
        r = self._roster([("wxid_a", "甲"), ("wxid_b", "乙")])
        people.upsert_roster(self.store, [r])
        first = people.stats(self.store)
        people.upsert_roster(self.store, [r])
        second = people.stats(self.store)
        self.assertEqual(first["links"], second["links"])
        self.assertEqual(first["people"], second["people"])


class ListingTest(PeopleBase):
    def setUp(self):
        super().setUp()
        self._say("张三", sender="wxid_z")
        people.upsert_roster(self.store, [self._roster(
            [("wxid_z", "20计科3班-张三"), ("wxid_l", "李四")])])

    def test_search_by_group_nick(self):
        got = people.listing(self.store, q="20计科")
        self.assertEqual(got["total"], 1)
        self.assertEqual(got["rows"][0]["wxid"], "wxid_z")

    def test_search_by_alias(self):
        """主名是群昵称，但按昵称"张三"也要搜得到。"""
        got = people.listing(self.store, q="张三")
        self.assertGreaterEqual(got["total"], 1)
        self.assertIn("wxid_z", [r["wxid"] for r in got["rows"]])

    def test_search_by_wxid(self):
        got = people.listing(self.store, q="wxid_l")
        self.assertEqual([r["name"] for r in got["rows"]], ["李四"])

    def test_filter_by_chat(self):
        self._say("王五", chat="群B", sender="wxid_w")
        people.upsert_roster(self.store, [self._roster([("wxid_w", "王五")], chat="群B")])
        chat_id = self.store.conn().execute(
            "SELECT id FROM chat WHERE chat_key='chat:群A'").fetchone()["id"]
        got = people.listing(self.store, chat_id=chat_id)
        self.assertEqual({r["wxid"] for r in got["rows"]}, {"wxid_z", "wxid_l"})

    def test_sort_by_msgs(self):
        for i in range(3):
            self._say("李四", sender="wxid_l", ts=BASE_TS + i)
        got = people.listing(self.store, sort="msgs")
        self.assertEqual(got["rows"][0]["wxid"], "wxid_l")

    def test_pinyin_search(self):
        """拼音是备选路径：中文名打不出来时按全拼也能找到。"""
        pid = people.listing(self.store, q="李四")["rows"][0]["id"]
        self.store.conn().execute(
            "UPDATE participant SET pinyin='lisi' WHERE id=?", (pid,))
        self.store.conn().commit()
        got = people.listing(self.store, q="lisi")
        self.assertEqual([r["id"] for r in got["rows"]], [pid])


class RoleTest(PeopleBase):
    def test_set_and_filter(self):
        self._say("班长", sender="wxid_b")
        pid = people.listing(self.store)["rows"][0]["id"]
        self.assertTrue(people.set_role(self.store, pid, "班长"))
        self.assertEqual(people.listing(self.store, role="班长")["total"], 1)
        self.assertEqual(people.roles(self.store), [{"role": "班长", "n": 1}])

    def test_clear_role(self):
        self._say("班长", sender="wxid_b")
        pid = people.listing(self.store)["rows"][0]["id"]
        people.set_role(self.store, pid, "班长")
        people.set_role(self.store, pid, "")
        self.assertEqual(people.listing(self.store, role="班长")["total"], 0)

    def test_missing_person(self):
        self.assertFalse(people.set_role(self.store, 99999, "班长"))


class MergeTest(PeopleBase):
    def test_merge_moves_messages_and_groups(self):
        """同一个人的两个微信号合并：消息和群关系都跟过去，旧行留指不删。"""
        self._say("张三", text="旧号发言", sender="wxid_old", ts=BASE_TS)
        self._say("张三", text="新号发言", sender="wxid_new", ts=BASE_TS + 10)
        people.upsert_roster(self.store, [
            self._roster([("wxid_old", "张三")], chat="群A"),
            self._roster([("wxid_new", "张三")], chat="群B"),
        ])
        old = people.listing(self.store, q="wxid_old")["rows"][0]["id"]
        new = people.listing(self.store, q="wxid_new")["rows"][0]["id"]

        out = people.merge(self.store, keep=new, drop=old)
        self.assertTrue(out["ok"])

        d = people.detail(self.store, new)
        self.assertEqual(d["msgs"], 2, "两个号的消息都要算到这个头上")
        self.assertEqual(len(d["groups"]), 2)
        # 被并的那行不能删：历史消息还挂着它
        row = self.store.conn().execute(
            "SELECT merged_into FROM participant WHERE id=?", (old,)).fetchone()
        self.assertEqual(row["merged_into"], new)
        # 列表里只出现合并后的那个
        self.assertEqual(people.listing(self.store, q="张三")["total"], 1)

    def test_merge_self_rejected(self):
        self._say("甲", sender="wxid_a")
        pid = people.listing(self.store)["rows"][0]["id"]
        self.assertFalse(people.merge(self.store, keep=pid, drop=pid)["ok"])

    def test_merge_missing(self):
        self.assertFalse(people.merge(self.store, keep=1, drop=99999)["ok"])


class ContactDbTest(unittest.TestCase):
    """真实结构的小号 contact.db：验证列缺失时不崩、备注昵称分开取。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "contact.db"
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT,"
                    " alias TEXT, quan_pin TEXT, pin_yin_initial TEXT)")
        con.execute("INSERT INTO contact VALUES('wxid_a','备注甲','昵称甲','alias_a','beijia','bj')")
        con.execute("INSERT INTO contact VALUES('wxid_b','','昵称乙','','','')")
        con.execute("CREATE TABLE chat_room(username TEXT, owner TEXT, ext_buffer BLOB)")
        con.execute("INSERT INTO chat_room VALUES('1@chatroom','wxid_a',?)",
                    (room_blob([("wxid_a", "群主甲"), ("wxid_b", "")]),))
        con.commit()
        con.close()

    def test_load_contacts_keeps_both_names(self):
        got = wxe_people.load_contacts(self.db)
        self.assertEqual(got["wxid_a"]["remark"], "备注甲")
        self.assertEqual(got["wxid_a"]["nick"], "昵称甲")
        self.assertEqual(got["wxid_a"]["pinyin"], "beijia")

    def test_load_rooms(self):
        got = wxe_people.load_rooms(self.db)
        room = got["1@chatroom"]
        self.assertEqual(room["owner"], "wxid_a")
        self.assertEqual(len(room["members"]), 2)
        self.assertEqual(room["nicks"]["wxid_a"], "群主甲")
        self.assertNotIn("wxid_b", room["nicks"], "没设昵称的人不该进 nicks")

    def test_old_schema_without_columns(self):
        """老版本微信的 contact 表没有 quan_pin 等列，不能崩。"""
        db = self.tmp / "old.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT)")
        con.execute("INSERT INTO contact VALUES('wxid_a','备注甲','昵称甲')")
        con.commit()
        con.close()
        got = wxe_people.load_contacts(db)
        self.assertEqual(got["wxid_a"]["remark"], "备注甲")
        self.assertEqual(got["wxid_a"]["pinyin"], "")

    def test_missing_file(self):
        self.assertEqual(wxe_people.load_contacts(self.tmp / "nope.db"), {})
        self.assertEqual(wxe_people.load_rooms(self.tmp / "nope.db"), {})


if __name__ == "__main__":
    unittest.main()
