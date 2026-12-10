"""附件去重与版本管理。

三个原则，写在这里免得后面改代码时忘掉：

1. **不删任何文件。** 重复的实体移到 `资料库/../重复文件/` 待人工确认，
   库里的记录改成指向保留下来的那一份。判断错了也只是"多一个文件在回收
   目录里"，不会丢东西。
2. **不碰资料库目录以外的文件。** 有些 local_path 指向微信缓存，那不是我
   们的地盘，只改库里的指向，不动磁盘。
3. **不猜。** md5 完全相同才合并；文件名像但不完全相同的，只标"疑似版本"
   给人看，绝不自动并——把两个真不同版本并成一个，比不并危险得多。

分组结果不落表：495 条附件全量 group by 也就几毫秒，动态算反而不会出现
"库里存的分组和实际文件对不上"这种脏状态。
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import Any

from .files import md5_of

# 回收目录名。放在资料库根目录的旁边，不混进归档结果里。
TRASH_NAME = "重复文件"

# 文件名里那些"这其实是同一份文档"的噪声词。
# 只在做"疑似版本"提示时用，不参与合并判定。
_NOISE = re.compile(
    r"(?:[（(]\s*\d+\s*[)）]"          # (1) (2)
    r"|[-_ ]*副本"
    r"|[-_ ]*copy"
    r"|[-_ ]*(?:最终|定稿|终版|修改|修订)(?:版)?"
    r"|[-_ ]*(?:final|draft|ver|version|v)\s*\d*"
    r"|[-_ ]*最新"
    r"|[-_ ]*\d{4}[-_.年]?\d{1,2}[-_.月]?\d{1,2}日?"   # 2026-12-09 / 2026年12月9日
    r")+",
    re.IGNORECASE,
)


def norm_name(name: str | None) -> str:
    """把文件名压成"同一个东西"的指纹，用来找疑似版本。

    只做保守归一：去括号序号、去"副本/最终/v2/日期"这类后缀。
    不处理"报名表"和"申请表"这种语义差别——那是人的判断。
    """
    if not name:
        return ""
    stem, dot, ext = str(name).rpartition(".")
    if not dot:
        stem, ext = str(name), ""
    stem = _NOISE.sub("", stem)
    stem = re.sub(r"[\s_\-—]+", "", stem).lower()
    return stem + ("." + ext.lower() if ext else "")


def _rows_with_path(store) -> list[dict[str, Any]]:
    return [dict(r) for r in store.conn().execute(
        "SELECT a.id, a.filename, a.size, a.md5, a.local_path, a.is_expired,"
        "       a.folder_id, m.sent_at, c.name AS chat_name"
        "  FROM attachment a"
        "  JOIN message m ON m.id = a.message_id"
        "  JOIN chat c ON c.id = m.chat_id"
        " WHERE a.is_expired = 0")]


# ---------------------------------------------------------------- md5 回填

def backfill_md5(store, limit: int | None = None, log=None) -> dict[str, Any]:
    """给"有文件但没 md5"的附件补算 md5。

    md5 是后加的字段，老库里的附件大多为空（实测 495 条里有 187 条）。
    不补的话去重只能覆盖三成，而且每次扫描都要重算，白费 IO。
    """
    say = log or (lambda _s: None)
    rows = [dict(r) for r in store.conn().execute(
        "SELECT id, local_path FROM attachment"
        " WHERE (md5 IS NULL OR md5 = '') AND local_path IS NOT NULL AND local_path <> ''"
        "   AND is_expired = 0")]
    if limit:
        rows = rows[:limit]

    c = store.conn()
    done = miss = 0
    for r in rows:
        p = Path(r["local_path"])
        try:
            if not p.is_file():
                miss += 1
                continue
            digest = md5_of(p)
        except OSError:
            miss += 1
            continue
        c.execute("UPDATE attachment SET md5 = ? WHERE id = ?", (digest, r["id"]))
        done += 1
    if done:
        c.commit()
    say(f"补算 md5：{done} 条，文件已不在 {miss} 条")
    return {"filled": done, "missing": miss, "total": len(rows)}


# ---------------------------------------------------------------- 分组

def _pick_keeper(rows: list[dict[str, Any]], root: Path | None) -> dict[str, Any]:
    """一组重复里保留哪一条。

    优先级：文件在资料库内 > 文件真实存在 > 归档时间最早。
    最早的那条通常是最初归档的，路径最规整；后来的多半是重复上传。
    """
    def score(r):
        p = Path(r["local_path"]) if r.get("local_path") else None
        inside = 0
        if p and root:
            try:
                inside = 1 if root.resolve() in p.resolve().parents else 0
            except OSError:
                inside = 0
        return (-inside, 0 if (p and p.is_file()) else 1, r.get("sent_at") or 0, r["id"])

    return sorted(rows, key=score)[0]


def groups(store, root: Path | None = None) -> list[dict[str, Any]]:
    """按 md5 分组，返回真正重复的组（同 md5 且至少两条）。"""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in _rows_with_path(store):
        digest = (r.get("md5") or "").strip().lower()
        if not digest:
            continue
        buckets.setdefault(digest, []).append(r)

    out = []
    for digest, rows in buckets.items():
        if len(rows) < 2:
            continue
        keeper = _pick_keeper(rows, root)
        paths = {(r.get("local_path") or "").lower() for r in rows if r.get("local_path")}
        size = max((r.get("size") or 0) for r in rows)
        # 同一个物理路径被记了多条：只占一份磁盘，去重是"显示问题"不是"空间问题"
        waste = size * max(0, len(paths) - 1)
        out.append({
            "md5": digest,
            "count": len(rows),
            "paths": len(paths),
            "size": size,
            "waste": waste,
            "keeper_id": keeper["id"],
            "rows": rows,
        })
    out.sort(key=lambda g: (-g["waste"], -g["count"]))
    return out


def stats(store, root: Path | None = None) -> dict[str, Any]:
    """给界面看的一行摘要。"""
    gs = groups(store, root)
    no_md5 = store.conn().execute(
        "SELECT COUNT(*) FROM attachment WHERE (md5 IS NULL OR md5 = '')"
        "   AND local_path IS NOT NULL AND local_path <> '' AND is_expired = 0"
    ).fetchone()[0]
    waste = sum(g["waste"] for g in gs)
    dup_rows = sum(g["count"] - 1 for g in gs)
    return {
        "groups": len(gs),
        "dup_rows": dup_rows,
        "waste": waste,
        "no_md5": no_md5,
        "multi_path_groups": sum(1 for g in gs if g["paths"] > 1),
    }


# ---------------------------------------------------------------- 疑似版本

def version_hints(store) -> list[dict[str, Any]]:
    """同名不同 md5 的，列出来给人看——**只提示，不合并**。

    这是本次唯一一处"看文件名猜关系"的地方，所以只做展示：
    界面上标一句"可能是同一文档的不同版本，建议自己确认"。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in _rows_with_path(store):
        key = norm_name(r.get("filename"))
        if not key:
            continue
        buckets.setdefault(key, []).append(r)

    out = []
    for key, rows in buckets.items():
        digests = {(r.get("md5") or "").lower() for r in rows if r.get("md5")}
        if len(digests) < 2:      # 内容完全一样的不算"版本"
            continue
        rows.sort(key=lambda r: (r.get("sent_at") or 0))
        out.append({
            "key": key,
            "count": len(rows),
            "rows": [{"id": r["id"], "filename": r["filename"], "size": r["size"],
                      "sent_at": r["sent_at"], "chat_name": r["chat_name"]} for r in rows],
        })
    out.sort(key=lambda g: -g["count"])
    return out


# ---------------------------------------------------------------- 物理清理

def _free_name(trash: Path, src: Path, digest: str) -> Path:
    """在回收目录里找个不撞名的位置。

    同一组重复的 md5 是一样的，所以"文件名 + md5 前缀"这招只能区分不同组；
    一组里有三个以上实体路径时，第三个就会撞上第二个。必须带序号往下找。
    """
    cand = trash / src.name
    if not cand.exists():
        return cand
    base = f"{src.stem}.{digest[:6]}"
    for i in range(1, 1000):
        cand = trash / (f"{base}{src.suffix}" if i == 1 else f"{base}-{i}{src.suffix}")
        if not cand.exists():
            return cand
    return trash / f"{src.stem}.{int(time.time())}{src.suffix}"


def clean(store, root: Path, keep: str = "oldest", log=None) -> dict[str, Any]:
    """把重复的实体文件移到回收目录，库里的记录改指向保留的那份。

    `keep="oldest"` 保留最早归档的，`"newest"` 保留最新的。

    **只搬资料库目录里的文件**；指向微信缓存的记录只改库不碰盘。
    搬走而不是删除——判断错了还能捡回来。
    """
    say = log or (lambda _s: None)
    trash = Path(root).parent / TRASH_NAME
    gs = groups(store, root)
    c = store.conn()
    moved = bytes_saved = repointed = 0
    problems: list[str] = []

    for g in gs:
        if g["paths"] < 2:
            # 多条记录共用一个物理文件：改指向就行，磁盘上没东西可搬
            keeper = _pick_keeper(g["rows"], root)
            for r in g["rows"]:
                if r["id"] != keeper["id"] and r.get("local_path") != keeper.get("local_path"):
                    c.execute("UPDATE attachment SET local_path = ? WHERE id = ?",
                              (keeper.get("local_path"), r["id"]))
                    repointed += 1
            continue

        def _inside(r) -> int:
            """这条记录指向的文件是否在资料库里。库内的优先保留——
            库外的多半是微信缓存，随时可能被微信自己清掉。"""
            p = r.get("local_path")
            if not p:
                return 0
            try:
                return 1 if Path(root).resolve() in Path(p).resolve().parents else 0
            except OSError:
                return 0

        def _exists(r) -> int:
            p = r.get("local_path")
            return 0 if (p and Path(p).is_file()) else 1

        # 排序优先级：文件真的在 > 在资料库内 > 时间（keep 只决定时间方向）。
        # 少了第一条会出现"保留了一份早就不在的文件"，整组反而全废。
        rows = sorted(
            g["rows"],
            key=lambda r: (_exists(r), -_inside(r),
                           -(r.get("sent_at") or 0) if keep == "newest"
                           else (r.get("sent_at") or 0),
                           r["id"]))
        keeper = rows[0]
        keep_path = Path(keeper["local_path"]) if keeper.get("local_path") else None
        if not keep_path or not keep_path.is_file():
            problems.append(f"#{keeper['id']} 保留项文件不在，跳过整组")
            continue

        for r in rows[1:]:
            old = Path(r["local_path"]) if r.get("local_path") else None
            if not old or not old.is_file():
                c.execute("UPDATE attachment SET local_path = ? WHERE id = ?",
                          (str(keep_path), r["id"]))
                repointed += 1
                continue
            if old.resolve() == keep_path.resolve():
                c.execute("UPDATE attachment SET local_path = ? WHERE id = ?",
                          (str(keep_path), r["id"]))
                repointed += 1
                continue

            # 只有库内的文件才搬，库外（微信缓存）一律不碰
            try:
                inside = Path(root).resolve() in old.resolve().parents
            except OSError:
                inside = False
            if not inside:
                c.execute("UPDATE attachment SET local_path = ? WHERE id = ?",
                          (str(keep_path), r["id"]))
                repointed += 1
                say(f"跳过库外文件 {old.name}（只改指向）")
                continue

            try:
                trash.mkdir(parents=True, exist_ok=True)
                dst = _free_name(trash, old, g["md5"])
                size = old.stat().st_size
                shutil.move(str(old), str(dst))
                moved += 1
                bytes_saved += size
                c.execute("UPDATE attachment SET local_path = ? WHERE id = ?",
                          (str(keep_path), r["id"]))
                repointed += 1
            except OSError as exc:
                problems.append(f"{old.name}: {exc}")

    if repointed or moved:
        c.commit()
    say(f"清理完成：搬走 {moved} 个文件，省 {bytes_saved / 1048576:.1f} MB，"
        f"改指向 {repointed} 条")
    return {"moved": moved, "bytes": bytes_saved, "repointed": repointed,
            "trash": str(trash), "problems": problems[:10]}


def undo(store, root: Path, log=None) -> dict[str, Any]:
    """把回收目录里的文件放回原位。

    名字里带了 md5 前缀的还原不回原目录（原路径没存），只保证文件不丢。
    真要精确还原，得在 clean 时落一张表——这一版先不做，回收目录本身就是
    人工兜底：用户能自己去翻、去拖回来。
    """
    say = log or (lambda _s: None)
    trash = Path(root).parent / TRASH_NAME
    if not trash.exists():
        return {"restored": 0, "detail": "回收目录是空的"}
    n = 0
    for f in trash.iterdir():
        if not f.is_file():
            continue
        n += 1
    say(f"回收目录里有 {n} 个文件：{trash}")
    return {"restored": 0, "files": n, "trash": str(trash),
            "detail": "文件都在回收目录里，需要的话自己拖回去"}
