"""常驻服务：定时同步。

刻意做成独立于界面的线程——关窗口、界面崩溃都不影响采集。
真实部署时这里会是单独的守护进程（开机自启 + 崩溃自恢复）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .agent import Agent
from .config import Config
from .enrich import Enricher
from .pipeline import sync_all
from .store import Store


class SyncService:
    def __init__(self, store: Store, cfg: Config, interval: int | None = None):
        self.store = store
        self.cfg = cfg
        self.interval = interval or int(cfg.data.get("service", {}).get("interval", 20))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run: float = 0.0
        self.last_result: list[dict[str, Any]] = []
        self.log_lines: list[str] = []
        # 整理器跟着服务走：分类/待办/归档是"入库之后"的活，与采集同频最省事
        self.enricher = Enricher(store, cfg)
        # AI 助手也挂在这里：定时规则要有个东西按分钟醒一次去看表，
        # 同步循环本来就是干这个的，不用再开一个线程。
        self.agent = Agent(store, cfg, self.log, files=self.enricher.files)
        # 图片识别的批量任务。用户选一个时间段，让它在后台慢慢认完——
        # 一次请求认几千张会让界面卡死，只能排队一批批来。
        self.ocr_job: dict[str, Any] = {
            "state": "idle", "since": 0, "until": 0, "label": "",
            "total": 0, "done": 0, "started": 0.0, "err": "",
        }
        self._ocr_lock = threading.Lock()

    def log(self, line: str) -> None:
        stamped = time.strftime("%H:%M:%S ") + line
        self.log_lines.append(stamped)
        del self.log_lines[:-200]

    def _loop(self) -> None:
        self._first_ocr()
        while not self._stop.is_set():
            try:
                self.last_result = sync_all(self.store, self.cfg, self.log)
                self.last_run = time.time()
                self.enricher.drain(log=self.log)
            except Exception as exc:  # 守护线程不能死
                self.log(f"同步异常：{exc}")
            self._tick_rules()
            self._tick_backup()
            self._tick_ocr()
            self._stop.wait(self.interval)

    def _tick_ocr(self) -> None:
        """每轮顺手识别几张图片里的文字。

        **为什么放在后台而不是等用户点。** 图库八千多张，一轮 30 张要点
        280 次「识别文字」——没人会这么做，于是"图片进检索"永远只有几十张
        有文字，问"昨天有没有补课"照样搜不到那张截图。

        两种模式：
        - 有批量任务（用户选了时间段）：这轮多认一些，认完把任务标记成 done；
        - 没有任务：按 id 顺序每轮认 4 张，慢慢把整个库补齐。

        每轮都有上限，不会把同步循环卡住；状态落库，重启后接着来。
        """
        try:
            from . import gallery, vision
            if not vision.engine():
                return
            job = self.ocr_job
            if job.get("state") == "running":
                got = gallery.ocr_near(
                    self.store, job["since"], job["until"],
                    limit=24, before_days=0, after_days=0, budget=20.0)
                with self._ocr_lock:
                    job["done"] = job.get("done", 0) + int(got.get("done") or 0)
                    job["left"] = int(got.get("left") or 0)
                    if not got.get("left"):
                        job["state"] = "done"
                        self.log(f"图片识别完成：{job['label']}，"
                                 f"共认出 {job['done']} 张")
                return
            n = gallery.ocr(self.store, limit=4)
            if n:
                self.log(f"识别了 {n} 张图片里的文字")
        except Exception as exc:                 # noqa: BLE001
            self.log(f"图片识别出错：{exc}")

    def request_ocr(self, since: int, until: int, label: str = "") -> dict[str, Any]:
        """排一个批量识别任务：把 [since, until) 里的图逐轮认完。

        不在这里开线程，也不立刻跑——交给同步循环每轮做一批。
        这样只有一个写入口，不会和"打开图库"抢 ffmpeg（那个并发问题
        曾经让打包版随机打不开图，见 paths.proc_lock）。
        """
        from . import gallery, vision
        if not vision.engine():
            return {"ok": False, "detail": "本机没有 OCR 引擎，认不了图里的字"}
        with self._ocr_lock:
            if self.ocr_job.get("state") == "running":
                return {"ok": False, "detail": "已经有一个识别任务在跑，等它认完"}
            left = gallery.ocr_left(self.store, since, until)
            self.ocr_job = {
                "state": "running" if left else "done",
                "since": int(since), "until": int(until),
                "label": label or time.strftime("%m-%d", time.localtime(since)),
                "total": left, "done": 0, "left": left,
                "started": time.time(), "err": "",
            }
        if left:
            self.log(f"开始识别图片：{self.ocr_job['label']}，共 {left} 张待认")
        return {"ok": True, "total": left, "job": dict(self.ocr_job)}

    def ocr_status(self) -> dict[str, Any]:
        with self._ocr_lock:
            return dict(self.ocr_job)

    def _first_ocr(self) -> None:
        """新设备第一次跑：自动认最近两周的图。

        换台电脑装好、同步完历史，图库几千张但一张都没认过——用户不问
        就永远不知道"图片进检索"其实读不到东西。这里先认近两周的：
        最近的群消息最可能被问到，两周也够覆盖"昨天/上周"这类问法。
        只做一次，做完打标记，以后启动不再重复。
        """
        try:
            if self.store.meta_get("ocr_warm_done", ""):
                return
            now = int(time.time())
            res = self.request_ocr(now - 14 * 86400, now + 86400, "最近两周")
            # **排上了才打标记。** 早先不看返回值就写，结果引擎那一瞬间没起来
            # （或磁盘满）时任务没排上，标记却写死了——以后每次启动都跳过，
            # 用户永远等不到那批图被认。宁可下次再试一次。
            if res.get("ok"):
                self.store.meta_set("ocr_warm_done", str(now))
            else:
                self.log(f"首次识别没排上：{res.get('detail')}")
        except Exception as exc:                 # noqa: BLE001
            self.log(f"首次识别安排失败：{exc}")

    def _tick_backup(self) -> None:
        """每天一次自动备份。放在同步循环里而不是定时器里，
        是为了躲开"窗口关了就没人记得备份"——只要程序在跑，它就一直在做。"""
        try:
            from . import backup
            if backup.due(self.store, self.cfg):
                out = backup.run(self.store, self.cfg, reason="auto")
                if out.get("ok"):
                    self.log(f"已自动备份（{out['size'] // 1024 // 1024} MB）")
                else:
                    self.log(f"自动备份失败：{out.get('detail')}")
        except Exception as exc:                 # noqa: BLE001
            self.log(f"自动备份出错：{exc}")

    def _tick_rules(self) -> None:
        """到点的自动化规则。

        先标"跑过了"再执行：执行是异步的，不先标的话下一轮（20 秒后）
        会看到它还没跑完，又发一次请求——同一个小时里能发三遍。
        """
        try:
            for rule in self.agent.due_rules():
                self.agent.mark_ran(int(rule["id"]))
                res = self.agent.run_rule(rule)
                if res.get("ok"):
                    self.log(f"自动化「{rule['name']}」已运行")
                else:
                    self.log(f"自动化「{rule['name']}」跳过：{res.get('detail')}")
        except Exception as exc:
            self.log(f"自动化出错：{exc}")

    def _warm_topics(self) -> None:
        """把资料库里还没按内容分类的文件补上（名单/报名表/证明…）。

        分片跑而不是一口气跑完：读 PDF 正文要几十毫秒，几百个文件连着跑
        会把磁盘占满，用户点开界面反而更卡。跑完就退出，不留常驻线程。
        """
        while not self._stop.is_set():
            try:
                if not self.enricher.file_topics.pending():
                    return
                self.enricher.file_topics.run(60, self.log)
            except Exception:
                return
            self._stop.wait(0.2)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="qunyu-sync", daemon=True)
        self._thread.start()
        threading.Thread(target=self._warm_topics, name="qunyu-ftopics",
                         daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def run_once(self) -> list[dict[str, Any]]:
        self.last_result = sync_all(self.store, self.cfg, self.log)
        self.last_run = time.time()
        # 手动同步时顺带把新消息整理掉，用户点完按钮就能看到分类和待办
        self.enricher.drain(log=self.log)
        return self.last_result
