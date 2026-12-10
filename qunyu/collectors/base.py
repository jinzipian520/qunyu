"""采集器契约。

三条路线（本地库读取 / 窗口读屏 / 文件投放）都必须实现这三个方法，
管道只认接口，不认来源。这样某个通道因客户端升级失效时，
只需新增一个 adapter，业务代码零改动。
"""

from __future__ import annotations

from typing import Any

from ..store import RawMessage


class Collector:
    name: str = "base"
    label: str = "未命名通道"

    def probe(self) -> dict[str, Any]:
        """探测本机环境是否可用。不可用则管道自动降级到下一个通道。"""
        return {"ok": True, "detail": ""}

    def pull(self, cursor: dict[str, Any]) -> tuple[list[RawMessage], dict[str, Any]]:
        """拉取游标之后的消息，返回 (消息列表, 新游标)。"""
        raise NotImplementedError

    def roster(self) -> list[dict[str, Any]]:
        """群成员名册：[{chat_key, chat_name, owner_key, members:[{wxid, group_nick, ...}]}]。

        可选能力，默认空。消息只能证明"谁说过话"，通讯录要的是"谁在群里"，
        两个集合的差集往往很大（500 人的群常年发言的只有三十人），
        所以能读名册的通道要单独提供这一份。
        """
        return []

    def health(self) -> dict[str, Any]:
        return {"ok": True, "detail": "", "latency_ms": 0}

    # 便于日志
    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} name={self.name!r}>"
