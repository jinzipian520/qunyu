"""图库：把图片当成第三条信息来源，和聊天记录、资料库并列。

问答以前只有两条路——群消息正文、附件正文。可群里真正"把话说死"的
常常是一张截图：缴费二维码、调课时间表、宿舍分配表。它们在库里只有一句
`[图片]`，正文是空的，于是永远搜不到，也永远进不了问答上下文。

**这里不假装能看懂图片。** 本机有没有 OCR 是不确定的（`media.ocr_engine()`），
没有就照实说没有，绝不编一段"图片里写着…"。所以一条图片能提供的信息分三层，
哪层有就给哪层：

  1. **来源信息**：哪个群、谁发的、什么时候、文件名。这层永远有。
  2. **同一时段的群聊**：发图的人前后往往会补一句"这是缴费码，周五前交"。
     这层是本地数据，白捡的，对"这张图是说什么的"最有用。
  3. **图片里的文字**：本机装了 OCR 才有（`ocr_text`），有就当正文用。

三层都没有时，界面和提示词都会明说"看不到图片内容"，而不是让模型猜。

**为什么要一张表**：三路来源（群消息、资料库、收件箱）如果每次查询都
UNION 起来，排序和分页会很难写对。扫描时materialize 进 `gallery_img`，
之后列表、搜索、筛选都只查一张表，行为和资料库的 file_topic 一个思路。
"""

from __future__ import annotations

import hashlib
import shutil
import time
import zlib
from pathlib import Path
from typing import Any

from .library import _terms as _terms_of

# 微信里能见到的图片格式。heic 是 iPhone 直出，Windows 不一定能显示，
# 但仍然先收进来——原图在，用户自己双击也能看。
IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic"}

# 一张图在问答里能占多少字。识别出的文字太长时截断，不然几张图就把
# 十几条聊天记录挤出上下文——图片是补充，不是主角。
TEXT_CAP = 700
# 同一时段的群聊取几条、往前往后各多少秒。10 分钟够覆盖"发图+补一句"，
# 再宽就会把整场闲聊都拖进来。
CTX_SPAN = 600
CTX_MAX = 5


# ────────────────────────────────────────────────────────── 表与扫描
# 老库升级时要补的列：`fmt` 判"这张图能不能直接显示"，`wx_kind` 记住它来自
# 微信的哪个 .dat（原图/高清/缩略图）——有它就说明要解密，没有就是普通文件。
_EXTRA_COLS = (("fmt", "TEXT NOT NULL DEFAULT ''"),
               ("w", "INTEGER NOT NULL DEFAULT 0"),
               ("h", "INTEGER NOT NULL DEFAULT 0"),
               ("wx_kind", "TEXT NOT NULL DEFAULT ''"))


def ensure(store) -> None:
    """建表。schema.sql 里也有，这里再兜一次：老库升级时不依赖启动顺序。"""
    c = store.conn()
    c.executescript(
        "CREATE TABLE IF NOT EXISTS gallery_img ("
        " id        INTEGER PRIMARY KEY,"
        " source    TEXT NOT NULL DEFAULT 'msg',"
        " ref_id    INTEGER NOT NULL DEFAULT 0,"
        " chat_id   INTEGER,"
        " chat_key  TEXT NOT NULL DEFAULT '',"
        " chat_name TEXT NOT NULL DEFAULT '',"
        " sender    TEXT NOT NULL DEFAULT '',"
        " sent_at   INTEGER NOT NULL DEFAULT 0,"
        " path      TEXT NOT NULL DEFAULT '',"
        " filename  TEXT NOT NULL DEFAULT '',"
        " bytes     INTEGER NOT NULL DEFAULT 0,"
        " md5       TEXT NOT NULL DEFAULT '',"
        " ocr_text  TEXT NOT NULL DEFAULT '',"
        " ocr_state TEXT NOT NULL DEFAULT '',"
        " note      TEXT NOT NULL DEFAULT '',"
        " at        TEXT NOT NULL DEFAULT '',"
        " fmt       TEXT NOT NULL DEFAULT '',"
        " w         INTEGER NOT NULL DEFAULT 0,"
        " h         INTEGER NOT NULL DEFAULT 0,"
        " wx_kind   TEXT NOT NULL DEFAULT ''"
        ");"
        "CREATE INDEX IF NOT EXISTS idx_gal_time ON gallery_img(sent_at DESC);"
        "CREATE INDEX IF NOT EXISTS idx_gal_chat ON gallery_img(chat_key);"
        # 群消息和资料库附件各自只会有一行；收件箱按路径去重。
        # 用部分索引而不是 (source,ref_id) 全表唯一：收件箱的 ref_id 是 0，
        # 全表唯一会让第二张上传的图插不进来。微信行（source='wx'）同样恒为 0，
        # 也必须排除在外，否则几千张图只会进去第一张。
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_gal_path"
        " ON gallery_img(path) WHERE source = 'file';"
        # 微信图片按文件路径去重：同一个 .dat 扫多少遍都只留一行。
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_gal_wx"
        " ON gallery_img(path) WHERE source = 'wx';"
    )
    # 老库上的 uq_gal_ref 是 `WHERE source <> 'file'`，会把所有 source='wx'
    # 的行（ref_id 恒为 0）判成重复。只有 SQL 里确实缺 'wx' 时才重建，
    # 避免每次打开图库都重建一遍索引。
    old = c.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_gal_ref'").fetchone()
    if old is None or "'wx'" not in (old[0] or ""):
        c.execute("DROP INDEX IF EXISTS uq_gal_ref")
        c.execute("CREATE UNIQUE INDEX uq_gal_ref ON gallery_img(source, ref_id)"
                  " WHERE source NOT IN ('file', 'wx')")
    have = {r[1] for r in c.execute("PRAGMA table_info(gallery_img)")}
    for name, decl in _EXTRA_COLS:
        if name not in have:
            c.execute(f"ALTER TABLE gallery_img ADD COLUMN {name} {decl}")
    c.commit()


def scan(store, root: str | Path | None = None, ocr_limit: int = 20,
         with_wx: bool = False) -> dict[str, Any]:
    """把各路图片收进索引。可以反复调用，已有的不会重复插入。

    `ocr_limit` 是这一轮最多识别几张。识别是 CPU 活，一次跑几百张会把
    同步循环卡住；剩下的下一轮接着来（界面上显示"还有 N 张没识别"）。

    `with_wx` 控制要不要去扫微信的图片目录。那一步要遍历上万个小文件、
    解密每一张的文件头，约 20 秒——**默认不做**。打开图库时先用聊天记录
    那批（毫秒级）把页面撑起来，微信图片由用户点「重新扫描」在后台补，
    否则第一次进图库会白等 20 秒，看着像卡死了。
    """
    ensure(store)
    c = store.conn()
    out = {"msg": 0, "lib": 0, "file": 0, "drop": 0, "ocr": 0,
           "wx": 0, "wx_new": 0, "wx_err": ""}

    out["msg"] += _scan_messages(c)
    out["lib"] += _scan_lib(c)
    n_file, n_drop = _scan_files(c, root)
    out["file"] = n_file
    out["drop"] = n_drop

    if with_wx:
        wx = _scan_wx(c)
        out["wx"] = wx.get("linked", 0) + wx.get("added", 0)
        out["wx_new"] = wx.get("added", 0)
        out["wx_err"] = wx.get("err", "")
        if wx.get("ok"):
            c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('gallery_wx_at', ?)",
                      (str(int(time.time())),))
    c.commit()

    out["ocr"] = _ocr_pending(store, ocr_limit)
    return out


# 文件时间与消息时间允许的偏差。微信落盘时间和服务端时间戳常有几秒到几十秒
# 的差；放到 3 分钟仍然足够精确（同一个群 3 分钟内连发两张图的情况很少）。
WX_MATCH_SPAN = 180


def _scan_wx(c) -> dict[str, Any]:
    """把微信 `.dat` 里的图片接进来，尽量挂到已有的图片消息上。

    关联靠两个已经验证过的对应关系：
      1. `msg/attach/<md5(群ID)>/` —— 目录名就是群的 md5，于是图能归到群；
      2. 文件修改时间 ≈ 收到时间 —— 于是在这个群里按时间对。

    **为什么不是"给每张图找时间最近的那条消息"**：同一时段连发几张截图时，
    最近邻会让几张图抢同一条消息，结果 5,886 个文件只挂上 1,915 条（实测）。
    改成按时间**单调配对**（两条队列各走一遍，谁落后推进谁），图的先后顺序
    和消息的先后顺序就一致了，一对一的正确率高得多。
    """
    from . import wxpic

    res = wxpic.scan()
    if not res.get("ok"):
        return {"ok": False, "err": res.get("err") or "扫不了微信图片目录",
                "linked": 0, "added": 0}

    chats: dict[str, tuple[int, str, str]] = {}
    for r in c.execute("SELECT id, chat_key, name FROM chat WHERE chat_key<>''"):
        chats[wxpic.chat_hash(r["chat_key"])] = (int(r["id"]), r["chat_key"], r["name"] or "")

    by_chat: dict[int, list[dict[str, Any]]] = {}
    orphans: list[dict[str, Any]] = []
    for it in res["items"]:
        ch = chats.get(it["chat_hash"])
        if ch:
            by_chat.setdefault(ch[0], []).append(it)
        else:
            orphans.append(it)

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    linked = added = 0
    for chat_id, items in by_chat.items():
        items.sort(key=lambda x: x["mtime"])
        msgs = c.execute(
            "SELECT id, sent_at FROM message"
            " WHERE chat_id=? AND kind='image' ORDER BY sent_at",
            (chat_id,)).fetchall()
        pairs: list[tuple[int, dict[str, Any]]] = []
        i = j = 0
        while i < len(msgs) and j < len(items):
            d = items[j]["mtime"] - int(msgs[i]["sent_at"] or 0)
            if abs(d) <= WX_MATCH_SPAN:
                pairs.append((int(msgs[i]["id"]), items[j]))
                i += 1
                j += 1
            elif d < 0:
                j += 1          # 这张图比当前消息更早：它是"没有消息的图"
            else:
                i += 1          # 这条消息比当前图更早：它是"没有图的消息"
        used_msg = {mid for mid, _ in pairs}
        used_file = {id(it) for _, it in pairs}
        # 时间配不上的，再按"同月同数量"补一轮。
        # 微信会批量重写文件，一批图的 mtime 会变成同一个时刻（实测过，
        # 四张图的 mtime 全是 19:50），光看时间只能配上三分之一。
        # 而"这个月这个群剩 5 张图、也正好剩 5 条图片消息"时，两边都只有
        # 一种排法——按顺序配是对的，且不需要相信 mtime 的绝对值。
        # 数量不等就不配：那说明有图被删了，硬配会把"谁发的"张冠李戴。
        rest_msg: dict[str, list[int]] = {}
        for m in msgs:
            if int(m["id"]) not in used_msg:
                rest_msg.setdefault(_month_of_msg(int(m["sent_at"] or 0)), []).append(int(m["id"]))
        rest_file: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            if id(it) not in used_file:
                rest_file.setdefault(_month_of_path(it["path"]), []).append(it)
        for mon, mids in rest_msg.items():
            fids = rest_file.get(mon) or []
            if not fids or len(fids) != len(mids):
                continue
            for mid, it in zip(mids, fids):
                pairs.append((mid, it))
                used_msg.add(mid)
                used_file.add(id(it))
        # 重新配对时，把这条群里"上一轮挂过但现在不该挂"的行清空，
        # 否则旧路径会留在别的消息上，看着像挂错了。
        keep = {it["path"] for _, it in pairs}
        for r in c.execute(
                "SELECT id, path FROM gallery_img"
                " WHERE source='msg' AND chat_id=? AND wx_kind<>''", (chat_id,)).fetchall():
            if r["path"] not in keep:
                c.execute("UPDATE gallery_img SET path='', fmt='', w=0, h=0,"
                          " wx_kind='', ocr_text='', ocr_state='' WHERE id=?", (r["id"],))
        for mid, it in pairs:
            c.execute(
                "UPDATE gallery_img SET path=?, fmt=?, w=?, h=?, wx_kind=?,"
                "       bytes=?, md5=?"
                " WHERE source='msg' AND ref_id=?",
                (it["path"], it["fmt"], int(it["w"]), int(it["h"]), it["kind"],
                 int(it["bytes"]), it["md5"], mid))
            linked += 1
        for it in items:
            if id(it) in used_file:
                continue
            added += _insert_wx_row(c, it, chats.get(it["chat_hash"]), now)

    for it in orphans:
        added += _insert_wx_row(c, it, None, now)
    # 之前没配上、单独存过的图，这一轮配上消息了：把那张独立行删掉，
    # 否则同一张图会在图库里出现两次（一次带来源，一次"微信缓存"）。
    c.execute("DELETE FROM gallery_img WHERE source='wx' AND path<>''"
              " AND path IN (SELECT path FROM gallery_img"
              "               WHERE source='msg' AND path<>'')")
    return {"ok": True, "err": "", "linked": linked, "added": added,
            "stat": res.get("stat") or {}}


def _month_of_msg(ts: int) -> str:
    return time.strftime("%Y-%m", time.localtime(ts)) if ts else ""


def _month_of_path(path: str) -> str:
    """微信图片路径里带年月：`.../<群哈希>/<2026-09>/Img/x.dat`。

    这一层目录是微信自己按月分的，比文件时间可信——文件时间会被批量重写。
    """
    parts = Path(path or "").parts
    for seg in reversed(parts):
        if len(seg) == 7 and seg[4] == "-" and seg[:4].isdigit() and seg[5:].isdigit():
            return seg
    return ""


def _insert_wx_row(c, it: dict[str, Any], chat, now: str) -> int:
    """没对上消息的图单独存一行。文件名留空——编一个"图片12345"会让用户
    以为真有这么个文件。"""
    cur = c.execute(
        "INSERT OR IGNORE INTO gallery_img"
        "(source, ref_id, chat_id, chat_key, chat_name, sender, sent_at,"
        " path, filename, bytes, md5, fmt, w, h, wx_kind, note, at)"
        " VALUES('wx',0,?,?,?,?,?,?,'',?,?,?,?,?,?,?,?)",
        (chat[0] if chat else None, chat[1] if chat else "", chat[2] if chat else "",
         "", int(it["mtime"]), it["path"], int(it["bytes"]), it["md5"],
         it["fmt"], int(it["w"]), int(it["h"]), it["kind"],
         "" if chat else "微信图片（没对上群）", now))
    return cur.rowcount


def _scan_messages(c) -> int:
    """聊天记录里的图片消息。数量最大（几万条），所以一条 SQL 批量插。

    这些行**没有像素**：微信只在库里留了 `[图片]`，图片本体在它自己的缓存里，
    本项目不碰。它们仍然值得进图库——"这张图谁在哪个群什么时候发的"
    本身就是答案，而且发图前后那几句群聊还能当上下文。
    """
    rows = c.execute(
        "SELECT m.id, m.chat_id, m.sent_at, m.text,"
        "       c.name AS chat_name, c.chat_key AS chat_key,"
        "       p.display_name AS sender"
        "  FROM message m"
        "  JOIN chat c ON c.id = m.chat_id"
        "  LEFT JOIN participant p ON p.id = m.participant_id"
        " WHERE m.kind = 'image'"
    ).fetchall()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for r in rows:
        # 有的图片消息带一句说明（"[图片] 缴费码"），那是有用信息，留成 note。
        note = (r["text"] or "").replace("[图片]", "").strip()
        cur = c.execute(
            "INSERT OR IGNORE INTO gallery_img"
            "(source, ref_id, chat_id, chat_key, chat_name, sender, sent_at, note, at)"
            " VALUES('msg',?,?,?,?,?,?,?,?)",
            (r["id"], r["chat_id"], r["chat_key"] or "", r["chat_name"] or "",
             r["sender"] or "", int(r["sent_at"] or 0), note[:200], now))
        n += cur.rowcount
    return n


def _scan_lib(c) -> int:
    """资料库里的图片附件。带 local_path，有像素。"""
    rows = c.execute(
        "SELECT a.id, a.filename, a.size, a.local_path,"
        "       m.chat_id, m.sent_at, c.name AS chat_name, c.chat_key AS chat_key,"
        "       p.display_name AS sender"
        "  FROM attachment a"
        "  JOIN message m ON m.id = a.message_id"
        "  JOIN chat c ON c.id = m.chat_id"
        "  LEFT JOIN participant p ON p.id = m.participant_id"
    ).fetchall()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for r in rows:
        name = (r["filename"] or "").strip()
        if Path(name).suffix.lower() not in IMG_EXT:
            continue
        cur = c.execute(
            "INSERT OR IGNORE INTO gallery_img"
            "(source, ref_id, chat_id, chat_key, chat_name, sender, sent_at,"
            " path, filename, bytes, at)"
            " VALUES('lib',?,?,?,?,?,?,?,?,?,?)",
            (r["id"], r["chat_id"], r["chat_key"] or "", r["chat_name"] or "",
             r["sender"] or "", int(r["sent_at"] or 0),
             r["local_path"] or "", name, int(r["size"] or 0), now))
        n += cur.rowcount
    return n


def _scan_files(c, root: str | Path | None) -> tuple[int, int]:
    """收件箱目录里的散图。用户把截图拖进来、或者从别处拷进来，都走这条路。

    返回 (新收进几张, 文件已经不在了几行)。后者不是错误：用户删掉图片后，
    图库里那行要标出来，而不是显示一个裂图。
    """
    if not root:
        return 0, 0
    base = Path(root)
    if not base.exists():
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            return 0, 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXT:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        key = str(p.resolve())
        if c.execute("SELECT 1 FROM gallery_img WHERE source='file' AND path=?",
                     (key,)).fetchone():
            continue
        cur = c.execute(
            "INSERT OR IGNORE INTO gallery_img"
            "(source, ref_id, chat_id, chat_key, chat_name, sender, sent_at,"
            " path, filename, bytes, note, at)"
            " VALUES('file',0,NULL,'',?,?,?,?,?,?,?,?)",
            # chat_name 存子目录名（收件箱 / 某个分类），sender 留空——
            # 本机图片没有发送人，写一个假的会让人以为是从群里来的。
            (p.parent.name if p.parent != base else "收件箱", "",
             int(st.st_mtime), key, p.name, int(st.st_size), "", now))
        n += cur.rowcount
    gone = 0
    for r in c.execute("SELECT id, path FROM gallery_img"
                       " WHERE source='file' AND path<>''").fetchall():
        if not Path(r["path"]).exists():
            c.execute("UPDATE gallery_img SET note=? WHERE id=?", ("文件已不在", r["id"]))
            gone += 1
    return n, gone


def ocr(store, limit: int = 30) -> int:
    """单独跑一轮识别（界面上「识别文字」按钮走这里）。

    单独包一层而不是让调用方直接摸 `_ocr_pending`，是因为**必须先 `ensure()`**：
    老库升级上来时 `wx_kind` / `ocr_state` 这些列还不存在，直接查会抛
    `no such column`——而且只有"没先打开过图库页"的人才会撞上，极难复现。
    """
    ensure(store)
    return _ocr_pending(store, limit=limit)


def _ocr_rows(store, rows, limit: int = 20) -> int:
    """把给定的这些行识别掉，返回识别出文字的条数。

    从 `_ocr_pending` 抽出来，是因为现在有两个入口：后台补（按 id 顺序）、
    以及问答时"现场看一眼"（按时间挑附近那几张）。两者的取行逻辑不同，
    但"解密 → 识别 → 落库"完全一样，分开写迟早会走偏。
    """
    from . import vision

    if limit <= 0 or not rows:
        return 0
    c = store.conn()
    rows = list(rows)[:limit]
    import tempfile
    todo: list[tuple[int, Path]] = []
    with tempfile.TemporaryDirectory(prefix="qy-gal-ocr-") as td:
        for r in rows:
            row = dict(r)
            got = load_image(row)
            if not got.get("ok"):
                # 解不开（缺 ffmpeg、密钥失效）：记 err，不要每轮重试。
                c.execute("UPDATE gallery_img SET ocr_state='err', note=? WHERE id=?",
                          ((got.get("err") or "")[:120], row["id"]))
                continue
            ext = ".png" if got.get("mime") == "image/png" else ".jpg"
            p = Path(td) / f"{row['id']}{ext}"
            try:
                p.write_bytes(got["data"])
            except OSError:
                continue
            todo.append((int(row["id"]), p))
        if not todo:
            c.commit()
            return 0
        res = vision.ocr_paths([p for _, p in todo], scale=2.5)
        n = 0
        for gid, p in todo:
            got = res.get(str(p)) or {}
            text = (got.get("text") or "").strip()
            if got.get("ok") and vision.usable(text):
                c.execute("UPDATE gallery_img SET ocr_text=?, ocr_state='done' WHERE id=?",
                          (text[:4000], gid))
                n += 1
            else:
                # 'none' = 认了但没认出字（缩略图、纯照片、表情包都这样）；
                # 'err' = 识别本身失败。两者必须分开：把"这张图没有字"记成失败，
                # 图库统计里就会出现"识别失败 3000 张"，看着像整个功能坏了。
                why = (got.get("err") or "").strip()
                blank = not why or "没识别出" in why
                c.execute(
                    "UPDATE gallery_img SET ocr_state=?, note=CASE WHEN ?<>'' THEN ?"
                    " ELSE note END WHERE id=?",
                    ("none" if blank else "err", "" if blank else why,
                     "" if blank else why[:120], gid))
    c.commit()
    return n


def ocr_left(store, since: int = 0, until: int = 0) -> int:
    """某段时间内还有多少张没识别过。

    批量任务的进度要靠它：任务开始时数一次当总量，之后每轮用
    `ocr_near` 返回的 `left` 递减。不能每轮都重新 count 一遍——
    识别中途新同步进来的图会让总数变大，进度条就倒着走了。
    """
    ensure(store)
    c = store.conn()
    sql = ("SELECT count(*) FROM gallery_img WHERE ocr_state='' AND path<>''")
    args: list[Any] = []
    if since:
        sql += " AND sent_at>=?"
        args.append(int(since))
    if until:
        sql += " AND sent_at<?"
        args.append(int(until))
    try:
        return int(c.execute(sql, args).fetchone()[0])
    except Exception:                                    # noqa: BLE001
        return 0


def ocr_near(store, since: int = 0, until: int = 0, limit: int = 12,
             before_days: int = 2, after_days: int = 1,
             budget: float = 6.0) -> dict[str, Any]:
    """把某段时间**前后**还没识别过的图片现场识别掉，给问答用。

    为什么需要这一步：图库有八千多张图，用户不会去点「识别文字」点到够
    （一轮 30 张，要点 280 次）。问"昨天有没有补课"，答案很可能就在
    昨天那张没人识别过的截图里——只搜已识别的那几十张，等于没检索图片。

    范围往前多留 `before_days` 天：通知往往是**提前**发的
    （12-07 发一张写着「12月9日补课」的截图）。往后留一天是余波
    （"昨天补完了"）。

    **按时间预算分批跑，不是一次全给。** 一天里可能发了一百多张图，
    全认完要一分钟，用户等不起。每批 4 张（一次进程），超时或认够 `limit`
    张就停；认不完的下次提问接着认（状态会落库，不会重复认）。

    返回 {ok, done, tried, left, err}；`left` 是这段时间还剩几张没认。
    """
    from . import vision

    if not since or not until:
        return {"ok": False, "done": 0, "tried": 0, "left": 0, "err": "没有时间范围"}
    if not vision.engine():
        return {"ok": False, "done": 0, "tried": 0, "left": 0, "err": "本机没有 OCR"}
    ensure(store)
    c = store.conn()
    lo = int(since) - max(0, before_days) * 86400
    hi = int(until) + max(0, after_days) * 86400
    where = (" FROM gallery_img WHERE ocr_state='' AND path<>''"
             " AND sent_at>=? AND sent_at<?")
    left = c.execute("SELECT count(*)" + where, (lo, hi)).fetchone()[0]
    if not left:
        return {"ok": True, "done": 0, "tried": 0, "left": 0, "err": ""}

    import time as _time
    t0 = _time.monotonic()
    done = tried = 0
    while done < limit and _time.monotonic() - t0 < budget:
        rows = c.execute(
            "SELECT *" + where +
            # 高清/原图优先：缩略图 210px 认出来的多半是错的，宁可少认几张
            " ORDER BY CASE WHEN wx_kind='thumb' THEN 1 ELSE 0 END, sent_at DESC"
            " LIMIT ?", (lo, hi, min(4, limit - done))).fetchall()
        if not rows:
            break
        tried += len(rows)
        done += _ocr_rows(store, rows, limit=len(rows))
        left = max(0, left - len(rows))
    return {"ok": True, "done": done, "tried": tried, "left": left, "err": ""}


def _ocr_pending(store, limit: int = 20) -> int:
    """给还没识别过的图片补 OCR。没有引擎就把状态记成 off，别每轮都试。

    微信图片要先解密才能识别，所以这里不能直接把 `path` 丢给 OCR——
    统一走 `load_image()`，普通文件读字节、`.dat` 先解密、wxgf 先转 JPEG。
    一次进程识别一整批，比逐张起进程快一个数量级。
    """
    from . import vision

    if limit <= 0:
        return 0
    c = store.conn()
    if not vision.engine():
        # 记成 off：界面上显示"本机没有 OCR"，也不会每轮重试几千次。
        c.execute("UPDATE gallery_img SET ocr_state='off'"
                  " WHERE ocr_state='' AND path<>''")
        c.commit()
        return 0
    # 高清图和原图先识别：缩略图只有 210px，认出来的多半是错的，
    # 排在后面既省时间，也不会让"识别了 3000 张却全是垃圾"占满结果。
    rows = c.execute("SELECT * FROM gallery_img WHERE ocr_state='' AND path<>''"
                     " ORDER BY CASE WHEN wx_kind='thumb' THEN 1 ELSE 0 END, id LIMIT ?",
                     (limit,)).fetchall()
    if not rows:
        return 0
    return _ocr_rows(store, rows, limit=limit)


def load_image(row: dict[str, Any] | None) -> dict[str, Any]:
    """拿到能直接显示/识别的图片字节。返回 {ok, data, mime, err}。

    普通文件直接读；`wx_kind` 有值说明这是微信的 `.dat`，要先解密，
    wxgf（HEVC）还要再过一道 ffmpeg。
    """
    p = path_of(row)
    if not p:
        return {"ok": False, "data": b"", "mime": "", "err": "原图不在本机"}
    if not (row.get("wx_kind") or "").strip():
        fmt = ((row.get("fmt") or p.suffix.lstrip(".")) or "").lower()
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
                "tif": "image/tiff", "tiff": "image/tiff"}.get(fmt, "")
        if not mime:
            return {"ok": False, "data": b"", "mime": "", "err": f"浏览器显示不了这个格式（{fmt or '未知'}）"}
        try:
            return {"ok": True, "data": p.read_bytes(), "mime": mime, "err": ""}
        except OSError as exc:
            return {"ok": False, "data": b"", "mime": "", "err": f"读不了：{exc}"}
    from . import wxpic
    k = wxpic.keys()
    if not k.get("ok"):
        return {"ok": False, "data": b"", "mime": "", "err": k.get("why") or "取不到图片密钥"}
    got = wxpic.decrypt_file(p, k["aes"], k["xor"])
    if not got.get("ok"):
        return {"ok": False, "data": b"", "mime": "", "err": got.get("err") or "解密失败"}
    return wxpic.to_display(got["data"], got["fmt"])


def add_file(store, src: str | Path, root: str | Path) -> dict[str, Any]:
    """把一张图收进图库（页面上拖进来 / 点"添加图片"走这里）。

    复制而不是移动：用户拖进来的可能是桌面上的原图，搬走了他自己就找不到了。
    重名自动加后缀，不覆盖。
    """
    ensure(store)
    p = Path(src)
    if not p.exists() or not p.is_file():
        return {"ok": False, "detail": "文件不在"}
    if p.suffix.lower() not in IMG_EXT:
        return {"ok": False, "detail": "这不是图片"}
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    dst = base / p.name
    i = 1
    while dst.exists():
        dst = base / f"{p.stem}-{i}{p.suffix}"
        i += 1
    try:
        shutil.copy2(p, dst)
    except OSError as exc:
        return {"ok": False, "detail": f"复制失败：{exc}"}
    res = scan(store, base, ocr_limit=1)
    row = store.conn().execute("SELECT id FROM gallery_img WHERE path=?",
                               (str(dst.resolve()),)).fetchone()
    return {"ok": True, "id": row["id"] if row else 0, "path": str(dst),
            "scanned": res}


# ────────────────────────────────────────────────────────── 查询
def _where(q: str, chat: str, source: str) -> tuple[str, list[Any]]:
    """拼 WHERE。搜索用 2 字词块做子串匹配，和资料库同一套理由：
    unicode61 会把一段中文切成整块 token，用户问"缴费码"永远命中不了。"""
    args: list[Any] = []
    sql = " WHERE 1=1"
    if source:
        sql += " AND source = ?"
        args.append(source)
    if chat:
        sql += " AND chat_key = ?"
        args.append(chat)
    terms = _terms_of(q)
    for t in terms:
        # 一条命中：文件名、群名、发送人、说明、识别出的文字，合起来搜。
        # 分开写五个 instr 既慢又难读，反正都是同一行的字段。
        sql += (" AND instr(lower(filename || ' ' || chat_name || ' ' || sender"
                " || ' ' || note || ' ' || ocr_text), ?) > 0")
        args.append(t)
    return sql, args


def search_ocr(store, terms: list[str], limit: int = 6,
               chat_key: str = "") -> list[dict[str, Any]]:
    """在已识别过文字的图片里按词块找。给问答当"第四条证据"。

    群里大量通知是截图：消息正文只有 `[图片]`，搜"补课""调课"永远搜不到，
    可字就在图里。这一路把 OCR 出来的文字当原文用，但有两条底线：

    1. **必须标清楚是识别结果**。系统 OCR 会认错字（"缴费"→"缴赞"），
       所以界面和提示词都要写明"这是图里的文字，可能有错"，并给出图片本身
       让用户点开核对——不能让它混在群消息里，看上去像谁说过的话。
    2. **只搜有文字的图**。8,000 多张里大多数还没识别或没字，全表扫
       `instr` 也能接受（单表 8 千行、无 join），但先按 `ocr_text<>''` 过滤，
       免得把没识别的图当成"没提到"。

    `terms` 用 OR 召回：问"昨天有没有补课"，图里可能只写了"补课"两个字；
    图里写「调课」的也算——补同义词，否则"同一件事不同叫法"永远搜不到。
    """
    from . import qa
    words = [t for t in (terms or []) if t]
    if not words:
        return []
    words = qa.expand_terms(words)
    ensure(store)
    c = store.conn()
    parts, args = [], []
    for t in words:
        parts.append("(instr(lower(coalesce(ocr_text,'')), ?) > 0)")
        args.append(t.lower())
    score = " + ".join(parts)
    # score 在 SELECT 和 WHERE 各出现一次，占位符也要给两遍
    sql = (f"SELECT id, chat_id, chat_key, chat_name, sender, sent_at, ocr_text,"
           f" wx_kind, w, h, path, filename, ({score}) AS cov"
           f" FROM gallery_img WHERE ocr_text<>'' AND ({score}) > 0")
    if chat_key:
        sql += " AND chat_key=?"
        args = args + args + [chat_key]
    else:
        args = args + args
    sql += " ORDER BY cov DESC, sent_at DESC LIMIT ?"
    args.append(max(1, limit))
    try:
        rows = c.execute(sql, args).fetchall()
    except Exception:                                    # noqa: BLE001
        return []                                        # 表坏了不该拖垮问答

    out: list[dict[str, Any]] = []
    for r in rows:
        text = (r["ocr_text"] or "").strip()
        if not text:
            continue
        cov = int(r["cov"] or 0)
        cover = cov / len(words)
        out.append({
            "id": int(r["id"]), "img_id": int(r["id"]),
            "text": text[:600], "sent_at": int(r["sent_at"] or 0),
            "chat_id": r["chat_id"], "chat_key": r["chat_key"] or "",
            "chat_name": r["chat_name"] or "", "sender": r["sender"] or "",
            # 分数只要能和消息 hit 同量级参与排序即可：命中越多越高，
            # 但封顶在消息通知的分数之下——图里的字终究是识别出来的，
            # 不该盖过群里白纸黑字的原文。
            "score": round(4.0 + 6.0 * cover, 2),
            "cover": round(cover, 2),
            "wx_kind": r["wx_kind"] or "", "w": int(r["w"] or 0),
            "h": int(r["h"] or 0), "has_file": bool(r["path"]),
            "filename": r["filename"] or "",
        })
    return out


def items(store, q: str = "", chat: str = "", source: str = "",
          order: str = "time:desc", limit: int = 60,
          offset: int = 0) -> dict[str, Any]:
    """图库一页。返回 {rows, total, stats}，total 是筛完之后的总数。"""
    ensure(store)
    c = store.conn()
    where, args = _where(q, chat, source)
    try:
        total = c.execute("SELECT count(*) FROM gallery_img" + where,
                          args).fetchone()[0]
    except Exception:                                    # noqa: BLE001
        return {"rows": [], "total": 0, "stats": {}}
    asc = order.endswith(":asc")
    sql = ("SELECT id, source, ref_id, chat_id, chat_key, chat_name, sender,"
           " sent_at, path, filename, bytes, ocr_text, ocr_state, note,"
           " fmt, w, h, wx_kind"
           " FROM gallery_img" + where +
           " ORDER BY sent_at " + ("ASC" if asc else "DESC") +
           " LIMIT ? OFFSET ?")
    rows = [dict(r) for r in c.execute(sql, args + [max(1, limit), max(0, offset)])]
    from . import wxpic
    has_ff = bool(wxpic.ffmpeg())
    for r in rows:
        r["has_file"] = bool(r["path"]) and Path(r["path"]).exists()
        # 能显示 = 有文件，且不是"需要 ffmpeg 才解得开的 wxgf"
        fmt = (r.get("fmt") or "").lower()
        r["showable"] = bool(r["has_file"]) and (
            not r.get("wx_kind") or fmt in ("jpeg", "png", "gif") or (fmt == "wxgf" and has_ff))
        # 列表里不返回整段识别文字，几百条一起传会把响应撑到几 MB。
        r["ocr_head"] = (r["ocr_text"] or "")[:80]
        r.pop("ocr_text", None)
    return {"rows": rows, "total": total, "stats": stats(store)}


def remove(store, ids: list[int]) -> dict[str, Any]:
    """从图库里删掉几张本机图片（连文件一起）。

    只删 `source='file'` 的：群消息里的图和资料库里的图是从库里推出来的，
    删了下一轮扫描又会回来，让用户以为"删不掉"。那两种要删得去原处删
    （群消息去消息页、资料库文件去资料库），这里明说。
    文件是本项目自己复制进来的副本，原图还在用户原来放的地方，所以删掉安全。
    """
    ensure(store)
    c = store.conn()
    gone, kept = 0, 0
    for gid in ids or []:
        try:
            gid = int(gid)
        except (TypeError, ValueError):
            continue
        row = c.execute("SELECT id, source, path FROM gallery_img WHERE id=?",
                        (gid,)).fetchone()
        if not row:
            continue
        if row["source"] != "file":
            kept += 1
            continue
        p = Path(row["path"] or "")
        if p.name:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass                       # 文件被别的程序占着：行照样删，下次扫描会补
        c.execute("DELETE FROM gallery_img WHERE id=?", (gid,))
        gone += 1
    c.commit()
    return {"ok": True, "removed": gone, "kept": kept}


def stats(store) -> dict[str, Any]:
    ensure(store)
    c = store.conn()
    try:
        row = c.execute(
            "SELECT count(*) AS n,"
            "       sum(CASE WHEN path<>'' THEN 1 ELSE 0 END) AS with_file,"
            "       sum(CASE WHEN ocr_state='done' THEN 1 ELSE 0 END) AS ocr_done,"
            "       sum(CASE WHEN ocr_state='off' THEN 1 ELSE 0 END) AS ocr_off,"
            "       sum(CASE WHEN ocr_state='none' THEN 1 ELSE 0 END) AS ocr_none,"
            "       sum(CASE WHEN ocr_state='err' THEN 1 ELSE 0 END) AS ocr_err,"
            "       sum(CASE WHEN ocr_state='' AND path<>'' THEN 1 ELSE 0 END) AS ocr_todo"
            "  FROM gallery_img").fetchone()
    except Exception:                                    # noqa: BLE001
        return {"n": 0, "with_file": 0, "ocr_done": 0, "ocr_off": 0}
    from . import vision, wxpic
    return {"n": row["n"] or 0, "with_file": row["with_file"] or 0,
            "ocr_done": row["ocr_done"] or 0, "ocr_off": row["ocr_off"] or 0,
            "ocr_none": row["ocr_none"] or 0, "ocr_err": row["ocr_err"] or 0,
            "ocr_todo": row["ocr_todo"] or 0,
            "engine": vision.engine(), "vision": bool(vision.available().get("vision")),
            "ffmpeg": bool(wxpic.ffmpeg())}


def item(store, gid: int) -> dict[str, Any] | None:
    ensure(store)
    r = store.conn().execute("SELECT * FROM gallery_img WHERE id=?",
                             (int(gid),)).fetchone()
    return dict(r) if r else None


def path_of(row: dict[str, Any] | None) -> Path | None:
    """原图在哪。没有像素（微信没落盘）就返回 None，界面显示占位。"""
    if not row:
        return None
    p = Path((row.get("path") or "").strip())
    return p if p.name and p.exists() else None


def context_of(store, row: dict[str, Any]) -> list[str]:
    """同一时段这个群里说了什么。

    发截图的人往往紧接着补一句"周五前交"——那句话才是答案，图片只是引子。
    只在有 chat_id 时查（收件箱里的散图没有群）。
    """
    if not row.get("chat_id"):
        return []
    t = int(row.get("sent_at") or 0)
    if not t:
        return []
    try:
        rows = store.conn().execute(
            "SELECT m.sent_at, m.text, p.display_name AS sender"
            "  FROM message m"
            "  LEFT JOIN participant p ON p.id = m.participant_id"
            " WHERE m.chat_id=? AND m.kind='text' AND m.text<>''"
            "   AND m.sent_at BETWEEN ? AND ?"
            " ORDER BY m.sent_at LIMIT ?",
            (row["chat_id"], t - CTX_SPAN, t + CTX_SPAN, CTX_MAX)).fetchall()
    except Exception:                                    # noqa: BLE001
        return []
    out = []
    for r in rows:
        hh = time.strftime("%H:%M", time.localtime(int(r["sent_at"] or 0)))
        who = (r["sender"] or "某人").strip()
        out.append(f"{hh} {who}：{(r['text'] or '').strip()[:120]}")
    return out


def evidence(store, ids: list[int]) -> list[dict[str, Any]]:
    """把选中的图整理成给模型看的那几条。

    返回每项：id / n（第几张）/ filename / chat_name / sender / sent_at /
    text（识别出的文字，可能为空）/ context（同一时段群聊）/ note。
    """
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for gid in ids or []:
        try:
            gid = int(gid)
        except (TypeError, ValueError):
            continue
        if gid in seen:
            continue
        seen.add(gid)
        row = item(store, gid)
        if not row:
            continue
        text = (row.get("ocr_text") or "").strip()
        out.append({
            "id": gid,
            "n": len(out) + 1,
            # 群消息里的图没有文件名（微信只留一句 [图片]），留空而不是编一个
            # "图片5640"——那串数字拼进答案里读着像真的文件名。
            "filename": (row.get("filename") or "").strip(),
            "chat_name": row.get("chat_name") or "",
            "sender": row.get("sender") or "",
            "sent_at": int(row.get("sent_at") or 0),
            "text": text[:TEXT_CAP],
            "context": context_of(store, row),
            "note": (row.get("note") or "").strip(),
            "has_file": bool(path_of(row)),
            "source": row.get("source") or "msg",
            # 缩略图（约 210px）识别出来的字经常是错的，提示词里要说清楚，
            # 否则模型会把"产土殇"当成原文抄进答案。
            "wx_kind": (row.get("wx_kind") or ""),
            "ocr_state": (row.get("ocr_state") or ""),
        })
        if len(out) >= 6:
            break
    return out


def prompt_lines(imgs: list[dict[str, Any]]) -> list[str]:
    """拼成提示词里的 [图1] 那几行。

    没有识别文字时**明说**"看不到图里的字"。不写这一句，模型会自己编
    "图片显示…"——那是最糟的一种错，用户没法从答案里看出它在猜。
    """
    out: list[str] = []
    for im in imgs:
        day = time.strftime("%Y-%m-%d %H:%M", time.localtime(im["sent_at"])) \
            if im.get("sent_at") else "时间不明"
        name = im.get("filename") or ""
        head = f"[图{im['n']}] " + (f"《{name}》" if name else "一张图片")
        # 收件箱里的图没有群：写成"发在《收件箱》"会被模型当成一个群名，
        # 答出来就是"这张图发在收件箱群"——一眼假。
        if im.get("source") == "file":
            head += f"（本机图片，{day}）"
        elif im.get("chat_name"):
            head += f"（{im['sender'] or '某人'} {day} 发在《{im['chat_name']}》）"
        else:
            head += f"（{day}）"
        body = [head]
        if im.get("note"):
            body.append(f"    发图时的说明：{im['note']}")
        if im.get("text"):
            # 缩略图（210px）识别出来的字常错，标一句让模型别当成原文抄。
            warn = "（这张只有缩略图，识别结果可能有错）" if im.get("wx_kind") == "thumb" else ""
            body.append(f"    图里的文字（OCR{warn}）：{im['text']}")
        else:
            body.append("    图里的文字：识别不出来（本机没有 OCR、字太小或没识别出字），"
                        "你看不到图片内容，不要描述图里有什么。")
        if im.get("context"):
            body.append("    同一时段群聊：" + " / ".join(im["context"]))
        out.append("\n".join(body))
    return out


def answer_of(imgs: list[dict[str, Any]]) -> str:
    """「这张图是哪来的」这类问题的直接答案：按元信息说清楚，不调模型。

    为什么不交给模型：它看不到像素，手里只有群名、发送人、时间和前后群聊。
    让模型"归纳"这几行，它要么复述一遍（不如我直接拼），要么答"没有找到
    相关记录"——而那明明就是答案。这类问题有确定答案，就该确定地回答，
    和 `kb.clock_answer` 处理"今天几号"是同一个道理。
    """
    if not imgs:
        return ""
    out: list[str] = []
    multi = len(imgs) > 1
    for im in imgs:
        day = time.strftime("%Y年%m月%d日 %H:%M", time.localtime(im["sent_at"])) \
            if im.get("sent_at") else "时间不明"
        name = im.get("filename") or ""
        # 多张一起问时必须标出"图2"，否则两句话都以"这张图"开头，读不出在说哪张。
        # 标了图号就不要再加"这张图"——"图2：这张图是…"读着别扭。
        if multi:
            subj = f"图{im['n']}" + (f"《{name}》" if name else "")
        else:
            subj = f"《{name}》" if name else "这张图"
        if im.get("source") == "file":
            where = im.get("chat_name") or "收件箱"
            out.append(f"{subj}是本机的一张图，{day} 收进图库（{where}）。")
        elif im.get("chat_name"):
            who = im.get("sender") or "有人"
            out.append(f"{subj}是{who}在{day}发到《{im['chat_name']}》的。")
        else:
            out.append(f"{subj}是 {day} 的。")
        if im.get("note"):
            out.append(f"发图时写的是「{im['note']}」。")
        if im.get("text"):
            out.append(f"图里的文字：{im['text'][:200]}")
        elif im.get("wx_kind") == "thumb":
            out.append("这张只找到缩略图，字太小没识别出来，只能按来源信息回答。")
        elif im.get("source") != "file":
            out.append("图里的文字没识别出来，只能按来源信息回答。")
        ctx = im.get("context") or []
        if ctx:
            out.append("同一时段群里在说：" + "；".join(ctx[:3]) + "。")
    return "".join(out)


def blob_text(imgs: list[dict[str, Any]]) -> str:
    """图片能提供的全部文字，给答案体检当语料（判"日期是不是编的"用）。"""
    parts: list[str] = []
    for im in imgs or []:
        parts.append(str(im.get("filename") or ""))
        parts.append(str(im.get("text") or ""))
        parts.extend(im.get("context") or [])
        parts.append(str(im.get("note") or ""))
    return " ".join(p for p in parts if p)


def digest(path: str | Path) -> str:
    """文件指纹。目前只用来给上传的图去重（同一个文件拖两次只留一份）。"""
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def fake_ref(path: str) -> int:
    """给收件箱文件一个稳定的整数引用（部分索引里 ref_id 是 0，这里只是备用）。"""
    return zlib.crc32(str(path).encode("utf-8"))
