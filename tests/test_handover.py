"""交接包的单元测试。

交接包会离开这台电脑，所以两件事必须钉死：

1. **内容对得上**：成员、待办、日程的条数要和库里一致。
2. **不能带进 HTML 注入**：群名里有 `<script>` 时，打开 README 不能执行它。

另外文件复制有上限——一个班几个 G 的材料全拷进去，下一任打开也会放弃。
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

from qunyu import handover
from qunyu.store import RawMessage, Store

BASE = int(datetime.datetime(2026, 12, 8, 10, 0).timestamp())


class HandoverBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        self.out = self.tmp / "AI生成"
        self.out.mkdir()
        self.chat = "chat:A"
        self.store.ensure_chat(self.chat, "26广电2班")

    def tearDown(self):
        self.store.close()

    def member(self, wxid: str, name: str, nick: str = "", role: str = "") -> None:
        pid = self.store.ensure_participant(f"wxid:{wxid}", name, BASE)
        c = self.store.conn()
        c.execute(
            "INSERT INTO chat_member(chat_id, participant_id, group_nick, is_owner,"
            " last_seen, updated_at) VALUES(?,?,?,0,0,'')"
            " ON CONFLICT(chat_id, participant_id) DO UPDATE SET group_nick=excluded.group_nick",
            (self.store.ensure_chat(self.chat, "26广电2班"), pid, nick))
        if role:
            c.execute("UPDATE participant SET role=? WHERE id=?", (role, pid))
        c.commit()

    def todo_in(self, text: str, due: int | None, owner: str = "") -> None:
        """把手待办挂在这个群下。

        用 store.add_todo 会落到「我添加的」那个虚拟群，而按群导出的交接包
        不该包含它——所以直接插库，模拟"从群里抽出来的待办"。
        """
        c = self.store.conn()
        chat_id = self.store.ensure_chat(self.chat, "26广电2班")
        c.execute(
            "INSERT INTO todo(chat_id, message_id, text, owner, due_at, priority,"
            " status, dedupe, evidence, created_at, manual)"
            " VALUES(?,NULL,?,?,?,'normal','open',?,'','2026-12-08 10:00:00',0)",
            (chat_id, text, owner, due, f"t{text}"))
        c.commit()

    def event_in(self, title: str, at: int, kind: str = "meeting") -> None:
        c = self.store.conn()
        chat_id = self.store.ensure_chat(self.chat, "26广电2班")
        c.execute(
            "INSERT INTO event(chat_id, message_id, kind, title, start_at, end_at,"
            " all_day, place, repeat, weekday, dedupe, created_at, manual)"
            " VALUES(?,NULL,?,?,?,NULL,0,'','',NULL,?,'2026-12-08 10:00:00',0)",
            (chat_id, kind, title, at, f"e{title}"))
        c.commit()

    def attach(self, filename: str, content: bytes, with_path: bool = True) -> int:
        self.store.insert_messages([RawMessage(
            chat_key=self.chat, chat_name="26广电2班", text=f"[文件] {filename}",
            sent_at=BASE, sender_key="user:a", sender_name="班长",
            filename=filename)])
        mid = int(self.store.conn().execute(
            "SELECT MAX(id) i FROM message").fetchone()["i"])
        local = ""
        if with_path:
            p = self.tmp / "src" / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
            local = str(p)
        c = self.store.conn()
        cur = c.execute(
            "INSERT INTO attachment(message_id, type, filename, size, md5, local_path,"
            " is_expired) VALUES(?, 'file', ?, ?, ?, ?, 0)",
            (mid, filename, len(content), "x" * 32, local))
        c.commit()
        return int(cur.lastrowid)


class BuildTest(HandoverBase):
    def test_writes_readme_and_csvs(self):
        self.member("a", "赵雪鸥", "20计科3班-赵雪鸥", "班长")
        self.member("b", "卓紫炫")
        self.todo_in("收齐材料", BASE + 86400, "班长")
        self.event_in("班会", BASE + 86400)
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        self.assertTrue(got["ok"], got)
        d = Path(got["dir"])
        self.assertTrue(d.is_dir())
        for name in ("README.html", "成员.csv", "待办.csv", "日程.csv",
                     "接龙.csv", "文件清单.csv"):
            self.assertTrue((d / name).exists(), name)
        self.assertEqual(got["stats"]["members"], 2)
        self.assertEqual(got["stats"]["todos"], 1)
        self.assertEqual(got["stats"]["events"], 1)

    def test_csv_has_bom_for_excel(self):
        self.member("a", "赵雪鸥")
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        raw = (Path(got["dir"]) / "成员.csv").read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))     # UTF-8 BOM
        self.assertIn("赵雪鸥".encode("utf-8"), raw)

    def test_html_escaped(self):
        self.member("a", "赵雪鸥")
        # 名字最后改：member() 会顺手把群名 ensure 回正常值
        self.store.ensure_chat(self.chat, "<script>alert(1)</script>")
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        html = (Path(got["dir"]) / "README.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_files_copied_within_limit(self):
        for i in range(3):
            self.attach(f"名单{i}.xlsx", b"x" * 1024)
        got = handover.build(self.store, self.out, [self.chat],
                            max_files=2, now=BASE)
        self.assertTrue(got["ok"], got)
        copied = list((Path(got["dir"]) / "附件").iterdir())
        self.assertEqual(len(copied), 2)
        self.assertEqual(got["stats"]["copied"], 2)
        self.assertGreaterEqual(got["stats"]["skipped"], 1)

    def test_file_without_local_path_not_copied(self):
        self.attach("只在微信里.pdf", b"", with_path=False)
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        self.assertEqual(got["stats"]["copied"], 0)
        rows = (Path(got["dir"]) / "文件清单.csv").read_text(encoding="utf-8-sig")
        self.assertIn("不在资料库", rows)

    def test_zip_created(self):
        self.member("a", "赵雪鸥")
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        self.assertTrue(got["zip"].endswith(".zip"))
        self.assertTrue(Path(got["zip"]).exists())

    def test_other_chats_excluded(self):
        other = self.store.ensure_chat("chat:B", "别的群")
        self.store.conn().execute(
            "INSERT INTO chat_member(chat_id, participant_id, group_nick, is_owner,"
            " last_seen, updated_at) VALUES(?,?, '', 0, 0, '')",
            (other, self.store.ensure_participant("wxid:z", "外人", BASE)))
        self.store.conn().commit()
        self.member("a", "赵雪鸥")
        got = handover.build(self.store, self.out, [self.chat], now=BASE)
        self.assertEqual(got["stats"]["chats"], 1)
        names = (Path(got["dir"]) / "成员.csv").read_text(encoding="utf-8-sig")
        self.assertNotIn("外人", names)

    def test_empty_store_is_rejected(self):
        empty = Store(self.tmp / "empty.db")
        try:
            got = handover.build(empty, self.out, None, now=BASE)
            self.assertFalse(got["ok"])
        finally:
            empty.close()


if __name__ == "__main__":
    unittest.main()
