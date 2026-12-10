"""处理管道：探测 → 拉取 → 归一化去重 → 入库 → 推进游标。

一次同步失败不能污染已有数据，所以整个过程是「先算后写」：
所有行准备完毕才开始事务，出错整体回滚，游标不前进。
"""

from __future__ import annotations

import traceback
from datetime import datetime, timezone
from typing import Any, Callable

from .collectors import build
from .config import Config
from .store import Store

Logger = Callable[[str], None]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sync_all(store: Store, cfg: Config, logger: Logger | None = None) -> list[dict[str, Any]]:
    log = logger or (lambda s: None)
    results: list[dict[str, Any]] = []

    for ccfg in cfg.collectors():
        col = build(ccfg)
        if col is None:
            results.append({"source": ccfg.get("name", "?"), "ok": False,
                            "detail": f"未知通道类型 {ccfg.get('type')!r}"})
            continue

        probe = col.probe()
        if not probe.get("ok"):
            log(f"[{col.name}] 通道不可用：{probe.get('detail')}")
            results.append({"source": col.name, "ok": False, "detail": probe.get("detail", "")})
            continue

        started = _now()
        try:
            cursor = store.get_cursor(col.name)
            messages, new_cursor = col.pull(cursor)
            # 解析账本先于入库输出：用户要知道"少掉的那些行去哪了"
            for rep in getattr(col, "last_reports", []) or []:
                log(f"  · {rep.file}：{rep.summary()}")
                for note in rep.notes:
                    log(f"      {note}")
            inserted, merged = store.insert_messages(messages)
            # 名册单独同步：消息只覆盖说过话的人，通讯录要的是"在群里的人"。
            # 失败不影响消息入库——通讯录是增益，不该拖垮主链路。
            roster_info: dict[str, Any] = {}
            try:
                rows = col.roster()
                if rows:
                    from . import people as _people
                    roster_info = _people.upsert_roster(store, rows, log=log)
            except Exception as exc:  # noqa: BLE001
                log(f"[{col.name}] 名册同步失败（不影响消息入库）：{exc}")
            store.set_cursor(
                col.name,
                "",
                new_cursor.get("last_seq"),
                new_cursor.get("last_ts"),
                new_cursor.get("extra"),
            )
            store.log_ingest(col.name, started, len(messages), inserted, merged)
            log(f"[{col.name}] 拉取 {len(messages)} · 新增 {inserted} · 合并 {merged}")
            results.append({
                "source": col.name, "ok": True, "pulled": len(messages),
                "inserted": inserted, "merged": merged,
                "detail": f"新增 {inserted}，合并重复 {merged}",
                "roster": roster_info,
                "reports": [
                    {"file": r.file, "parsed": r.parsed, "orphans": r.orphans,
                     "bad_time": r.bad_time, "summary": r.summary(), "notes": r.notes}
                    for r in (getattr(col, "last_reports", []) or [])
                ],
            })
        except Exception as exc:
            store.log_ingest(col.name, started, 0, 0, 0, error=f"{exc}\n{traceback.format_exc()[-800:]}")
            log(f"[{col.name}] 失败：{exc}")
            results.append({"source": col.name, "ok": False, "detail": str(exc)})

    return results
