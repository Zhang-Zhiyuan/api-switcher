"""Read ZCode's local history without writing to the agent or task databases.

Storage references in zai-org/ZCode:
apps/zcode-cli/packages/adapters/src/storage/session-store/{paths.ts,repositories/}
packages/services/src/{paths.ts,session/tasksDatabase/schema-v1.ts}
packages/shared/src/conversation-message-projection-policy.ts
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3


_FORMAT = "api-switcher-zcode-history-v1"
_MAX_BYTES = 64 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DB = "cli/db/db.sqlite"
_INDEX = "v2/tasks-index.sqlite"
_CHILD_TYPES = {"selection_side_chat", "workflow_child", "subagent_child", "nested_workflow_child"}
_RUNTIME_SOURCES = {
    "agent_control_message", "agent_listing_delta", "background_task", "bot_topic_context",
    "fork", "goal-continuation", "goal_completion_verification", "goal_state_change", "plugin_reference",
    "queued_system_notification", "resume_goal_state", "resume_referenced_session_context", "rewind",
    "selection_side_chat", "subagent", "subagent_message", "target_continuation", "task_notification",
    "task_status", "todo_reminder",
}


def _timestamp(value) -> str:
    try:
        return datetime.fromtimestamp(int(value) / 1000, timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


@contextmanager
def _reader(home, relative):
    from core.session_migration import _validate_local_source_file

    db = home / relative
    _validate_local_source_file(db, home)
    for suffix in ("-wal", "-shm", "-journal"):
        extra = db.with_name(db.name + suffix)
        if extra.exists() or extra.is_symlink():
            _validate_local_source_file(extra, home)
    # Do not use immutable=1. A running client's latest replies can be in the WAL.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn


def _columns(conn, table):
    return {row["name"] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _database(home):
    """An explicitly selected CLI SQLite file is an alternative to the shared root."""
    if home.is_file():
        if home.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
            raise ValueError("请选择 ZCode 数据目录或会话数据库")
        return home.parent, home
    return home, home / _DB


def _desktop_index(home):
    """The task index supplies user overrides, never the conversation body."""
    if not (home / _INDEX).is_file():
        return {}
    with _reader(home, _INDEX) as conn:
        cols = _columns(conn, "tasks")
        if not {"task_id", "deleted"} <= cols:
            return {}
        fields = [key for key in ("task_id", "title", "workspace_path", "deleted", "model") if key in cols]
        rows = conn.execute("SELECT " + ",".join(fields) + " FROM tasks")
        return {row["task_id"]: dict(row) for row in rows}


def _catalog(conn, index):
    cols = _columns(conn, "session")
    if not {"id", "title", "directory", "time_created", "time_updated"} <= cols:
        raise ValueError("无法识别此版本的 ZCode 会话数据库")
    fields = [key for key in ("id", "title", "directory", "owner_project_path", "time_created",
                              "time_updated", "parent_id", "task_type", "time_deleted") if key in cols]
    rows = {row["id"]: dict(row) for row in conn.execute("SELECT " + ",".join(fields) + " FROM session")}
    removed = {sid for sid, row in rows.items() if row.get("time_deleted") is not None or index.get(sid, {}).get("deleted")}
    if "session_id" in _columns(conn, "session_purge"):
        removed.update(row[0] for row in conn.execute("SELECT session_id FROM session_purge"))
    edges = {}
    if {"parent_session_id", "child_session_id"} <= _columns(conn, "session_task_link"):
        for parent, child in conn.execute("SELECT parent_session_id, child_session_id FROM session_task_link"):
            if parent and child:
                edges[child] = parent
    roots, children = {}, defaultdict(list)
    for sid, row in rows.items():
        if sid in removed or not isinstance(sid, str) or not _ID.fullmatch(sid):
            continue
        task = index.get(sid, {})
        row["title"] = str(task.get("title") or row["title"] or sid)
        row["project"] = str(task.get("workspace_path") or row.get("owner_project_path") or row["directory"] or "")
        row["model"] = str(task.get("model") or "")
        # A user-visible fork has parent_id as well, but owns a separate transcript.
        kind = row.get("task_type")
        parent = edges.get(sid)
        if kind in _CHILD_TYPES or (not kind and row.get("parent_id")):
            parent = row.get("parent_id") or parent
            if not parent:
                continue
        if parent and kind != "fork":
            row["parent"] = parent
            children[parent].append(row)
        else:
            roots[sid] = [row]
    for group in roots.values():
        for member in group:
            group.extend(children.get(member["id"], ()))
    return roots, set(rows) | removed


def _stats(conn):
    # Do not materialize all message parts on every library refresh.
    size = "octet_length(data)" if sqlite3.sqlite_version_info >= (3, 43) else "length(CAST(data AS blob))"
    totals = defaultdict(lambda: [0, 0])
    for table in ("message", "part"):
        if not _columns(conn, table) and table == "part":
            continue
        for sid, count, length in conn.execute(f"SELECT session_id,count(*),sum({size}) FROM {table} GROUP BY session_id"):
            if table == "message":
                totals[sid][0] = count
            totals[sid][1] += length or 0
    return totals


def _legacy(path, home):
    from core.session_migration import _open_validated_local_source, _validate_local_source_file

    info = _validate_local_source_file(path, home)
    if info.st_size > _MAX_BYTES:
        raise ValueError("ZCode 会话超过 64 MiB")
    with _open_validated_local_source(path, home, info) as src:
        data = src.read(_MAX_BYTES + 1)
    current = _validate_local_source_file(path, home)
    if (len(data) != info.st_size or current.st_size != info.st_size
            or current.st_mtime_ns != info.st_mtime_ns or current.st_ino != info.st_ino):
        raise ValueError("ZCode 快照已变化，请刷新列表")
    doc = json.loads(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("meta"), dict) or not isinstance(doc.get("messages"), list):
        raise ValueError("无效的 ZCode 快照")
    meta = doc["meta"]
    if meta.get("taskId") != path.stem or meta.get("deleted") or path.with_suffix(".deleted.json").exists():
        raise ValueError("快照已删除或标识不匹配")
    messages = []
    for item in doc["messages"]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant") or _hidden_context(item):
            continue
        body = item.get("content") if isinstance(item.get("content"), str) else ""
        if item["role"] == "assistant" and isinstance(item.get("parts"), list):
            # Checkpoints can have a longer streamed reply than the flat field.
            # Restrict this fallback to visible content, never thoughts or tools.
            streamed = "".join(
                part["content"] for part in item["parts"] if isinstance(part, dict)
                and part.get("type") == "content" and isinstance(part.get("content"), str)
                and not _hidden_context(part)
            )
            if streamed.startswith(body):
                body = streamed
        if body.strip():
            messages.append({"role": item["role"], "text": body,
                             "time": _timestamp(item.get("timestamp", item.get("createdAt")))})
    return meta, messages, info.st_size


def discover(provider: str, home: Path) -> list:
    from core.session_migration import SessionRecord, _local_directory_is_safe

    if provider != "zcode":
        raise ValueError("工具类型不匹配")
    home = home.absolute()
    root_dir, db = _database(home)
    if not _local_directory_is_safe(root_dir):
        return []
    records = []
    index = _desktop_index(home) if home != db else {}
    known = set()
    if db.is_file():
        with _reader(root_dir, db) as conn:
            groups, known = _catalog(conn, index)
            stats = _stats(conn)
        for sid, group in groups.items():
            root = group[0]
            count = sum(stats[item["id"]][0] for item in group)
            if not count:
                continue
            relative = f"cli/db/{sid}.json"
            records.append(SessionRecord(
                f"zcode:{relative}", provider, sid, root["title"],
                f"含 {len(group) - 1} 个子任务" if len(group) > 1 else "",
                db, relative, project_path=root["project"], model=root["model"],
                created_at=_timestamp(root["time_created"]),
                updated_at=max(_timestamp(item["time_updated"]) for item in group),
                message_count=count, size_bytes=sum(stats[item["id"]][1] for item in group),
            ))

    # Older desktop builds used a JSON file per task. Never list a stale
    # snapshot of a task already migrated to SQLite or marked for deletion.
    if home == db:
        return records
    legacy = home / "v2/sessions"
    if _local_directory_is_safe(home / "v2") and _local_directory_is_safe(legacy):
        for folder in legacy.iterdir():
            if not re.fullmatch(r"[0-9a-f]{12}", folder.name) or not _local_directory_is_safe(folder):
                continue
            for path in folder.glob("*.json"):
                sid = path.stem
                if sid in known or not _ID.fullmatch(sid) or index.get(sid, {}).get("deleted"):
                    continue
                try:
                    meta, messages, size = _legacy(path, home)
                except (ValueError, OSError, RecursionError):
                    continue
                if not messages:
                    continue
                relative = path.relative_to(home).as_posix()
                records.append(SessionRecord(
                    f"zcode:{relative}", provider, sid, str(meta.get("title") or sid), "", path, relative,
                    project_path=str(meta.get("workspacePath") or ""), model=str(meta.get("model") or ""),
                    created_at=_timestamp(meta.get("createdAt")), updated_at=_timestamp(meta.get("updatedAt")),
                    message_count=len(messages), size_bytes=size,
                ))
    return records


def _hidden_context(value):
    """Skip copied parent history, compact summaries and runtime instructions."""
    meta = value["metadata"] if isinstance(value.get("metadata"), dict) else {}
    sem = value["semantics"] if isinstance(value.get("semantics"), dict) else {}
    source = value.get("source") or meta.get("source") or sem.get("source")
    if (value.get("synthetic") is True or value.get("visibility") == "model-only"
            or meta.get("visibility") == "model-only"
            or sem.get("kind") in ("compact_summary", "timeline_event", "fork_notice")
            or sem.get("uiVisibility") == "hidden" or sem.get("transcriptVisibility") == "hidden"):
        return True
    # Modern explicit semantics take precedence over legacy source hints.
    if (sem.get("origin") == "real_user"
            or (value.get("role") == "assistant" and sem.get("kind") == "assistant_response"
                and sem.get("uiVisibility") == sem.get("transcriptVisibility") == "visible")):
        return False
    return (str(source) in _RUNTIME_SOURCES or sem.get("origin") == "agent_runtime"
            or sem.get("providerVisibility") == "visible")


def _messages(conn, sid, remaining):
    parts = defaultdict(list)
    unordered = set()
    hidden = set()
    for table in ("part", "message"):
        cols = _columns(conn, table)
        if not cols and table == "part":
            continue
        sequence = "sequence IS NULL, sequence," if "sequence" in cols else ""
        key = "message_id" if table == "part" else "id"
        tie = "id" if table == "part" else "rowid"
        query = f"SELECT {key},data,time_created FROM {table} WHERE session_id=? ORDER BY {sequence} time_created,{tie}"
        for mid, data, created in conn.execute(query, (sid,)):
            if not isinstance(data, (bytes, str)):
                raise ValueError("无效的 ZCode 消息")
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError("无效的 ZCode 消息")
            if table == "part":
                if value.get("type") == "compaction":
                    hidden.add(mid)
                # ZCode persists some streamed blocks after tool calls, so their
                # write order is not always the assistant's original order.
                order = value.get("blockIndex")
                if value.get("type") in ("text", "tool", "reasoning") and (type(order) is not int or order < 0):
                    unordered.add(mid)
                if value.get("type") == "text" and (value.get("ignored") or _hidden_context(value)):
                    hidden.add(mid)
                elif value.get("type") == "text" and isinstance(value.get("text"), str):
                    remaining[0] -= len(value["text"].encode("utf-8"))
                    if remaining[0] < 0:
                        raise ValueError("ZCode 会话超过 64 MiB")
                    parts[mid].append((order, value["text"]))
            elif value.get("role") in ("user", "assistant") and "summary" not in value and not _hidden_context(value):
                blocks = parts.pop(mid, [])
                if value["role"] == "assistant" and mid not in unordered:
                    blocks.sort(key=lambda block: block[0])
                # textFromZCodeMessageParts concatenates chunks verbatim. Extra
                # line breaks corrupt code, links and even a single split word.
                body = "".join(text for _, text in blocks)
                if not body and mid not in hidden:
                    body = value.get("content")
                    if isinstance(body, str):
                        remaining[0] -= len(body.encode("utf-8"))
                        if remaining[0] < 0:
                            raise ValueError("ZCode 会话超过 64 MiB")
                if isinstance(body, str) and body.strip():
                    yield {"role": value["role"], "text": body, "time": _timestamp(created)}


def export_data(record, home: Path) -> bytes:
    home = home.absolute()
    sid = record.session_id
    if record.provider != "zcode" or not _ID.fullmatch(sid):
        raise ValueError("无效的 ZCode 会话")
    root_dir, db = _database(home)
    index = _desktop_index(home) if home != db else {}
    if record.relative_path == f"cli/db/{sid}.json" and record.source_path == db:
        with _reader(root_dir, db) as conn:
            group = _catalog(conn, index)[0].get(sid)
            if not group:
                raise ValueError("ZCode 会话已变化，请刷新列表")
            remaining = [_MAX_BYTES]
            project = group[0]["project"]
            threads = [{"id": item["id"], "parent": item.get("parent", ""), "title": item["title"],
                        "messages": list(_messages(conn, item["id"], remaining))} for item in group]
    else:
        if (home == db or not re.fullmatch(r"v2/sessions/[0-9a-f]{12}/" + sid + r"\.json", record.relative_path)
                or record.source_path != home / record.relative_path or index.get(sid, {}).get("deleted")):
            raise ValueError("无效的 ZCode 快照位置")
        if db.is_file():
            with _reader(root_dir, db) as conn:
                if sid in _catalog(conn, index)[1]:
                    raise ValueError("ZCode 会话已迁移或删除，请刷新列表")
        meta, messages, _ = _legacy(record.source_path, home)
        project = str(meta.get("workspacePath") or "")
        threads = [{"id": sid, "parent": "", "title": str(meta.get("title") or sid), "messages": messages}]
    if not any(t["messages"] for t in threads):
        raise ValueError("ZCode 会话中没有可读取的对话正文")
    return _encode({"format": _FORMAT, "session_id": sid, "project_path": project, "threads": threads})


def _encode(doc):
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > _MAX_BYTES:
        raise ValueError("ZCode 会话超过 64 MiB")
    return data


def _block(text):
    # Indent every line, including lines containing HTML, links or fences.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) + 4 * (1 + text.count("\n")) > _MAX_BYTES:
        raise ValueError("ZCode 会话超过 64 MiB")
    return "    " + text.replace("\n", "\n    ")


def restore_files(provider: str, home: Path, session_id: str, data: bytes, project_path: str = "") -> dict[str, bytes]:
    """Create only passive documents in the caller's independent archive folder."""
    if provider != "zcode" or not isinstance(session_id, str) or not _ID.fullmatch(session_id) or len(data) > _MAX_BYTES:
        raise ValueError("无效的 ZCode 归档")
    doc = json.loads(data)
    if (not isinstance(doc, dict) or doc.get("format") != _FORMAT or doc.get("session_id") != session_id
            or not isinstance(doc.get("project_path"), str) or not isinstance(doc.get("threads"), list)):
        raise ValueError("ZCode 归档格式或标识不匹配")
    doc["project_path"] = project_path or doc["project_path"]
    lines = ["# ZCode 对话归档", "在新会话中引用此文件可提供历史上下文。仅含对话正文，请先核对内容。"]
    if doc["project_path"]:
        lines += ["项目目录", _block(doc["project_path"])]
    seen = set()
    count = 0
    for thread in doc["threads"]:
        if (not isinstance(thread, dict) or not isinstance(thread.get("id"), str)
                or not _ID.fullmatch(thread["id"]) or thread["id"] in seen
                or not isinstance(thread.get("messages"), list) or not isinstance(thread.get("title"), str)
                or not isinstance(thread.get("parent"), str)
                or (not seen and (thread["id"] != session_id or thread["parent"]))
                or (seen and thread["parent"] not in seen)):
            raise ValueError("无效的 ZCode 会话关系")
        lines += ["## 子任务" if seen else "## 主对话", _block(thread["title"])]
        seen.add(thread["id"])
        for m in thread["messages"]:
            if (not isinstance(m, dict) or m.get("role") not in ("user", "assistant")
                    or not isinstance(m.get("time"), str)
                    or not isinstance(m.get("text"), str) or not m["text"].strip()):
                raise ValueError("无效的 ZCode 对话正文")
            lines += ["### 用户" if m["role"] == "user" else "### 助手", _block(m["text"])]
            count += 1
    if not count:
        raise ValueError("ZCode 归档无对话正文")
    name = f"zcode-{session_id}"
    markdown = "\n\n".join(lines).encode("utf-8")
    if len(markdown) > _MAX_BYTES:
        raise ValueError("ZCode 会话超过 64 MiB")
    return {name + ".json": _encode(doc), name + ".md": markdown}
