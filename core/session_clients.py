"""Local session adapters and their user-visible restore contracts.

Only this registry chooses client roots. A package never supplies a home or
selects a Python module. Non-native clients always restore to a separate inbox.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_CLIENT_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Client:
    name: str
    mode: str
    hint: str


CLIENTS = {
    "claude": Client("Claude Code", "原生恢复", "本机或 SSH，可映射项目路径。"),
    "codex": Client("Codex CLI", "原生恢复", "本机或 SSH，主对话和子代理一起迁移。"),
    "zcode": Client("ZCode", "上下文归档", "在智谱 ZCode 新任务中点「+」添加归档的 Markdown 文档继续。"),
    "gemini": Client("Gemini CLI", "原生恢复", "在目标项目重开 Gemini CLI，运行 gemini --resume。"),
    "qwen": Client("Qwen Code", "原生恢复", "在目标项目重开 Qwen Code，运行 qwen --resume。"),
    "opencode": Client("OpenCode", "官方导入文件", "进入目标项目目录，按编号依次导入 JSON。v1 用 opencode import，v2 用 opencode session import。"),
    "kimi": Client("Kimi Code CLI", "原生恢复", "换电脑时选「导入并改路径」登记新项目，在项目中运行 kimi --resume。"),
    "copilot": Client("GitHub Copilot CLI", "上下文归档", "提取本地会话事件中的对话，导入后可阅读或引用 Markdown。"),
    "cursor": Client("Cursor", "上下文归档", "读取本地 agent-transcripts 文本记录，不改动 Cursor 的数据库。"),
    "cline": Client("Cline", "上下文归档", "读取 VS Code 扩展的本地任务记录，不改动编辑器索引。"),
    "roo": Client("Roo Code", "上下文归档", "读取 VS Code 扩展的本地任务记录，不改动编辑器索引。"),
}
REMOTE = frozenset({"claude", "codex"})
LOCAL = tuple(key for key in CLIENTS if key not in REMOTE)
ARCHIVE = frozenset(key for key, spec in CLIENTS.items() if spec.mode != "原生恢复")


def _env(name, default):
    return Path(os.environ.get(name) or default).expanduser()


def home(provider: str) -> Path:
    user = Path.home()
    if provider == "claude":
        return _env("CLAUDE_CONFIG_DIR", user / ".claude")
    if provider == "codex":
        return _env("CODEX_HOME", user / ".codex")
    if provider == "zcode":
        custom = os.environ.get("ZCODE_SESSION_DB_PATH") or os.environ.get("ZCODE_SESSION_DB")
        if custom:
            db = Path(custom).expanduser()
            if db.is_absolute() and not db.drive.startswith("\\\\") and db.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                return db
        return _env("ZCODE_DATA_BASE_DIR", user) / ".zcode"
    if provider == "gemini":
        return _env("GEMINI_CLI_HOME", user) / ".gemini"
    if provider == "qwen":
        return _env("QWEN_HOME", user / ".qwen")
    if provider == "opencode":
        data = _env("XDG_DATA_HOME", user / ".local/share") / "opencode"
        name = os.environ.get("OPENCODE_DB")
        return data / name if name else data
    if provider == "kimi":
        return _env("KIMI_SHARE_DIR", user / ".kimi")
    if provider == "copilot":
        return _env("COPILOT_HOME", user / ".copilot")
    if provider == "cursor":
        return user / ".cursor"
    extension = {"cline": "saoudrizwan.claude-dev", "roo": "rooveterinaryinc.roo-cline"}[provider]
    if sys.platform == "win32":
        base = _env("APPDATA", user / "AppData/Roaming")
    elif sys.platform == "darwin":
        base = user / "Library/Application Support"
    else:
        base = _env("XDG_CONFIG_HOME", user / ".config")
    return base / "Code/User/globalStorage" / extension


def archive_root() -> Path:
    return Path.home() / "API切换器会话归档"


def adapter(provider):
    if provider == "zcode":
        from core import session_zcode as module
    elif provider == "opencode":
        from core import session_opencode as module
    elif provider in {"gemini", "qwen"}:
        from core import session_google as module
    elif provider in {"kimi", "cursor", "copilot", "cline", "roo"}:
        from core import session_transcripts as module
    else:
        raise ValueError("未知的会话工具")
    return module


class SessionList(list):
    """Retain partial scan warnings without disguising an error as an empty list."""
    def __init__(self, items=()):
        super().__init__(items)
        self.unavailable = []


def _source(provider, overrides):
    return Path((overrides or {}).get(provider) or home(provider)).expanduser().absolute()


def discover(providers, overrides=None):
    result = SessionList()
    for key in providers:
        try:
            root = _source(key, overrides)
            if key == "opencode" and root.name == ":memory:":
                continue
            try:
                info = root.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("会话目录不能是链接或重解析点")
            records = adapter(key).discover(key, root)
            result.extend(records)
        except Exception as exc:
            # One locked client must not hide the other clients' sessions. Never
            # display database errors which might include raw message text.
            if len(providers) == 1:
                raise ValueError(f"{CLIENTS[key].name} 会话读取失败，请核对数据目录和文件格式，关闭占用后重试。") from exc
            result.unavailable.append(CLIENTS[key].name)
    return result


def package_path(provider, record_key):
    digest = hashlib.sha256(record_key.encode("utf-8")).hexdigest()
    return f"{provider}/{digest}.asxdata"


def valid_member(provider, name):
    return provider in LOCAL and re.fullmatch(rf"{provider}/[0-9a-f]{{64}}\.asxdata", name)


def payload(record, overrides, snapshots=None):
    key = record.provider
    options = {"snapshots": snapshots} if key in {"gemini", "qwen"} and snapshots is not None else {}
    data = adapter(key).export_data(record, _source(key, overrides), **options)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_CLIENT_BYTES:
        raise ValueError(f"{CLIENTS[key].name} 单条会话为空或超出 64 MiB 上限，已取消导出。")
    return data


def validate_output(output: Path, overrides):
    archive = archive_root().resolve(strict=False)
    if output == archive or (archive in output.parents and output.suffix.lower() != ".asxsession"):
        raise ValueError("请选择不会覆盖会话归档的迁移包位置。")
    for key in LOCAL:
        root = _source(key, overrides)
        if root.name == ":memory:":
            continue
        roots = [root]
        if overrides and key in overrides:
            roots.append(home(key))
        for candidate in roots:
            if candidate.name == ":memory:":
                continue
            resolved = candidate.resolve(strict=False)
            if output == resolved or resolved in output.parents or (
                key in {"zcode", "opencode"} and output.parent == resolved.parent
                and any(output == Path(str(resolved) + suffix) for suffix in ("-wal", "-shm", "-journal"))
            ):
                raise ValueError(f"迁移包不能保存在 {CLIENTS[key].name} 数据目录内")


def restore_files(provider, session_id, data, project_path, overrides):
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 512:
        raise ValueError("无效会话标识")
    base = archive_root() if provider in ARCHIVE else _source(provider, overrides)
    home_dir = base / provider if provider in ARCHIVE else base
    files = adapter(provider).restore_files(provider, home_dir, session_id, data, project_path or "")
    if not files or len(files) > 5000 or sum(len(value) for value in files.values()) > 2 * MAX_CLIENT_BYTES:
        raise ValueError("会话还原文件为空或超过上限")
    result = {}
    for name, content in files.items():
        if not isinstance(content, bytes):
            raise ValueError("无效会话内容")
        if provider in ARCHIVE:
            if not name.endswith((".json", ".jsonl", ".md")):
                raise ValueError("只允许写入会话归档文件")
            name = f"{provider}/{name}"
        elif provider == "kimi":
            if not re.fullmatch(r"sessions/[0-9a-f]{32}/[A-Za-z0-9_-]+/(?:(?:context|wire)\.jsonl|state\.json)", name):
                raise ValueError("无效 Kimi 会话路径")
        elif provider == "qwen":
            if not re.fullmatch(r"projects/[^/]+/(?:chats/[^/]+|subagents/[0-9A-Fa-f-]{32,36}/agent-[A-Za-z0-9_-]+)\.jsonl", name):
                raise ValueError("无效 Qwen Code 会话路径")
        elif provider == "gemini":
            if not re.fullmatch(r"tmp/[^/]+/(?:\.project_root|chats/(?:[^/]+/)*[^/]+\.jsonl?)", name):
                raise ValueError("无效 Gemini CLI 会话路径")
        else:
            raise ValueError("不支持写入该客户端")
        result[name] = content
    return base, result
