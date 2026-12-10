"""改代码前先留一份能回滚的快照。

    python tools/backup.py            # 备份到 backup/<时间戳>/
    python tools/backup.py --list     # 看现有备份

数据库必须用 sqlite3 的 backup API，不能直接复制文件：库开着 WAL，
最近的写入还在 .db-wal 里，只拷 .db 会丢数据、甚至拷到半页状态。
backup API 会把 WAL 合并进快照，拿到的是"此刻可用"的一致副本。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "backup"

# 源码与构建配置：体积小、改动频繁，每次全备
CODE_DIRS = ["qunyu", "tests", "tools"]
CODE_FILES = ["群语.spec", "build.py", "run_qunyu.py", "README.md"]

# 数据库：不可再生，优先保证
DATABASES = ["dist/data/qunyu.db", "data/qunyu.db"]

# 产物：回滚时能直接换回去
ARTIFACTS = ["dist/群语.exe"]


def _snapshot_db(src: Path, dst: Path) -> str:
    """用 backup API 做一致性快照，返回一句说明。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        o = sqlite3.connect(str(dst))
        try:
            s.backup(o)          # 会带上 WAL 里未落盘的改动
            n = o.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            o.close()
    finally:
        s.close()
    size = dst.stat().st_size / 1048576
    return f"{src} → {size:.1f} MB，integrity={n}"


def run() -> int:
    stamp = time.strftime("%Y-%m-%d-%H%M")
    dst = BACKUP / stamp
    if dst.exists():
        dst = BACKUP / f"{stamp}-{int(time.time()) % 1000}"

    print(f"备份到 {dst}")
    dst.mkdir(parents=True)

    # 1) 源码
    for d in CODE_DIRS:
        src = ROOT / d
        if not src.exists():
            continue
        shutil.copytree(src, dst / "code" / d,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        print(f"  源码 {d}/")
    for f in CODE_FILES:
        src = ROOT / f
        if src.exists():
            (dst / "code").mkdir(exist_ok=True)
            shutil.copy2(src, dst / "code" / f)
            print(f"  配置 {f}")

    # 2) 数据库（一致性快照）
    dbs = []
    for rel in DATABASES:
        src = ROOT / rel
        if not src.exists():
            continue
        note = _snapshot_db(src, dst / "data" / Path(rel).name)
        dbs.append(f"- `{rel}`：{note}")
        print(f"  数据库 {note}")

    # 3) 产物
    exes = []
    for rel in ARTIFACTS:
        src = ROOT / rel
        if not src.exists():
            continue
        (dst / "dist").mkdir(exist_ok=True)
        shutil.copy2(src, dst / "dist" / Path(rel).name)
        mb = src.stat().st_size / 1048576
        exes.append(f"- `{rel}`（{mb:.1f} MB，{time.strftime('%m-%d %H:%M', time.localtime(src.stat().st_mtime))}）")
        print(f"  产物 {rel}（{mb:.1f} MB）")

    # 4) 回滚说明
    (dst / "RESTORE.md").write_text(
        f"""# 回滚说明 · {stamp}

## 这份备份是什么

改动「附件去重与版本管理」之前的完整快照。

## 怎么回滚

代码：

```
cp -r backup/{dst.name}/code/qunyu   ./
cp -r backup/{dst.name}/code/tests   ./
cp    backup/{dst.name}/code/群语.spec ./
```

数据库（**先关掉群语，否则文件被占用**）：

```
cp backup/{dst.name}/data/qunyu.db dist/data/qunyu.db
rm -f dist/data/qunyu.db-wal dist/data/qunyu.db-shm
```

删掉 `-wal` / `-shm` 是必须的：它们是旧库的增量日志，
留着盖到新库上会直接损坏。

可执行文件：

```
cp backup/{dst.name}/dist/群语.exe dist/群语.exe
```

## 内容清单

{dbs[0] if dbs else '- 无数据库'}
{chr(10).join(exes) if exes else '- 无产物'}

## 注意

- 备份里的数据库是**快照**，不含此后新增的消息。回滚等于丢掉这之后同步的内容
  （微信缓存里通常还在，重新同步能补回来）。
- 附件实体文件（data 目录下的 docx/pdf 等）没有备份：本次改动不删除任何
  原始文件，去重只做逻辑合并与"移到回收目录"，可逆。
""",
        encoding="utf-8")

    total = sum(f.stat().st_size for f in dst.rglob("*") if f.is_file()) / 1048576
    print(f"\n完成：{total:.1f} MB  →  {dst}")
    return 0


def show() -> int:
    if not BACKUP.exists():
        print("还没有备份")
        return 0
    for d in sorted(BACKUP.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        mb = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1048576
        print(f"{d.name}  {mb:.1f} MB")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    raise SystemExit(show() if a.list else run())
