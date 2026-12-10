from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "db_path": "data/qunyu.db",
    "raw_dir": "data/raw",
    "account": {"display_name": "本机", "is_disposable": True},
    "collectors": [
        {
            "type": "fsdrop",
            "name": "fs-export",
            "enabled": True,
            "path": "sample",
            "interval": 15,
            "chat_allowlist": [],
        },
        {
            "type": "wechat_message",
            "name": "wechat-message",
            "enabled": True,
            "data_dir": "",
            "keys_file": "wechat_keys.json",
            "chat_allowlist": [],
            "only_groups": True,
            "batch": 2000,
            "max_per_pull": 20000,
            "auto_extract_keys": True,
            "keep_plaintext": False,
        },
        {
            "type": "wechat_local",
            "name": "wechat-local",
            "enabled": False,
            "data_dir": "",
        },
        {
            "type": "sqlite_map",
            "name": "src-db",
            "enabled": False,
            "db_path": "",
            "table": "",
            "id_column": "rowid",
            "batch": 500,
            "columns": {
                "chat_key": "",
                "chat_name": "",
                "chat_type": "",
                "sender_key": "",
                "sender_name": "",
                "server_id": "",
                "sent_at": "",
                "kind": "",
                "text": "",
            },
            "sent_at_format": "unix",
            "static": {"chat_key": "", "chat_name": "", "chat_type": "group"},
        },
    ],
    "service": {"interval": 20},
    # 整理：分类 / 待办 / 文件归档。关掉不影响采集与检索。
    "enrich": {
        "enabled": True,
        "batch": 3000,          # 每轮处理多少条待整理消息
        "todo_max_age_days": 60,   # 超过这么多天的消息不再抽待办
        "files": {
            "enabled": True,
            "root": "",         # 留空 = 数据库同级的「资料库」目录
            "max_mb": 200,      # 超过就不复制，只登记
            "per_round": 30,    # 每轮最多归档几个文件（拷贝慢，别堵住同步）
            "copy": True,       # False = 只登记不复制（试跑用）
        },
        "schedule": {
            # 日程提醒：提前几分钟在右下角弹窗。界面上改过之后以库里的为准。
            "remind_lead_minutes": 30,
            # 作息表：{"1": ["08:00", "08:45"], …}。各校不同，留空用内置的。
            "periods": {},
        },
    },
    # AI 助手。留空 = 没配，界面会提示去填。
    # 走 OpenAI 兼容协议，DeepSeek / 通义 / Kimi / 智谱 / 本地 Ollama 都行，
    # 只换 base_url 和 model。密钥只存在这个文件里，不进数据库。
    "agent": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
    },
    # 「我是谁」（F05）。没有它，"我发的""@我的""我的承诺"都算不出来。
    # 支持多个别名：备注、群昵称、常用缩写都可能被人叫。
    "me": {"names": [], "wxid": ""},
    # 检索增强。同义词表由用户自己加，内置的一份在 searchx.DEFAULT_SYNONYMS。
    "search": {"synonyms": {}},
    # 本地识别引擎（可选）。没有就界面上说清楚，不影响其它功能。
    "media": {"vosk_dir": "", "ocr_lang": "chi_sim+eng"},
}


@dataclass
class Config:
    data: dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_CONFIG)))
    # 相对路径（db_path / raw_dir）相对这个目录解析。打包成 exe 后要指向 exe 所在目录。
    base: Path = field(default_factory=lambda: ROOT)
    # 这份配置是从哪个文件读来的。save() 要写回原处，而不是永远写 ROOT/config.json——
    # 否则界面里改个设置会把 exe 目录下的配置盖掉，测试也会污染真实配置。
    path: Path | None = None

    @classmethod
    def load(cls, path: Path | None = None, base: Path | None = None) -> "Config":
        path = path or CONFIG_PATH
        # 显式传了配置路径，就默认以它所在目录为基准（exe 模式即如此）
        b = base or (path.parent if path != CONFIG_PATH else ROOT)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            merged = json.loads(json.dumps(DEFAULT_CONFIG))
            _deep_update(merged, raw)
            return cls(data=merged, base=b, path=path)
        cfg = cls(data=json.loads(json.dumps(DEFAULT_CONFIG)), base=b, path=path)
        cfg.save(path)
        return cfg

    def save(self, path: Path | None = None) -> None:
        path = path or self.path or CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def path_of(self, key: str) -> Path:
        p = Path(self.data[key])
        return p if p.is_absolute() else (self.base / p)

    @property
    def db_path(self) -> Path:
        return self.path_of("db_path")

    @property
    def raw_dir(self) -> Path:
        return self.path_of("raw_dir")

    def collectors(self) -> list[dict[str, Any]]:
        # 带上 base，采集器才能把配置里的相对路径（密钥文件等）解析对；
        # exe 模式下 CWD 不等于程序目录，靠 cwd 猜路径一定会错。
        out = []
        for c in self.data.get("collectors", []):
            if c.get("enabled"):
                item = dict(c)
                item["_base"] = str(self.base)
                out.append(item)
        return out


def _deep_update(base: dict, extra: dict) -> None:
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def ensure_dirs(cfg: Config) -> None:
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.raw_dir.mkdir(parents=True, exist_ok=True)
    os.makedirs(ROOT / "data", exist_ok=True)
