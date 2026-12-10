"""隐私：PIN 锁 + 群黑名单。

这个工具的定位是"本机、只读、数据不出机"，但屏幕是给人看的——宿舍里
旁边坐个人，界面上就是全部聊天。所以这里只做两件事：

1. **黑名单**：几个群（家人、私聊、不想被翻到的群）从检索与总览里彻底消失。
   落在 Store.blocked 上，`_where` 是唯一入口，所以搜索、上下文、问答召回
   一起生效，不会有"这张页面忘了过滤"的漏网。
2. **PIN**：启动时先锁一层，输对了才给看。

要诚实说清楚的一点：PIN 记在本机配置里，哈希过的，但它拦的是"顺手点开
看一眼"的人，不是拿到这台电脑文件系统的人。真加密整库是另一件事（要
每次查询都带密钥），不在这一版里假装做了。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Any

DEFAULTS: dict[str, Any] = {
    # 存 chat_key（唯一），界面上显示群名。用 key 是因为群改名之后，
    # 按名字屏蔽会悄悄失效——而"悄悄失效"正是隐私功能最不能有的表现。
    "blocked_chats": [],
    "pin_hash": "",
    "pin_salt": "",
    "lock_after": 5,       # 分钟；0 = 不自动锁
}


def opts(cfg) -> dict[str, Any]:
    data = getattr(cfg, "data", None) or {}
    raw = data.get("privacy") or {}
    out = json_copy(DEFAULTS)
    out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    return out


def json_copy(d: dict[str, Any]) -> dict[str, Any]:
    import json
    return json.loads(json.dumps(d))


def _hash(pin: str, salt: str) -> str:
    return hashlib.sha256((salt + ":" + pin).encode("utf-8")).hexdigest()


def set_pin(cfg, pin: str) -> dict[str, Any]:
    """设/改/清除 PIN。空串 = 取消锁定。"""
    p = opts(cfg)
    pin = (pin or "").strip()
    if pin and not (4 <= len(pin) <= 12):
        return {"ok": False, "detail": "PIN 用 4-12 位数字"}
    if pin and not pin.isdigit():
        return {"ok": False, "detail": "PIN 只能有数字"}
    p["pin_salt"] = os.urandom(8).hex() if pin else ""
    p["pin_hash"] = _hash(pin, p["pin_salt"]) if pin else ""
    cfg.data["privacy"] = p
    cfg.save()
    return {"ok": True, "locked": bool(pin)}


def check_pin(cfg, pin: str) -> bool:
    p = opts(cfg)
    if not p["pin_hash"]:
        return True
    return hmac.compare_digest(_hash((pin or "").strip(), p["pin_salt"]), p["pin_hash"])


def set_blocked(cfg, chats: list[str]) -> dict[str, Any]:
    p = opts(cfg)
    clean: list[str] = []
    for c in chats or []:
        c = str(c).strip()
        if c and c not in clean:
            clean.append(c[:80])
    p["blocked_chats"] = clean[:200]
    cfg.data["privacy"] = p
    cfg.save()
    return {"ok": True, "blocked": p["blocked_chats"]}


def apply(store, cfg) -> set[str]:
    """把配置里的黑名单挂到 Store 上。启动时和每次改完都调一次。"""
    blocked = set(opts(cfg)["blocked_chats"])
    if store is not None:
        store.blocked = blocked
    return blocked


def state(cfg, store=None) -> dict[str, Any]:
    p = opts(cfg)
    return {
        "locked": bool(p["pin_hash"]),
        "lock_after": p["lock_after"],
        "blocked": p["blocked_chats"],
        "at": int(time.time()),
    }
