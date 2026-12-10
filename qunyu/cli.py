"""命令行入口。

    python -m qunyu init          初始化配置与数据库
    python -m qunyu seed          生成演示数据到 sample/
    python -m qunyu pull          手动同步一次
    python -m qunyu serve         启动界面（默认 http://127.0.0.1:8765）
    python -m qunyu status        查看库状态
    python -m qunyu probe         只探测采集通道（不写库）
    python -m qunyu inspect       解析预览：入库前看结果和问题行
    python -m qunyu export        按条件导出
    python -m qunyu enrich        整理：分类 + 待办 + 文件归档
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from .config import Config, ensure_dirs
from .normalize import fmt_time, to_epoch
from .pipeline import sync_all
from .seed import main as seed_main
from .store import Store


def _open(args) -> tuple[Config, Store]:
    cfg = Config.load()
    ensure_dirs(cfg)
    return cfg, Store(cfg.db_path)


def cmd_init(args) -> int:
    cfg, store = _open(args)
    s = store.stats()
    print("已初始化")
    print(f"  配置文件  {cfg.db_path.parent.parent / 'config.json'}")
    print(f"  数据库    {cfg.db_path}")
    print(f"  采集目录  {cfg.raw_dir}")
    print(f"  当前消息  {s['messages']} 条")
    print("\n下一步：python -m qunyu seed  →  python -m qunyu serve")
    return 0


def cmd_seed(args) -> int:
    cfg, _ = _open(args)
    target = Path(args.dir) if args.dir else Path("sample")
    if not target.is_absolute():
        from .config import ROOT
        target = ROOT / target
    seed_main(target)
    # 把 fsdrop 的采集目录指向演示数据
    for c in cfg.data["collectors"]:
        if c.get("type") == "fsdrop":
            c["path"] = str(target.relative_to(Path(__file__).resolve().parent.parent))
            c["enabled"] = True
    cfg.save()
    print("\n采集目录已指向演示数据，执行 python -m qunyu pull 入库。")
    return 0


def cmd_pull(args) -> int:
    cfg, store = _open(args)
    results = sync_all(store, cfg, lambda s: print("  " + s))
    if not results:
        print("  没有启用的采集通道，检查 config.json")
        return 1
    ok = [r for r in results if r.get("ok")]
    print(f"\n完成：{len(ok)}/{len(results)} 个通道成功")
    s = store.stats()
    print(f"  库内消息 {s['messages']} 条 · 可见 {s['visible']} · 噪音 {s['noise']} · 疑似重复 {s['suspected_dup']}")
    return 0


def cmd_enrich(args) -> int:
    from .enrich import Enricher

    cfg, store = _open(args)
    en = Enricher(store, cfg)
    if args.reset:
        en.reset(args.reset)
        print(f"  已重置（{args.reset}），待整理 {en.pending()} 条")

    total = {"scanned": 0, "todos": 0, "files": 0, "rounds": 0}
    while True:
        left = en.pending()
        if args.limit and total["scanned"] >= args.limit:
            break
        if left <= 0 and not args.files_only:
            break
        batch = min(en.batch, args.limit - total["scanned"]) if args.limit else en.batch
        res = en.run(limit=batch, files_limit=args.files, log=lambda s: print("  " + s))
        total["rounds"] += 1
        total["scanned"] += res.get("scanned", 0)
        total["todos"] += res.get("todos", 0)
        f = res.get("files") or {}
        total["files"] += f.get("exported", 0)
        print(f"  第 {total['rounds']} 轮：整理 {res.get('scanned', 0)} 条 · "
              f"新待办 {res.get('todos', 0)} · 归档 {f.get('exported', 0)} 个 · 剩余 {res.get('pending', 0)}")
        if args.files_only or (left <= 0 and not f.get("scanned")):
            break
        if res.get("scanned", 0) == 0 and f.get("exported", 0) == 0:
            break

    st = store.stats()
    print(f"\n完成：整理 {total['scanned']} 条 · 新待办 {total['todos']} 条 · 归档 {total['files']} 个文件")
    print(f"  待办未完成 {st['todos_open']} · 待整理 {st['enrich_pending']}")
    print(f"  资料库 {en.library_root}")
    return 0


def cmd_serve(args) -> int:
    from .server import serve
    from .service import SyncService

    cfg, store = _open(args)
    service = SyncService(store, cfg)
    if not args.no_sync:
        print("  后台同步已启动（每 %d 秒）" % service.interval)
        service.start()
    serve(store, cfg, service, port=args.port)
    service.stop()
    return 0


def cmd_status(args) -> int:
    cfg, store = _open(args)
    s = store.stats()
    print(f"数据库   {cfg.db_path}")
    print(f"大小     {s['db_bytes'] / 1048576:.2f} MB")
    print(f"消息     {s['messages']} 条（可见 {s['visible']} · 噪音 {s['noise']} · 疑似重复 {s['suspected_dup']}）")
    print(f"会话     {s['chats']} 个 · 发言人 {s['participants']} 位")
    print(f"待办     {s['todos_open']} 条未完成 · 待整理 {s['enrich_pending']} 条")
    if s["first_at"]:
        print(f"时间跨度 {fmt_time(s['first_at'])} ~ {fmt_time(s['last_at'])}")
    last = s.get("last_ingest")
    if last:
        print(f"上次同步 {last['ended_at']} · 拉取 {last['pulled']} · 新增 {last['inserted']} · 合并 {last['merged']}")
        if last.get("error"):
            print(f"  错误：{last['error'][:300]}")
    print("\n采集通道：")
    from .collectors import build
    for c in cfg.data.get("collectors", []):
        flag = "启用" if c.get("enabled") else "停用"
        print(f"  [{flag}] {c.get('name')} ({c.get('type')})")
        col = build(c)
        if col is not None:
            p = col.probe()
            mark = "可用" if p.get("ok") else "不可用"
            print(f"        {mark} · {p.get('detail', '')}")
            for a in p.get("accounts", [])[:3]:
                print(f"        · {a['name']}  {a['dbs']} 个库 / {a['mb']} MB / 明文 {a['plain']}")
    return 0


def cmd_inspect(args) -> int:
    """解析预览：不入库，先看解析结果、时间跨度、问题行。

    这是"导入不靠猜"的关键一步。用户看到问题行出现在哪、丢了几条，
    才会相信入库的数字；否则第一次导入就错乱，不会给第二次机会。
    """
    from .collectors.fsdrop import SUPPORTED_EXT, FolderDropCollector
    cfg, store = _open(args)

    target = Path(args.path) if args.path else Path(
        (cfg.data["collectors"][0].get("path") or "sample"))
    if target.is_file():
        files = [target]
    elif target.is_dir():
        files = sorted(p for p in target.rglob("*")
                       if p.is_file() and p.suffix.lower() in SUPPORTED_EXT)
    else:
        print(f"路径不存在：{target}")
        return 1
    if not files:
        print(f"{target} 里没有可解析的文件（支持 {'/'.join(sorted(SUPPORTED_EXT))}）")
        return 1

    col = FolderDropCollector({"path": str(target)})
    shown = args.rows
    total_new = total_dup = 0

    for p in files:
        print(f"\n── {p.name}")
        try:
            msgs, rep = col.parse_file(p)
        except Exception as exc:  # noqa: BLE001
            print(f"   解析异常：{type(exc).__name__}: {exc}")
            continue

        print(f"   格式 {rep.fmt or p.suffix} · 编码 {rep.encoding} · 行数 {rep.lines}")
        print(f"   解析 {rep.parsed} 条 · 群 {len(rep.chats)} 个 · "
              f"时间 {fmt_time(rep.first_at) or '无'} ~ {fmt_time(rep.last_at) or '无'}")
        flags = []
        if rep.orphans:
            flags.append(f"无法识别 {rep.orphans} 行")
        if rep.bad_time:
            flags.append(f"时间异常 {rep.bad_time}")
        if rep.dropped_empty:
            flags.append(f"空消息 {rep.dropped_empty}")
        if flags:
            print("   问题 " + " · ".join(flags))
        for note in rep.notes[:4]:
            print(f"     - {note}")

        # 和库里已有的比一遍，回答"这次导入会新增多少"
        keys = dedupe_keys_of(msgs)
        conn = store.conn()
        chat_ids = {r["chat_key"]: r["id"] for r in conn.execute("SELECT id, chat_key FROM chat")}
        new = dup = 0
        for m, k in keys:
            cid = chat_ids.get(m.chat_key)
            if cid is None:
                new += 1
                continue
            hit = conn.execute(
                "SELECT 1 FROM message WHERE chat_id=? AND dedupe_key=? LIMIT 1", (cid, k)).fetchone()
            new, dup = (new + 1, dup) if not hit else (new, dup + 1)
        total_new += new
        total_dup += dup
        print(f"   入库预估 新增 {new} 条 · 已在库 {dup} 条")

        for m in msgs[:shown]:
            when = fmt_time(m.sent_at) or "时间缺失"
            body = m.text.replace("\n", " ⏎ ")[:56]
            print(f"     {when}  {m.sender_name}：{body}")

    print(f"\n合计：将新增 {total_new} 条，跳过已在库 {total_dup} 条")
    print("确认无误后执行  python -m qunyu pull")
    return 0


def dedupe_keys_of(msgs) -> list:
    """预览用：算出每条消息的去重键，用来对比库内已有数据。

    必须和 store.insert_messages 用完全相同的算法（含发言人收敛），
    否则预览说"新增 10 条"、实际入库 0 条，用户会以为工具在乱报。
    """
    from .normalize import canonical_sender, dedupe_keys, normalize_text, plausible_time

    out = []
    for m in msgs:
        text = normalize_text(m.text)
        sender_key, _ = canonical_sender(m.sender_key, m.sender_name)
        sent_at = m.sent_at if plausible_time(m.sent_at) else 0
        key1, _ = dedupe_keys(m.chat_key, sender_key, sent_at, text, m.server_id)
        out.append((m, key1))
    return out


def cmd_probe(args) -> int:
    """只探测通道，不写库。用来回答「现在到底卡在哪一步」。"""
    cfg, _ = _open(args)
    from .collectors import build
    if not cfg.data.get("collectors"):
        print("配置里没有任何采集通道。")
        return 1
    for c in cfg.data["collectors"]:
        col = build(c)
        print(f"\n通道 {c.get('name')} ({c.get('type')})")
        if col is None:
            print("  未知类型")
            continue
        p = col.probe()
        print(f"  状态  {'可用' if p.get('ok') else '不可用'} · 阶段 {p.get('stage', '-')}")
        print(f"  说明  {p.get('detail', '')}")
        if p.get("hint"):
            print(f"  下一步 {p['hint']}")
        for a in p.get("accounts", [])[:5]:
            print(f"  账号  {a['name']} · {a['dbs']} 库 / {a['mb']} MB / 明文 {a['plain']}")
            print(f"         {a['account']}")
        if p.get("dbs"):
            print(f"  汇总  {p['dbs']} 个库 · 明文 {p['plain']} · 加密 {p['encrypted']}"
                  f" · 客户端{'运行中' if p.get('client_running') else '未运行'}")
    return 0


def cmd_export(args) -> int:
    cfg, store = _open(args)
    filters = {
        "q": args.q,
        "chat_key": args.chat,
        "sender_key": args.sender,
        "kind": args.kind,
        "include_noise": args.noise,
    }
    if args.since:
        filters["start"] = to_epoch(args.since) or None
    rows = store.export_rows(**filters)
    out = Path(args.out)
    if args.fmt == "md":
        lines = [f"# 群消息导出 · {len(rows)} 条", ""]
        cur = None
        for r in sorted(rows, key=lambda x: x["sent_at"]):
            if r["chat_name"] != cur:
                cur = r["chat_name"]
                lines += ["", f"## {cur}", ""]
            lines.append(f"- `{fmt_time(r['sent_at'])}` **{r['sender_name']}**：{r['text']}")
        out.write_text("\n".join(lines), encoding="utf-8")
    else:
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["时间", "群", "发言人", "类型", "内容", "状态", "来源"])
            for r in sorted(rows, key=lambda x: x["sent_at"]):
                w.writerow([fmt_time(r["sent_at"]), r["chat_name"], r["sender_name"],
                            r["kind"], r["text"], r["status"], r["source"]])
    print(f"已导出 {len(rows)} 条 → {out.resolve()}")
    return 0


def cmd_preview(args) -> int:
    """看某个文件在窗口里会怎么被解析——排查"为什么这个文件看不了"。"""
    from .preview import describe, kind_of

    p = Path(args.file)
    if not p.is_file():
        print(f"没有这个文件：{p}")
        return 1
    d = describe(p)
    print(f"文件    {p}")
    print(f"类型    {kind_of(p)} · {d.get('format') or p.suffix.lstrip('.') or '无扩展名'}")
    print(f"大小    {p.stat().st_size / 1024:.1f} KB")
    if d.get("kind") == "pdf":
        print(f"页数    {d.get('pages') or '未知'}（渲染方式：{d.get('render')}）")
    if d.get("kind") == "sheet":
        for s in d.get("sheets") or []:
            print(f"工作表  {s['name']} · {len(s['rows'])} 行")
            for row in s["rows"][: args.rows]:
                print("   ", " | ".join(row[:8]))
    elif d.get("text") is not None:
        lines = d["text"].splitlines()[: args.rows]
        print("内容    " + "\n        ".join(lines or ["（空）"]))
    if d.get("note"):
        print(f"说明    {d['note']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="qunyu", description="群语 · 本地群消息仓库")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化配置与数据库").set_defaults(func=cmd_init)

    sp = sub.add_parser("seed", help="生成演示数据")
    sp.add_argument("--dir", default=None, help="输出目录，默认 sample/")
    sp.set_defaults(func=cmd_seed)

    sub.add_parser("pull", help="手动同步一次").set_defaults(func=cmd_pull)

    sp = sub.add_parser("serve", help="启动本地界面")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-sync", action="store_true", help="不启动后台同步")
    sp.set_defaults(func=cmd_serve)

    sub.add_parser("status", help="查看库状态").set_defaults(func=cmd_status)

    sub.add_parser("probe", help="只探测采集通道是否可用（不写库）").set_defaults(func=cmd_probe)

    sp = sub.add_parser("inspect", help="解析预览：入库前看结果与问题行")
    sp.add_argument("path", nargs="?", default=None, help="文件或目录，默认取第一个采集通道的目录")
    sp.add_argument("--rows", type=int, default=5, help="每个文件展示几条解析结果")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("enrich", help="整理：分类 + 待办 + 日程 + 文件归档")
    sp.add_argument("--limit", type=int, default=0, help="本次最多整理多少条（0 = 全部）")
    sp.add_argument("--files", type=int, default=200, help="每轮归档多少个文件")
    sp.add_argument("--files-only", action="store_true", help="只归档文件，不动分类")
    sp.add_argument("--reset", choices=["all", "topics", "todos", "events"], default=None,
                    help="规则改了以后重算")
    sp.set_defaults(func=cmd_enrich)

    sp = sub.add_parser("preview", help="看某个文件在窗口里会被怎么解析")
    sp.add_argument("--file", required=True, help="文件路径")
    sp.add_argument("--rows", type=int, default=5, help="展示几行内容")
    sp.set_defaults(func=cmd_preview)

    sp = sub.add_parser("export", help="按条件导出")
    sp.add_argument("--fmt", choices=["csv", "md"], default="csv")
    sp.add_argument("-o", "--out", default="qunyu-export.csv")
    sp.add_argument("-q", "--q", default=None)
    sp.add_argument("--chat", default=None, help="群 chat_key")
    sp.add_argument("--sender", default=None, help="发言人 wxid_hash")
    sp.add_argument("--kind", default=None)
    sp.add_argument("--since", default=None, help="起始日期，如 2026-12-01")
    sp.add_argument("--noise", action="store_true", help="包含系统消息")
    sp.set_defaults(func=cmd_export)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"出错了：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
