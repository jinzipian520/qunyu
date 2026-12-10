"""从微信 4.x 本地消息库读取群消息（只读、只处理指定群）。

这条路线的三个关键事实，代码是围绕它们写的：

1. **库是 SQLCipher 加密的**，密钥不在磁盘上、只在进程内存里，所以先用
   `wechat_key` 取密钥，再用 `wechat_db` 整库解密到临时目录。全程只读源文件。
2. **正文不一定在 message_content 里**。文本类通常明文，图片/语音/视频/链接
   被 zstd 压过（`WCDB_CT_message_content=4`），要先解压再当 XML 解析；
   压缩标志取的是**旁列**，不是靠 magic 猜。
3. **群消息正文带发言人前缀**（`wxid_xxx:\n正文`），不清掉的话搜索"wxid"
   会命中一片，摘要也会被前缀污染。

游标用每张分表的 `local_id`（表内自增，单调），而不是时间戳：
时间戳会因补录、设备时钟漂移而回退，`local_id` 不会。
"""

from __future__ import annotations

import atexit
import hashlib
import html
import json
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..store import RawMessage
from . import wxe_people as people
from .base import Collector
from .wechat_db import decrypt_database_fresh, verify_page_hmac, wal_path_of

TYPE_MASK = 0xFFFFFFFF          # local_type 高 32 位是子类型标记，基础类型在低位
CT_ZSTD = 4                     # WCDB_CT_* 列的取值：4 = zstd 压缩

TEXT_TYPES = {1}
_IMG, _VOICE, _VIDEO, _EMOJI, _APP = 3, 34, 43, 47, 49
_LOCATION, _CARD, _VOIP, _SYS = 48, 42, 50, 10000
_SYS2 = 10002                   # 撤回、群公告等系统提示

_WXID_PREFIX = re.compile(r"^(wxid_[0-9a-zA-Z]+|[0-9a-zA-Z_\-]{5,64}):\s*")
_TAG_NAMES = ("title", "des", "type", "content", "replacemsg", "poiname",
              "label", "nickname", "voicelength", "playlength", "url")


def zstd_decompress(data: bytes, limit: int = 16 << 20) -> bytes:
    """解 zstd。正常路径一次解完，超大正文退回流式，避免 max_output_size 卡死。"""
    import zstandard

    d = zstandard.ZstdDecompressor()
    try:
        return d.decompress(data, max_output_size=limit)
    except Exception:
        with d.stream_reader(data) as r:
            return r.read(limit)


def decode_text(blob: bytes | str) -> str:
    if isinstance(blob, str):
        return blob
    if not blob:
        return ""
    for enc in ("utf-8", "gb18030"):
        try:
            return blob.decode(enc)
        except UnicodeDecodeError:
            continue
    return blob.decode("utf-8", "replace")


def tag_value(name: str, text: str) -> str:
    """按标签名取值，允许带属性，也剥 CDATA。

    不能用"通用配对正则"一次扫全篇：`<sysmsg type=..><revokemsg><content>` 这种
    嵌套下，通用正则只会匹配到最外层，`content` 就永远取不到，
    表现成"撤回消息变成了一句空话"。
    """
    m = re.search(rf"<{name}(?:\s[^>]*)?>(.*?)</{name}>", text, re.S)
    if not m:
        return ""
    v = m.group(1)
    cdata = re.search(r"<!\[CDATA\[(.*?)\]\]>", v, re.S)
    if cdata:
        v = cdata.group(1)
    return html.unescape(v.strip())


def attr_value(tag: str, attr: str, text: str) -> str:
    """取标签属性。语音时长、视频时长、位置名、名片昵称都在属性里，不在子标签里。"""
    m = re.search(rf"<{tag}\b[^>]*\b{attr}\s*=\s*[\"']([^\"']*)[\"']", text, re.S)
    return html.unescape(m.group(1).strip()) if m else ""


def xml_tags(text: str, names: tuple[str, ...] = _TAG_NAMES) -> dict[str, str]:
    out = {}
    for n in names:
        v = tag_value(n, text)
        if v:
            out[n] = v
    return out


def strip_group_prefix(text: str, sender: str) -> str:
    """群消息正文形如 `wxid_abc123:\\n今天开会`，把前缀摘掉。

    只在前缀确实等于发言人时才摘：正常聊天里"注意:\n"这种内容不该被吃掉。
    """
    if sender and text.startswith(sender + ":\n"):
        return text[len(sender) + 2:].lstrip("\n")
    m = _WXID_PREFIX.match(text)
    if m and (not sender or m.group(1) == sender):
        return text[m.end():].lstrip("\n")
    return text


def render(local_type: int, content: bytes | str, ct: int) -> tuple[str, str | None]:
    """返回 (可检索正文, 附件文件名或 None)。占位符要稳定，才能被归类与筛选。"""
    base = local_type & TYPE_MASK
    raw = content
    if isinstance(raw, (bytes, bytearray)) and ct == CT_ZSTD:
        try:
            raw = zstd_decompress(bytes(raw))
        except Exception:
            return "[内容无法解压]", None
    text = decode_text(raw) if isinstance(raw, (bytes, bytearray)) else (raw or "")

    if base in TEXT_TYPES:
        return text, None
    if base == _IMG:
        return "[图片]", None
    if base == _VOICE:
        ms = xml_tags(text).get("voicelength") or attr_value("voicemsg", "voicelength", text)
        secs = int(ms) // 1000 if ms.isdigit() else 0
        return (f"[语音 {secs}″]" if secs else "[语音]"), None
    if base == _VIDEO:
        raw_secs = xml_tags(text).get("playlength") or attr_value("videomsg", "playlength", text)
        secs = int(raw_secs) if raw_secs.isdigit() else 0
        return (f"[视频 {secs}″]" if secs else "[视频]"), None
    if base == _EMOJI:
        return "[表情]", None
    if base == _LOCATION:
        label = (xml_tags(text).get("poiname") or attr_value("location", "poiname", text)
                 or attr_value("location", "label", text))
        return (f"[位置] {label}".strip(), None)
    if base == _CARD:
        nick = xml_tags(text).get("nickname") or attr_value("msg", "nickname", text)
        return (f"[名片] {nick}".strip(), None)
    if base == _VOIP:
        return "[语音通话]", None
    if base in (_SYS, _SYS2):
        if "<sysmsg" in text or text.startswith("<?xml"):
            tags = xml_tags(text)
            # 撤回消息的正文在 <content> 里；<replacemsg> 是给客户端显示的兜底文案
            plain = tags.get("content") or tags.get("replacemsg") or tags.get("title") or ""
            return plain.strip() or "系统消息", None
        return text.strip() or "[系统消息]", None
    if base == _APP:
        tags = xml_tags(text)
        title = tags.get("title", "").strip()
        des = tags.get("des", "").strip()
        app_type = tags.get("type", "")
        if title.lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx",
                                   ".ppt", ".pptx", ".zip", ".rar", ".7z",
                                   ".txt", ".csv", ".apk")) or app_type == "6":
            return (f"[文件] {title}".strip(), title or None)
        if app_type == "62":            # 拍一拍：title 里就是"某某拍了拍某某"
            return (title or "[拍一拍]"), None
        if app_type == "57":            # 引用消息
            return (f"[引用] {title}".strip(), None)
        if tags.get("url") and not title:
            return ("[链接]", None)
        body = " ".join(x for x in (title, des) if x)
        return (body or "[链接/文件]"), None
    if base == 62:
        return "[小视频]", None
    plain = text.strip()
    if plain and not plain.startswith("<"):
        return plain, None
    return f"[消息类型 {base}]", None


@dataclass
class Snapshot:
    message_db: Path
    contact_db: Path | None
    own_wxid: str = ""
    tables: dict[str, str] = field(default_factory=dict)   # 表名 → 会话 username
    names: dict[str, str] = field(default_factory=dict)     # username → 显示名
    sender_names: dict[str, str] = field(default_factory=dict)
    senders: dict[int, str] = field(default_factory=dict)   # Name2Id.rowid → username
    # 三个名字分开留着：备注 / 昵称 / 群昵称，合并展示时才不会丢信息
    contacts: dict[str, dict[str, str]] = field(default_factory=dict)
    rooms: dict[str, dict[str, Any]] = field(default_factory=dict)  # 群 → 成员名册


# 这两个状态必须活过采集器实例：同步每 20 秒重建一次采集器，
# 放在实例上等于每轮都从零开始（重复扫盘、重复扫内存取密钥）。
_last_extract = 0.0
_prober = None


class WechatMessageCollector(Collector):
    name = "wechat-message"
    label = "微信本地消息库（只读）"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.base = Path(cfg.get("_base") or ".").resolve()

        def resolve(value: str, default: str) -> Path:
            p = Path(value or default)
            return p if p.is_absolute() else (self.base / p)

        raw_dir = str(cfg.get("data_dir") or "").strip()
        self.data_dir = resolve(raw_dir, "") if raw_dir else None
        self.keys_file = resolve(str(cfg.get("keys_file") or ""), "wechat_keys.json")
        cache = str(cfg.get("cache_dir") or "").strip()
        self.cache_dir = Path(cache) if cache else None
        self.allow = [s.strip() for s in (cfg.get("chat_allowlist") or []) if s.strip()]
        self.only_groups = bool(cfg.get("only_groups", True))
        self.batch = int(cfg.get("batch") or 2000)
        self.max_per_pull = int(cfg.get("max_per_pull") or 20000)
        self.own_name = str(cfg.get("own_name") or "我")
        self.keep_plaintext = bool(cfg.get("keep_plaintext", False))
        self.auto_keys = bool(cfg.get("auto_extract_keys", True))
        self._memkeys: dict[str, str] = {}
        self.last_reports: list[Any] = []
        self._snap: Snapshot | None = None
        self._sig: tuple | None = None
        self._cleanup_hooked = False
        self._contact_sig: tuple | None = None
        # 名册限频：同步每 20 秒一轮，而群成员几小时才变一次
        self.roster_ttl = float(cfg.get("roster_ttl") or 300)
        self._roster_at: float = 0.0

    # ------------------------------------------------------------ 环境
    def _resolve_data_dir(self) -> Path | None:
        if self.data_dir and self.data_dir.exists():
            return self.data_dir
        from .wechat_local import WeChatLocalCollector

        global _prober
        if _prober is None:
            _prober = WeChatLocalCollector({})
        info = _prober.probe()
        for acct in info.get("accounts") or []:
            p = Path(acct["account"])
            if (p / "db_storage").exists():
                return p
        return None

    def _keys(self) -> dict[str, str]:
        # 文件优先，内存兜底：exe 放在 Program Files 这类不可写目录时，
        # 取到的密钥写不回磁盘，但本次运行内必须照样能用，否则每分钟重扫一次内存。
        out = dict(self._memkeys)
        if self.keys_file.exists():
            try:
                out.update(json.loads(self.keys_file.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        return out

    def _message_db(self, root: Path) -> Path | None:
        cand = root / "db_storage" / "message" / "message_0.db"
        if cand.exists():
            return cand
        hits = sorted(root.rglob("message_0.db"))
        return hits[0] if hits else None

    def _db_key(self, db: Path) -> bytes | None:
        global _last_extract

        key = self._key_from_file(db)
        if key:
            return key
        # 微信每次重启都会换 salt，旧密钥全部失效。用户不该为此重装软件，
        # 所以在这里自动重取一次；取不到就如实报"需要微信在登录状态"。
        if not self.auto_keys or time.time() - _last_extract < 60:
            return None
        _last_extract = time.time()
        if self._extract_keys(db.parents[2]):
            return self._key_from_file(db)
        return None

    def _key_from_file(self, db: Path) -> bytes | None:
        hexkey = self._keys().get(db.name)
        if not hexkey:
            return None
        try:
            key = bytes.fromhex(hexkey)
        except ValueError:
            return None
        with db.open("rb") as f:
            page1 = f.read(4096)
        return key if verify_page_hmac(key, page1) else None

    def _extract_keys(self, root: Path) -> bool:
        """从微信进程内存重新取密钥，只写回验证通过的。

        密钥不是磁盘上的裸串：它在 `Config.Cipher` 对象后面被 32 字节掩码 XOR 过，
        解出来是 `x'<key><salt>'`。salt 与目标库页 1 前 16 字节一致才算配对成功，
        最后仍要用页 1 的 HMAC 复核——salt 相同不等于密钥正确。
        """
        try:
            from .wechat_key import find_cipher_blobs, pick_weixin_pid
        except Exception:
            return False
        try:
            pid, _ = pick_weixin_pid()
            blobs = find_cipher_blobs(pid)
        except Exception:
            return False

        by_salt: dict[str, str] = {}
        for b in blobs:
            for key_hex, salt_hex in b.get("literals") or []:
                # 有些候选只有 key、没有 salt（blob 尾部被截断），没法配对，跳过
                if key_hex and salt_hex:
                    by_salt.setdefault(salt_hex.lower(), key_hex.lower())
        if not by_salt:
            return False

        found: dict[str, str] = {}
        for db in (root / "db_storage").rglob("*.db"):
            try:
                with db.open("rb") as f:
                    page1 = f.read(4096)
            except OSError:
                continue
            hexkey = by_salt.get(page1[:16].hex())
            if not hexkey:
                continue
            if verify_page_hmac(bytes.fromhex(hexkey), page1):
                found[db.name] = hexkey
        if not found:
            return False

        self._memkeys.update(found)
        keys = self._keys()
        keys.update(found)
        try:
            self.keys_file.parent.mkdir(parents=True, exist_ok=True)
            self.keys_file.write_text(json.dumps(keys, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
        except OSError:
            pass
        return True

    def probe(self) -> dict[str, Any]:
        root = self._resolve_data_dir()
        if not root:
            return {"ok": False, "detail": "没找到微信数据目录（微信可能没登录过或装在非默认路径）"}
        db = self._message_db(root)
        if not db:
            return {"ok": False, "detail": f"{root} 下没有 message_0.db"}
        if not self._db_key(db):
            return {"ok": False, "detail": "密钥缺失或不匹配：需要先取一次密钥（软件→取密钥）"}
        return {"ok": True, "detail": f"已就绪 · {db}", "data_dir": str(root)}

    # ------------------------------------------------------------ 快照
    def _cache_path(self) -> Path:
        base = self.cache_dir or Path(tempfile.gettempdir()) / "qunyu_wechat"
        base.mkdir(parents=True, exist_ok=True)
        if not getattr(self, "_cache_swept", False):
            self._cache_swept = True
            # 上次如果是被强制结束（关机、任务管理器、升级），atexit 来不及跑，
            # 明文副本会留在 temp 里。这些副本随时能重新解出来，没必要留着。
            cutoff = time.time() - 3600
            for f in base.glob("*.plain.db*"):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass
        return base

    @staticmethod
    def _signature(db: Path) -> tuple:
        wal = wal_path_of(db)
        st = db.stat()
        wst = wal.stat() if wal.exists() else None
        return (st.st_mtime_ns, st.st_size,
                wst.st_mtime_ns if wst else 0, wst.st_size if wst else 0)

    def _snapshot(self) -> Snapshot:
        root = self._resolve_data_dir()
        if not root:
            raise RuntimeError("找不到微信数据目录")
        db = self._message_db(root)
        if not db:
            raise RuntimeError("找不到 message_0.db")
        key = self._db_key(db)
        if not key:
            raise RuntimeError("密钥缺失或不匹配，需要重新取密钥")

        cache = self._cache_path()
        sig = self._signature(db)
        plain = cache / "message_0.plain.db"

        sig_file = cache / "message_0.sig"
        cached_sig = None
        if plain.exists() and sig_file.exists():
            try:
                cached_sig = tuple(json.loads(sig_file.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, TypeError):
                cached_sig = None

        # 同步是每 20 秒一轮、每轮重新构造采集器，只靠内存缓存等于没缓存：
        # 每轮都要 1 秒多的 AES 解密。签名落盘后，源码没变就直接复用副本。
        if self._snap is None and cached_sig == sig and plain.exists():
            self._sig = sig
        elif sig != self._sig or not plain.exists() or cached_sig != sig:
            tmp = plain.with_suffix(".tmp")
            decrypt_database_fresh(db, tmp, key)
            tmp.replace(plain)
            sig_file.write_text(json.dumps(list(sig)), encoding="utf-8")
            self._sig = sig
            self._snap = None
            if not self.keep_plaintext and not self._cleanup_hooked:
                atexit.register(self._cleanup)
                self._cleanup_hooked = True

        if self._snap is not None:
            return self._snap

        # 通讯录库只用来拿群名/昵称，变化少，单独按签名缓存
        contact_src = None
        for cand in (root / "db_storage" / "contact" / "contact.db", root / "contact.db"):
            if cand.exists():
                contact_src = cand
                break
        contact_plain = None
        if contact_src:
            csig = self._signature(contact_src)
            nkey = self._db_key(contact_src)
            if nkey and (self._contact_sig != csig or not (cache / "contact.plain.db").exists()):
                tmp = cache / "contact.tmp.db"
                decrypt_database_fresh(contact_src, tmp, nkey)
                tmp.replace(cache / "contact.plain.db")
                self._contact_sig = csig
            if (cache / "contact.plain.db").exists():
                contact_plain = cache / "contact.plain.db"

        snap = Snapshot(message_db=plain, contact_db=contact_plain)
        con = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rev = {}
            for r in con.execute("SELECT rowid, user_name FROM Name2Id"):
                if r["user_name"]:
                    rev[r["rowid"]] = r["user_name"]
            snap.senders = rev
            snap.own_wxid = self._own_wxid(root)

            md5_of: dict[str, str] = {}
            for name in set(rev.values()):
                if not name.startswith("Msg_"):
                    md5_of[hashlib.md5(name.encode()).hexdigest()] = name
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                user = md5_of.get(r["name"].split("_", 1)[1])
                if user:
                    snap.tables[r["name"]] = user
        finally:
            con.close()

        if contact_plain:
            snap.contacts = people.load_contacts(contact_plain)
            snap.names = {u: (people.best_name(c) or u) for u, c in snap.contacts.items()}
            snap.sender_names = dict(snap.names)
            # 群成员名册（含从未发言的人），群昵称在这里面
            snap.rooms = people.load_rooms(contact_plain)
        self._snap = snap
        return snap

    @staticmethod
    def _own_wxid(root: Path) -> str:
        """账号目录名形如 wxid_oumtx0xpaj0t22_22ef，前半段才是自己的 wxid。

        不能拿"第一个 wxid_ 开头的名字"当自己：那就是个随机朋友，
        自己的发言会被算到别人头上。
        """
        # 只会切掉末尾的 4 位短码（wxid_xxx_22ef），不能按第一个下划线切：
        # wxid 本身不含下划线，但切错一位就变成 "wxid"，自己的发言会全部认不出来。
        return root.name.rsplit("_", 1)[0] if root.name.startswith("wxid_") else ""

    def _allowed(self, user: str, name: str) -> bool:
        if self.only_groups and not user.endswith("@chatroom"):
            return False
        if not self.allow or "*" in self.allow:
            return True
        return any(a in (user, name) for a in self.allow)

    # ------------------------------------------------------------ 拉取
    def pull(self, cursor: dict[str, Any]) -> tuple[list[RawMessage], dict[str, Any]]:
        snap = self._snapshot()
        done: dict[str, int] = dict((cursor.get("extra") or {}).get("tables") or {})
        con = sqlite3.connect(f"file:{snap.message_db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        out: list[RawMessage] = []
        max_ts = int(cursor.get("last_ts") or 0)
        try:
            for table, user in snap.tables.items():
                name = snap.names.get(user, user)
                if not self._allowed(user, name):
                    continue
                while len(out) < self.max_per_pull:
                    last = int(done.get(table, 0))
                    rows = con.execute(
                        f'SELECT * FROM "{table}" WHERE local_id > ? ORDER BY local_id LIMIT ?',
                        (last, self.batch),
                    ).fetchall()
                    if not rows:
                        break
                    for r in rows:
                        msg = self._to_message(r, user, name, snap, table)
                        if msg:
                            out.append(msg)
                            max_ts = max(max_ts, msg.sent_at)
                    done[table] = int(rows[-1]["local_id"])
                    if len(rows) < self.batch:
                        break
                if len(out) >= self.max_per_pull:
                    break
        finally:
            con.close()

        extra = {"tables": done, "snapshot_at": int(time.time())}
        return out, {"last_seq": max(done.values(), default=0), "last_ts": max_ts, "extra": extra}

    def _to_message(self, r: sqlite3.Row, chat_user: str, chat_name: str,
                    snap: Snapshot, table: str) -> RawMessage | None:
        lt = int(r["local_type"] or 0)
        ct = int(r["WCDB_CT_message_content"] or 0)
        raw = r["message_content"]
        if isinstance(raw, (bytes, bytearray)) and ct == CT_ZSTD:
            try:
                raw = zstd_decompress(bytes(raw))
            except Exception:
                return None            # 解不开的一条不该拖垮整批
        body = decode_text(raw) if isinstance(raw, (bytes, bytearray)) else (raw or "")

        sender = snap.senders.get(r["real_sender_id"], "") or ""
        # 群消息正文前面挂的是发言人 wxid，链接/文件/系统提示同样带；
        # 有些类型 real_sender_id 指向空名，这时前缀是唯一的发言人线索。
        if chat_user.endswith("@chatroom"):
            m = _WXID_PREFIX.match(body)
            if m and (not sender or m.group(1) == sender):
                sender = sender or m.group(1)
                body = body[m.end():]

        text, filename = render(lt, body, 0)
        if not text.strip():
            return None
        # 撤回/群公告这类系统提示，real_sender_id 指向空名。不收敛成"系统消息"，
        # 它们会变成几千条"未知"发言人，筛选栏和发言统计都被污染。
        if (lt & TYPE_MASK) in (_SYS, _SYS2):
            sender, sender_name = "system", "系统消息"
        else:
            if sender == snap.own_wxid:
                sender_name = self.own_name
            else:
                # 群昵称优先：群里显示的就是这个字，用别名的名字用户反而对不上号
                room_nick = ""
                room = snap.rooms.get(chat_user)
                if room:
                    room_nick = (room.get("nicks") or {}).get(sender, "")
                sender_name = people.best_name(snap.contacts.get(sender), room_nick)
                if not sender_name:
                    # contact.db 读不到时（缺密钥/换版本）退回 Name2Id 里的名字，
                    # 再不行才用 wxid——总比整屏"未知"强
                    sender_name = snap.sender_names.get(sender) or sender or "未知"
        return RawMessage(
            chat_key=chat_user,
            chat_name=chat_name,
            text=text,
            sent_at=int(r["create_time"] or 0),
            sender_key="me" if sender == snap.own_wxid else (sender or "unknown"),
            sender_name=sender_name,
            chat_type="group" if chat_user.endswith("@chatroom") else "direct",
            server_id=(str(r["server_id"]) if r["server_id"] else None),
            kind=None,          # 交给人库时的 classify()，避免两套分类
            filename=filename,
            raw={"local_type": lt, "table": table, "seq": r["sort_seq"]},
            source=self.name,
        )

    # ------------------------------------------------------------ 名册
    def roster(self, force: bool = False) -> list[dict[str, Any]]:
        """每个群的完整成员名册，含从未发过言的人。

        消息只能告诉我们"谁说过话"，而通讯录要的是"这个群里有谁"。
        差集往往是大多数——一个 500 人的群里常年发言的可能只有三十人，
        只看消息建出来的通讯录会把 470 个人漏掉。

        **默认限频**：名册变化很慢（有人进出群才会变），而同步每 20 秒一轮，
        每次都写 5000 条成员关系纯属浪费。5 分钟内读过就直接返回空，
        管道那边看到空列表就跳过写库。手动点「刷新名册」时 force=True。
        """
        if not force and self._roster_at and (time.time() - self._roster_at) < self.roster_ttl:
            return []
        snap = self._snapshot()
        out: list[dict[str, Any]] = []
        for room, info in (snap.rooms or {}).items():
            members = info.get("members") or []
            if not members:
                continue
            owner = info.get("owner") or ""
            chat_name = snap.names.get(room, room)
            out.append({
                "chat_key": room,
                "chat_name": chat_name,
                "owner_key": owner,
                "members": [
                    {
                        "wxid": m["wxid"],
                        "group_nick": m.get("nick") or "",
                        "is_owner": 1 if owner and m["wxid"] == owner else 0,
                        "remark": (snap.contacts.get(m["wxid"]) or {}).get("remark", ""),
                        "nick": (snap.contacts.get(m["wxid"]) or {}).get("nick", ""),
                    }
                    for m in members if m.get("wxid")
                ],
            })
        self._roster_at = time.time()
        return out

    def _cleanup(self) -> None:
        cache = self._cache_path()
        for f in cache.glob("*.plain.db"):
            try:
                f.unlink()
            except OSError:
                pass
        shutil.rmtree(cache, ignore_errors=True)


__all__ = ["WechatMessageCollector", "render", "strip_group_prefix", "zstd_decompress"]
