"""提醒自检：真的挂一个托盘图标，真的弹一个气泡。

    python tools/smoke_remind.py

弹完自己退出（约 6 秒）。改完提醒逻辑后跑一遍——气泡是系统 API，
单元测试只能证明"该弹"，证明不了"弹得出来"。
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qunyu.config import Config          # noqa: E402
from qunyu.enrich import Enricher        # noqa: E402
from qunyu.remind import Reminder        # noqa: E402
from qunyu.store import RawMessage, Store  # noqa: E402
from qunyu.tray import Tray              # noqa: E402


def main() -> int:
    tray = Tray(tooltip="群语 · 提醒自检")
    if not tray.start():
        print("托盘起不来（非 Windows 或没有图形会话），跳过")
        return 1
    print("托盘已就绪")

    tmp = Path(tempfile.mkdtemp())
    store = Store(tmp / "t.db")
    now = int(time.time())
    # 造一条 29 分钟后开始的事：提前半小时的提醒点刚好在一分钟前，
    # 落在"允许迟到"的窗口里，tick 一次就该弹。
    store.insert_messages([RawMessage(
        chat_key="chat:自检", chat_name="自检群",
        text="今天下午的班会改到实验楼302", sent_at=now - 3600,
        sender_key="user:me", sender_name="我", source="test")])
    en = Enricher(store, Config.load())

    # 直接写事件，绕开抽取规则：自检只关心提醒，不关心抽取
    chat = store.conn().execute("SELECT id FROM chat LIMIT 1").fetchone()
    msg = store.conn().execute("SELECT id FROM message LIMIT 1").fetchone()
    start = now + 29 * 60
    store.insert_events([(chat["id"], msg["id"], "meeting", "自检 · 实验楼302班会",
                          start, start + 3600, 0, "实验楼302", "", None, "selftest",
                          time.strftime("%Y-%m-%dT%H:%M:%S"))])

    rem = Reminder(store, tray=tray, lead=30 * 60)
    fired = rem.tick(now)
    print("本次弹出：", [(f["title"], f["start_at"]) for f in fired])
    if not fired:
        print("没有触发提醒，检查 remind_at / schedule 窗口")
        tray.stop()
        return 1

    print("气泡已发出，停 4 秒后退出（看屏幕右下角）")
    time.sleep(4)
    tray.stop()
    en = None
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
