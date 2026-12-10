"""采集端模板：往群语的 /api/ingest 推送消息。

这就是"实时"的客户端一侧。任何能拿到消息的程序——本地库读取、窗口读屏、
第三方导出器、甚至你自己的脚本——只要按这个格式 POST，界面会在 1 秒内出现。

推送是幂等的：同一条消息重复推、乱序推、断点续推都不会产生重复行。
所以采集端不需要维护游标，只管把看到的消息推过来。

用法：
    python tools/push_demo.py --port 8765 --token <令牌> --count 5 --interval 2

    # 或者集群一次推多条（更快）
    python tools/push_demo.py --port 8765 --count 200 --batch 50 --interval 0
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import urllib.request
import uuid

SENDERS = ["张三", "李四", "王五", "赵六", "老陈", "小林"]
CHATS = ["AI 产品交流群", "周四读书会", "阳光小区业主群"]
LINES = [
    "这个报价我看了，8 万以内可以谈",
    "明天下午三点线上同步一下进度",
    "接龙：1. 张三 2. 李四 3. 王五",
    "刚上传的文档在群文件里，第三页有改动",
    "楼上说得对，我补充一个数据源",
    "https://example.com/report/2026-q4",
    "会议纪要我来整理，今晚发群里",
    "这条先撤回，我说错了",
]
SEQ = 0


def push(port: int, token: str, messages: list[dict], timeout: float = 10.0) -> dict:
    body = json.dumps({"messages": messages}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ingest",
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Qunyu-Token": token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def make_message(chat: str | None = None) -> dict:
    global SEQ
    SEQ += 1
    chat = chat or random.choice(CHATS)
    sender = random.choice(SENDERS)
    return {
        "chat_name": chat,
        "sender_name": sender,
        "text": random.choice(LINES),
        # 不传 sent_at 就由服务端记 0；真实采集端必须给准确时间
        "sent_at": int(time.time()),
        # server_id 必须唯一且稳定。真实采集端用微信自己的 msg_id/SvrId；
        # 拿不到时宁可不传（服务端会退化成内容指纹去重），也别用时间戳凑。
        "server_id": f"demo-{uuid.uuid4().hex[:12]}-{SEQ}",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="向群语推送消息（采集端模板）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="", help="桌面版启动令牌；命令行 serve 模式留空")
    ap.add_argument("--chat", default=None, help="只往这一个群推")
    ap.add_argument("--count", type=int, default=5, help="总共推多少条")
    ap.add_argument("--batch", type=int, default=1, help="每批几条")
    ap.add_argument("--interval", type=float, default=2.0, help="两批之间隔几秒")
    args = ap.parse_args()

    sent = 0
    while sent < args.count:
        n = min(args.batch, args.count - sent)
        batch = [make_message(args.chat) for _ in range(n)]
        try:
            res = push(args.port, args.token, batch)
        except Exception as exc:
            print(f"  推送失败：{exc}", file=sys.stderr)
            return 1
        sent += n
        print(f"  第 {sent}/{args.count} 条 → 新增 {res['inserted']}，重复 {res['merged']}")
        if sent < args.count and args.interval:
            time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
