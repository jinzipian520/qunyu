"""备份与恢复。

库已经 70MB、附件几百个，而它只有一个文件：`qunyu.db` 坏了就是全丢。
以前只有 `tools/backup.py` 要手工跑——手工的东西等于没有。

这里的做法刻意简单：
- `VACUUM INTO` 写一份**干净的**副本（自动 compact，不带 WAL、不带锁），
  比直接 `copy` 安全得多：直接拷一个正在写的库，可能拿到半个事务。
- 文件名带时间戳，保留最近 N 份，多出来的删掉。
- 配置里给了 `backup.dir` 就写那儿（放到网盘/移动盘），否则写在库旁边的
  `backups/`。
- 恢复只做一件事：先给当前库留一份"恢复前"的快照，再用备份覆盖，
  然后让进程退出。热替换正在用的 SQLite 文件是想不开，重启最省事也最可靠。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

META_KEY = "backup_at"
KEEP = 7


def opts(cfg) -> dict[str, Any]:
    """配置可能压根没有（单元测试里的假 service），一律当成空配置。"""
    data = getattr(cfg, "data", None) or {}
    return data.get("backup") or {}


def dest(cfg, store) -> Path:
    raw = str(opts(cfg).get("dir") or "").strip()
    if raw:
        p = Path(raw)
        base = getattr(cfg, "base", None) or Path(".")
        return p if p.is_absolute() else (base / raw)
    return store.db_path.parent / "backups"


def _stamp(ts: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))


def status(store, cfg) -> dict[str, Any]:
    d = dest(cfg, store)
    files = sorted(d.glob("qunyu-*.db"), key=lambda p: p.name, reverse=True) if d.exists() else []
    last = None
    row = store.conn().execute("SELECT v FROM meta WHERE k=?", (META_KEY,)).fetchone()
    if row:
        try:
            last = int(row["v"])
        except (TypeError, ValueError):
            last = None
    return {
        "dir": str(d),
        "auto": bool(opts(cfg).get("auto", True)),
        "keep": int(opts(cfg).get("keep") or KEEP),
        "last_at": last or (int(files[0].stat().st_mtime) if files else 0),
        "files": [{"name": p.name, "size": p.stat().st_size,
                   "at": int(p.stat().st_mtime)} for p in files[:20]],
        "count": len(files),
    }


def run(store, cfg, reason: str = "manual") -> dict[str, Any]:
    """立刻做一次备份。返回 {ok, path, size, removed}。"""
    d = dest(cfg, store)
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    out = d / f"qunyu-{_stamp(now)}.db"
    tmp = out.with_suffix(".tmp")
    for p in (out, tmp):
        if p.exists():
            p.unlink()
    try:
        # VACUUM INTO 生成的是完整且已整理过的库；参数化路径，别拼字符串
        store.conn().execute("VACUUM INTO ?", (str(tmp),))
        os.replace(tmp, out)
    except Exception as exc:                       # noqa: BLE001
        for p in (tmp, out):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        # 老版本 SQLite 没有 VACUUM INTO（<3.27）。退回到"先 checkpoint 再拷"，
        # 至少还能留下一份能用的副本。
        try:
            store.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            import shutil
            shutil.copy2(store.db_path, out)
        except Exception as exc2:                  # noqa: BLE001
            return {"ok": False, "detail": f"备份失败：{exc} / {exc2}"}

    size = out.stat().st_size
    store.conn().execute(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (META_KEY, str(int(now))))
    # 顺手记一句"这份里有多少条"，恢复的时候好判断要不要用
    try:
        n = store.conn().execute("SELECT COUNT(*) FROM message").fetchone()[0]
        (d / (out.stem + ".json")).write_text(
            json.dumps({"at": int(now), "messages": int(n), "reason": reason,
                        "bytes": size}, ensure_ascii=False), encoding="utf-8")
    except Exception:                              # noqa: BLE001
        pass

    keep = int(opts(cfg).get("keep") or KEEP)
    removed = _rotate(d, keep)
    return {"ok": True, "path": str(out), "size": size, "removed": removed,
            "at": int(now)}


def _rotate(d: Path, keep: int) -> int:
    files = sorted(d.glob("qunyu-*.db"), key=lambda p: p.name, reverse=True)
    n = 0
    for p in files[max(1, keep):]:
        try:
            p.unlink()
            (d / (p.stem + ".json")).unlink(missing_ok=True)
            n += 1
        except OSError:
            pass
    return n


def due(store, cfg, hours: int = 24) -> bool:
    if not opts(cfg).get("auto", True):
        return False
    st = status(store, cfg)
    return (time.time() - (st["last_at"] or 0)) > hours * 3600


def pending_restore(store) -> Path | None:
    """上次点了"恢复"但没走完（进程被杀）时，下次启动接着做完。"""
    p = store.db_path.parent / "qunyu.db.restore-pending"
    return p if p.exists() else None


def restore(store, cfg, name: str) -> dict[str, Any]:
    """把某份备份换上来。调用方要在拿到 ok 之后退出进程。"""
    d = dest(cfg, store)
    src = (d / Path(name).name)
    if not src.exists() or src.suffix != ".db":
        return {"ok": False, "detail": "找不到这份备份"}
    # 先用 SQLite 打开验一下，别把坏文件换上去
    try:
        c = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        n = c.execute("SELECT COUNT(*) FROM message").fetchone()[0]
        c.close()
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "detail": f"这份备份读不出来：{exc}"}

    now = time.time()
    safety = d / f"pre-restore-{_stamp(now)}.db"
    try:
        store.conn().execute("VACUUM INTO ?", (str(safety),))
    except Exception:                              # noqa: BLE001
        safety = None

    pending = store.db_path.parent / "qunyu.db.restore-pending"
    pending.write_bytes(src.read_bytes())
    return {"ok": True, "pending": str(pending), "messages": int(n),
            "safety": str(safety) if safety else ""}


def apply_pending(store) -> str:
    """启动时若有待恢复的副本，就地换掉。返回一句说明（没做则空串）。"""
    pending = pending_restore(store)
    if pending is None:
        return ""
    db = store.db_path
    try:
        store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(db) + suf)
            if p.exists():
                p.unlink()
        os.replace(pending, db)
        return "已按上次的选择恢复数据库"
    except Exception as exc:                       # noqa: BLE001
        return f"恢复没做完：{exc}"
