"""从微信 contact.db 里读「人」和「群成员」。

两件事值得先说清楚，否则后面读代码会踩坑：

**一、为什么要解析 ext_buffer。**
微信 4.x 把「群昵称」放在 `chat_room.ext_buffer` 这个 protobuf 字段里，
没有独立的表。不解析它，就只能拿到联系人级的一个名字，
而群里显示的往往是「20计科3班-张三」这种群昵称——恰恰是认人最关键的信息。
protobuf 结构（实测，字段号稳定）：

    field 1 (repeated, message):  一个成员
      ├─ field 1 (string): wxid
      ├─ field 2 (string): 群昵称，没设昵称时该字段不存在
      ├─ field 3 (varint): 标志位（实测 1 / 9，含义未知，不依赖）
      └─ field 4 (string): 邀请人 wxid（群主那条是自己）

**二、为什么不用 protobuf 库。**
只解一层固定结构，引一个 C 扩展依赖不值得；而且第三方库遇到微信的
非标准字节会直接抛异常，把整轮同步带崩。这里手写的解析器遇到任何
不认识的 wire type 就地停止，返回已经解出来的部分——宁可少几个人，
不能整批失败。

同一个人在不同群有不同群昵称，这是常态（「张三」/「3班-张三」/「🌸小张」），
所以群昵称必须挂在「人 × 群」这个二元组上，不能挂在人身上。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------- protobuf

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    """读一个 varint，返回 (值, 新下标)。"""
    val = shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("varint 截断")
        byte = buf[i]
        i += 1
        val |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长")


def _fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """把一段 protobuf 解成 [(字段号, wire type, 值)]。

    解到坏字节就停，不抛异常——返回已解出的部分。
    """
    out: list[tuple[int, int, Any]] = []
    i = 0
    n = len(buf)
    while i < n:
        try:
            key, i = _varint(buf, i)
        except ValueError:
            break
        field, wt = key >> 3, key & 7
        if field == 0:
            break
        try:
            if wt == 0:
                val, i = _varint(buf, i)
                out.append((field, 0, val))
            elif wt == 2:
                ln, i = _varint(buf, i)
                if ln < 0 or i + ln > n:
                    break
                out.append((field, 2, buf[i:i + ln]))
                i += ln
            elif wt == 5:
                if i + 4 > n:
                    break
                out.append((field, 5, buf[i:i + 4]))
                i += 4
            elif wt == 1:
                if i + 8 > n:
                    break
                out.append((field, 1, buf[i:i + 8]))
                i += 8
            else:
                # 3/4 是已废弃的 group，遇到就停
                break
        except ValueError:
            break
    return out


def _text(raw: Any) -> str:
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    try:
        s = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return ""
    # 控制字符说明这不是文本字段，别当成名字用
    if any(ord(ch) < 0x20 for ch in s):
        return ""
    return s.strip()


def parse_room_members(blob: bytes) -> list[dict[str, Any]]:
    """解 ext_buffer，返回 [{wxid, nick, inviter}]。

    群昵称没设时 nick 为空字符串——这是正常状态，不是解析失败。
    """
    out: list[dict[str, Any]] = []
    for field, wt, raw in _fields(blob or b""):
        if field != 1 or wt != 2:
            continue
        wxid = nick = inviter = ""
        for f, w, v in _fields(raw):
            if w != 2:
                continue
            if f == 1:
                wxid = _text(v)
            elif f == 2:
                nick = _text(v)
            elif f == 4:
                inviter = _text(v)
        if not wxid:
            continue
        out.append({"wxid": wxid, "nick": nick, "inviter": inviter})
    return out


# ---------------------------------------------------------------- 读库

def _open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def load_contacts(path: Path) -> dict[str, dict[str, str]]:
    """wxid → {remark, nick, alias, pinyin}。

    三个名字分开存，不再压成一个：备注是你起的，昵称是对方起的，
    群昵称是对方在这个群里起的——三个都可能不同，合并展示时都要。
    """
    out: dict[str, dict[str, str]] = {}
    try:
        con = _open_ro(path)
    except sqlite3.DatabaseError:
        return out
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(contact)")}
        want = [c for c in ("username", "remark", "nick_name", "alias", "quan_pin",
                            "remark_quan_pin", "pin_yin_initial") if c in cols]
        if "username" not in want:
            return out

        def get(row, name: str) -> str:
            # sqlite3.Row 对不存在的列会抛 IndexError，不能靠 get 默认值
            if name not in want:
                return ""
            try:
                return (row[name] or "").strip()
            except (IndexError, KeyError):
                return ""

        for r in con.execute("SELECT %s FROM contact" % ", ".join(want)):
            u = get(r, "username")
            if not u:
                continue
            out[u] = {
                "remark": get(r, "remark"),
                "nick": get(r, "nick_name"),
                "alias": get(r, "alias"),
                # 全拼优先用备注的全拼，没有再用昵称的
                "pinyin": get(r, "remark_quan_pin") or get(r, "quan_pin"),
                "initial": get(r, "pin_yin_initial"),
            }
    except sqlite3.DatabaseError:
        pass
    finally:
        con.close()
    return out


def load_rooms(path: Path) -> dict[str, dict[str, Any]]:
    """群 username → {owner, members: [{wxid, nick, inviter}], nicks: {wxid: 群昵称}}。

    nicks 是给逐条消息查名字用的扁平索引——每条消息都遍历 members 列表
    在几万条的量级上会明显变慢。
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        con = _open_ro(path)
    except sqlite3.DatabaseError:
        return out
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(chat_room)")}
        if not {"username", "ext_buffer"} <= cols:
            return out
        owner_col = "owner" if "owner" in cols else "''"
        for r in con.execute(f"SELECT username, {owner_col} AS owner, ext_buffer FROM chat_room"):
            room = (r["username"] or "").strip()
            if not room:
                continue
            blob = r["ext_buffer"]
            members = parse_room_members(blob if isinstance(blob, (bytes, bytearray)) else b"")
            out[room] = {
                "owner": (r["owner"] or "").strip(),
                "members": members,
                "nicks": {m["wxid"]: m["nick"] for m in members if m["nick"]},
            }
    except sqlite3.DatabaseError:
        pass
    finally:
        con.close()
    return out


def best_name(contact: dict[str, str] | None, group_nick: str = "") -> str:
    """一个人该显示成什么：群昵称 > 备注 > 昵称 > 微信号。

    跟微信客户端一致。群昵称排最前，因为那是你在这个群里看到的字，
    用它你才认得出来是谁。
    """
    if group_nick:
        return group_nick
    if contact:
        for k in ("remark", "nick"):
            if contact.get(k):
                return contact[k]
    return ""
