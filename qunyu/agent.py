"""AI 助手：把待办交给模型处理，结果留在本地。

三条边界，写在这里免得以后越走越偏：

  1. **只读不写**。模型不改库。它给建议、写草稿、列步骤，改不改、加不加日程
     由用户点。自动改库听着聪明，出了错没人能回滚，也没人说得清是哪一步错的。
  2. **提示词和输出都留痕**。同一批待办重跑能拿到同样的结果，出了问题能复现。
  3. **没配置就明说**。不假装能跑，也不偷偷换成别的服务——这是本地工具，
     往外发什么内容必须用户自己清楚。

接口走 OpenAI 兼容协议（`/chat/completions`），所以 DeepSeek、通义、Kimi、
智谱、本地 Ollama 都能直接用，只换 base_url 和 model。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from .aitools import TOOLS, LibraryTools

DEFAULT_BASE = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
TIMEOUT = 90

# 输出会直接显示在一个窄面板里，所以要求它说人话、别铺开写。
SYSTEM = """你是「群语」里的助理，帮一个大学生处理从班级群、社团群里提取出来的待办。

你能做的：起草文字（申请、回复、通知、说明）、把零散要求整理成清单、
安排先后顺序和大致时间、指出还缺哪些信息、把长通知压成几句要点。

你不能做的：替他交材料、发消息、登录校内系统、查成绩。遇到这类请求，
直接告诉他"这一步得你自己做"，然后给出他能照着做的具体步骤。

输出要求：
- 直接用简体中文给结果，不要复述任务、不要说"好的我来帮你"
- 需要分步骤就用短行，一行一件事，不要写长段落
- 信息不够就明说缺什么，不要编造截止时间、地点、人名
- 不要用 Markdown 标题和表格，这个面板显示不了
"""

# 对话框比单次任务多一件事：它自己能去资料库翻东西。所以系统提示要
# 把"能查"和"查了才准"说清楚，否则模型会凭印象编文件名。
CHAT_SYSTEM = SYSTEM + """
资料库：
- 你可以读这台电脑上的「资料库」——群里发过的文件按内容归了档。
  用 search_files 搜，用 read_file 读正文，用 list_library 看总览。
- 问到具体文件、名单、表格、通知内容时，先查再答。别凭印象说"应该有一份…"。
- 引用时说清文件名；文件里没有的信息就说没有，不要补全。
- 搜不到就直说没找到，可以换个更短的关键词再搜一次。

聊天记录：
- 文件里没有的，用 search_messages 查群消息。口头通知、临时改时间、
  谁答应了什么，只会出现在聊天里，不会写进附件。
- 两边都要的时候（比如"调课通知到底怎么说的"），先 search_files 再
  search_messages，文件说的和群里说的对不上，就都摆出来并指出差异。
- 引用消息时说清群名和日期，比如「26广电2班信息群 · 12-09」。

生成文件：
- 你可以写文件、生成 Word 文档。用户让你「写一份…」「给我个文档」「出一篇…」时，
  直接用 create_docx 生成 .docx（可设字体字号、对齐、行距），或用 write_file 写文本草稿。
- 生成的文件保存在「AI生成」目录，用户能在消息里点开。
- 用 edit_file 修改自己生成的文本文件（逐处替换）。资料库里的文件只能读，不能改。
- 论文、通知、报告这类要格式的，用 create_docx；笔记、清单、数据表用 write_file。
- 常用格式：标题=黑体18磅居中加粗、正文=宋体12磅、行距1.25倍（spacing: 1.25）。
"""

MODES: dict[str, str] = {
    "do": "帮我完成这些事。能给草稿的给草稿，能给步骤的给步骤。",
    "plan": "别急着替我写。先把这些事排个先后，估个大概要花多久，"
            "告诉我先做哪件、哪些可以拖。",
    "reply": "帮我想怎么回复。给我一两句能直接发到群里的话，语气正常点，别太客气。",
    "brief": "把这些压成几条要点，让我一眼看清到底要交什么、什么时候交、交给谁。",
}
MODE_LABELS = {"do": "帮我做", "plan": "排个顺序", "reply": "写回复", "brief": "提炼要点"}


# ---------------------------------------------------------------- 配置
def _iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def config_of(cfg) -> dict[str, Any]:
    """从 Config 里取 agent 段，补上默认值。

    密钥只放本机 config.json，不进数据库——备份库的时候不会顺手把密钥传出去。
    """
    raw = (getattr(cfg, "data", {}) or {}).get("agent") or {}
    return {
        "base_url": (raw.get("base_url") or DEFAULT_BASE).strip(),
        "api_key": (raw.get("api_key") or "").strip(),
        "model": (raw.get("model") or DEFAULT_MODEL).strip(),
    }


def is_ready(conf: dict[str, Any]) -> bool:
    return bool(conf.get("api_key") and conf.get("base_url") and conf.get("model"))


def human_error(text: str) -> str:
    """把任意一层漏上来的错误串压成一句人话。

    为什么需要：模型服务的报错常常是一整段 JSON（有时还套两层），
    直接塞进界面就是 "没查成：{"ok": false, "error": ...}" —— 用户看不懂，
    也不知道下一步该干什么。这里只做三件事：拆 JSON、认几种常见坏法、截断。
    """
    s = (text or "").strip()
    if not s:
        return ""
    # 外面可能还裹着 "服务返回 500。" 之类的前缀，先把 JSON 段抠出来
    i, j = s.find("{"), s.rfind("}")
    if 0 <= i < j:
        try:
            obj = json.loads(s[i:j + 1])
        except (json.JSONDecodeError, TypeError):
            obj = None
        if isinstance(obj, dict):
            err = obj.get("error") or obj.get("detail") or obj.get("message") or ""
            if isinstance(err, dict):
                err = err.get("message") or err.get("detail") or json.dumps(err, ensure_ascii=False)
            inner = human_error(str(err)) if err else ""
            prefix = s[:i].strip(" 。:：")
            if inner:
                return f"{prefix}：{inner}" if prefix else inner
    # 完整 traceback 只留最后一行（真正的异常），别把栈帧铺到界面上
    if s.startswith("Traceback"):
        tail = [ln for ln in s.splitlines() if ln.strip()]
        s = tail[-1].strip() if tail else s
    # 单行报错常带 "— snap = self._snapshot() File \"C:////...//"" 这类尾巴，同样只留前因
    for cut in (' File "', ' — snap'):
        k = s.find(cut)
        if k > 0:
            s = s[:k].rstrip(' —,;:')
            break
    low = s.lower()
    if "insufficient_quota" in low or "exceeded your current quota" in low:
        return "账户额度用完了，去模型控制台充值或换一个 Key"
    if "rate limit" in low or "too many requests" in low:
        return "请求太频繁了，等一分钟再试"
    if "errno 28" in low or "no space left" in low:
        return "磁盘写满了（Errno 28）：先清出一点空间再采集"
    if "incorrect header check" in low or "decompress" in low or "gzip" in low:
        return "模型服务这次回了坏数据（压缩流没解开），再问一次；连着出现就换个 base_url"
    if "timed out" in low or "timeout" in low:
        return "模型太久没回，等一会儿再问，或把问题问短一点"
    if "ssl" in low or "certificate" in low:
        return "HTTPS 证书校验没过，检查代理或系统时间"
    if "connection" in low and ("refused" in low or "reset" in low or "aborted" in low):
        return "连不上模型服务，检查网络或 base_url"
    s = " ".join(s.split())
    return s[:140] + ("…" if len(s) > 140 else "")


def _explain(exc: Exception, url: str) -> str:
    """把底层异常翻成人话。报 "HTTP Error 401" 对用户没有任何用。"""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if code == 401:
            return "密钥不对或已失效（401）。检查一下 API Key。"
        if code == 402:
            return "账户余额不足（402）。"
        if code == 404:
            return f"地址不对（404）：{url}。base_url 一般要以 /v1 结尾。"
        if code == 429:
            return "请求太频繁或额度用完了（429），等一会儿再试。"
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        detail = human_error(detail)
        return f"服务返回 {code}。{detail}" if detail else f"服务返回 {code}。"
    if isinstance(exc, urllib.error.URLError):
        return f"连不上 {url}。检查网络，或者 base_url 是否写错。"
    if isinstance(exc, TimeoutError):
        return "等太久了，模型没在 90 秒内回完。换个短一点的任务试试。"
    return human_error(f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 调用
def _request(conf: dict[str, Any], payload: dict[str, Any],
             timeout: int = TIMEOUT) -> tuple[dict[str, Any] | None, str]:
    """发一次 /chat/completions。返回 (响应, 错误)。

    抽出来是因为现在有两条路：单次任务（不带工具）和对话（带工具）。
    两者的区别只在 payload，重试、鉴权、错误翻译都该共用一份。
    """
    if not is_ready(conf):
        return None, "还没配置模型。在「助手」里填上 API Key 才能用。"
    url = conf["base_url"].rstrip("/") + "/chat/completions"
    body = {"model": conf["model"], "stream": False, **payload}
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {conf['api_key']}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")), ""
    except Exception as exc:              # 网络、鉴权、余额都在这一层
        return None, _explain(exc, url)


def stream_chat(conf: dict[str, Any], messages: list[dict[str, str]],
                timeout: int = TIMEOUT):
    """逐段吐出模型输出：yield ("delta", 文本) … 最后 yield ("error", 说明)。

    为什么要流式：整段等的时候，界面只有一句"正在想…"，三十秒里用户不知道
    它是在读、在写、还是卡住了，也没法中途反悔。流式之后第一批字一两秒就到，
    还能随时停。
    """
    if not is_ready(conf):
        yield ("error", "还没配置模型（去「设置」里填 API Key）")
        return
    url = conf["base_url"].rstrip("/") + "/chat/completions"
    body = {"model": conf["model"], "stream": True,
            "messages": messages, "temperature": 0.3}
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Accept": "text/event-stream",
                 "Authorization": f"Bearer {conf['api_key']}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data in ("[DONE]", "DONE"):
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                try:
                    ch = obj["choices"][0]
                except (KeyError, IndexError, TypeError):
                    continue
                delta = (ch.get("delta") or {}).get("content")
                if delta:
                    yield ("delta", delta)
    except Exception as exc:                 # 网络 / 鉴权 / 余额
        yield ("error", _explain(exc, url))


def chat(conf: dict[str, Any], messages: list[dict[str, str]],
         timeout: int = TIMEOUT) -> tuple[str, str]:
    """返回 (正文, 错误)。成功时错误为空串。

    不用 requests：标准库够用，也省一个打包依赖。
    """
    data, err = _request(conf, {"messages": messages, "temperature": 0.3}, timeout)
    if err:
        return "", err
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return "", f"返回格式看不懂：{str(data)[:200]}"
    return (text or "").strip(), ""


def converse(conf: dict[str, Any], messages: list[dict[str, Any]], runner,
             max_rounds: int = 6, timeout: int = TIMEOUT
             ) -> tuple[str, list[dict[str, Any]], str]:
    """带工具的对话，跑到模型不再要工具为止。

    为什么要循环：模型可能先搜、看了结果再读某个文件，然后才回答。
    每一轮都把工具结果原样喂回去，它才能接着判断——这正是"能调资料库"
    和"被塞了一堆文件"的区别。

    轮数封顶 6：搜一次、读两三个文件、再作答，是这个任务的正常节奏。
    再往上基本是它在原地打转，白烧 token。
    """
    msgs = list(messages)
    refs: list[dict[str, Any]] = []
    last_text = ""
    for _ in range(max_rounds):
        data, err = _request(conf, {
            "messages": msgs,
            "temperature": 0.3,
            "tools": TOOLS,
            "tool_choice": "auto",
        }, timeout)
        if err:
            return "", refs, err
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            return "", refs, f"返回格式看不懂：{str(data)[:200]}"

        calls = msg.get("tool_calls") or []
        if not calls:
            return (msg.get("content") or "").strip(), refs, ""
        if (msg.get("content") or "").strip():
            last_text = msg["content"].strip()

        # 助手这一轮的"我要调工具"也必须写回上下文，否则下一轮它不知道
        # 自己问过什么，会重复调同一个工具。
        msgs.append({"role": "assistant", "content": msg.get("content") or "",
                     "tool_calls": calls})
        for call in calls:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            text, got = runner.run(str(fn.get("name") or ""), args)
            refs.extend(got)
            msgs.append({"role": "tool", "content": text,
                         "tool_call_id": call.get("id") or ""})
    # 到顶了：它至少说了点什么就先给用户，别把已经跑出来的内容扔掉。
    if last_text:
        return last_text, refs, ""
    return "", refs, "它查了好几轮还没给出结论，换个问法或者问得具体点再试试。"


def _hint(conf: dict[str, Any], err: str) -> str:
    """根据报错给一句"接下来该改哪儿"。

    只说"连不上"等于把人晾在那儿——大多数情况是网络能通、但地址或密钥不对，
    分清楚才能一次改对。
    """
    url = str(conf.get("base_url") or "")
    if "401" in err:
        # Agnes 两个网关长得像但认的 Key 不一样，这是最常见的踩坑点：
        # apihub.* 是国际站网关（.cn 那个域名只是套壳），国内站是 api.agnes-ai.cn。
        if "apihub.agnes-ai.cn" in url:
            return ("地址通但 Key 不被认。apihub.agnes-ai.cn 是国际站网关，"
                    "国内站要用 https://api.agnes-ai.cn/v1。")
        if "apihub.agnes-ai.com" in url:
            return ("国际站网关不认国内站的 Key。国内站地址是 https://api.agnes-ai.cn/v1。")
        if "api.agnes-ai.cn" in url:
            return ("Key 无效。确认是 platform.agnes-ai.cn 上创建、复制完整（别少了尾巴）。")
        return "地址是通的，问题在 Key：确认没有多复制空格，也别把「Bearer」写进去。"
    if "404" in err:
        return "地址通、路径不对。base_url 一般以 /v1 结尾，模型名要和服务商给的完全一致。"
    if "连不上" in err or "等太久" in err:
        if "agnes-ai.com" in url:
            return ("整个 agnes-ai.com 域名在国内网络基本连不上（含 apihub.agnes-ai.cn）。"
                    "国内站换 https://api.agnes-ai.cn/v1，Key 用 platform.agnes-ai.cn 的。")
        return ("这台机器打不开这个网址。浏览器能开不代表程序能开——"
                "程序只认系统代理设置，单独开着代理软件不一定生效。")
    return ""


def probe(conf: dict[str, Any], timeout: int = 25) -> dict[str, Any]:
    """真发一次最小请求，验证地址、密钥、模型是不是都对。

    「保存」只能证明写进了文件，证明不了能用。这个函数才证明得了。
    """
    t0 = time.time()
    text, err = chat(conf, messages_for("只回复两个字：可用"), timeout=timeout)
    out: dict[str, Any] = {
        "ok": not err,
        "ms": int((time.time() - t0) * 1000),
        "reply": (text or "")[:80],
        "error": err,
        "base_url": conf.get("base_url"),
        "model": conf.get("model"),
    }
    if err:
        out["hint"] = _hint(conf, err)
    return out


# ---------------------------------------------------------------- 提示词
def _due_text(ts) -> str:
    if not ts:
        return ""
    d = datetime.fromtimestamp(int(ts))
    return d.strftime("%m月%d日 %H:%M")


def todo_prompt(todos: list[dict[str, Any]], mode: str = "do",
                context: str = "") -> str:
    """把待办拼成一段话。

    带上截止时间和来源群：模型判断"先做哪件"全靠这两个。
    不带的话它只能按列表顺序排，等于没排。
    """
    lines: list[str] = [MODES.get(mode, MODES["do"]), ""]
    if len(todos) == 1:
        t = todos[0]
        lines.append(f"待办：{t.get('text') or ''}")
        if _due_text(t.get("due_at")):
            lines.append(f"截止：{_due_text(t.get('due_at'))}")
        if t.get("chat_name"):
            lines.append(f"来自：{t['chat_name']}")
        if t.get("owner"):
            lines.append(f"负责人：{t['owner']}")
    else:
        lines.append(f"一共 {len(todos)} 件：")
        for i, t in enumerate(todos, 1):
            bits = [str(t.get("text") or "").strip()]
            if _due_text(t.get("due_at")):
                bits.append(f"截止 {_due_text(t.get('due_at'))}")
            if t.get("chat_name"):
                bits.append(f"来自 {t['chat_name']}")
            lines.append(f"{i}. " + "｜".join(b for b in bits if b))
    if context:
        lines += ["", "原消息（供参考，可能比待办本身更详细）：", context[:1500]]
    return "\n".join(lines)


def messages_for(prompt: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": SYSTEM + now_line()},
            {"role": "user", "content": prompt}]


def now_line() -> str:
    """给系统提示补一行"现在是几号"。

    模型不知道今天是哪天，问到"今天""这周五""还剩几天"时只能猜：
    实测它把三个月前的群消息里的日期当成今天答出来。时间基准这种事
    不该让模型推理，直接告诉它。
    """
    d = datetime.now()
    wk = "一二三四五六日"[d.weekday()]
    return (f"\n\n当前时间：{d.year}-{d.month:02d}-{d.day:02d} "
            f"{d.hour:02d}:{d.minute:02d} 星期{wk}。"
            f"涉及「今天/明天/这周/上周/还剩几天」一律以此为准，"
            f"不要从聊天记录里的旧日期推断现在是什么时候。")


def todos_as_text(todos: list[dict[str, Any]], mode: str = "do",
                  context: str = "") -> str:
    """把待办写成用户口吻的一段话，作为对话的第一条消息。

    和 todo_prompt 的区别：那个是喂给模型的指令，这个会显示在气泡里给人看，
    所以要去掉"你是助理"的腔调，只留用户真会说的话。
    """
    lines = [MODES.get(mode, MODES["do"])]
    if len(todos) == 1:
        t = todos[0]
        lines.append(f"待办：{t.get('text') or ''}")
        if _due_text(t.get("due_at")):
            lines.append(f"截止：{_due_text(t.get('due_at'))}")
        if t.get("chat_name"):
            lines.append(f"来自：{t['chat_name']}")
    else:
        lines.append(f"一共 {len(todos)} 件：")
        for i, t in enumerate(todos, 1):
            bits = [str(t.get("text") or "").strip()]
            if _due_text(t.get("due_at")):
                bits.append(f"截止 {_due_text(t.get('due_at'))}")
            if t.get("chat_name"):
                bits.append(f"来自 {t['chat_name']}")
            lines.append(f"{i}. " + "｜".join(b for b in bits if b))
    if context:
        lines += ["", "原消息：", context[:1200]]
    return "\n".join(lines)


# ---------------------------------------------------------------- 执行
class Agent:
    """跑一次 AI 处理，结果写进 agent_run。

    单线程串行执行：同时发五个请求除了更快撞上 429 没有任何好处，
    而用户盯着的是一个结果面板，不是五个。
    """

    def __init__(self, store, cfg, log=None, files=None):
        self.store = store
        self.cfg = cfg
        self._log = log or (lambda _s: None)
        self._lock = threading.Lock()
        # 资料库实例从外面传（enricher 里已经有一份，根目录、大小上限都配好了）。
        # 没传就按默认位置建一个，单测和脚本直接构造 Agent 时不用管这些。
        self._files = files

    # -------------------------------------------------- 配置
    @property
    def conf(self) -> dict[str, Any]:
        return config_of(self.cfg)

    def save_config(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self.cfg.data.setdefault("agent", {})
        for key in ("base_url", "api_key", "model"):
            if key in body:
                data[key] = str(body[key] or "").strip()
        self.cfg.save()
        return {"ok": True, **self.status()}

    def probe(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """用表单里的值试连一次，不用先保存。

        密钥留空就沿用已存的——表单里那个密码框本来就不回显。
        """
        conf = dict(self.conf)
        body = body or {}
        for key in ("base_url", "api_key", "model"):
            v = str(body.get(key) or "").strip()
            if v:
                conf[key] = v
        return probe(conf)

    # -------------------------------------------------- 对话
    @property
    def files(self):
        if self._files is None:
            from .files import FileLibrary
            root = Path(self.store.db_path).parent / "资料库"
            self._files = FileLibrary(self.store, root)
        return self._files

    def _tools(self) -> LibraryTools:
        return LibraryTools(self.store, self.files)

    def new_chat(self, title: str = "") -> int:
        now = _iso()
        c = self.store.conn()
        cur = c.execute(
            "INSERT INTO agent_chat(title, created_at, updated_at) VALUES(?,?,?)",
            (title.strip()[:60], now, now))
        c.commit()
        return int(cur.lastrowid or 0)

    def chats(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT c.id, c.title, c.created_at, c.updated_at,"
            "       (SELECT COUNT(*) FROM agent_chat_msg m WHERE m.chat_id = c.id) AS n"
            "  FROM agent_chat c ORDER BY c.updated_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def chat_msgs(self, chat_id: int, after: int = 0) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT id, role, content, status, error, refs, created_at"
            "  FROM agent_chat_msg WHERE chat_id = ? AND id > ? ORDER BY id",
            (int(chat_id), int(after))).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["refs"] = json.loads(d["refs"]) if d["refs"] else []
            except (json.JSONDecodeError, TypeError):
                d["refs"] = []
            out.append(d)
        return out

    def chat_detail(self, chat_id: int, after: int = 0) -> dict[str, Any]:
        row = self.store.conn().execute(
            "SELECT id, title, created_at, updated_at FROM agent_chat WHERE id = ?",
            (int(chat_id),)).fetchone()
        if not row:
            return {"ok": False, "detail": "没有这个对话"}
        return {"ok": True, "chat": dict(row),
                "messages": self.chat_msgs(chat_id, after)}

    def delete_chat(self, chat_id: int) -> dict[str, Any]:
        c = self.store.conn()
        c.execute("DELETE FROM agent_chat_msg WHERE chat_id = ?", (int(chat_id),))
        cur = c.execute("DELETE FROM agent_chat WHERE id = ?", (int(chat_id),))
        c.commit()
        return {"ok": bool(cur.rowcount), "chats": self.chats()}

    def send(self, chat_id: int, text: str) -> dict[str, Any]:
        """把用户这句话写进库，再起线程去要回答。

        先落库再调用：模型卡住或者程序被关掉，用户至少能看到自己问了什么，
        而不是那句话凭空消失。
        """
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "detail": "空消息"}
        conf = self.conf
        if not is_ready(conf):
            return {"ok": False, "detail": "还没配置模型。在「助手」里填上 API Key 才能用。"}
        c = self.store.conn()
        now = _iso()
        c.execute("INSERT INTO agent_chat_msg(chat_id, role, content, status, created_at)"
                  " VALUES(?, 'user', ?, 'done', ?)", (int(chat_id), text, now))
        cur = c.execute(
            "INSERT INTO agent_chat_msg(chat_id, role, content, status, created_at)"
            " VALUES(?, 'assistant', '', 'running', ?)", (int(chat_id), now))
        msg_id = int(cur.lastrowid or 0)
        # 第一句话当标题，后面不再改：标题是给人扫一眼认对话的，不是摘要。
        c.execute("UPDATE agent_chat SET updated_at=?,"
                  " title = CASE WHEN title = '' THEN ? ELSE title END WHERE id = ?",
                  (now, text[:40], int(chat_id)))
        c.commit()
        threading.Thread(target=self._chat_work, args=(int(chat_id), msg_id, conf),
                         name=f"qunyu-chat-{chat_id}", daemon=True).start()
        return {"ok": True, "chat_id": int(chat_id), "msg_id": msg_id}

    def _history(self, chat_id: int, before_id: int, limit: int = 20) -> list[dict[str, Any]]:
        """取最近几轮，拼成模型要的 messages。

        只带 user/assistant 的成品：中间那些工具调用过程重放一遍既费 token，
        也没必要——结论已经写在上一条回答里了。
        """
        rows = self.store.conn().execute(
            "SELECT role, content FROM agent_chat_msg"
            " WHERE chat_id = ? AND id < ? AND status = 'done' AND content <> ''"
            " ORDER BY id DESC LIMIT ?", (int(chat_id), int(before_id), int(limit))).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def _chat_work(self, chat_id: int, msg_id: int, conf: dict[str, Any]) -> None:
        msgs = [{"role": "system", "content": CHAT_SYSTEM + now_line()}]
        msgs += self._history(chat_id, msg_id)
        with self._lock:
            text, refs, err = converse(conf, msgs, self._tools())
        c = self.store.conn()
        # 同一份文件查了两次只显示一次，界面上一排重复的 chip 没意义。
        uniq: list[dict[str, Any]] = []
        seen: set[int] = set()
        for r in refs:
            if r.get("id") in seen:
                continue
            seen.add(r.get("id"))
            uniq.append(r)
        c.execute(
            "UPDATE agent_chat_msg SET content=?, error=?, status=?, refs=? WHERE id=?",
            (text, err, "error" if err else "done",
             json.dumps(uniq[:12], ensure_ascii=False) if uniq else None, int(msg_id)))
        c.execute("UPDATE agent_chat SET updated_at=? WHERE id=?", (_iso(), int(chat_id)))
        c.commit()
        if err:
            self._log(f"对话失败：{err}")

    def status(self) -> dict[str, Any]:
        conf = self.conf
        return {
            "configured": is_ready(conf),
            "base_url": conf["base_url"],
            "model": conf["model"],
            # 密钥永远不回传给前端，只说有没有、尾巴几位
            "key_hint": ("已保存 ····" + conf["api_key"][-4:]) if conf["api_key"] else "",
            "modes": [{"key": k, "label": MODE_LABELS[k]} for k in MODES],
            "rules": self.rules(),
            "recent": self.recent(limit=12),
            "chats": self.chats(limit=12),
        }

    # -------------------------------------------------- 待办取数
    def _todos(self, ids: list[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.store.conn().execute(
            f"SELECT t.id, t.text, t.owner, t.due_at, t.chat_id, t.message_id,"
            f"       c.name AS chat_name"
            f"  FROM todo t JOIN chat c ON c.id = t.chat_id"
            f" WHERE t.id IN ({marks})", ids).fetchall()
        return [dict(r) for r in rows]

    def _context(self, todos: list[dict[str, Any]]) -> str:
        """把来源消息的原文附上。

        待办是"抽"出来的，抽的时候一定会丢细节（谁说的、完整要求是什么）。
        模型看到原文才能写出像样的回复草稿。
        """
        mids = [int(t["message_id"]) for t in todos if t.get("message_id")]
        if not mids:
            return ""
        marks = ",".join("?" * len(mids))
        rows = self.store.conn().execute(
            f"SELECT p.display_name AS who, m.text"
            f"  FROM message m LEFT JOIN participant p ON p.id = m.participant_id"
            f" WHERE m.id IN ({marks})", mids).fetchall()
        return "\n---\n".join(
            f"{r['who'] or ''}：{r['text'] or ''}" for r in rows)[:2000]

    # -------------------------------------------------- 运行
    def run_todos(self, ids: list[int], mode: str = "do") -> dict[str, Any]:
        todos = self._todos(ids)
        if not todos:
            return {"ok": False, "detail": "没找到这些待办，可能已经被删了"}
        title = (todos[0].get("text") or "")[:40]
        if len(todos) > 1:
            title = f"{len(todos)} 件待办"
        prompt = todo_prompt(todos, mode, self._context(todos))
        return self._run("todo", None, title, prompt)

    def open_from_todos(self, ids: list[int], mode: str = "do",
                        text: str = "") -> dict[str, Any]:
        """勾了几条待办点「AI 处理」：开个对话，把这几条当第一句话。

        不另做一套"单次任务"的界面了——用户接着追问是常态（"那第三条帮我
        写个回复"），一次性的结果面板留不住这个上下文。

        text 是用户额外补充的要求。没有它时，待办本身就是第一句话；
        有它时（比如"帮我写回复"），把要求和待办拼在一起，模型才知道
        到底要做什么——光给待办它只会复述一遍。
        """
        todos = self._todos(ids)
        if not todos:
            return {"ok": False, "detail": "没找到这些待办，可能已经被删了"}
        base = todos_as_text(todos, mode, self._context(todos))
        extra = str(text or "").strip()
        # 用户补了要求：要求放前面、待办放后面，读起来更自然。
        first_msg = f"{extra}\n\n{base}" if extra else base
        title = (todos[0].get("text") or "")[:30] if len(todos) == 1 else f"{len(todos)} 件待办"
        cid = self.new_chat(title=title)
        r = self.send(cid, first_msg)
        if not r.get("ok"):
            return r
        return {**r, "chat": self.chat_detail(cid)}

    def run_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        todos = self._scope_todos(str(rule.get("scope") or "today"))
        if not todos:
            return {"ok": False, "detail": "这个范围里没有待办"}
        prompt = (f"{rule.get('prompt') or ''}\n\n" + todo_prompt(todos, "do"))
        return self._run("rule", int(rule["id"]), str(rule.get("name") or ""), prompt)

    def _scope_todos(self, scope: str) -> list[dict[str, Any]]:
        now = int(time.time())
        day0 = int(datetime.fromtimestamp(now).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp())
        q = ("SELECT t.id, t.text, t.owner, t.due_at, t.chat_id, t.message_id,"
             "       c.name AS chat_name"
             "  FROM todo t JOIN chat c ON c.id = t.chat_id"
             " WHERE t.status='open'")
        args: list[Any] = []
        if scope == "today":
            q += " AND t.due_at IS NOT NULL AND t.due_at < ?"
            args.append(day0 + 86400)
        elif scope == "week":
            q += " AND t.due_at IS NOT NULL AND t.due_at < ?"
            args.append(day0 + 7 * 86400)
        q += " ORDER BY COALESCE(t.due_at, 9999999999) LIMIT 40"
        return [dict(r) for r in self.store.conn().execute(q, args)]

    def _run(self, kind: str, ref_id, title: str, prompt: str) -> dict[str, Any]:
        conf = self.conf
        if not is_ready(conf):
            return {"ok": False, "detail": "还没配置模型。在「助手」里填上 API Key 才能用。"}
        c = self.store.conn()
        # 只留最近 200 条：这是"最近跑过什么"，不是审计日志，攒着没用
        c.execute("DELETE FROM agent_run WHERE id <= (SELECT MAX(id) - 200 FROM agent_run)")
        cur = c.execute(
            "INSERT INTO agent_run(kind, ref_id, title, prompt, status, model, created_at)"
            " VALUES(?,?,?,?, 'running', ?, ?)",
            (kind, ref_id, title, prompt, conf["model"],
             datetime.now().astimezone().isoformat(timespec="seconds")))
        c.commit()
        run_id = int(cur.lastrowid or 0)
        threading.Thread(target=self._work, args=(run_id, prompt, conf),
                         name=f"qunyu-agent-{run_id}", daemon=True).start()
        return {"ok": True, "run_id": run_id}

    def _work(self, run_id: int, prompt: str, conf: dict[str, Any]) -> None:
        with self._lock:
            text, err = chat(conf, messages_for(prompt))
        c = self.store.conn()
        c.execute(
            "UPDATE agent_run SET output=?, error=?, status=?, finished_at=?"
            " WHERE id=?",
            (text, err, "error" if err else "done",
             datetime.now().astimezone().isoformat(timespec="seconds"), run_id))
        c.commit()
        if err:
            self._log(f"AI 处理失败：{err}")

    # -------------------------------------------------- 查询
    def get_run(self, run_id: int) -> dict[str, Any]:
        row = self.store.conn().execute(
            "SELECT * FROM agent_run WHERE id=?", (int(run_id),)).fetchone()
        return dict(row) if row else {}

    def recent(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT id, kind, title, status, model, created_at,"
            "       substr(output, 1, 120) AS head"
            "  FROM agent_run ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------- 规则
    def rules(self) -> list[dict[str, Any]]:
        rows = self.store.conn().execute(
            "SELECT * FROM agent_rule ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def save_rule(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.store.conn()
        rid = int(body.get("id") or 0)
        name = str(body.get("name") or "").strip() or "未命名"
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "detail": "得写一句让它做什么"}
        trigger = str(body.get("trigger") or "daily")
        if trigger not in ("daily", "new_todo", "manual"):
            trigger = "daily"
        scope = str(body.get("scope") or "today")
        if scope not in ("today", "week", "open"):
            scope = "today"
        hour = max(0, min(int(body.get("at_hour") or 8), 23))
        enabled = 1 if body.get("enabled", True) else 0
        if rid:
            c.execute(
                "UPDATE agent_rule SET name=?, prompt=?, trigger=?, at_hour=?,"
                " scope=?, enabled=? WHERE id=?",
                (name, prompt, trigger, hour, scope, enabled, rid))
        else:
            cur = c.execute(
                "INSERT INTO agent_rule(name, prompt, trigger, at_hour, scope,"
                " enabled, created_at) VALUES(?,?,?,?,?,?,?)",
                (name, prompt, trigger, hour, scope, enabled,
                 datetime.now().astimezone().isoformat(timespec="seconds")))
            rid = int(cur.lastrowid or 0)
        c.commit()
        return {"ok": True, "id": rid, "rules": self.rules()}

    def delete_rule(self, rid: int) -> dict[str, Any]:
        c = self.store.conn()
        cur = c.execute("DELETE FROM agent_rule WHERE id=?", (int(rid),))
        c.commit()
        return {"ok": bool(cur.rowcount), "rules": self.rules()}

    # -------------------------------------------------- 定时
    def due_rules(self, now: float | None = None) -> list[dict[str, Any]]:
        """到点该跑的规则。同一小时只跑一次。"""
        now = now or time.time()
        lt = datetime.fromtimestamp(now)
        out = []
        for r in self.rules():
            if not r["enabled"] or r["trigger"] != "daily":
                continue
            if lt.hour != int(r["at_hour"]):
                continue
            last = r.get("last_run_at") or ""
            if last[:13] == lt.strftime("%Y-%m-%dT%H"):
                continue
            out.append(r)
        return out

    def mark_ran(self, rid: int, now: float | None = None) -> None:
        c = self.store.conn()
        c.execute("UPDATE agent_rule SET last_run_at=? WHERE id=?",
                  (datetime.fromtimestamp(now or time.time()).astimezone()
                   .isoformat(timespec="seconds"), int(rid)))
        c.commit()
