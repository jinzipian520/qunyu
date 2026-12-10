"""把微信群里的文件落到本地资料库。

微信 4.x 把收到的文件放在 `<账号>/msg/file/<YYYY-MM>/<原始文件名>`——**明文、保留真名**，
所以不需要解密、不需要从 .dat 反解。图片和视频不是这样（`msg/attach/*/Img/*.dat` 是
加密碎片），这里只处理文件，图片只在消息里留占位符。

三条硬规则：
  - 只复制，不移动、不删除源文件。微信还要用它们；
  - 目标路径按 `群名/年月/文件名` 组织，同名不同内容自动避让，不覆盖；
  - md5 相同就不重复写盘，但每个群仍各有一份——用户是按群找东西的。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import time
from pathlib import Path
from typing import Any

from .store import Store

_FILE_PREFIX = re.compile(r"^\[文件\]\s*(.+)$")
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

# 归类表。顺序即界面上的显示顺序：越常用的越靠前。
# 只按扩展名判，不看内容——群里传的东西九成能靠扩展名认出来，
# 认不出来的进"其他"，比用关键词瞎猜更不容易错。
CATS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("pdf", "PDF", frozenset({".pdf"})),
    ("doc", "文档", frozenset({".doc", ".docx", ".wps", ".rtf", ".txt", ".md",
                              ".odt", ".pages", ".tex"})),
    ("sheet", "表格", frozenset({".xls", ".xlsx", ".xlsm", ".xlsb", ".csv",
                                ".et", ".ods", ".tsv"})),
    ("slide", "演示", frozenset({".ppt", ".pptx", ".pps", ".ppsx", ".dps", ".odp", ".key"})),
    ("image", "图片", frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp",
                                ".heic", ".tif", ".tiff", ".svg", ".psd"})),
    ("video", "视频", frozenset({".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv",
                                ".m4v", ".rmvb", ".ts", ".webm"})),
    ("audio", "音频", frozenset({".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg",
                                ".amr", ".silk", ".wma"})),
    ("archive", "压缩包", frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2",
                                    ".xz", ".zst", ".iso"})),
    ("app", "安装包", frozenset({".exe", ".msi", ".apk", ".dmg", ".pkg", ".deb"})),
    ("code", "代码", frozenset({".py", ".js", ".ts", ".java", ".c", ".cpp", ".h",
                               ".hpp", ".cs", ".go", ".rs", ".php", ".rb", ".sql",
                               ".json", ".xml", ".yaml", ".yml", ".html", ".css",
                               ".sh", ".bat", ".ipynb"})),
    ("other", "其他", frozenset()),
)

CAT_LABEL: dict[str, str] = {k: label for k, label, _ in CATS}
_EXT_CAT: dict[str, str] = {ext: k for k, _, exts in CATS for ext in exts}


def category_of(filename: str | None) -> str:
    """按扩展名归类。没有扩展名或认不出来的进 other。

    群文件常见 `XXX.zip`、`附件1.docx`，也可能带尾部空格或大写扩展名，
    统一转小写再判。
    """
    name = (filename or "").strip().lower()
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return "other"
    return _EXT_CAT.get(name[dot:], "other")
# 群名常带表情和装饰符（"26广电2班信息群📄"），做目录名很难看，只清目录不清文件名
_DECOR = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF\u2190-\u21FF]")
_MAX_NAME = 120
_INDEX_TTL = 300.0


def safe_name(name: str, limit: int = _MAX_NAME) -> str:
    """去掉路径分隔符与控制字符，并保证长度可控（Windows 有 260 字符上限）。"""
    cleaned = _BAD_CHARS.sub("_", (name or "").strip()).strip(". ")
    if not cleaned:
        cleaned = "未命名"
    if len(cleaned) > limit:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 8:
            keep = limit - len(ext) - 1
            cleaned = f"{stem[:keep]}.{ext}"
        else:
            cleaned = cleaned[:limit]
    return cleaned


def file_name_of(text: str) -> str:
    m = _FILE_PREFIX.match((text or "").strip())
    return m.group(1).strip() if m else ""


def md5_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _collapse(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一份文件被发过多次时，列表里只留一条，带 ×N 和来源。

    只按 md5 合并——内容完全一致才算"同一份"。文件名像但 md5 不同的是
    真·不同版本，合了反而害人（用户会以为只剩一版而用错），那种情况交给
    dedup.version_hints 只做提示，不合并。
    """
    heads: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for r in rows:
        digest = (r.get("md5") or "").strip().lower()
        if not digest:
            out.append(r)
            continue
        head = heads.get(digest)
        if head is None:
            r["dup_count"] = 1
            r["dup_ids"] = [r["id"]]
            r["dup_chats"] = [r.get("chat_name") or ""]
            r["dup_names"] = [r.get("filename") or ""]
            heads[digest] = r
            out.append(r)
        else:
            head["dup_count"] += 1
            head["dup_ids"].append(r["id"])
            chat = r.get("chat_name") or ""
            if chat and chat not in head["dup_chats"]:
                head["dup_chats"].append(chat)
            name = r.get("filename") or ""
            if name and name not in head["dup_names"]:
                head["dup_names"].append(name)
    return out


class FileLibrary:
    """按群/月归档微信文件。`root` 是资料库根目录。"""

    def __init__(self, store: Store, root: Path, account_root: Path | None = None,
                 max_mb: float = 200.0, copy: bool = True):
        self.store = store
        self.root = Path(root)
        self.account_root = Path(account_root) if account_root else None
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.copy = copy
        self._index: dict[str, Path] = {}
        self._index_at = 0.0

    # ------------------------------------------------------------ 源文件索引
    def build_index(self, force: bool = False) -> dict[str, Path]:
        """文件名（小写）→ 源路径。同名取最新的一份。

        微信用文件名而不是哈希做目录，所以同名文件可能有多份；取 mtime 最新的
        那份，与用户"最近一次发的"直觉一致。
        """
        now = time.monotonic()
        if not force and self._index and now - self._index_at < _INDEX_TTL:
            return self._index
        idx: dict[str, Path] = {}
        if self.account_root:
            base = self.account_root / "msg" / "file"
            if base.is_dir():
                for p in base.rglob("*"):
                    try:
                        if not p.is_file():
                            continue
                    except OSError:
                        continue
                    key = p.name.lower()
                    old = idx.get(key)
                    if old is None or p.stat().st_mtime > old.stat().st_mtime:
                        idx[key] = p
        self._index = idx
        self._index_at = now
        return idx

    # ------------------------------------------------------------ 待归档
    def pending(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT m.id, m.text, m.sent_at, c.name AS chat_name, c.chat_key"
            "  FROM message m"
            "  JOIN chat c ON c.id = m.chat_id"
            "  LEFT JOIN attachment a ON a.message_id = m.id"
            " WHERE m.kind = 'file' AND a.id IS NULL"
            " ORDER BY m.sent_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _target(self, chat_name: str, sent_at: int, filename: str) -> Path:
        month = time.strftime("%Y-%m", time.localtime(sent_at or time.time()))
        folder = self.root / safe_name(_DECOR.sub("", chat_name or "") or "未命名群", 60) / month
        return folder / safe_name(filename)

    def _free_path(self, path: Path, size: int, digest: str) -> tuple[Path, bool]:
        """返回 (可用路径, 是否已存在同内容)。不覆盖任何已有文件。

        判"同一份"必须比 md5 而不是比大小：同名同大小、内容不同的文件太常见
        （比如同一份表格的两个版本），按大小判会把新文件当成旧的丢掉。
        """
        if not path.exists():
            return path, False
        try:
            if path.stat().st_size == size and md5_of(path) == digest:
                return path, True
        except OSError:
            pass
        stem, dot, ext = path.name.rpartition(".")
        if not dot:
            stem, ext = path.name, ""
        for i in range(2, 100):
            cand = path.with_name(f"{stem} ({i}){'.' + ext if ext else ''}")
            if not cand.exists():
                return cand, False
        return path.with_name(f"{stem} ({int(time.time())}){'.' + ext if ext else ''}"), False

    def run(self, limit: int = 200, log=None) -> dict[str, Any]:
        say = log or (lambda _s: None)
        if not self.account_root:
            return {"ok": False, "detail": "没有微信账号目录，无法定位源文件",
                    "exported": 0, "missing": 0, "skipped": 0}

        self.reconcile(say)          # 先修掉指向已不存在文件的旧记录
        idx = self.build_index()
        rows = self.pending(limit)
        stat = {"ok": True, "scanned": len(rows), "exported": 0, "reused": 0,
                "missing": 0, "skipped": 0, "bytes": 0, "detail": ""}
        if not rows:
            stat["detail"] = "没有待归档的文件"
            return stat

        missing: list[str] = []
        c = self.store.conn()
        for row in rows:
            name = file_name_of(row["text"])
            if not name:
                stat["skipped"] += 1
                continue
            src = idx.get(name.lower())
            if src is None:
                stat["missing"] += 1
                if len(missing) < 5:
                    missing.append(name)
                # 记一行"过期"，下次不再反复找它
                self._record(row["id"], "file", name, 0, "", "", expired=1)
                continue
            try:
                size = src.stat().st_size
            except OSError:
                stat["skipped"] += 1
                continue
            if size > self.max_bytes:
                stat["skipped"] += 1
                self._record(row["id"], "file", name, size, "", str(src), expired=0)
                say(f"跳过超大文件 {name}（{size / 1048576:.0f} MB）")
                continue

            digest = md5_of(src)
            dst = self._target(row["chat_name"], row["sent_at"], name)
            final, exists = self._free_path(dst, size, digest)
            if exists:
                stat["reused"] += 1
            elif self.copy:
                try:
                    final.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, final)
                    stat["exported"] += 1
                    stat["bytes"] += size
                except OSError as exc:
                    stat["skipped"] += 1
                    say(f"复制失败 {name}：{exc}")
                    continue
            self._record(row["id"], "file", name, size, digest, str(final), expired=0)

        if missing:
            stat["detail"] = "有文件已不在微信目录（可能被清理）：" + "、".join(missing)
        return stat

    def reconcile(self, log=None) -> dict[str, Any]:
        """修掉"记录还在、文件没了"的旧行。

        两种成因：老版本把群名里的表情写进了目录名，后来改了命名规则；
        或者用户手动搬动/删除了资料库里的文件。处理顺序是
        「先在资料库里按文件名找回 → 再从微信源目录重新复制 → 都不行才标失效」，
        这样统计数字和列表状态才和磁盘一致。
        """
        say = log or (lambda _s: None)
        c = self.store.conn()
        rows = c.execute(
            "SELECT id, filename, local_path, folder_id FROM attachment"
            " WHERE local_path <> '' AND is_expired = 0"
        ).fetchall()
        fixed = expired = 0
        by_name: dict[str, Path] | None = None
        for row in rows:
            p = Path(row["local_path"])
            try:
                if p.is_file():
                    continue
            except OSError:
                pass
            name = (row["filename"] or "").lower()
            if by_name is None:
                by_name = {}
                for f in self.root.rglob("*"):
                    if f.is_file():
                        by_name.setdefault(f.name.lower(), f)
            hit = by_name.get(name)
            if hit is not None:
                c.execute("UPDATE attachment SET local_path=? WHERE id=?",
                          (str(hit), row["id"]))
                fixed += 1
                continue
            # 资料库里没有，回微信源目录再捞一次（同一文件可能还躺着）
            src = self.build_index().get(name) if self.account_root else None
            if src is not None:
                try:
                    size = src.stat().st_size
                    digest = md5_of(src)
                    # 已经被用户归进文件夹的，找回来要放回那个文件夹，
                    # 不能丢回群目录——不然界面上它还在文件夹里，文件却在别处。
                    if row["folder_id"]:
                        fol = self.store.folder_get(int(row["folder_id"]))
                        if fol:
                            base = self.root / fol["rel"] / safe_name(row["filename"])
                        else:
                            base = self._target(row.get("chat_name") or "", 0, row["filename"])
                    else:
                        base = self._target(row.get("chat_name") or "", 0, row["filename"])
                    target, _ = self._free_path(base, size, digest)
                    if not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, target)
                    c.execute("UPDATE attachment SET local_path=?, size=?, md5=?"
                              " WHERE id=?", (str(target), size, digest, row["id"]))
                    fixed += 1
                    continue
                except OSError:
                    pass
            c.execute("UPDATE attachment SET is_expired=1 WHERE id=?", (row["id"],))
            expired += 1
        if fixed or expired:
            say(f"修复失效记录：找回 {fixed} 个，标记失效 {expired} 个")
        return {"fixed": fixed, "expired": expired}

    def _record(self, message_id: int, kind: str, name: str, size: int,
                digest: str, path: str, expired: int = 0) -> None:
        c = self.store.conn()
        c.execute(
            "INSERT INTO attachment(message_id, type, filename, size, md5, local_path, is_expired)"
            " VALUES(?,?,?,?,?,?,?)",
            (message_id, kind, name, size, digest, path, expired),
        )

    # ------------------------------------------------------------ 去重
    def dedup_stats(self) -> dict[str, Any]:
        """重复情况摘要。给资料库顶部那一行"可回收 XX MB"用。"""
        from . import dedup as _dd
        return _dd.stats(self.store, self.root)

    def dedup_scan(self, log=None) -> dict[str, Any]:
        """补算 md5 + 重新分组。归档跑完后自动调，也可手动点。"""
        from . import dedup as _dd
        filled = _dd.backfill_md5(self.store, log=log)
        st = _dd.stats(self.store, self.root)
        st["filled"] = filled["filled"]
        st["missing_files"] = filled["missing"]
        return st

    def dedup_groups(self) -> list[dict[str, Any]]:
        """重复组明细，给"看看重复了什么"的界面用。"""
        from . import dedup as _dd
        return _dd.groups(self.store, self.root)

    def dedup_clean(self, keep: str = "oldest", log=None) -> dict[str, Any]:
        """把重复实体移到回收目录。只搬库内文件，搬不删。"""
        from . import dedup as _dd
        return _dd.clean(self.store, self.root, keep=keep, log=log)

    def version_hints(self) -> list[dict[str, Any]]:
        """同名不同内容的，只做提示。"""
        from . import dedup as _dd
        return _dd.version_hints(self.store)

    # ------------------------------------------------------------ 查询
    def summary(self) -> dict[str, Any]:
        """统计 + 各分类的文件数。

        `files` 数的是资料库里的**记录数**（含源文件已被微信清理的），
        和列表里能看到多少条对得上；`bytes` 只累加还在盘上的。
        `kinds` 是按扩展名的格式统计，`topics` 是按内容用途的统计。
        """
        c = self.store.conn()
        total = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN is_expired=0 AND local_path<>''"
            " THEN size ELSE 0 END),0) b FROM attachment"
        ).fetchone()
        missing = c.execute("SELECT COUNT(*) n FROM attachment WHERE is_expired=1").fetchone()
        live = c.execute("SELECT COUNT(*) n FROM attachment"
                         " WHERE is_expired=0 AND local_path<>''").fetchone()
        kinds = {k: 0 for k, _, _ in CATS}
        for row in c.execute("SELECT filename FROM attachment"):
            kinds[category_of(row["filename"])] += 1
        return {
            "files": total["n"], "bytes": total["b"], "live": live["n"],
            "missing": missing["n"], "root": str(self.root),
            "kinds": kinds,
        }

    def get(self, att_id: int) -> dict[str, Any] | None:
        """按附件 id 取一行（含群名、发送时间），给预览窗口用。"""
        row = self.store.conn().execute(
            "SELECT a.id, a.filename, a.size, a.local_path, a.is_expired, a.md5,"
            "       m.sent_at, m.id AS message_id, c.name AS chat_name"
            "  FROM attachment a"
            "  JOIN message m ON m.id = a.message_id"
            "  JOIN chat c ON c.id = m.chat_id"
            " WHERE a.id = ?",
            (int(att_id),),
        ).fetchone()
        return dict(row) if row else None

    def path_of(self, att_id: int) -> Path | None:
        """附件在磁盘上的真实路径，且必须落在资料库目录里。

        只认库内路径：这个接口会把文件内容原样吐给浏览器，如果 local_path
        被改成了 `C:\\Windows\\System32\\config\\SAM`，就等于给了个任意文件读取。
        """
        row = self.get(att_id)
        if not row or not row.get("local_path"):
            return None
        try:
            p = Path(row["local_path"]).resolve()
            root = self.root.resolve()
        except OSError:
            return None
        if p != root and root not in p.parents:
            return None
        return p if p.is_file() else None

    def listing(self, limit: int = 100, chat: str | None = None,
                cat: str | None = None, topic: str | None = None,
                folder: str | int | None = None,
                collapse: bool = True, offset: int = 0) -> list[dict[str, Any]]:
        return self.page(limit=limit, chat=chat, cat=cat, topic=topic,
                         folder=folder, collapse=collapse, offset=offset)["rows"]

    def page(self, limit: int = 100, chat: str | None = None,
             cat: str | None = None, topic: str | None = None,
             folder: str | int | None = None,
             collapse: bool = True, offset: int = 0,
             q: str = "", tag: str = "") -> dict[str, Any]:
        """按时间倒序列出附件，可再按群、按格式、按内容分类、按文件夹筛。

        `cat` 是扩展名（PDF/表格…，算出来的），`topic` 是内容分类
        （名单/报名表/证明…，由 filetopic 写进 file_topic 表）。
        用户手动改过分类的，以 `cat_override` 为准——`topic` 字段返回的就是
        生效后的值，前端不用再判一次。

        `folder` 三种取值：
          None    不按文件夹筛（"全部"视图，含文件夹里的）
          "root"  只出分类根下的（不含任何文件夹里的）
          int     只出这个文件夹里的

        `q` 同时搜文件名、路径和**正文**（B01/B02）：正文走 file_fts，
        命中时 `hit` 带一句上下文，界面直接显示"为什么它被搜到"。
        `tag` 按标签名筛（E01），与分类、文件夹可叠加。
        """
        qtext = (q or "").strip()
        qhits: dict[int, str] = {}
        if qtext:
            from . import textract                                  # noqa: PLC0415
            qhits = textract.search(self.store, qtext, limit=3000)
        q = ("SELECT a.id, a.filename, a.size, a.local_path, a.is_expired, a.md5,"
             "       a.folder_id, a.last_open_at, m.sent_at, m.id AS message_id,"
             "       c.name AS chat_name,"
             "       COALESCE(NULLIF(a.cat_override,''), NULLIF(t.topic,''), 'other') AS topic,"
             "       COALESCE(f.name,'') AS folder_name"
             "  FROM attachment a"
             "  JOIN message m ON m.id = a.message_id"
             "  JOIN chat c ON c.id = m.chat_id"
             "  LEFT JOIN file_topic t ON t.att_id = a.id"
             "  LEFT JOIN file_folder f ON f.id = a.folder_id")
        args: list[Any] = []
        if chat:
            q += " WHERE c.chat_key = ?"
            args.append(chat)
        q += " ORDER BY m.sent_at DESC"
        # 取的时候一次性取够（封顶 5000 行），不在 SQL 里做分页切片。
        # 原因有两个：
        #   1) 筛（格式/分类/文件夹）和折叠（collapse）都在 Python 里做，
        #      先按 offset+limit 截断再筛，可能筛完不够一页，前端会以为到底；
        #   2) `total` 必须是"筛完还剩多少"，如果它是被 LIMIT 截断后的长度，
        #      就会随 limit 变化（limit=20 报 14、limit=120 报 98），
        #      前端拿它算"还有多少个"必然算错。
        # 资料库是几百条的量级，取全量再切片的代价可以忽略。
        q += " LIMIT 5000"
        rows = [dict(r) for r in self.store.conn().execute(q, args)]
        for r in rows:
            r["cat"] = category_of(r["filename"])
            if qtext:
                r["hit"] = qhits.get(int(r["id"]), "")
        if cat:
            rows = [r for r in rows if r["cat"] == cat]
        if topic:
            rows = [r for r in rows if (r["topic"] or "other") == topic]
        if qtext:
            low = qtext.lower()

            def _hit(r: dict[str, Any]) -> bool:
                return (low in (r["filename"] or "").lower()
                        or low in (r.get("local_path") or "").lower()
                        or bool(r.get("hit")))
            rows = [r for r in rows if _hit(r)]
        if tag:
            ids = {int(x["att_id"]) for x in self.store.conn().execute(
                "SELECT m.att_id FROM file_tag_map m JOIN file_tag t ON t.id=m.tag_id"
                " WHERE t.name=?", (tag,)).fetchall()}
            rows = [r for r in rows if int(r["id"]) in ids]
        if folder == "root":
            rows = [r for r in rows if not r.get("folder_id")]
        elif isinstance(folder, int):
            rows = [r for r in rows if r.get("folder_id") == folder]
        if collapse:
            rows = _collapse(rows)
        total = len(rows)
        return {"rows": rows[offset:offset + limit], "total": total}

    # ------------------------------------------------------------ 文件夹
    def folder_dir(self, name: str) -> Path:
        """文件夹在磁盘上的目录：`资料库/分类/<文件夹名>/`。

        不带分类名做一级：分类可以改名，路径跟着改就要搬一堆目录；
        而文件夹名本身已经是用户给的可读名字，打开资料库一眼能认出来。
        同名文件夹（不同分类下的）在磁盘上加 (2) 避让，DB 里各存各的 rel。
        """
        base = self.root / "分类"
        want = safe_name(name, 60)
        p = base / want
        stem, dot, ext = want.rpartition(".")
        n = 2
        while p.exists() and p.is_dir() and any(p.iterdir()):
            p = base / (f"{stem} ({n}).{ext}" if dot and ext else f"{want} ({n})")
            n += 1
        return p

    def move(self, ids: list[int], *, folder_id: int | None = None,
             to_root: bool = False, cat: str | None = None) -> dict[str, Any]:
        """把文件放进文件夹 / 移出文件夹 / 改分类。

        三件事可以叠加：放进文件夹时分类自动跟着文件夹走（否则会出现
        "文件在『班费』文件夹里，标签却写着『名单』"这种自相矛盾的状态）。

        `to_root=True` 表示移出文件夹，回到原来的「群/月」目录——不删文件，
        只是把它放回自动归档的位置。
        """
        c = self.store.conn()
        folder = None
        if folder_id is not None:
            folder = self.store.folder_get(folder_id)
            if not folder:
                return {"ok": False, "detail": "文件夹不存在", "moved": 0}
        if to_root:
            folder = None

        moved = failed = 0
        errs: list[dict[str, Any]] = []
        for att_id in ids:
            row = c.execute(
                "SELECT a.id, a.filename, a.local_path, a.folder_id,"
                "       m.sent_at, ch.name AS chat_name"
                "  FROM attachment a"
                "  JOIN message m ON m.id = a.message_id"
                "  JOIN chat ch ON ch.id = m.chat_id"
                " WHERE a.id = ?", (int(att_id),)).fetchone()
            if not row:
                failed += 1
                errs.append({"id": att_id, "detail": "记录不存在"})
                continue
            src = Path(row["local_path"]) if row["local_path"] else None
            if src is None or not src.is_file():
                # 源文件已经不在盘上了，只更新归属，别让整个操作卡住
                c.execute("UPDATE attachment SET folder_id=?, cat_override=? WHERE id=?",
                          (folder["id"] if folder else None,
                           (folder["cat"] if folder else (cat or "")) , int(att_id)))
                moved += 1
                continue

            if folder is None:
                dst = self._target(row["chat_name"] or "", row["sent_at"] or 0,
                                   row["filename"] or src.name)
            else:
                dst = self.root / folder["rel"] / safe_name(row["filename"] or src.name)
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.resolve() != src.resolve():
                    # 目标已存在同内容就直接复用，别留两份一样的
                    try:
                        same = (dst.is_file() and dst.stat().st_size == src.stat().st_size
                                and md5_of(dst) == md5_of(src))
                    except OSError:
                        same = False
                    if same:
                        src.unlink(missing_ok=True)
                    else:
                        dst = self._free_path(dst, src.stat().st_size, md5_of(src))[0]
                        shutil.move(str(src), str(dst))
                new_cat = folder["cat"] if folder else (cat if cat is not None else None)
                if new_cat is None:
                    c.execute("UPDATE attachment SET local_path=?, folder_id=? WHERE id=?",
                              (str(dst), folder["id"] if folder else None, int(att_id)))
                else:
                    c.execute("UPDATE attachment SET local_path=?, folder_id=?, cat_override=?"
                              " WHERE id=?", (str(dst), folder["id"] if folder else None,
                                              new_cat, int(att_id)))
                moved += 1
            except OSError as exc:
                failed += 1
                errs.append({"id": att_id, "detail": str(exc)})
        return {"ok": failed == 0, "moved": moved, "failed": failed, "errors": errs}

    def set_cat(self, ids: list[int], cat: str) -> dict[str, Any]:
        """只改分类，不动文件。`cat` 传空串 = 交回自动分类。"""
        c = self.store.conn()
        n = 0
        for att_id in ids:
            cur = c.execute("UPDATE attachment SET cat_override=? WHERE id=?",
                            ((cat or ""), int(att_id)))
            n += cur.rowcount
        return {"ok": True, "updated": n}

    # ------------------------------------------------------------ 标签
    def tags(self) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT t.id, t.name, t.color, COUNT(m.att_id) AS n FROM file_tag t"
            " LEFT JOIN file_tag_map m ON m.tag_id=t.id"
            " GROUP BY t.id ORDER BY n DESC, t.name").fetchall()
        return [dict(r) for r in rows]

    def tags_of(self, att_id: int) -> list[str]:
        rows = self.store.conn().execute(
            "SELECT t.name FROM file_tag_map m JOIN file_tag t ON t.id=m.tag_id"
            " WHERE m.att_id=? ORDER BY t.name", (int(att_id),)).fetchall()
        return [r["name"] for r in rows]

    def set_tags(self, ids: list[int], tags: list[str], mode: str = "add") -> dict[str, Any]:
        """给一批文件打标签。`mode='set'` 先清空再打，`add` 只加不删。"""
        c = self.store.conn()
        names: list[str] = []
        for t in tags or []:
            t = str(t).strip().lstrip("#")[:20]
            if t and t not in names:
                names.append(t)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for name in names:
            c.execute("INSERT OR IGNORE INTO file_tag(name, color, at) VALUES(?,?,?)",
                      (name, "", now))
        tids = []
        for name in names:
            row = c.execute("SELECT id FROM file_tag WHERE name=?", (name,)).fetchone()
            if row:
                tids.append(int(row["id"]))
        changed = 0
        for aid in ids:
            if mode == "set":
                c.execute("DELETE FROM file_tag_map WHERE att_id=?", (int(aid),))
            for tid in tids:
                c.execute("INSERT OR IGNORE INTO file_tag_map(att_id, tag_id) VALUES(?,?)",
                          (int(aid), tid))
            changed += 1
        c.commit()
        return {"ok": True, "changed": changed, "tags": names}

    def tag_delete(self, name: str) -> dict[str, Any]:
        c = self.store.conn()
        row = c.execute("SELECT id FROM file_tag WHERE name=?", (name,)).fetchone()
        if row:
            c.execute("DELETE FROM file_tag_map WHERE tag_id=?", (row["id"],))
            c.execute("DELETE FROM file_tag WHERE id=?", (row["id"],))
        c.commit()
        return {"ok": True}

    def mark_opened(self, att_id: int) -> None:
        """记一次打开。冷热分层只看这个字段，不看"谁点过"。"""
        self.store.conn().execute("UPDATE attachment SET last_open_at=? WHERE id=?",
                                  (int(time.time()), int(att_id)))
