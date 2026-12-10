from __future__ import annotations

from typing import Any

from .base import Collector
from .fsdrop import FolderDropCollector
from .sqlite_map import SqliteMapCollector
from .wechat_local import WeChatLocalCollector
from .wechat_msg import WechatMessageCollector

REGISTRY: dict[str, type[Collector]] = {
    "fsdrop": FolderDropCollector,
    "sqlite_map": SqliteMapCollector,
    "wechat_local": WeChatLocalCollector,
    "wechat_message": WechatMessageCollector,
}


def build(cfg: dict[str, Any]) -> Collector | None:
    cls = REGISTRY.get(cfg.get("type", ""))
    if cls is None:
        return None
    return cls(cfg)


__all__ = ["Collector", "FolderDropCollector", "SqliteMapCollector",
           "WeChatLocalCollector", "WechatMessageCollector", "REGISTRY", "build"]
