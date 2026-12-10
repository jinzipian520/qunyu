"""微信客户端本地库通道（R1）。

职责边界，先写清楚，避免以后自己越界：
  - 只读。本文件不存在任何写库、发消息、改状态的代码路径。
  - 只读本机、当前登录账号的数据目录，不联网。
  - 不解密就什么都看不到——这是官方加密设计的结果，不是本工具的缺陷。

微信 4.x 的真实结构（本机实测）：
    <data_dir>/xwechat_files/<wxid>_<hash>/db_storage/message/message_0.db
    <data_dir>/xwechat_files/<wxid>_<hash>/db_storage/{contact,session}/...
所有 .db 都是 SQLCipher 加密的：文件头不是 b"SQLite format 3\\x00"。

所以 probe() 回答三个问题：
  1. 数据目录在哪（找不到就给出找过的路径）
  2. 有几个库、是否加密
  3. 要跑起来还缺什么（缺密钥 / 缺权限 / 客户端没运行）
"""

from __future__ import annotations

import os
import string
import time
from pathlib import Path
from typing import Any

from .base import Collector
from ..store import RawMessage

SQLITE_MAGIC = b"SQLite format 3\x00"
WXID_PREFIXES = ("wxid_",)
# 4.x 账号目录形如 wxid_oumtx0xpaj0t22_22ef（wxid + 4 位十六进制后缀）
DB_SUBDIRS = ("message", "contact", "session")

# 进程探测与目录扫描都是"几秒内不会变"的事实，但同步循环每 20 秒、
# /api/stats 每 60 秒都会重建一次采集器，实例级缓存等于没有。
# 用模块级 TTL 缓存兜住，避免重复扫盘、重复起子进程。
_RUNNING_TTL = 15.0
_running_cache: list[Any] = [0.0, False]
_PROBE_TTL = 10.0
_probe_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _drives() -> list[str]:
    if os.name == "nt":
        return [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
    return ["/"]


def _home() -> Path:
    return Path.home()


class WeChatLocalCollector(Collector):
    name = "wechat-local"
    label = "微信本地库（只读）"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = cfg or {}
        self._probe_cache: dict[str, Any] | None = None

    # ------------------------------------------------------------ 目录发现
    def _known_roots(self) -> list[Path]:
        """最可能命中的位置。先查这里，避免每次都全盘扫描。"""
        out: list[Path] = []
        explicit = self.cfg.get("data_dir") or os.environ.get("QUNYU_WECHAT_DIR")
        if explicit:
            out.append(Path(explicit))
        home = _home()
        for rel in (
            "Documents/xwechat_files",          # 4.x 默认
            "Documents/WeChat Files",           # 3.x 默认
            "AppData/Roaming/Tencent/xwechat_files",
        ):
            out.append(home / rel)
        return [p for p in out if p.is_dir()]

    def _scan_roots(self) -> list[Path]:
        """已知位置没命中时才做的浅层扫描。很多人把数据放到了别的盘。"""
        out: list[Path] = []
        for d in _drives():
            base = Path(d)
            for pattern in ("xwechat_files", "*/xwechat_files", "*/*/xwechat_files",
                            "WeChat Files", "*/WeChat Files"):
                try:
                    out.extend(p for p in base.glob(pattern) if p.is_dir())
                except (OSError, PermissionError):
                    continue
        return out

    def _candidate_roots(self) -> list[Path]:
        seen: set[str] = set()
        uniq: list[Path] = []
        for p in self._known_roots():
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                uniq.append(p)
        # 已知位置里已经有账号目录就不用扫盘了
        if not any(self._accounts(p) for p in uniq):
            for p in self._scan_roots():
                key = str(p).lower()
                if key not in seen:
                    seen.add(key)
                    uniq.append(p)
        return uniq

    def _accounts(self, root: Path) -> list[Path]:
        """根目录下的账号目录。跳过 all_users / Backup 这类非账号目录。"""
        out: list[Path] = []
        try:
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                low = child.name.lower()
                if low in ("all_users", "backup", "applet", "cache"):
                    continue
                # 4.x: wxid_xxx_hash；3.x: 直接是 wxid_xxx 或自定义微信号名
                if low.startswith(WXID_PREFIXES) or (child / "db_storage").is_dir() or (child / "Msg").is_dir():
                    out.append(child)
        except (OSError, PermissionError):
            pass
        return out

    def _db_files(self, account: Path) -> list[Path]:
        """只挑展示消息必需的库，不碰图片、表情、朋友圈。"""
        out: list[Path] = []
        for sub in DB_SUBDIRS:
            d = account / "db_storage" / sub
            if d.is_dir():
                out.extend(sorted(p for p in d.glob("*.db") if p.is_file()))
            # 3.x 结构：<acct>/Msg/Multi/MSG*.db
            d3 = account / "Msg" / "Multi"
            if d3.is_dir():
                out.extend(sorted(p for p in d3.glob("MSG*.db") if p.is_file()))
        return out

    @staticmethod
    def _is_plaintext(p: Path) -> bool:
        try:
            with p.open("rb") as f:
                return f.read(16) == SQLITE_MAGIC
        except OSError:
            return False

    def _client_running(self) -> bool:
        """Windows 下靠进程名判断；不注入、不读内存。"""
        if os.name != "nt":
            return False
        now = time.monotonic()
        if now - _running_cache[0] < _RUNNING_TTL:
            return bool(_running_cache[1])
        ok = self._probe_process()
        _running_cache[0] = now
        _running_cache[1] = ok
        return ok

    @staticmethod
    def _probe_process() -> bool:
        """优先用 psutil，绝不起控制台子进程。

        这里曾经是 `subprocess.run(["tasklist", ...])`。在窗口化的 exe 里没有
        控制台，Windows 会为每个控制台子进程**新建一个控制台窗口**——表现就是
        打开程序后每隔几秒闪一次黑框（同步每 20 秒、状态接口每 60 秒各触发一次）。
        psutil 只是读内核快照，不创建进程，自然没有窗口。
        """
        try:
            import psutil

            for p in psutil.process_iter(["name"]):
                name = (p.info.get("name") or "").lower()
                if name in ("weixin.exe", "wechat.exe"):
                    return True
            return False
        except Exception:
            pass

        # psutil 缺失时的兜底：必须显式禁止创建窗口
        try:
            import subprocess

            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            si = None
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/NH"],
                capture_output=True, text=True, timeout=5,
                creationflags=flags, startupinfo=si,
            ).stdout.lower()
            return "weixin.exe" in out
        except Exception:
            return False

    # ------------------------------------------------------------ 探测
    def _remember(self, res: dict[str, Any], key: str, ttl: float) -> dict[str, Any]:
        self._probe_cache = res
        if ttl > 0:
            _probe_cache[key] = (time.monotonic(), res)
        return res

    def probe(self) -> dict[str, Any]:
        if self._probe_cache is not None:
            return self._probe_cache

        # data_dir 不同就是不同的探测对象，缓存键必须带上它，
        # 否则用户改了配置要等 TTL 过期才生效。
        key = f"{self.cfg.get('data_dir') or ''}|{os.environ.get('QUNYU_WECHAT_DIR') or ''}"
        ttl = float(self.cfg.get("probe_ttl", _PROBE_TTL) or 0)
        if ttl > 0:
            hit = _probe_cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                self._probe_cache = hit[1]
                return hit[1]

        roots = self._candidate_roots()
        if not roots:
            res = {
                "ok": False,
                "stage": "locate",
                "detail": "没找到微信数据目录。如果微信装在非默认位置，请在 config.json 里指定 data_dir。",
                "roots": [],
            }
            return self._remember(res, key, ttl)

        accounts: list[dict[str, Any]] = []
        total_db = plain_db = 0
        for root in roots:
            for acct in self._accounts(root):
                dbs = self._db_files(acct)
                if not dbs:
                    continue
                plain = [p for p in dbs if self._is_plaintext(p)]
                total_db += len(dbs)
                plain_db += len(plain)
                accounts.append({
                    "root": str(root),
                    "account": str(acct),
                    "name": acct.name,
                    "dbs": len(dbs),
                    "plain": len(plain),
                    "mb": round(sum(p.stat().st_size for p in dbs) / 1048576, 1),
                })

        if not accounts:
            res = {
                "ok": False,
                "stage": "account",
                "detail": f"找到了数据目录但里面没有账号库：{roots[0]}（可能是全新的、还没登录过的安装）",
                "roots": [str(r) for r in roots],
            }
            return self._remember(res, key, ttl)

        running = self._client_running()
        encrypted = total_db - plain_db
        base = {
            "roots": [str(r) for r in roots],
            "accounts": accounts,
            "dbs": total_db,
            "plain": plain_db,
            "encrypted": encrypted,
            "client_running": running,
        }

        if plain_db:
            res = {"ok": True, "stage": "ready",
                   "detail": f"发现 {plain_db} 个明文库，可直接读取", **base}
        else:
            # 这是当前真实情况：库都在，但全是 SQLCipher 加密的
            res = {
                "ok": False,
                "stage": "decrypt",
                "detail": (
                    f"找到 {total_db} 个库，全部是加密的（SQLCipher），"
                    "需要先取到当前登录账号的密钥才能读。"
                    + ("微信正在运行，可以取密钥。" if running else "微信没运行，取密钥前需要先登录微信。")
                ),
                "hint": "下一步：从 Weixin.exe 进程内存中定位密钥，再解密读取。该步骤需要你确认。",
                **base,
            }
        return self._remember(res, key, ttl)

    def pull(self, cursor: dict[str, Any]) -> tuple[list[RawMessage], dict[str, Any]]:
        """通道未打通前返回空，并把原因写进游标，避免静默失败。

        真正实现时，这里只做「解密 + 读 message 表 + 映射到 RawMessage」，
        清洗、去重、归类全部交给下游，保持单向依赖。
        """
        p = self.probe()
        if not p.get("ok"):
            raise RuntimeError(f"通道不可用（{p.get('stage')}）：{p.get('detail')}")
        # 走到这里说明存在明文库；按 message 表读取的逻辑与 sqlite_map 通道共用，
        # 先明确报未实现，绝不返回半成品数据污染库。
        raise NotImplementedError("明文库读取待接入（当前环境为加密库）")

    def health(self) -> dict[str, Any]:
        p = self.probe()
        return {"ok": bool(p.get("ok")), "detail": p.get("detail", "")}
