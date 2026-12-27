"""Native Gemini CLI and Qwen Code transcripts, without CLI settings or credentials.

Gemini's projectRegistry.ts can recover a short ID from a .project_root marker.
Qwen's Storage.getProjectDir instead uses sanitizeCwd, *not* the project hash.
The adapters never run either CLI or write a user's project registry.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath

from core.session_clients import MAX_CLIENT_BYTES as _MAX_BYTES

_PREVIEW_BYTES = 1024 * 1024
_GEMINI_NAME = re.compile(r"session-[A-Za-z0-9._-]{1,204}\.jsonl?")
_QWEN_NAME = re.compile(r"[0-9a-fA-F-]{32,36}\.jsonl")
_QWEN_AGENT = re.compile(r"agent-[A-Za-z0-9_-]{1,194}\.jsonl")
_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,199}")
_SLUG = re.compile(r"[A-Za-z0-9_-]{1,240}")
_ROOTS = {"gemini": "tmp", "qwen": "projects"}


def _valid_id(value):
    from core.session_migration import _safe_portable_path_component

    if not isinstance(value, str) or not _ID.fullmatch(value) or not _safe_portable_path_component(value):
        raise ValueError("会话标识无效")
    return value


def _project(value):
    if value is None or value == "":
        return ""
    if (not isinstance(value, str) or len(value) > 4096 or value != value.strip()
            or any(ord(c) < 32 for c in value)):
        raise ValueError("项目路径无效")
    # Treat paths as metadata. Never stat or resolve a directory named by a package.
    if value.startswith("/") and not value.startswith("//"):
        path = PurePosixPath(value)
    elif re.match(r"^[A-Za-z]:[\\/]", value):
        path = PureWindowsPath(value)
    else:
        raise ValueError("需要指定绝对项目路径")
    if ".." in path.parts:
        raise ValueError("项目路径不能包含上级目录")
    return str(path)


def _normalized(value):
    return value.lower() if value[1:2] == ":" else value


def _gemini_project(directories, digest):
    """Recover an unmarked project only when a directory matches its recorded hash."""
    for value in directories:
        if not isinstance(value, str) or not value:
            continue
        try:
            path = _project(value)
        except ValueError:
            continue
        if any(hashlib.sha256(candidate.encode()).hexdigest() == digest.lower()
               for candidate in (value, path, _normalized(path))):
            return path
    return ""


def _same_project(value, source):
    if not source or not isinstance(value, str):
        return False
    try:
        return _normalized(_project(value)) == _normalized(source)
    except ValueError:
        return False


def _qwen_key(value):
    # JS replaces one UTF-16 code unit at a time, including surrogate pairs.
    return "".join(c if c.isascii() and c.isalnum() else "--" if ord(c) > 65535 else "-"
                   for c in _normalized(value))


def _filename_id(value):
    # Gemini sanitizeFilenamePart and Qwen sanitizeFilenameComponent share
    # this rule. Keep the unsanitized ID inside the transcript for lineage.
    return _valid_id("".join(c if c.isascii() and (c.isalnum() or c in "-_")
                             else "__" if ord(c) > 65535 else "_" for c in value))


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _node_transcript(text):
    # Node readline also splits on Unicode LS and PS. Escape these JSON string
    # characters on restore so the CLI doesn't silently drop a partial record.
    return text.replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")


def _read(home, path, *, limit=None, preview=False, snapshots=None, info=None):
    from core import session_migration as sm

    if limit is None:
        limit = _MAX_BYTES
    info = info or sm._validate_local_source_file(path, home)
    if info.st_size > limit and not preview:
        raise ValueError("会话或索引超出读取上限，未截断写入。单个会话上限为 64 MiB。")
    with sm._open_validated_local_source(path, home, info) as source:
        raw = source.read(min(limit, info.st_size) + 1)
    if snapshots is not None:
        snapshots.append((path, sm._export_source_stamp(info)))
    if len(raw) > limit:
        if not preview:
            raise sm.SessionSourceChangedError("读取期间会话内容已改变，请刷新后重试")
        raw = raw.rpartition(b"\n")[0]
    return raw.decode("utf-8-sig")


def _directories(home, relative):
    from core.session_migration import _local_directory_is_safe

    parent = home
    if not _local_directory_is_safe(home):
        return
    for part in relative.parts:
        parent /= part
        if not _local_directory_is_safe(parent):
            return
    try:
        yield from parent.iterdir()
    except OSError:
        return


def _gemini_projects(home):
    """Resolve only local slug owners, ignoring other data in projects.json."""
    projects = {}
    try:
        registry = json.loads(_read(home, home / "projects.json", limit=4 * _PREVIEW_BYTES))
        mapping = registry.get("projects") if isinstance(registry, dict) else None
        if isinstance(mapping, dict):
            for project, slug in mapping.items():
                if isinstance(slug, str) and _SLUG.fullmatch(slug):
                    try:
                        projects[slug] = _project(project)
                    except ValueError:
                        continue
    except (OSError, ValueError, RecursionError):
        pass
    for base in ("history", "tmp"):
        for folder in _directories(home, Path(base)):
            if not _SLUG.fullmatch(folder.name):
                continue
            try:
                marker = _read(home, folder / ".project_root", limit=16384)
                project = _project(marker.strip())
            except (OSError, ValueError):
                continue
            if folder.name in projects and _normalized(projects[folder.name]) != _normalized(project):
                projects[folder.name] = ""
            else:
                projects[folder.name] = project
    return projects


def _gemini_slug(home, project, project_hash):
    from core.session_migration import _safe_portable_path_component

    owners = _gemini_projects(home)
    if project:
        for slug, owner in owners.items():
            if _normalized(owner) == _normalized(project) and _safe_portable_path_component(slug):
                return slug
    if not re.fullmatch("[0-9a-fA-F]{64}", project_hash):
        raise ValueError("Gemini 无法确定原项目，请选择“导入并改路径”")
    # Older clients use the full hash. Current ones adopt the hash folder
    # via the ownership marker even if its path was not in projects.json.
    if project_hash in owners and _normalized(owners[project_hash]) != _normalized(project):
        raise ValueError("Gemini 项目目录已有其他归属")
    return project_hash


def _json_lines(raw):
    # Split only on LF. Unicode line separators are legal inside chat text.
    for line in raw.split("\n"):
        if line.strip():
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError("会话记录格式错误")
            yield entry


def _gemini_item(kind, content, model, has_tools=False):
    """Match the Gemini session selector's resumable-content filter."""
    from core import session_migration as sm

    if kind == "user":
        text = sm._clean_text(sm._extract_text(content))
        if text.startswith(("/", "?", "<session_context>", "<hook_context>")):
            text = ""
        return kind, text, model, bool(text)
    return kind, "", model, kind == "gemini" and (has_tools or bool(sm._extract_text(content).strip()))


def _gemini_edit(index, row, *, raw=False):
    """Follow Gemini's visible message order without storing complete tool outputs."""
    if "$rewindTo" in row:
        # Rewind discards the named message and everything after it.
        while index:
            if index.popitem()[0] == row["$rewindTo"]:
                break
    if "$patch" not in row:
        return
    patch = row["$patch"]
    if not isinstance(patch, dict) or any(
        not isinstance(patch.get(k, []), list) for k in ("updates", "removeIds", "orderIds")
    ):
        raise ValueError("Gemini 消息修订记录无效")
    for update in (patch, *patch.get("updates", [])):
        if not isinstance(update, dict):
            raise ValueError("Gemini 消息修订内容无效")
        key = update.get("id")
        if not isinstance(key, str) or key not in index:
            continue
        if raw:
            index[key].update({k: v for k, v in update.items() if k not in ("updates", "removeIds", "orderIds")})
        elif "content" in update:
            kind, _, model, visible = index[key]
            index[key] = _gemini_item(kind, update["content"], model, visible)
    for key in patch.get("removeIds", []):
        if isinstance(key, str):
            index.pop(key, None)
    for key in patch.get("orderIds", []):
        if isinstance(key, str) and key in index:
            index[key] = index.pop(key)


def _parse(provider, raw, filename, *, source="", target="", child_of="", preview=False, budget=None):
    """Validate every record. Preserve patches and rewind operations in their original order."""
    from core import session_migration as sm

    gemini = provider == "gemini"
    legacy = gemini and filename.endswith(".json")
    rows = iter((json.loads(raw),)) if legacy else _json_lines(raw)
    sid = project_hash = cwd = title = summary = model = created = updated = agent = ""
    count = 0
    index = {}
    seen = set()
    output = []
    remaining = budget if budget is not None else 2 * _MAX_BYTES
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("会话记录格式错误")
        if gemini:
            if not (
                ("sessionId" in row and "projectHash" in row) or "id" in row or "$set" in row
                or isinstance(row.get("$patch"), dict) or isinstance(row.get("$rewindTo"), str)
            ):
                raise ValueError("Gemini 会话记录无效")
            metadata = row.get("$set", row)
            if not isinstance(metadata, dict):
                raise ValueError("Gemini 元数据无效")
            if not sid:
                sid = _valid_id(metadata.get("sessionId"))
                project_hash = metadata.get("projectHash")
                if not isinstance(project_hash, str) or not _SLUG.fullmatch(project_hash):
                    raise ValueError("Gemini 项目标识无效")
            if metadata.get("sessionId", sid) != sid or metadata.get("projectHash", project_hash) != project_hash:
                raise ValueError("Gemini 文件包含不同会话或项目")
            lineage = metadata.get("subagentMetadata") or {}
            if not isinstance(lineage, dict) or lineage.get("parentSessionId", child_of) != child_of:
                raise ValueError("Gemini 子任务与主会话不匹配")
            if metadata.get("kind", "subagent" if child_of else "main") != ("subagent" if child_of else "main"):
                raise ValueError("Gemini 会话类型与路径不匹配")
            title = metadata.get("summary") or title
            created = created or metadata.get("startTime", "")
            updated = metadata.get("lastUpdated") or updated
            messages = metadata.get("messages", [row] if "id" in row else [])
            if not isinstance(messages, list):
                raise ValueError("Gemini 消息列表无效")
            if "messages" in metadata:
                index.clear()
            if "$rewindTo" in row or "$patch" in row:
                _gemini_edit(index, row)
            directories = metadata.get("directories")
            if not cwd and isinstance(directories, list):
                cwd = _gemini_project(directories, project_hash)
            if target:
                if "projectHash" in metadata:
                    metadata["projectHash"] = hashlib.sha256(target.encode()).hexdigest()
                if isinstance(directories, list):
                    metadata["directories"] = [
                        target if _same_project(p, source or cwd) else p for p in directories
                    ]
        else:
            sid = sid or _valid_id(row.get("sessionId"))
            if row.get("sessionId") != sid or row.get("type") not in ("system", "user", "assistant", "tool_result"):
                raise ValueError("Qwen Code 会话标识或记录类型无效")
            if not row.get("uuid") or not isinstance(row["uuid"], str):
                raise ValueError("Qwen Code 缺少消息标识")
            if child_of:
                agent = agent or row.get("agentId")
                if (not isinstance(agent, str) or not agent or row.get("agentId") != agent
                        or sid != child_of or row.get("isSidechain") is not True):
                    raise ValueError("Qwen Code 子任务与主会话不匹配")
            if not cwd:
                cwd = _project(row.get("cwd"))
                if not cwd:
                    raise ValueError("Qwen Code 会话缺少项目路径")
            if target:
                row["cwd"] = target
            if row.get("subtype") == "custom_title" and isinstance(row.get("systemPayload"), dict):
                title = row["systemPayload"].get("customTitle") or title
            messages = [row]
        for msg in messages:
            if not isinstance(msg, dict):
                raise ValueError("会话消息无效")
            created = created or msg.get("timestamp", "")
            updated = msg.get("timestamp") or updated
            if gemini:
                if not isinstance(msg.get("id"), str) or not msg["id"] or not isinstance(msg.get("type"), str):
                    raise ValueError("Gemini 消息标识或类型无效")
                if (msg["type"] in ("user", "gemini") and "content" not in msg
                        and not msg.get("toolCalls") and not msg.get("thoughts")):
                    raise ValueError("Gemini 消息内容缺失")
                index[msg["id"]] = _gemini_item(msg["type"], msg.get("content"), msg.get("model"),
                                                bool(msg.get("toolCalls") or msg.get("thoughts")))
                continue
            if msg.get("type") not in ("user", "assistant") or msg.get("isSidechain"):
                continue
            if msg.get("subtype") in ("notification", "agent_mention", "agent_message", "cron"):
                continue
            # Qwen can append an assistant usage row without a model message.
            if msg["type"] == "assistant" and "message" not in msg:
                model = msg.get("model") or model
                continue
            if not isinstance(msg.get("message"), dict):
                raise ValueError("Qwen Code 消息内容缺失")
            if msg["uuid"] in seen:
                continue
            seen.add(msg["uuid"])
            count += 1
            model = msg.get("model") or model
            if msg["type"] == "user" and not summary:
                summary = sm._clean_text(sm._extract_text(msg["message"].get("parts", msg["message"])))
        if target:
            encoded = _node_transcript(_dump(row))
            remaining -= len(encoded.encode()) + 1
            if remaining < 0:
                raise ValueError("路径映射后会话文件过大")
            output.append(encoded)
    for _, text, msg_model, visible in index.values():
        if visible:
            count += 1
            summary = summary or text
            model = msg_model or model
    if not sid or (not count and not child_of and not preview):
        raise ValueError("未找到可恢复的会话消息")
    if agent:
        # Qwen writes the parent sessionId on every sidechain row. The agent
        # filename is derived from agentId, never from a path supplied in a zip.
        sid = _filename_id("agent-" + agent)
    elif not gemini and sid + ".jsonl" != filename:
        raise ValueError("Qwen Code 文件名与会话标识不符")
    if not all(isinstance(v, str) for v in (created, updated, model, title)):
        raise ValueError("会话元数据无效")
    title = sm._title_from_summary(sm._clean_text(title) or summary, f"{'Gemini' if gemini else 'Qwen'} {sid[:8]}")
    info = dict(session_id=sid, title=title, summary=summary or title, model=model, message_count=count,
                created_at=created, updated_at=updated)
    transcript = ("\n".join(output) + "\n") if target else _node_transcript(raw)
    return info, project_hash, cwd, transcript


def _main_name(provider, name):
    return isinstance(name, str) and (_GEMINI_NAME if provider == "gemini" else _QWEN_NAME).fullmatch(name)


def _children(provider, path, sid, snapshots):
    """List only native sidechain logs. Exclude runtime state, streams and sidecars."""
    from core import session_migration as sm

    parent = path.parent if provider == "gemini" else path.parent.parent / "subagents"
    directory = parent / _filename_id(sid)
    for folder in (parent, directory):
        try:
            marker = folder.lstat()
        except FileNotFoundError:
            snapshots.append((folder, None))
            return
        if not sm._local_directory_is_safe(folder):
            raise ValueError("子任务目录存在链接或不可访问")
    snapshots.append((directory, sm._export_source_stamp(marker)))
    for child in directory.iterdir():
        if child.suffix == ".jsonl" and (provider == "gemini" or _QWEN_AGENT.fullmatch(child.name)):
            yield child


def _gemini_conversion(home, records):
    """Recognize a conversion by its actual history, never the backup's mtime."""
    if len(records) != 2:
        return None
    legacy, modern = sorted(records, key=lambda item: item.source_path.suffix)
    if (legacy.source_path.suffix != ".json" or modern.source_path.suffix != ".jsonl"
            or legacy.source_path.parent != modern.source_path.parent):
        return None
    # Keep both sources when comparing complete editable histories would make
    # discovery load two potentially huge chats alongside the normal preview.
    if legacy.size_bytes + modern.size_bytes > 8 * 1024 * 1024:
        return None
    try:
        checked = []
        old = json.loads(_read(home, legacy.source_path, snapshots=checked))
        expected = old.get("messages") if isinstance(old, dict) else None
        if not isinstance(expected, list) or not expected:
            return None
        current = {}
        edited = False
        for row in _json_lines(_read(home, modern.source_path, snapshots=checked)):
            metadata = row.get("$set", row)
            if not isinstance(metadata, dict) or metadata.get("sessionId", legacy.session_id) != legacy.session_id:
                return None
            if metadata.get("projectHash", old.get("projectHash")) != old.get("projectHash"):
                return None
            if "messages" in metadata and current:
                current.clear()
                edited = True
            if "$patch" in row or "$rewindTo" in row:
                _gemini_edit(current, row, raw=True)
                edited = True
            messages = metadata.get("messages", [row] if "id" in row else [])
            if not isinstance(messages, list):
                return None
            for message in messages:
                if not isinstance(message, dict) or not isinstance(message.get("id"), str):
                    return None
                current[message["id"]] = message
        # The new client can regenerate IDs after a rewind. Require the actual
        # content, timestamps, model, tools and other fields to match in order.
        for left, right in zip(expected, current.values()):
            if not isinstance(left, dict) or left != {**right, "id": left.get("id")}:
                return None
        if len(current) >= len(expected):
            return replace(modern, _conversion_sources=tuple(checked))
        # A partial conversion must not hide the complete legacy transcript.
        # An intentional rewind is a different history, so retain both.
        return replace(legacy, _conversion_sources=tuple(checked)) if current and not edited else None
    except (OSError, ValueError, RecursionError):
        return None


def discover(provider: str, home: Path):
    from core import session_migration as sm

    home = Path(home).absolute()
    projects = _gemini_projects(home) if provider == "gemini" else {}
    found = {}
    for folder in _directories(home, Path(_ROOTS[provider])):
        if not _SLUG.fullmatch(folder.name) or not sm._safe_portable_path_component(folder.name):
            continue
        for path in _directories(home, Path(_ROOTS[provider]) / folder.name / "chats"):
            if not _main_name(provider, path.name):
                continue
            try:
                info = sm._validate_local_source_file(path, home)
                legacy = path.suffix == ".json"
                truncated = not legacy and info.st_size > _PREVIEW_BYTES
                raw = _read(home, path, limit=_MAX_BYTES if legacy else _PREVIEW_BYTES, preview=truncated, info=info)
                if truncated and not raw.strip():
                    # Even the first Qwen message can contain a large image.
                    raw = _read(home, path, info=info)
                    truncated = False
                fields, _, cwd, _ = _parse(provider, raw, path.name, preview=truncated)
                fields["updated_at"] = sm._file_time_iso(path)
                relative = path.relative_to(home).as_posix()
                record = sm.SessionRecord(
                    key=f"{provider}:{relative}", provider=provider, source_path=path, relative_path=relative,
                    project_key=folder.name, project_path=projects.get(folder.name) or cwd,
                    size_bytes=info.st_size, **fields,
                )
                identity = ("" if provider == "gemini" else folder.name, record.session_id)
                found.setdefault(identity, []).append(record)
            except (OSError, ValueError, RecursionError):
                continue
    result = []
    for records in found.values():
        if len(records) == 1:
            result.extend(records)
        elif provider == "gemini" and (converted := _gemini_conversion(home, records)):
            result.append(converted)
        else:
            result.extend(replace(row, title=f"【同 ID 不同来源 · {row.source_path.suffix[1:].upper()}】{row.title}")
                          for row in records)
    return result


def export_data(record, home: Path, *, snapshots: list[tuple[Path, tuple | None]] | None = None) -> bytes:
    from core import session_migration as sm

    home = Path(home).absolute()
    provider = record.provider
    path = record.source_path
    if (provider not in _ROOTS or not _main_name(provider, path.name)
            or not _SLUG.fullmatch(record.project_key)
            or path != home / _ROOTS[provider] / record.project_key / "chats" / path.name):
        raise ValueError("源文件不属于所选会话目录")
    checked = list(record._conversion_sources)
    if provider == "gemini" and path.suffix == ".json":
        # A client may start the conversion after discovery. The new log can
        # receive replies without touching the original JSON or child folder.
        peer = path.with_suffix(".jsonl")
        if not any(source == peer for source, _ in checked):
            checked.append((peer, sm._optional_export_stamp(peer)))
    raw = _read(home, path, snapshots=checked)
    fields, digest, cwd, _ = _parse(provider, raw, path.name)
    sid = fields["session_id"]
    if sid != record.session_id:
        raise sm.SessionSourceChangedError("源会话标识已变化，请刷新后重试")
    children = []
    remaining = _MAX_BYTES - len(raw.encode())
    seen = {_filename_id(sid).casefold()}
    for child in _children(provider, path, sid, checked):
        if len(children) >= 4998:
            raise ValueError("子任务过多，已取消导出")
        text = _read(home, child, limit=remaining, snapshots=checked)
        child_info, child_hash, _, _ = _parse(provider, text, child.name, child_of=sid)
        if _filename_id(child_info["session_id"]) != child.stem or child_hash != digest or child.stem.casefold() in seen:
            raise ValueError("子任务与主会话不匹配或标识重复")
        seen.add(child.stem.casefold())
        children.append(text)
        remaining -= len(text.encode())
    project = (record.project_path or cwd) if provider == "gemini" else cwd
    payload = _dump({"version": 1, "name": path.name, "project": project,
                     "transcript": raw, "children": children}).encode()
    if len(payload) > _MAX_BYTES:
        raise ValueError("单个会话包内容超过 64 MiB，已取消导出，未截断会话")
    sm._verify_export_sources(checked)
    if snapshots is not None:
        snapshots.extend(checked)
    return payload


def restore_files(provider: str, home: Path, session_id: str, data: bytes, project_path: str = "") -> dict[str, bytes]:
    if provider not in _ROOTS or len(data) > _MAX_BYTES:
        raise ValueError("会话类型不符或超过 64 MiB")
    payload = json.loads(data)
    if (not isinstance(payload, dict) or payload.get("version") != 1
            or not _main_name(provider, payload.get("name")) or not isinstance(payload.get("transcript"), str)
            or not isinstance(payload.get("children"), list)):
        raise ValueError("会话包结构无效")
    name = payload["name"]
    source = _project(payload.get("project"))
    target = _project(str(project_path or ""))
    fields, digest, cwd, content = _parse(provider, payload["transcript"], name, source=source, target=target)
    if fields["session_id"] != session_id:
        raise ValueError("会话标识与文件内容不符")
    project = target or source
    if provider == "qwen":
        key = _qwen_key(project)
        if cwd != source or not _SLUG.fullmatch(key):
            raise ValueError("Qwen Code 会话项目无效，请选择“导入并改路径”")
        files = {f"projects/{key}/chats/{name}": content.encode()}
        children_root = f"projects/{key}/subagents/{session_id}"
    else:
        # Earlier packages could lack the project field even though a matching
        # directory is verifiable from the transcript's own project hash.
        project = project or cwd
        project_hash = hashlib.sha256(target.encode()).hexdigest() if target else digest
        slug = _gemini_slug(Path(home), project, project_hash)
        root = f"tmp/{slug}"
        files = {f"{root}/chats/{name}": content.encode()}
        if project:
            files[f"{root}/.project_root"] = _normalized(project).encode()
        children_root = f"{root}/chats/{_filename_id(session_id)}"
    if len(payload["children"]) > 4998:
        raise ValueError("子任务过多")
    seen = {_filename_id(session_id).casefold()}
    remaining = 2 * _MAX_BYTES - sum(map(len, files.values()))
    for child in payload["children"]:
        if not isinstance(child, str):
            raise ValueError("子任务格式无效")
        info, child_hash, _, content = _parse(
            provider, child, "agent.jsonl", source=source, target=target, child_of=session_id, budget=remaining,
        )
        child_id = _filename_id(info["session_id"])
        if child_hash != digest or child_id.casefold() in seen:
            raise ValueError("子任务项目不符或标识重复")
        seen.add(child_id.casefold())
        encoded = content.encode()
        remaining -= len(encoded)
        files[f"{children_root}/{child_id}.jsonl"] = encoded
    return files
