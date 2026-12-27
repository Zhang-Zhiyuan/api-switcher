"""Local Kimi CLI sessions and text-only archives for editor/CLI transcripts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from core.atomic_io import temp_path_for
from core.session_clients import CLIENTS, MAX_CLIENT_BYTES
from core.session_migration import (
    SessionRecord, SessionSourceChangedError, _export_source_stamp, _local_directory_is_safe,
    _open_validated_local_source, _validate_local_source_file,
)

_ID = re.compile(r"[A-Za-z0-9_-]{1,180}")
_HASH = re.compile(r"[0-9a-f]{32}")
_PREVIEW = 256 * 1024
_INDEX_LOCK = threading.Lock()
_SUMMARY_LIMIT = 2048
_SUMMARY_LOCK = threading.Lock()
_SUMMARIES: OrderedDict[tuple, tuple[tuple, SessionRecord]] = OrderedDict()


def _cwd_hash(cwd):
    # Kimi's on-disk project directory convention.
    return hashlib.md5(cwd.encode(), usedforsecurity=False).hexdigest()


def _read(home, path, *, preview=False, limit=MAX_CLIENT_BYTES, info=None):
    if info is None:
        info = _validate_local_source_file(path, home)
    if info.st_size > limit or info.st_nlink > 1:
        raise ValueError("会话文件过大或有多个硬链接")
    partial = preview and info.st_size > _PREVIEW
    with _open_validated_local_source(path, home, info) as handle:
        # Avoid allocating the entire 64 MiB limit for every small JSON file.
        expected = _PREVIEW if partial else info.st_size
        data = handle.read(expected if partial else expected + 1)
    if len(data) != expected or _export_source_stamp(info) != _export_source_stamp(path.lstat()):
        raise SessionSourceChangedError("会话正在写入，请稍后重试。")
    if partial:
        data = data.rpartition(b"\n")[0]
    return data.decode("utf-8-sig"), info


def _projects(home):
    try:
        meta = json.loads(_read(home, home / "kimi.json", limit=2**20)[0])
    except (OSError, ValueError, RecursionError):
        return {}
    rows = meta.get("work_dirs") if isinstance(meta, dict) else None
    if not isinstance(rows, list):
        return {}
    return {_cwd_hash(row["path"]): row["path"] for row in rows
            if isinstance(row, dict) and row.get("kaos", "local") == "local"
            and isinstance(row.get("path"), str) and row["path"]}


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Kimi 项目索引中有重复字段，已停止导入。")
    return obj


def register_kimi_project(home, project, *, preview=False):
    """Register only an explicit destination, never a path supplied by the archive."""
    from core import session_migration as sm

    if not project or not Path(project).is_absolute():
        raise ValueError("请指定 Kimi 的本机目标项目。")
    with _INDEX_LOCK:
        index = home / "kimi.json"
        exists = sm._validate_local_import_destination(home, index)
        doc = {}
        if exists:
            raw, original = _read(home, index, limit=2**20)
            try:
                doc = json.loads(raw, object_pairs_hook=_unique_keys)
            except (ValueError, RecursionError):
                raise ValueError("无法安全读取 Kimi 项目索引，已停止导入。") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("work_dirs", []), list):
            raise ValueError("Kimi 项目索引格式不兼容。")
        rows = doc.setdefault("work_dirs", [])
        for item in rows:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise ValueError("Kimi 项目索引格式不兼容。")
            if item["path"] == project and item.get("kaos", "local") == "local":
                return
        rows.append({"path": project, "kaos": "local"})
        data = json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False).encode()
        if len(data) > 2**20:
            raise ValueError("Kimi 项目索引过大。")
        if preview:
            return
        sm._prepare_local_import_parent(home, index)
        tmp = temp_path_for(index)
        try:
            with open(tmp, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if (exists != sm._validate_local_import_destination(home, index)
                    or (exists and _export_source_stamp(original) != _export_source_stamp(index.lstat()))
                    or not sm._commit_local_temp_file(tmp, index, overwrite=exists)):
                raise ValueError("Kimi 项目索引已变化，请关闭占用后重试。")
        finally:
            tmp.unlink(missing_ok=True)


def _custom_title(home, context):
    if context.name != "context.jsonl":
        return ""
    for filename, key in (("state.json", "custom_title"), ("metadata.json", "title")):
        try:
            raw, _ = _read(home, context.with_name(filename), limit=2**20)
            meta = json.loads(raw)
            value = meta.get(key) if isinstance(meta, dict) else None
            if isinstance(value, str) and value.strip() and value != "Untitled":
                return " ".join(value.split())[:512]
        except (OSError, ValueError, RecursionError):
            pass
    return ""


def _dirs(root):
    if _local_directory_is_safe(root):
        for item in root.iterdir():
            if _local_directory_is_safe(item):
                yield item


def _sources(provider, home):
    if provider == "kimi":
        projects = _projects(home)
        for folder in _dirs(home / "sessions"):
            if _HASH.fullmatch(folder.name):
                for item in _dirs(folder):
                    yield item / "context.jsonl", item.name, projects.get(folder.name, "")
                for legacy in folder.glob("*.jsonl"):
                    if _ID.fullmatch(legacy.stem) and not (folder / legacy.stem / "context.jsonl").exists():
                        yield legacy, legacy.stem, projects.get(folder.name, "")
    elif provider == "copilot":
        for item in _dirs(home / "session-state"):
            yield item / "events.jsonl", item.name, ""
    elif provider == "cursor":
        for project in _dirs(home / "projects"):
            folder = project / "agent-transcripts"
            if _local_directory_is_safe(folder):
                for item in folder.iterdir():
                    if item.suffix == ".jsonl":
                        yield item, item.stem, ""
                    elif _local_directory_is_safe(item):
                        yield item / f"{item.name}.jsonl", item.name, ""
    elif provider in ("cline", "roo"):
        for item in _dirs(home / "tasks"):
            main = item / "api_conversation_history.json"
            yield main if main.is_file() else item / "ui_messages.json", item.name, ""


def _content(value, *, include_completion=False):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        lines = []
        for part in value:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
                lines.append(part["text"])
            elif (include_completion and part.get("type") == "tool_use"
                  and part.get("name") == "attempt_completion" and isinstance(part.get("input"), dict)):
                # Recover the user-facing final answer only. Never copy commands
                # or arbitrary tool parameters from the API conversation log.
                result = part["input"].get("result")
                if isinstance(result, str) and result.strip() and (not lines or lines[-1].strip() != result.strip()):
                    lines.append(result)
        return "\n".join(lines)
    return ""


def _parse(provider, session_id, text, is_array):
    rows = json.loads(text) if is_array else (json.loads(line) for line in text.split("\n") if line.strip())
    if is_array and not isinstance(rows, list):
        raise ValueError("无效任务文件")
    project = ""
    messages = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("无效会话事件")
        role = row.get("role")
        body = row.get("content")
        if provider == "copilot":
            kind = row.get("type")
            payload = row.get("data")
            if not isinstance(payload, dict):
                continue
            if kind == "session.start":
                if payload.get("sessionId", session_id) != session_id:
                    raise ValueError("Copilot 会话标识不一致")
                context = payload.get("context")
                if isinstance(context, dict) and isinstance(context.get("cwd"), str):
                    project = context["cwd"]
            role = {"user.message": "user", "assistant.message": "assistant"}.get(kind)
            body = payload.get("content")
        elif provider == "cursor" and isinstance(row.get("message"), dict):
            body = row["message"].get("content")
        elif provider in {"cline", "roo"} and not role:
            role = {"task": "user", "user_feedback": "user", "text": "assistant",
                    "completion_result": "assistant"}.get(row.get("say"))
            body = row.get("text")
        elif provider == "kimi" and not isinstance(role, str):
            raise ValueError("无效 Kimi 会话")
        value = _content(body, include_completion=provider in {"cline", "roo"} and role == "assistant")
        if role in ("user", "assistant") and value.strip():
            messages.append({"role": role, "text": value})
    if not messages:
        raise ValueError("未找到可迁移的对话正文")
    return messages, project


def discover(provider: str, home: Path):
    records = []
    scope = (provider, str(Path.home()), str(home.absolute()))
    for path, sid, project in _sources(provider, home):
        if not _ID.fullmatch(sid):
            continue
        try:
            array = path.suffix == ".json"
            info = _validate_local_source_file(path, home)
            if info.st_nlink > 1 or info.st_size > MAX_CLIENT_BYTES:
                continue
            # Kimi also depends on state.json and the work-directory registry.
            # Never cache partial JSONL previews, errors or full message bodies.
            cacheable = provider != "kimi" and (array or info.st_size <= _PREVIEW)
            if cacheable:
                key = (*scope, str(path))
                stamp = _export_source_stamp(info)
                with _SUMMARY_LOCK:
                    cached = _SUMMARIES.get(key)
                    if cached is not None and cached[0] == stamp:
                        _SUMMARIES.move_to_end(key)
                        records.append(cached[1])
                        continue
            raw, info = _read(home, path, preview=not array, info=info)
            try:
                messages, cwd = _parse(provider, sid, raw, array)
            except ValueError:
                if array or info.st_size <= _PREVIEW:
                    raise
                raw, info = _read(home, path)
                messages, cwd = _parse(provider, sid, raw, array)
            relative = path.relative_to(home).as_posix()
            title = next((m["text"] for m in messages if m["role"] == "user"), messages[0]["text"])
            if provider == "kimi":
                title = _custom_title(home, path) or title
            record = SessionRecord(
                f"{provider}:{relative}", provider, sid, " ".join(title[:160].split())[:90],
                f"{CLIENTS[provider].name} · {CLIENTS[provider].mode}", path, relative,
                project_path=project or cwd, updated_at=datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                size_bytes=info.st_size, message_count=len(messages) if array or info.st_size <= _PREVIEW else 0,
            )
            records.append(record)
            if cacheable and len(record.project_path) <= 4096:
                with _SUMMARY_LOCK:
                    _SUMMARIES[key] = stamp, record
                    _SUMMARIES.move_to_end(key)
                    while len(_SUMMARIES) > _SUMMARY_LIMIT:
                        _SUMMARIES.popitem(last=False)
        except (ValueError, OSError, RecursionError, OverflowError):
            continue
    return records


def _encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def export_data(record, home: Path) -> bytes:
    provider, path = record.provider, record.source_path
    raw, info = _read(home, path)
    messages, cwd = _parse(provider, record.session_id, raw, path.suffix == ".json")
    doc = {"format": f"asx-{provider}-1", "id": record.session_id, "project": cwd or record.project_path}
    if provider == "kimi":
        native = path.parent.name == record.session_id and path.name == "context.jsonl"
        doc.update(context=raw, directory=path.parent.parent.name if native else path.parent.name)
        if native and (title := _custom_title(home, path)):
            doc["title"] = title
        wire = path.with_name("wire.jsonl")
        if native and wire.exists():
            doc["wire"] = _read(home, wire, limit=MAX_CLIENT_BYTES - info.st_size)[0]
            _validate_wire(doc["wire"])
        if _export_source_stamp(info) != _export_source_stamp(path.lstat()):
            raise SessionSourceChangedError("Kimi 会话正在更新，请稍后再试。")
    else:
        doc["messages"] = messages
    return _encode(doc)


def _validate_wire(text):
    if not isinstance(text, str) or any(not isinstance(json.loads(line), dict)
                                        for line in text.split("\n") if line.strip()):
        raise ValueError("Kimi 交互日志格式无效")


def restore_files(provider: str, home: Path, session_id: str, data: bytes, project_path: str = ""):
    doc = json.loads(data)
    if (not _ID.fullmatch(session_id) or not isinstance(doc, dict) or doc.get("id") != session_id
            or doc.get("format") != f"asx-{provider}-1" or not isinstance(doc.get("project"), str)):
        raise ValueError("会话内容与标识不符")
    if provider == "kimi":
        key = doc.get("directory")
        if (not isinstance(key, str) or not _HASH.fullmatch(key) or not isinstance(doc.get("context"), str)
                or (doc["project"] and _cwd_hash(doc["project"]) != key)):
            raise ValueError("Kimi 会话与项目不符")
        _parse(provider, session_id, doc["context"], False)
        folder = f"sessions/{_cwd_hash(project_path) if project_path else key}/{session_id}"
        result = {f"{folder}/context.jsonl": doc["context"].encode()}
        if "title" in doc:
            title = doc["title"]
            if (not isinstance(title, str) or not 1 <= len(title) <= 512
                    or not title.strip() or any(ord(char) < 32 for char in title)):
                raise ValueError("Kimi 标题无效")
            # Do not carry over tool approvals, permissions, tasks or additional directories.
            result[f"{folder}/state.json"] = _encode({"version": 1, "custom_title": title})
        if "wire" in doc:
            _validate_wire(doc["wire"])
            result[f"{folder}/wire.jsonl"] = doc["wire"].encode()
        return result

    rows = doc.get("messages")
    if not isinstance(rows, list) or not rows:
        raise ValueError("缺少对话正文")
    clean = []
    lines = [f"# {CLIENTS[provider].name} · {session_id}"]
    for row in rows:
        if (not isinstance(row, dict) or row.get("role") not in ("user", "assistant")
                or not isinstance(row.get("text"), str) or not row["text"].strip()):
            raise ValueError("对话正文不完整")
        clean.append({"role": row["role"], "text": row["text"]})
        lines.extend(("", "## 用户" if row["role"] == "user" else "## 助手", ""))
        text = row["text"].replace("\r\n", "\n").replace("\r", "\n")
        if len(text) + 4 * text.count("\n") > MAX_CLIENT_BYTES:
            raise ValueError("归档正文过大")
        lines.append("    " + text.replace("\n", "\n    "))
    result = {"id": session_id, "project": project_path or doc["project"], "messages": clean}
    return {f"{provider}-{session_id}.json": _encode(result),
            f"{provider}-{session_id}.md": ("\n".join(lines) + "\n").encode()}
