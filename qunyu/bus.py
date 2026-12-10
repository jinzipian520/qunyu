"""进程内事件总线：入库成功后广播，界面通过 SSE 实时收到。

为什么不用轮询：轮询的延迟下限就是轮询间隔，而且空转浪费。
但事件总线只能是"进程内"的——跨进程要靠 HTTP 推送，见 server 的 /api/ingest。
"""

from __future__ import annotations

import queue
import threading
from typing import Any


class EventBus:
    """极简发布/订阅。订阅者拿不到就丢弃，绝不阻塞写入路径。"""

    def __init__(self, maxsize: int = 256):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._maxsize = maxsize

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._maxsize)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        """非阻塞发布。宁可丢事件，也不能让慢客户端拖住入库。"""
        with self._lock:
            targets = list(self._subs)
        for q in targets:
            try:
                q.put_nowait({"event": event, "data": data})
            except queue.Full:
                # 客户端太慢：丢掉最旧的一条，保证它最终能看到最新状态
                try:
                    q.get_nowait()
                    q.put_nowait({"event": event, "data": data})
                except (queue.Empty, queue.Full):
                    pass


BUS = EventBus()
