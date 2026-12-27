"""Read OpenCode v1/v2 SQLite sessions. Restore only numbered CLI import files.

The DB can also contain credentials. Never copy it or open it for writing.
The transfer contracts are SessionTransfer.Data in the v2 protocol OpenAPI
and {info, messages: [{info, parts}]} in v1's cli/cmd/import.ts.
"""
from __future__ import annotations

import base64
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from core.session_clients import MAX_CLIENT_BYTES


_LAYOUTS = {
    "v2": ("session_v2", "session_message", "session_part"),
    "v1": ("session", "message", "part"),
}
_ID = re.compile(r"ses[A-Za-z0-9_-]{1,96}")
_MAX_GROUP = 5000


def _regular(path):
    from core.session_migration import _path_is_link_or_reparse

    info = path.lstat()
    if _path_is_link_or_reparse(path, info) or not stat.S_ISREG(info.st_mode):
        raise ValueError("OpenCode 文件不能是链接或重解析点")
    return info


@contextmanager
def _snapshot(home):
    from core.session_migration import _local_directory_is_safe

    db = home / "opencode.db" if home.is_dir() else home
    if not _local_directory_is_safe(db.parent):
        raise ValueError("OpenCode 数据目录不可访问或是链接")
    _regular(db)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _regular(Path(str(db) + suffix))
        except FileNotFoundError:
            pass
    # Do not use immutable=1: a live database may have its newest turns in WAL.
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_CLIENT_BYTES)
        conn.execute("BEGIN")
        tables = {row["name"] for row in conn.execute("PRAGMA main.table_list") if row["type"] == "table"}
        yield conn, db, tables


def _roots(conn, tables):
    """Prefer the migrated v2 copy when an old table remains in the DB."""
    seen = set()
    for version, (sessions, messages, parts) in _LAYOUTS.items():
        if not {sessions, messages} <= tables or (version == "v1" and parts not in tables):
            continue
        rows = {}
        children = defaultdict(list)
        for row in conn.execute(
            f"SELECT id, parent_id, title, directory, time_created, time_updated FROM {sessions} ORDER BY id"
        ):
            sid = row["id"]
            if not isinstance(sid, str) or not _ID.fullmatch(sid) or sid in seen:
                continue
            if sid in rows:
                raise ValueError("OpenCode 数据库中会话 ID 重复")
            rows[sid] = row
            if row["parent_id"]:
                children[row["parent_id"]].append(sid)
        seen.update(rows)
        for sid, row in rows.items():
            if row["parent_id"]:
                continue
            # A fork is independent. Only parent_id denotes a child agent.
            order = [sid]
            for item in order:
                order.extend(children.get(item, ()))
            yield version, [rows[key] for key in order]


def _timestamp(ms):
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    except (OSError, OverflowError, TypeError, ValueError):
        return ""


def _stats(conn, tables, version):
    _, messages, parts = _LAYOUTS[version]
    size = "octet_length(data)" if sqlite3.sqlite_version_info >= (3, 43) else "length(cast(data AS blob))"
    counts = {}
    sizes = defaultdict(int)
    for table in (messages, parts):
        if table not in tables:
            continue
        for sid, count, length in conn.execute(
            f"SELECT session_id, count(*), sum({size}) FROM {table} GROUP BY session_id"
        ):
            sizes[sid] += length or 0
            if table == messages:
                counts[sid] = count
    return counts, sizes


def discover(provider: str, home: Path):
    from core.session_migration import SessionRecord

    records = []
    if not home.exists() or (home.is_dir() and not (home / "opencode.db").exists()):
        return records
    with _snapshot(home) as (conn, db, tables):
        stats = {}
        for version, group in _roots(conn, tables):
            if version not in stats:
                stats[version] = _stats(conn, tables, version)
            counts, sizes = stats[version]
            root = group[0]
            sid = root["id"]
            rel = f"{version}/{sid}.json"
            summary = f"OpenCode {version}"
            if len(group) > 1:
                summary += f" · 含 {len(group) - 1} 个子任务"
            records.append(SessionRecord(
                key=f"{provider}:{rel}", provider=provider, session_id=sid, title=root["title"] or sid,
                summary=summary, source_path=db, relative_path=rel, project_path=root["directory"] or "",
                created_at=_timestamp(root["time_created"]),
                updated_at=_timestamp(max(item["time_updated"] for item in group)),
                message_count=sum(counts.get(item["id"], 0) for item in group),
                size_bytes=sum(sizes[item["id"]] for item in group),
            ))
    return records


def _info(conn, version, sid):
    table = _LAYOUTS[version][0]
    optional = {"time_archived", "slug", "version", "agent", "model", "cost", "tokens_input", "tokens_output",
                "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "fork_session_id", "fork_boundary"}
    columns = ["id", "project_id", "parent_id", "title", "directory", "time_created", "time_updated"]
    columns.extend(row["name"] for row in conn.execute(f"PRAGMA table_info({table})") if row["name"] in optional)
    row = dict(conn.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE id=?", (sid,)).fetchone())
    info = {"id": sid, "projectID": row["project_id"], "title": row["title"] or sid,
            "time": {"created": row["time_created"], "updated": row["time_updated"]}}
    if row.get("time_archived") is not None:
        info["time"]["archived"] = row["time_archived"]
    if row["parent_id"]:
        info["parentID"] = row["parent_id"]
    # No source permissions, share links, workspace state or provider credentials.
    if version == "v1":
        info.update(directory=row["directory"], slug=row.get("slug") or sid, version=row.get("version") or "1")
    else:
        info["location"] = {"directory": row["directory"]}
        info["cost"] = row.get("cost") or 0
        info["tokens"] = {k: row.get("tokens_" + k) or 0 for k in ("input", "output", "reasoning")}
        info["tokens"]["cache"] = {k: row.get("tokens_cache_" + k) or 0 for k in ("read", "write")}
        if row.get("agent"):
            info["agent"] = row["agent"]
        if row.get("model"):
            model = json.loads(row["model"])
            info["model"] = {"id": model["id"], "providerID": model["providerID"],
                             "variant": model.get("variant") or "default"}
        if row.get("fork_session_id") and row.get("fork_boundary"):
            info["fork"] = {"sessionID": row["fork_session_id"], "boundary": json.loads(row["fork_boundary"])}
    return info


def _blob_folder(db: Path) -> Path:
    # OPENCODE_DB relocates only SQLite. OpenCode still writes attachments
    # under its XDG data root. Unrelated or explicitly sandboxed database
    # paths must never fall back to the user's attachment store.
    from core.session_clients import home

    if os.environ.get("OPENCODE_DB") and db.absolute() == home("opencode").absolute():
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share").expanduser()
        return data / "opencode" / "blobs"
    return db.parent / "blobs"


def _media(conn, tables, db, sid, mid, digest, budget):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("OpenCode 媒体标识无效")
    raw = None
    if {"blob_ref_v2", "blob_v2"} <= tables and conn.execute(
        "SELECT 1 FROM blob_ref_v2 r JOIN blob_v2 b ON b.id=r.blob_id "
        "WHERE r.session_id=? AND r.message_id=? AND b.hash=?", (sid, mid, digest),
    ).fetchone():
        from core.session_migration import _local_directory_is_safe

        folder = _blob_folder(db)
        path = folder / digest
        if _local_directory_is_safe(folder.parent) and _local_directory_is_safe(folder):
            try:
                if _regular(path).st_size <= budget:
                    with path.open("rb") as handle:
                        raw = handle.read(budget + 1)
            except FileNotFoundError:
                pass  # Report a missing attachment without exposing the source path.
    elif {"blob", "blob_ref"} <= tables:
        row = conn.execute(
            "SELECT b.data FROM blob_ref r JOIN blob b ON b.hash=r.hash "
            "WHERE r.session_id=? AND r.message_id=? AND b.hash=? AND length(b.data)<=?",
            (sid, mid, digest, budget),
        ).fetchone()
        if row:
            raw = row[0]
    if not isinstance(raw, bytes) or len(raw) > budget or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("OpenCode 附件缺失、损坏或超出上限，请使用官方导出")
    return base64.b64encode(raw).decode("ascii")


def _attachments(message):
    if message["type"] == "user":
        yield from message.get("files", ())
    if message["type"] == "assistant":
        for part in message.get("content", ()):
            if part["type"] == "tool":
                yield from part.get("state", {}).get("content", ())


def _read_session(conn, tables, db, version, sid, remaining):
    _, messages, parts = _LAYOUTS[version]
    legacy = version == "v1"
    content = defaultdict(list)
    if parts in tables:
        fields = "id, message_id, data" if legacy else "type, message_id, data"
        order = "message_id, id" if legacy else "message_id, ordinal"
        for key, mid, raw in conn.execute(
            f"SELECT {fields} FROM {parts} WHERE session_id=? ORDER BY {order}", (sid,),
        ):
            remaining -= len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
            if remaining < 0:
                raise ValueError("OpenCode 会话超出 64 MiB")
            part = json.loads(raw)
            if legacy:
                part.update(id=key, messageID=mid, sessionID=sid)
            else:
                part["type"] = key
            content[mid].append(part)
    output = []
    fields = "id, time_created, data" if legacy else "id, type, data"
    order = "time_created, id" if legacy else "seq"
    for mid, kind, raw in conn.execute(
        f"SELECT {fields} FROM {messages} WHERE session_id=? ORDER BY {order}", (sid,),
    ):
        remaining -= len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
        if remaining < 0:
            raise ValueError("OpenCode 会话超出 64 MiB")
        message = json.loads(raw)
        message["id"] = mid
        chunks = content.pop(mid, [])
        if legacy:
            message["sessionID"] = sid
            output.append({"info": message, "parts": chunks})
            continue
        message["type"] = kind
        if chunks:
            if kind != "assistant":
                raise ValueError("OpenCode 消息分片类型异常")
            message["content"] = chunks + message.get("content", [])
        for item in _attachments(message):
            uri = item.get("uri", "")
            if uri.startswith("media:"):
                encoded = _media(conn, tables, db, sid, mid, uri[6:], remaining // 4 * 3)
                remaining -= len(encoded)
                if kind == "user":
                    del item["uri"]
                    item["data"] = encoded
                else:
                    item["uri"] = f"data:{item['mime']};base64,{encoded}"
        output.append(message)
    if content:
        raise ValueError("OpenCode 缺少消息主记录")
    return {"info": _info(conn, version, sid), "messages": output}


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def export_data(record, home: Path) -> bytes:
    from core.session_migration import SessionSourceChangedError

    with _snapshot(home) as (conn, db, tables):
        if record.provider != "opencode" or db != record.source_path:
            raise SessionSourceChangedError("OpenCode 数据库位置已变化，请刷新")
        for version, group in _roots(conn, tables):
            if record.session_id != group[0]["id"] or record.relative_path != f"{version}/{record.session_id}.json":
                continue
            if len(group) > _MAX_GROUP:
                raise ValueError("OpenCode 子任务过多")
            remaining = MAX_CLIENT_BYTES
            sessions = []
            for row in group:
                session = _read_session(conn, tables, db, version, row["id"], remaining)
                remaining -= len(_encode(session))
                if remaining < 0:
                    raise ValueError("OpenCode 会话超出 64 MiB")
                sessions.append(session)
            _validate(version, sessions, record.session_id)
            packed = _encode({"version": version, "sessions": sessions})
            if len(packed) > MAX_CLIENT_BYTES:
                raise ValueError("OpenCode 会话超出 64 MiB")
            return packed
    raise SessionSourceChangedError("OpenCode 会话已变化，请刷新")


def _validate(version, sessions, root):
    if version not in _LAYOUTS or not isinstance(sessions, list) or not 0 < len(sessions) <= _MAX_GROUP:
        raise ValueError("无效的 OpenCode 归档")
    seen, messages, parts = set(), set(), set()
    for session in sessions:
        if not isinstance(session, dict) or set(session) != {"info", "messages"}:
            raise ValueError("OpenCode 会话格式无效")
        info = session["info"]
        sid = info["id"]
        linked = info.get("parentID") in seen if seen else sid == root and "parentID" not in info
        if not _ID.fullmatch(sid) or sid in seen or not linked:
            raise ValueError("OpenCode 会话 ID 或父子关系无效")
        seen.add(sid)
        if not isinstance(session["messages"], list) or "permission" in info or "permissions" in info:
            raise ValueError("OpenCode 归档含无效消息或权限设置")
        directory = info["directory"] if version == "v1" else info["location"]["directory"]
        if (not isinstance(directory, str) or not isinstance(info["projectID"], str) or not info["projectID"]
                or not isinstance(info["time"], dict) or not {"created", "updated"} <= info["time"].keys()):
            raise ValueError("OpenCode 项目标识无效")
        if version == "v2" and not {"cost", "tokens"} <= info.keys():
            raise ValueError("OpenCode v2 会话元数据不完整")
        for entry in session["messages"]:
            msg = entry["info"] if version == "v1" else entry
            if not msg["id"].startswith("msg_") or msg["id"] in messages or "created" not in msg["time"]:
                raise ValueError("OpenCode 消息 ID 或时间无效")
            messages.add(msg["id"])
            if version == "v1":
                if (msg["sessionID"] != sid or not isinstance(entry["parts"], list)
                        or msg["role"] not in ("user", "assistant")):
                    raise ValueError("OpenCode 消息归属无效")
                for part in entry["parts"]:
                    if (part["sessionID"] != sid or part["messageID"] != msg["id"]
                            or not part["id"].startswith("prt_") or part["id"] in parts):
                        raise ValueError("OpenCode 分片归属无效")
                    parts.add(part["id"])
            elif ((msg["type"] == "assistant" and msg["time"].get("completed") is None)
                  or (msg["type"] in ("shell", "compaction") and msg.get("status") == "running")):
                raise ValueError("OpenCode 仍有未完成消息，请待回复结束后再导出")
            elif ((msg["type"] == "user" and not isinstance(msg.get("text"), str))
                  or (msg["type"] == "assistant" and not isinstance(msg.get("content"), list))):
                raise ValueError("OpenCode 会话缺少消息正文")
            elif any(item.get("uri", "").startswith("media:") for item in _attachments(msg)):
                raise ValueError("OpenCode 归档附件不完整")


def restore_files(provider: str, home: Path, session_id: str, data: bytes, project_path: str = "") -> dict[str, bytes]:
    """Write nothing here. The caller places files in a dedicated archive only."""
    if (provider != "opencode" or not isinstance(session_id, str)
            or not _ID.fullmatch(session_id) or len(data) > MAX_CLIENT_BYTES):
        raise ValueError("OpenCode 归档标识无效")
    try:
        packet = json.loads(data)
        version, sessions = packet["version"], packet["sessions"]
        _validate(version, sessions, session_id)
        files = {}
        for i, session in enumerate(sessions, 1):
            info = session["info"]
            if project_path:
                location = info if version == "v1" else info["location"]
                location["directory"] = project_path
            files[f"{version}/{session_id}/{i:04d}-{info['id']}.json"] = _encode(session)
        return files
    except (AttributeError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("OpenCode 归档结构无效") from exc
