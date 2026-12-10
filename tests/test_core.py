"""核心回归测试。可直接 `python tests/test_core.py`，也兼容 pytest。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qunyu.normalize import (  # noqa: E402
    canonical_sender,
    classify,
    dedupe_keys,
    fts_usable,
    normalize_text,
    query_tokens,
    to_epoch,
    tokenize,
)
from qunyu.store import RawMessage, Store  # noqa: E402

# ---------------------------------------------------------------- 归一化
def test_normalize_idempotent():
    raw = "　这个报价 是  ８万\u200b元  "
    once = normalize_text(raw)
    assert once == normalize_text(once), "归一化必须幂等"
    assert "８" not in once, "全角数字应转半角"
    assert "\u200b" not in once, "零宽字符应清掉"


def test_normalize_keeps_newlines():
    assert normalize_text("第一行\n\n\n\n第二行") == "第一行\n\n第二行"


def test_tokenize_cjk_bigram():
    toks = tokenize("报价单")
    assert toks == ["报价", "价单"], toks


def test_tokenize_mixed():
    toks = tokenize("预算 8万 ok")
    assert "8" in toks or "8万" in toks
    assert "ok" in toks


def test_query_single_cjk_falls_back():
    toks = query_tokens("钱")
    assert toks == ["钱"]
    assert fts_usable(toks) is False, "单字中文没有索引 token，应走 LIKE"
    assert fts_usable(query_tokens("报价")) is True


# ---------------------------------------------------------------- 分类
def test_classify_noise():
    assert classify("张三 撤回了一条消息")[0] == "recall"
    assert classify("李四 邀请 王五 加入了群聊")[1] is True
    assert classify("王阿姨 拍了拍 老李")[1] is True
    assert classify("这个报价是不是有点高") == ("text", False)


def test_classify_link_and_image():
    assert classify("看这个 https://example.com/a")[0] == "link"
    assert classify("", filename="截图.png")[0] == "image"


# ---------------------------------------------------------------- 去重键
def test_dedupe_server_id_wins():
    a = dedupe_keys("g1", "u1", 100, "你好", "srv-1")
    b = dedupe_keys("g1", "u1", 100, "你好改了一下", "srv-1")
    assert a[0] == b[0], "同 server_id 必须同键（内容改了也算同一条）"


def test_dedupe_content_fallback():
    a = dedupe_keys("g1", "u1", 100, "你好", None)
    b = dedupe_keys("g1", "u1", 100, "你好", None)
    c = dedupe_keys("g1", "u1", 101, "你好", None)
    assert a[0] == b[0]
    assert a[0] != c[0], "时间不同应视为不同消息"


def test_canonical_sender_collapses_system():
    assert canonical_sender("user:系统消息", "系统消息") == ("system", "系统消息")
    assert canonical_sender("system", "系统") == ("system", "系统消息")
    assert canonical_sender("", "") == ("unknown", "未知")
    assert canonical_sender("", "张三") == ("user:张三", "张三")
    assert canonical_sender("user:wxid_abc", "张三")[0] == "user:wxid_abc", "已有 key 不应被改写"


def test_system_sender_messages_share_one_participant():
    """系统消息不管标签写"系统"还是"系统消息"，都该归到同一个发言人。"""
    store = Store(":memory:")
    store.insert_messages([
        RawMessage(chat_key="chat:g", chat_name="g", text="老李 邀请 新邻居 加入了群聊",
                   sent_at=1700000000, sender_name="系统消息"),
        RawMessage(chat_key="chat:g", chat_name="g", text="王阿姨 拍了拍 老李",
                   sent_at=1700000100, sender_key="system", sender_name="系统"),
    ])
    n = store.conn().execute("SELECT COUNT(DISTINCT participant_id) FROM message").fetchone()[0]
    assert n == 1, f"应有 1 个发言人，实际 {n}"


def test_dedupe_isolated_by_chat():
    a = dedupe_keys("g1", "u1", 100, "你好", "s1")
    b = dedupe_keys("g2", "u1", 100, "你好", "s1")
    assert a[0] != b[0], "同一个 server_id 在不同群应互不干扰"


# ---------------------------------------------------------------- 时间
def test_to_epoch_variants():
    assert to_epoch(1796628780) == 1796628780
    assert to_epoch(1796628780000) == 1796628780, "毫秒应折算成秒"
    assert to_epoch("2026-12-07 15:33:00") > 1796000000
    assert to_epoch("") == 0
    assert to_epoch("不是时间") == 0


# ---------------------------------------------------------------- 存储
def _msg(text, sid=None, sender="张三", chat="测试群", ts=1796628780):
    return RawMessage(
        chat_key=f"chat:{chat}", chat_name=chat, text=text, sent_at=ts,
        sender_key=f"user:{sender}", sender_name=sender, server_id=sid, source="test",
    )


def _fresh_store() -> Store:
    tmp = tempfile.mkdtemp(prefix="qunyu-test-")
    return Store(Path(tmp) / "t.db")


def test_insert_is_idempotent():
    s = _fresh_store()
    msgs = [_msg("第一条", "s1"), _msg("第二条", "s2"), _msg("第三条", "s3")]
    assert s.insert_messages(msgs) == (3, 0)
    assert s.insert_messages(msgs) == (0, 3), "重复拉取应全部合并，不新增"
    assert s.stats()["messages"] == 3


def test_suspected_dup_not_dropped():
    s = _fresh_store()
    s.insert_messages([_msg("同一段话", "s1")])
    # 转发副本：内容相同、server_id 不同
    inserted, _ = s.insert_messages([_msg("同一段话", "s1-fw")])
    assert inserted == 1, "疑似重复应入库，不能静默丢掉"
    assert s.stats()["suspected_dup"] == 1
    assert s.stats()["messages"] == 2


def test_noise_stored_but_hidden():
    s = _fresh_store()
    s.insert_messages([_msg("张三 撤回了一条消息", "s1"), _msg("正常内容", "s2")])
    assert s.stats()["messages"] == 2
    assert s.stats()["noise"] == 1
    rows, total = s.search()
    assert total == 1, "默认不显示噪音"
    rows, total = s.search(include_noise=True)
    assert total == 2, "勾选后应能看到"


def test_search_chinese():
    s = _fresh_store()
    s.insert_messages([
        _msg("这个报价是不是有点高，预算只有 8 万", "s1"),
        _msg("报名接龙：1.陈默 2.林一", "s2"),
    ])
    rows, total = s.search(q="报价")
    assert total == 1 and "报价" in rows[0]["text"]
    rows, total = s.search(q="接龙")
    assert total == 1
    assert s.search(q="不存在的内容")[1] == 0


def test_search_single_char():
    s = _fresh_store()
    s.insert_messages([_msg("充电多少钱一度", "s1"), _msg("无关内容", "s2")])
    assert s.search(q="钱")[1] == 1, "单字中文应走 LIKE 兜底"


def test_search_filter_by_chat():
    s = _fresh_store()
    s.insert_messages([_msg("共同关键词", "s1", chat="A群"), _msg("共同关键词", "s2", chat="B群")])
    assert s.search(q="共同", chat_key="chat:A群")[1] == 1


def test_alias_merge_keeps_one_participant():
    s = _fresh_store()
    s.insert_messages([_msg("旧昵称发言", "s1", sender="老王")])
    s.insert_messages([_msg("新昵称发言", "s2", sender="老王")])
    assert s.stats()["participants"] == 1, "同一个人改昵称不应变成两个发言人"


def test_bad_timestamp_marked():
    s = _fresh_store()
    s.insert_messages([_msg("时间异常", "s1", ts=0)])
    row = s.conn().execute("SELECT sent_at, time_suspect FROM message").fetchone()
    assert row["sent_at"] == 0 and row["time_suspect"] == 1


def test_context_window():
    s = _fresh_store()
    s.insert_messages([_msg(f"第{i}条", f"s{i}", ts=1796628780 + i) for i in range(5)])
    rows, _ = s.search(q="第2条")
    ctx = s.context(rows[0]["id"], n=1)
    assert len(ctx) == 3, "锚点前后各一条 + 锚点本身"
    assert any(c["text"] == "第2条" for c in ctx)


def test_export_rows():
    s = _fresh_store()
    s.insert_messages([_msg("导出测试", "s1")])
    assert len(s.export_rows(q="导出")) == 1


# ---------------------------------------------------------------- 微信本地库通道
def test_wechat_plaintext_detection():
    """明文库和加密库必须能一眼区分——这决定通道是"可直接读"还是"缺密钥"。"""
    from qunyu.collectors.wechat_local import WeChatLocalCollector

    with tempfile.TemporaryDirectory() as d:
        plain = Path(d) / "plain.db"
        plain.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
        enc = Path(d) / "enc.db"
        enc.write_bytes(bytes(range(16)) + b"\x00" * 100)
        assert WeChatLocalCollector._is_plaintext(plain) is True
        assert WeChatLocalCollector._is_plaintext(enc) is False
        assert WeChatLocalCollector._is_plaintext(Path(d) / "missing.db") is False


def test_wechat_db_layout_discovery():
    """按 4.x 结构造一个假账号目录，确认能定位到 message/contact/session 三个库。"""
    from qunyu.collectors.wechat_local import WeChatLocalCollector

    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "xwechat_files"
        acct = root / "wxid_test_abcd"
        for sub in ("message", "contact", "session"):
            (acct / "db_storage" / sub).mkdir(parents=True)
        (acct / "db_storage" / "message" / "message_0.db").write_bytes(b"\x01" * 32)
        (acct / "db_storage" / "contact" / "contact.db").write_bytes(b"\x01" * 32)
        (acct / "db_storage" / "session" / "session.db").write_bytes(b"\x01" * 32)
        (root / "all_users").mkdir()  # 非账号目录，必须排除

        col = WeChatLocalCollector({"data_dir": str(root)})
        accts = col._accounts(root)
        assert len(accts) == 1, f"应只识别 1 个账号目录，实际 {[a.name for a in accts]}"
        assert len(col._db_files(accts[0])) == 3


def test_stats_includes_wal_bytes():
    """WAL 模式下主库可能只有 4KB，只算主库会让界面显示 0.0 MB。"""
    with tempfile.TemporaryDirectory() as d:
        s = Store(Path(d) / "t.db")
        s.insert_messages([RawMessage(chat_key="chat:g", chat_name="g", text="测试",
                                      sent_at=1796116020, sender_name="张三")])
        size = s.stats()["db_bytes"]
        s.close()  # Windows 下不关连接，临时目录删不掉
        assert size > 0


# ---------------------------------------------------------------- 导入解析
def _drop():
    from qunyu.collectors.fsdrop import FolderDropCollector

    return FolderDropCollector({"path": ".", "name": "t"})


def test_read_text_detects_gb18030():
    """Excel 导出的中文 CSV 基本都是 GB18030，按 UTF-8 硬读会变乱码。"""
    from qunyu.collectors.fsdrop import read_text

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "gb.csv"
        p.write_bytes("时间,发言人,内容\n2026-12-01 10:00,张三,报价八万\n".encode("gb18030"))
        text, enc = read_text(p)
        assert enc == "gb18030", f"应识别为 gb18030，实际 {enc}"
        assert "报价八万" in text


def test_txt_block_format_time_then_sender():
    """微信 PC「导出为 txt」：时间+发言人一行，正文从下一行开始。"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "读书会.txt"
        p.write_text(
            "2026-12-01 10:23:03 张三\n第一行正文\n第二行正文\n"
            "2026-12-01 10:25:11 李四\n收到\n",
            encoding="utf-8",
        )
        msgs, rep = _drop().parse_file(p)
        assert rep.parsed == 2, f"应解析 2 条，实际 {rep.parsed}"
        assert msgs[0].text == "第一行正文\n第二行正文", "多行正文必须合并成一条"
        assert msgs[0].sender_name == "张三"


def test_txt_sender_then_time():
    """部分第三方导出工具把发言人放在时间前面。"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "群.txt"
        p.write_text("张三 2026-12-01 10:23:03\n内容在这\n", encoding="utf-8")
        msgs, rep = _drop().parse_file(p)
        assert rep.parsed == 1
        assert msgs[0].sender_name == "张三" and msgs[0].text == "内容在这"


def test_txt_date_separator_and_time_only():
    """日期分隔行 + 只有时间的行：日期要从上下文补上，不能丢掉。"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "群.txt"
        p.write_text(
            "------- 2026-12-03 -------\n10:23 张三: 早上好\n10:25 李四: 早\n",
            encoding="utf-8",
        )
        msgs, rep = _drop().parse_file(p)
        assert rep.parsed == 2, f"应解析 2 条，实际 {rep.parsed}"
        assert msgs[0].sent_at > 0, "日期必须从分隔行补全"
        assert "2026-12-03" in msgs[0].raw["ts"]


def test_txt_orphans_are_counted_not_swallowed():
    """认不出的行必须计数，让用户知道丢了多少。"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "群.txt"
        p.write_text("随便一行没有发言人\n又一行\n", encoding="utf-8")
        _, rep = _drop().parse_file(p)
        assert rep.parsed == 0
        assert rep.orphans == 2, f"应计 2 行无法识别，实际 {rep.orphans}"
        assert any("无法识别的行示例" in n for n in rep.notes)


def test_csv_tab_delimited():
    """制表符分隔却存成 .csv 的很常见。"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "群.csv"
        p.write_text("时间\t发言人\t内容\n2026-12-01 10:00\t张三\t报价八万\n", encoding="utf-8")
        msgs, rep = _drop().parse_file(p)
        assert rep.parsed == 1, f"应解析 1 条，实际 {rep.parsed}"
        assert msgs[0].text == "报价八万"


def test_chat_allowlist_filters_other_groups():
    """群白名单：将来接微信采集时，这份名单就是数据边界。"""
    from qunyu.collectors.fsdrop import FolderDropCollector

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "a.jsonl"
        p.write_text(
            '{"chat_name":"要的群","sender_name":"张三","sent_at":1796116020,"text":"保留"}\n'
            '{"chat_name":"别的群","sender_name":"李四","sent_at":1796116020,"text":"丢弃"}\n',
            encoding="utf-8",
        )
        col = FolderDropCollector({"path": d, "chat_allowlist": ["要的群"]})
        msgs, _ = col.pull({})
        assert [m.text for m in msgs] == ["保留"], "白名单外的群必须被过滤"
        assert any("白名单" in n for r in col.last_reports for n in r.notes)


# ---------------------------------------------------------------- 推送接入
def test_ingest_payload_shapes():
    """三种形态都要能接：{messages:[]}、裸数组、单个对象。"""
    from qunyu.server import payload_to_messages

    a = payload_to_messages({"messages": [{"chat_name": "群A", "text": "一"}]})
    b = payload_to_messages([{"chat_name": "群A", "text": "二"}])
    c = payload_to_messages({"chat_name": "群A", "text": "三"})
    assert len(a) == len(b) == len(c) == 1
    assert a[0].chat_name == "群A"
    assert a[0].chat_key == "chat:群A", "缺 chat_key 应由 chat_name 推导"
    assert a[0].sender_name == "未知", "缺发言人要有兜底，不能整批 400"


def test_ingest_accepts_time_string():
    """time 既可以是 epoch 秒，也可以是可读时间串。"""
    from qunyu.server import payload_to_messages

    m = payload_to_messages([{"chat_name": "群A", "text": "x",
                              "sent_at": "2026-12-01 10:23:03"}])[0]
    assert m.sent_at > 1_700_000_000


def test_ingest_skips_garbage_items():
    """夹杂非对象元素时只丢坏的那条，不要整批失败。"""
    from qunyu.server import payload_to_messages

    msgs = payload_to_messages({"messages": [{"chat_name": "群A", "text": "好"},
                                              "垃圾", None, 42]})
    assert len(msgs) == 1


def test_bus_publish_without_subscriber():
    """没人订阅时发布不能抛异常——否则入库路径会被日志端拖死。"""
    from qunyu.bus import EventBus

    bus = EventBus()
    bus.publish("messages", {"inserted": 1})   # 不应抛
    q = bus.subscribe()
    bus.publish("messages", {"inserted": 2})
    assert q.get_nowait()["data"]["inserted"] == 2
    bus.unsubscribe(q)
    assert bus.subscribers == 0


def test_bus_drops_when_full():
    """慢客户端不能把发布方堵住：队列满时丢最旧的。"""
    from qunyu.bus import EventBus

    bus = EventBus(maxsize=2)
    q = bus.subscribe()
    for i in range(10):
        bus.publish("messages", {"inserted": i})
    assert q.qsize() == 2, "队列应被限长，不能无限堆积"
    last = q.get_nowait()
    q.get_nowait()
    assert last["data"]["inserted"] == 8, "保留的应是最新的"


# ---------------------------------------------------------------- runner
def _run() -> int:
    fns = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERR   {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
