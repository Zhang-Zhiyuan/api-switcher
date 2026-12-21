"""Local Claude Code and Codex session discovery and migration."""
from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import stat
import tempfile
import threading
import uuid
import zipfile
from copy import copy
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from core.atomic_io import replace_with_retry, temp_path_for
from core import codex_history, profile_manager, remote_config
from core.ssh_manager import ssh_manager


PACKAGE_FORMAT = "api-switcher-session-migration"
PACKAGE_VERSION = 1
PACKAGE_EXTENSION = ".asxsession"
CONTENT_MODE_FULL = "full"
CONTENT_MODE_COMPACT = "compact"
COMPACT_TOOL_OUTPUT_LIMIT_BYTES = 256 * 1024
COMPACT_TOOL_OUTPUT_MARKER = "[API切换器精简迁移包：已省略超大工具输出]"
EXPORT_SPOOL_MAX_MEMORY_BYTES = 8 * 1024 * 1024
MAX_SCAN_LINES = 200
MAX_REMOTE_SESSION_FILES = 5000
MAX_REMOTE_PARSE_BYTES = 8 * 1024 * 1024
MAX_PACKAGE_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_PACKAGE_FILE_BYTES = MAX_PACKAGE_TOTAL_BYTES
MAX_REGULAR_PACKAGE_FILE_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_CODEX_HEADER_SCAN_BYTES = 512 * 1024 * 1024
MAX_REWRITE_JSONL_LINE_BYTES = 16 * 1024 * 1024
MAX_SESSION_EXPORT_FILES = MAX_REMOTE_SESSION_FILES
LOCAL_SESSION_CACHE_MAX_ENTRIES = 32
_LOCAL_SESSION_CACHE_LOCK = threading.RLock()
_LOCAL_SESSION_CACHE: OrderedDict[
    tuple[str, str, str],
    tuple[tuple, tuple[Any, ...]],
] = OrderedDict()


class SessionSourceChangedError(ValueError):
    """A selected source changed after its export size was validated."""


class SessionPackageWriteError(OSError):
    """An opened ZIP member cannot safely be discarded after a write error."""


class SessionLineTooLargeError(ValueError):
    """The session can be copied verbatim but cannot be compacted safely."""


_CODEX_INDEX_APPEND_LOCK = threading.RLock()


@dataclass(frozen=True)
class SessionRecord:
    key: str
    provider: str
    session_id: str
    title: str
    summary: str
    source_path: Path
    relative_path: str
    project_key: str = ""
    project_path: str = ""
    created_at: str = ""
    updated_at: str = ""
    size_bytes: int = 0
    message_count: int = 0
    model: str = ""
    origin: str = "local"
    ssh_name: str = ""
    remote_path: str = ""
    codex_is_child: bool = False
    codex_is_copy: bool = False
    codex_main_id: str = ""
    codex_segmented: bool = False
    codex_header_digest: bytes = field(default=b"", repr=False)
    codex_auxiliary: tuple[SessionRecord, ...] = field(default=(), repr=False)

    @property
    def codex_child_count(self) -> int:
        return sum(record.codex_is_child and not record.codex_is_copy for record in self.codex_auxiliary)

    @property
    def codex_copy_count(self) -> int:
        return sum(record.codex_is_copy for record in self.codex_auxiliary)

    def to_manifest(self) -> dict[str, Any]:
        # A worker contributes a file, never a second title, preview or index row.
        data = {f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith("codex_")}
        data["source_path"] = str(self.source_path)
        return data


@dataclass(frozen=True)
class _CodexThread:
    record: SessionRecord
    thread_id: str
    parent_id: str
    session_id: str
    mtime: float
    base_id: str = ""


@dataclass(frozen=True)
class SessionExportResult:
    path: Path
    session_count: int
    file_count: int
    total_bytes: int
    skipped_keys: list[str]
    content_mode: str = CONTENT_MODE_FULL
    omitted_output_count: int = 0
    omitted_bytes: int = 0
    skipped_support_files: int = 0


@dataclass(frozen=True)
class SessionImportResult:
    session_count: int
    file_count: int
    skipped_existing: int
    skipped_invalid: int
    repaired_indexes: int = 0
    recovered_codex_count: int = 0


@dataclass(frozen=True)
class SessionPackageSummary:
    session_count: int
    file_count: int
    total_bytes: int
    providers: dict[str, int]
    project_paths: list[str]
    content_mode: str = CONTENT_MODE_FULL
    omitted_output_count: int = 0
    omitted_bytes: int = 0
    incomplete_codex_count: int = 0


def default_claude_home() -> Path:
    return Path.home() / ".claude"


def default_codex_home() -> Path:
    return Path.home() / ".codex"


def clear_local_session_cache() -> None:
    with _LOCAL_SESSION_CACHE_LOCK:
        _LOCAL_SESSION_CACHE.clear()


def _local_session_cache_key(provider: str, claude_home: Path, codex_home: Path) -> tuple[str, str, str]:
    return (
        str(provider or "all").lower(),
        str(Path(claude_home).expanduser().resolve(strict=False)),
        str(Path(codex_home).expanduser().resolve(strict=False)),
    )


def _session_file_signature(path: Path, root: Path, provider: str):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _path_is_link_or_reparse(path, info):
            return None
        try:
            relative = path.relative_to(root)
        except ValueError:
            relative = path
        return (provider, str(relative).replace("\\", "/"), int(info.st_size), int(info.st_mtime_ns))
    except OSError:
        return None


def _local_session_signature(provider: str, claude_home: Path, codex_home: Path) -> tuple:
    provider = str(provider or "all").lower()
    parts = []
    if provider in {"all", "claude"}:
        projects_dir = Path(claude_home) / "projects"
        if _local_directory_is_safe(projects_dir):
            for path in sorted(_iter_local_claude_session_files(projects_dir)):
                try:
                    _validate_local_source_file(path, projects_dir)
                except (OSError, ValueError):
                    continue
                signature = _session_file_signature(path, claude_home, "claude")
                if signature is not None:
                    parts.append(signature)
    if provider in {"all", "codex"}:
        codex_home = Path(codex_home)
        index_signature = _session_file_signature(codex_home / "session_index.jsonl", codex_home, "codex-index")
        if index_signature is not None:
            parts.append(index_signature)
        sessions_dir = codex_home / "sessions"
        if _local_directory_is_safe(sessions_dir):
            for path in sorted(path for path in _iter_local_files(sessions_dir) if path.suffix == ".jsonl"):
                try:
                    _validate_local_source_file(path, sessions_dir)
                except (OSError, ValueError):
                    continue
                signature = _session_file_signature(path, codex_home, "codex")
                if signature is not None:
                    parts.append(signature)
    return tuple(parts)


def _session_view(records, include_codex_auxiliary: bool) -> list[SessionRecord]:
    if not include_codex_auxiliary:
        return list(records)
    expanded = [item for root in records for item in (root, *root.codex_auxiliary)]
    return sorted(expanded, key=lambda item: item.updated_at or item.created_at, reverse=True)


def list_sessions(
    provider: str = "all",
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    ssh_name: str | None = None,
    *,
    include_codex_auxiliary: bool = False,
) -> list[SessionRecord]:
    """Return conversations newest first, with Codex worker rollouts folded by default."""
    if ssh_name:
        return list_remote_sessions(ssh_name, provider, include_codex_auxiliary=include_codex_auxiliary)

    provider = (provider or "all").lower()
    claude_home = claude_home or default_claude_home()
    codex_home = codex_home or default_codex_home()
    cache_key = _local_session_cache_key(provider, claude_home, codex_home)
    signature = _local_session_signature(provider, claude_home, codex_home)
    with _LOCAL_SESSION_CACHE_LOCK:
        cached = _LOCAL_SESSION_CACHE.get(cache_key)
        if cached and cached[0] == signature:
            _LOCAL_SESSION_CACHE.move_to_end(cache_key)
            return _session_view(cached[1], include_codex_auxiliary)

    records: list[SessionRecord] = []
    if provider in {"all", "claude"}:
        records.extend(_list_claude_sessions(claude_home))
    if provider in {"all", "codex"}:
        records.extend(_list_codex_sessions(codex_home))

    records = sorted(records, key=lambda item: item.updated_at or item.created_at, reverse=True)
    with _LOCAL_SESSION_CACHE_LOCK:
        _LOCAL_SESSION_CACHE.pop(cache_key, None)
        _LOCAL_SESSION_CACHE[cache_key] = (signature, tuple(records))
        while len(_LOCAL_SESSION_CACHE) > LOCAL_SESSION_CACHE_MAX_ENTRIES:
            _LOCAL_SESSION_CACHE.popitem(last=False)
    return _session_view(records, include_codex_auxiliary)


def list_remote_sessions(
    ssh_name: str, provider: str = "all", *, include_codex_auxiliary: bool = False,
) -> list[SessionRecord]:
    """Return Claude Code and/or Codex sessions from an SSH server."""
    provider = (provider or "all").lower()
    profile, client = _connect_ssh(ssh_name)
    claude_home = _remote_provider_home(client, profile, "claude")
    codex_home = _remote_provider_home(client, profile, "codex")

    sftp = None
    try:
        sftp = client.open_sftp()
        records: list[SessionRecord] = []
        if provider in {"all", "claude"}:
            records.extend(_list_remote_claude_sessions(sftp, claude_home, ssh_name))
        if provider in {"all", "codex"}:
            records.extend(_list_remote_codex_sessions(sftp, codex_home, ssh_name))
        records.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
        return _session_view(records, include_codex_auxiliary)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


def codex_export_groups(records, keys: set[str]) -> dict[str, tuple[str, ...]]:
    """Freeze the worker paths shown under each selected conversation, excluding copies."""
    groups = {}
    for record in records:
        if record.key not in keys:
            continue
        workers = tuple(
            item.key for item in getattr(record, "codex_auxiliary", ())
            if item.codex_is_child and not item.codex_is_copy
        )
        if workers:
            groups[record.key] = workers
    return groups


def _codex_selection_catalog(codex_home, ssh_name, sftp):
    if sftp is not None:
        return _list_remote_codex_sessions(sftp, str(codex_home), ssh_name)
    return _list_codex_sessions(Path(codex_home))


def _selected_codex_records(
    keys: set[str], codex_home: Path | str, *, ssh_name: str = "", sftp=None, catalog=None,
) -> list[SessionRecord]:
    """Re-read selected headers so a stale UI snapshot cannot attach an unrelated file."""
    prefix = f"ssh:{ssh_name}:codex:" if ssh_name else "codex:"
    if sftp is not None and len(keys) > MAX_REMOTE_SESSION_FILES:
        raise ValueError("选择的远端会话过多，请分批导出")
    index = (
        _read_remote_codex_index(sftp, str(codex_home)) if sftp is not None
        else _read_codex_index(Path(codex_home))
    )
    threads = []
    for key in sorted(keys):
        relative = key[len(prefix):]
        try:
            _validate_provider_session_path("codex", relative)
            if not relative.endswith(".jsonl"):
                continue
            if sftp is None:
                home = Path(codex_home)
                path = home / relative
                root = home / "sessions"
                info = _validate_local_source_file(path, root)
                with _open_validated_local_source(path, root, info) as source:
                    thread = _read_codex_thread(source, path, relative, info, index)
            else:
                path = posixpath.join(str(codex_home), relative)
                _, info = _remote_export_file_info(sftp, path, str(codex_home), "codex")
                with sftp.open(path, "rb") as source:
                    _validate_open_remote_source(sftp, path, source, info)
                    thread = _read_codex_thread(source, path, relative, info, index, ssh_name)
        except (OSError, ValueError, EOFError):
            continue
        threads.append(thread)
    # A fork's worker can retain the original user's session_id. A missing
    # parent in this subset may simply be an unselected fork, not an archive.
    ids = {t.thread_id for t in threads if t.thread_id}
    roots = {t.thread_id for t in threads if t.thread_id and not (t.parent_id or t.session_id)}
    fallback = {
        (t.record.key, t.session_id) for t in threads
        if t.parent_id and t.parent_id not in ids and t.session_id in roots
    }
    if fallback:
        if catalog is None:
            catalog = _codex_selection_catalog(codex_home, ssh_name, sftp)
        confirmed = {
            (child.key, root.session_id)
            for root in catalog for child in root.codex_auxiliary if child.codex_is_child
        }
        if not fallback.issubset(confirmed):
            raise SessionSourceChangedError("Codex 子任务归属无法确认，请刷新列表或分别导出相关对话")
    return _group_codex_threads(threads)


def _export_selection(keys, codex_home, codex_groups, list_records, *, provider="all", ssh_name="", sftp=None):
    """Resolve a logical selection once, keeping only explicitly selected duplicate files."""
    prefix = (f"ssh:{ssh_name}:" if ssh_name else "") + "codex:sessions/"
    codex_keys = {key for key in keys if key.startswith(prefix)} if provider in {"all", "codex"} else set()
    other_keys = keys - codex_keys
    selected = []
    catalog = None
    if other_keys:
        records = list_records()
        selected.extend(
            replace(item, codex_auxiliary=()) for item in _session_view(records, True) if item.key in other_keys
        )
        if codex_groups is None:
            catalog = records
            codex_groups = codex_export_groups(records, codex_keys)
    if codex_keys:
        if codex_groups is None:
            # Direct callers may not have a list snapshot. The UI always passes
            # one, even when empty, to avoid scanning unrelated SSH conversations.
            catalog = _codex_selection_catalog(codex_home, ssh_name, sftp)
            codex_groups = codex_export_groups(catalog, codex_keys)
        expected = {root: set(children) for root, children in codex_groups.items() if root in codex_keys and children}
        members = set().union(*expected.values())
        if any(not key.startswith(prefix) for key in members):
            raise ValueError("Codex 子任务来源与主对话不一致，请刷新列表")
        roots = _selected_codex_records(
            codex_keys | members, codex_home, ssh_name=ssh_name, sftp=sftp, catalog=catalog,
        )
        confirmed = codex_export_groups(roots, codex_keys)
        if any(not children.issubset(confirmed.get(root, ())) for root, children in expected.items()):
            raise SessionSourceChangedError("Codex 子任务已缺失或归属发生变化，请刷新列表后重新导出")
        selected.extend(roots)
    selected.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
    found = {item.key for item in _session_view(selected, True)}
    return selected, sorted(keys - found)


def _history_lookup(home, sftp=None):
    """Index filenames lazily and open only the predecessors referenced by a rollout."""
    index = None

    def lookup(rollout_id):
        nonlocal index
        if index is None:
            index = {}
            for directory in ("sessions", "archived_sessions"):
                if sftp is None:
                    folder = Path(home) / directory
                    if not _local_directory_is_safe(folder):
                        continue
                    files = ((path, path.name, None) for path in _iter_local_files(folder))
                else:
                    folder = posixpath.join(home, directory)
                    files = ((path, posixpath.basename(path), attr) for path, attr in
                             _remote_walk_files(sftp, folder, suffix=".jsonl"))
                for path, name, attr in files:
                    ids = codex_history.rollout_ids(name)
                    if ids:
                        index.setdefault(ids[1], []).append((path, name, attr))
        matches = index.get(rollout_id, ())
        if len(matches) > 1:
            raise codex_history.HistoryError("同一 Codex 历史分段有多个来源，无法安全合并")
        if not matches:
            return None
        path, name, attr = matches[0]
        if sftp is None:
            attr = _validate_local_source_file(path, Path(home))
        return codex_history.Source(name, lambda: _open_codex_import_file(home, path, sftp), attr.st_size)
    return lookup


def _write_paginated(bundle, archive_path, path, home, size, lookup, handle, expected, *, sftp=None, compact, limit):
    source = codex_history.Source(
        Path(path).name, lambda: _open_codex_import_file(home, path, sftp), size,
    )
    try:
        header = codex_history.read_header(handle, MAX_REWRITE_JSONL_LINE_BYTES)
        if not header or codex_history.header_digest(header) != expected.codex_header_digest:
            raise codex_history.HistoryError("Codex 分页历史头部已改变，请刷新列表")
        history = codex_history.History.resolve(
            source, header, lookup, line_limit=MAX_REWRITE_JSONL_LINE_BYTES, byte_limit=MAX_PACKAGE_TOTAL_BYTES,
        )
        if history.missing:
            raise codex_history.HistoryError(
                f"缺少 Codex 前段历史 {history.missing}，已取消导出。请从保留完整历史的原机导出。"
            )
        with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES) as prepared:
            size = history.write(
                prepared, line_limit=MAX_REWRITE_JSONL_LINE_BYTES,
                byte_limit=MAX_PACKAGE_TOTAL_BYTES if compact else limit,
            )
            prepared.seek(0)
            if compact:
                return _write_compact_stream_to_bundle(
                    prepared, bundle, archive_path, "codex", max_output_bytes=limit,
                )
            with _open_package_writer(bundle, archive_path, size) as target:
                shutil.copyfileobj(prepared, target)
            return size, 0, 0
    except codex_history.HistoryError:
        raise
    except (OSError, ValueError, EOFError) as exc:
        raise codex_history.HistoryError("无法完整读取 Codex 分页历史，已取消导出") from exc


def export_sessions(
    output_path: str | Path,
    selected_keys: set[str] | list[str] | tuple[str, ...],
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    content_mode: str = CONTENT_MODE_FULL,
    *,
    codex_groups: dict[str, tuple[str, ...]] | None = None,
) -> SessionExportResult:
    """Export selected sessions to a portable .asxsession zip package."""
    content_mode = _normalize_content_mode(content_mode)
    keys = {str(key) for key in selected_keys}
    if not keys:
        raise ValueError("请选择要导出的会话")

    claude_home = claude_home or default_claude_home()
    codex_home = codex_home or default_codex_home()
    output_path = Path(output_path)
    _validate_local_export_path(output_path, claude_home, codex_home)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    selected, skipped_keys = _export_selection(
        keys, codex_home, codex_groups,
        lambda: list_sessions("all", claude_home=claude_home, codex_home=codex_home),
    )
    if not selected:
        raise ValueError("没有找到可导出的会话")

    manifest_entries: list[dict[str, Any]] = []
    skipped_support_files = 0
    file_count = 0
    total_bytes = 0
    omitted_output_count = 0
    omitted_bytes = 0

    tmp_output = temp_path_for(output_path)
    history_lookup = _history_lookup(codex_home)
    try:
        with zipfile.ZipFile(tmp_output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for index, record in enumerate(selected):
                home = _provider_home(record.provider, claude_home, codex_home)
                segments = {r.relative_path: r for r in (record, *record.codex_auxiliary) if r.codex_segmented}
                entry = record.to_manifest()
                entry["files"] = []

                for file_path in _record_files(
                    record,
                    include_support_files=content_mode == CONTENT_MODE_FULL,
                ):
                    is_main = file_path == record.source_path
                    try:
                        relative_path, file_info = _local_export_file_info(
                            file_path,
                            home,
                            record.provider,
                        )
                        size = int(file_info.st_size)
                    except (OSError, ValueError):
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    compact_main = content_mode == CONTENT_MODE_COMPACT and (is_main or record.provider == "codex")
                    output_limit = _package_file_limit(
                        record.provider, relative_path, total_bytes,
                        main=is_main and relative_path == record.relative_path,
                    )
                    if output_limit <= 0 or (not compact_main and not 0 <= size <= output_limit):
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    if len(entry["files"]) >= MAX_SESSION_EXPORT_FILES:
                        raise ValueError(
                            f"单个会话导出文件数量超过安全上限（{MAX_SESSION_EXPORT_FILES} 个）"
                        )

                    archive_path = f"files/{index}/{relative_path}"
                    written_size = None
                    try:
                        source_root = _local_provider_session_root(home, record.provider)
                        with _open_validated_local_source(file_path, source_root, file_info) as source:
                            if relative_path in segments:
                                written_size, file_omitted_count, file_omitted_bytes = _write_paginated(
                                    bundle, archive_path, file_path, home, size, history_lookup,
                                    source, segments[relative_path], compact=compact_main, limit=output_limit,
                                )
                            elif compact_main:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compact_stream_to_bundle(
                                    source,
                                    bundle,
                                    archive_path,
                                    record.provider,
                                    max_output_bytes=output_limit,
                                )
                            else:
                                with _open_package_writer(bundle, archive_path, size) as target:
                                    written_size = _copy_binary_stream(source, target, size)
                                    if written_size != size:
                                        raise SessionSourceChangedError("会话文件在导出期间被截断，请重试")
                                file_omitted_count = 0
                                file_omitted_bytes = 0
                    except (SessionSourceChangedError, SessionLineTooLargeError, SessionPackageWriteError,
                            codex_history.HistoryError):
                        # The ZIP entry may already contain partial bytes. Abort
                        # the temporary package instead of returning a bloated
                        # archive whose manifest omits that orphan entry.
                        raise
                    except (OSError, ValueError):
                        if written_size is not None:
                            raise
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    file_entry = {
                        "relative_path": relative_path,
                        "archive_path": archive_path,
                        "size": written_size,
                        "main": is_main,
                    }
                    if record.provider == "codex":
                        file_entry["source_mtime"] = file_info.st_mtime
                    if file_omitted_count:
                        file_entry.update({
                            "source_size": size,
                            "compacted": True,
                            "omitted_output_count": file_omitted_count,
                            "omitted_bytes": file_omitted_bytes,
                        })
                    entry["files"].append(file_entry)
                    file_count += 1
                    total_bytes += written_size
                    omitted_output_count += file_omitted_count
                    omitted_bytes += file_omitted_bytes

                _require_complete_codex_group(record, entry)
                if _entry_has_main_file(entry):
                    manifest_entries.append(entry)
                else:
                    skipped_keys.append(record.key)

            manifest = {
                "format": PACKAGE_FORMAT,
                "version": PACKAGE_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "content_mode": content_mode,
                "compact_policy": {
                    "max_tool_output_bytes": COMPACT_TOOL_OUTPUT_LIMIT_BYTES,
                    "include_claude_support_files": False,
                } if content_mode == CONTENT_MODE_COMPACT else None,
                "omitted_output_count": omitted_output_count,
                "omitted_bytes": omitted_bytes,
                "sessions": manifest_entries,
            }
            bundle.writestr("manifest.json", _encode_manifest(manifest))
        _publish_session_package(tmp_output, output_path, manifest_entries, bool(skipped_keys or skipped_support_files))
    except Exception:
        tmp_output.unlink(missing_ok=True)
        raise

    return SessionExportResult(
        path=output_path,
        session_count=len(manifest_entries),
        file_count=file_count,
        total_bytes=total_bytes,
        skipped_keys=sorted(set(skipped_keys)),
        skipped_support_files=skipped_support_files,
        content_mode=content_mode,
        omitted_output_count=omitted_output_count,
        omitted_bytes=omitted_bytes,
    )


def export_remote_sessions(
    ssh_name: str,
    output_path: str | Path,
    selected_keys: set[str] | list[str] | tuple[str, ...],
    provider: str = "all",
    content_mode: str = CONTENT_MODE_FULL,
    *,
    codex_groups: dict[str, tuple[str, ...]] | None = None,
) -> SessionExportResult:
    """Export selected sessions from an SSH server to a local .asxsession package."""
    content_mode = _normalize_content_mode(content_mode)
    keys = {str(key) for key in selected_keys}
    if not keys:
        raise ValueError("请选择要导出的会话")

    output_path = Path(output_path)
    _validate_local_export_path(output_path, default_claude_home(), default_codex_home())
    profile, client = _connect_ssh(ssh_name)
    claude_home = _remote_provider_home(client, profile, "claude")
    codex_home = _remote_provider_home(client, profile, "codex")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_entries: list[dict[str, Any]] = []
    skipped_support_files = 0
    file_count = 0
    total_bytes = 0
    omitted_output_count = 0
    omitted_bytes = 0
    tmp_output = temp_path_for(output_path)
    sftp = None
    try:
        sftp = client.open_sftp()
        history_lookup = _history_lookup(codex_home, sftp)
        selected, skipped_keys = _export_selection(
            keys, codex_home, codex_groups, lambda: list_remote_sessions(ssh_name, provider),
            provider=(provider or "all").lower(), ssh_name=ssh_name, sftp=sftp,
        )
        if not selected:
            raise ValueError("没有找到可导出的会话")
        with zipfile.ZipFile(tmp_output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for index, record in enumerate(selected):
                home = claude_home if record.provider == "claude" else codex_home
                segments = {r.relative_path: r for r in (record, *record.codex_auxiliary) if r.codex_segmented}
                entry = record.to_manifest()
                entry["source"] = "ssh"
                entry["ssh_name"] = ssh_name
                entry["files"] = []

                for remote_path in _remote_record_files(
                    sftp,
                    record,
                    include_support_files=content_mode == CONTENT_MODE_FULL,
                ):
                    is_main = remote_path == record.remote_path
                    try:
                        relative_path, info = _remote_export_file_info(
                            sftp,
                            remote_path,
                            home,
                            record.provider,
                        )
                    except Exception:
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    size = int(getattr(info, "st_size", 0) or 0)
                    compact_main = content_mode == CONTENT_MODE_COMPACT and (is_main or record.provider == "codex")
                    output_limit = _package_file_limit(
                        record.provider, relative_path, total_bytes,
                        main=is_main and relative_path == record.relative_path,
                    )
                    if output_limit <= 0 or (not compact_main and not 0 <= size <= output_limit):
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    if len(entry["files"]) >= MAX_SESSION_EXPORT_FILES:
                        raise ValueError(
                            f"单个会话导出文件数量超过安全上限（{MAX_SESSION_EXPORT_FILES} 个）"
                        )

                    archive_path = f"files/{index}/{relative_path}"
                    written_size = None
                    try:
                        with sftp.open(remote_path, "rb") as source:
                            _validate_open_remote_source(sftp, remote_path, source, info)
                            if relative_path in segments:
                                written_size, file_omitted_count, file_omitted_bytes = _write_paginated(
                                    bundle, archive_path, remote_path, home, size, history_lookup,
                                    source, segments[relative_path], sftp=sftp, compact=compact_main, limit=output_limit,
                                )
                            elif compact_main:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compact_stream_to_bundle(
                                    source,
                                    bundle,
                                    archive_path,
                                    record.provider,
                                    max_output_bytes=output_limit,
                                )
                            else:
                                written_size = _write_binary_stream_to_bundle(
                                    source,
                                    bundle,
                                    archive_path,
                                    expected_size=size,
                                )
                                file_omitted_count = 0
                                file_omitted_bytes = 0
                    except (SessionLineTooLargeError, SessionPackageWriteError, codex_history.HistoryError):
                        raise
                    except Exception:
                        if written_size is not None:
                            raise
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    file_entry = {
                        "relative_path": relative_path,
                        "archive_path": archive_path,
                        "size": written_size,
                        "main": is_main,
                    }
                    if record.provider == "codex":
                        file_entry["source_mtime"] = getattr(info, "st_mtime", None)
                    if file_omitted_count:
                        file_entry.update({
                            "source_size": size,
                            "compacted": True,
                            "omitted_output_count": file_omitted_count,
                            "omitted_bytes": file_omitted_bytes,
                        })
                    entry["files"].append(file_entry)
                    file_count += 1
                    total_bytes += written_size
                    omitted_output_count += file_omitted_count
                    omitted_bytes += file_omitted_bytes

                _require_complete_codex_group(record, entry)
                if _entry_has_main_file(entry):
                    manifest_entries.append(entry)
                else:
                    skipped_keys.append(record.key)

            manifest = {
                "format": PACKAGE_FORMAT,
                "version": PACKAGE_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "content_mode": content_mode,
                "compact_policy": {
                    "max_tool_output_bytes": COMPACT_TOOL_OUTPUT_LIMIT_BYTES,
                    "include_claude_support_files": False,
                } if content_mode == CONTENT_MODE_COMPACT else None,
                "omitted_output_count": omitted_output_count,
                "omitted_bytes": omitted_bytes,
                "sessions": manifest_entries,
            }
            bundle.writestr("manifest.json", _encode_manifest(manifest))
        _publish_session_package(tmp_output, output_path, manifest_entries, bool(skipped_keys or skipped_support_files))
    except Exception:
        tmp_output.unlink(missing_ok=True)
        raise
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass

    return SessionExportResult(
        path=output_path,
        session_count=len(manifest_entries),
        file_count=file_count,
        total_bytes=total_bytes,
        skipped_keys=sorted(set(skipped_keys)),
        skipped_support_files=skipped_support_files,
        content_mode=content_mode,
        omitted_output_count=omitted_output_count,
        omitted_bytes=omitted_bytes,
    )


def _codex_header(source) -> dict[str, Any]:
    return next((
        item["payload"] for item in _iter_jsonl_lines(_codex_preview_lines(source))
        if item.get("type") == "session_meta" and isinstance(item.get("payload"), dict) and item["payload"]
    ), {})


def _legacy_codex_groups(bundle, sessions) -> dict[int, list[int]]:
    """Fold separate v1 entries using rollout identity, never titles or file stems."""
    candidates = [
        (i, session) for i, session in enumerate(sessions)
        if isinstance(session, dict) and str(session.get("provider")).lower() == "codex"
        and isinstance(session.get("files"), list)
    ]
    if len(candidates) < 2:
        return {}
    threads = []
    preview_bytes = 0
    for number, session in candidates:
        relative = session.get("relative_path")
        if not isinstance(relative, str) or not relative.endswith(".jsonl"):
            continue
        mains = [f for f in session["files"] if isinstance(f, dict) and f.get("main") is True]
        if len(mains) != 1 or mains[0].get("relative_path") != relative:
            continue
        try:
            info, _ = _package_file_info(bundle, session, mains[0], preview_bytes)
        except ValueError:
            continue
        with bundle.open(info) as source:
            meta = _codex_header(source)
            preview_bytes += source.tell()
        thread_id = _codex_thread_id(meta)
        if not thread_id or thread_id != _codex_id(session.get("session_id")):
            continue
        parent, root = _codex_relationship(meta)
        record = SessionRecord(
            key=str(number), provider="codex", session_id=thread_id, title="", summary="",
            source_path=Path(relative), relative_path=relative, size_bytes=info.file_size,
        )
        # Older manifests list the most recent activity first.
        threads.append(_CodexThread(record, thread_id, parent, root, -number, _codex_base_id(meta)))
    return {
        int(root.key): [int(item.key) for item in root.codex_auxiliary]
        for root in _group_codex_threads(threads) if root.codex_auxiliary
    }


def _package_conversations(bundle, manifest):
    """Keep each file's original owner for path/size checks, with only one logical main."""
    sessions = manifest["sessions"]
    # The standalone overlay no longer has the links needed to distinguish
    # an older page from the current file of the same thread.
    groups = _legacy_codex_groups(bundle.bundle if isinstance(bundle, _PreparedBundle) else bundle, sessions)
    folded = {child for members in groups.values() for child in members}
    for number, session in enumerate(sessions):
        if number in folded:
            continue
        files = session.get("files") if isinstance(session, dict) else None
        if not isinstance(files, list):
            yield session, None
            continue
        entries = [(session, entry) for entry in files]
        for child in groups.get(number, ()):
            owner = sessions[child]
            entries.extend((owner, entry) for entry in owner["files"])
        yield session, entries


def _existing_codex_root_matches(home, path, sftp, session) -> bool:
    """Do not attach workers to an unrelated file occupying the same path."""
    expected = _codex_id(session.get("session_id"))
    try:
        with _open_codex_import_file(home, path, sftp) as source:
            return bool(expected) and _codex_thread_id(_codex_header(source)) == expected
    except (OSError, ValueError):
        return False


def _restore_rollout_mtime(path, timestamp, *, sftp=None):
    # Import order must not turn an older, explicitly selected copy into
    # the current conversation. Apply only to our uncommitted temporary file.
    if type(timestamp) not in (int, float) or not 0 < timestamp <= datetime.now(timezone.utc).timestamp():
        return
    try:
        if sftp is None:
            if os.utime in os.supports_follow_symlinks:
                os.utime(path, (timestamp, timestamp), follow_symlinks=False)
            else:
                # Windows Python 3.12 lacks the follow_symlinks argument.
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or _path_is_link_or_reparse(path, info) or info.st_nlink != 1:
                    raise ValueError("会话临时文件已发生变化")
                os.utime(path, (timestamp, timestamp))
        elif hasattr(sftp, "utime"):
            sftp.utime(path, (int(timestamp), int(timestamp)))
    except (OSError, NotImplementedError, OverflowError):
        pass  # Some SFTP servers do not allow SETSTAT.


def _package_histories(bundle, manifest):
    """Use only validated members of this package, never unrelated destination files."""
    sources = {}
    entries = {}
    referenced = []
    scanned = 0
    for session in manifest["sessions"]:
        if not isinstance(session, dict) or str(session.get("provider")).lower() != "codex":
            continue
        files = session.get("files")
        if not isinstance(files, list):
            continue
        for entry in files:
            if not isinstance(entry, dict) or not str(entry.get("relative_path")).lower().endswith(".jsonl"):
                continue
            try:
                info, limit = _package_file_info(bundle, session, entry, 0)
            except ValueError:
                continue
            name = PurePosixPath(entry["relative_path"]).name
            if info.filename in entries:
                raise codex_history.HistoryError("迁移包中的同一文件被多次用作 Codex 会话")
            entries[info.filename] = entry
            src = codex_history.Source(name, lambda member=info: bundle.open(member), info.file_size)
            ids = codex_history.rollout_ids(name)
            if ids:
                sources.setdefault(ids[1], []).append((src, entry))
            with src.open() as handle:
                header = codex_history.read_header(handle, MAX_REWRITE_JSONL_LINE_BYTES)
                scanned += handle.tell()
                # Preview reads have a separate bound. An oversized member is
                # skipped by the import budget, not a fatal error for other files.
                if scanned > MAX_CODEX_HEADER_SCAN_BYTES:
                    raise ValueError("迁移包的历史记录头部超出读取限制")
            if codex_history.depends_on_history(header):
                referenced.append((info, src, header, limit))

    def lookup(identifier):
        matches = sources.get(identifier, ())
        if len(matches) > 1:
            raise codex_history.HistoryError("迁移包中有重复的 Codex 分页来源")
        return matches[0][0] if matches else None

    for info, src, header, limit in referenced:
        history = codex_history.History.resolve(
            src, header, lookup, line_limit=MAX_REWRITE_JSONL_LINE_BYTES, byte_limit=MAX_PACKAGE_TOTAL_BYTES,
        )
        # Old packages can also list the predecessor as an explicit copy.
        # Once flattened, the original link disappears. Keep that copy older
        # even when SFTP only supplied second-resolution timestamps.
        if len(history.segments) > 1:
            now = datetime.now(timezone.utc).timestamp()
            stamp = entries[info.filename].get("source_mtime")
            if type(stamp) not in (float, int) or not 1 < stamp <= now:
                stamp = now
            for segment in history.segments[:-1]:
                logical, physical = codex_history.rollout_ids(segment.source.name)
                if logical != _codex_thread_id(header["payload"]).lower():
                    continue
                _, predecessor = sources[physical][0]
                old = predecessor.get("source_mtime")
                if type(old) not in (float, int) or not 0 < old < int(stamp):
                    predecessor["source_mtime"] = int(stamp) - 1
        yield info, history, limit


class _PreparedBundle:
    """A read-only overlay of standalone histories, shared by copy and index repair."""
    def __init__(self, bundle):
        self.bundle = bundle
        self.files = {}
        self.recovered = set()

    def getinfo(self, name):
        if name in self.files:
            return self.files[name][0]
        return self.bundle.getinfo(name)

    def budget_size(self, info):
        return max(info.file_size, self.bundle.getinfo(info.filename).file_size)

    def open(self, info, mode="r"):
        if info.filename in self.files:
            return self.files[info.filename][1].open("rb")
        return self.bundle.open(info, mode)


@contextmanager
def _prepared_package(input_path, recover_incomplete):
    with zipfile.ZipFile(input_path, "r") as original, tempfile.TemporaryDirectory(prefix="asx-history-") as tmp:
        manifest = _read_manifest(original)
        bundle = _PreparedBundle(original)
        remaining = MAX_PACKAGE_TOTAL_BYTES
        for number, (info, history, limit) in enumerate(_package_histories(original, manifest)):
            if history.missing:
                if not recover_incomplete:
                    raise codex_history.HistoryError(
                        "迁移包缺少 Codex 早期分页历史。请从原机重新导出，或在导入预览中确认只恢复最近可用的历史。"
                    )
                bundle.recovered.add(info.filename)
            path = Path(tmp) / str(number)
            normalized = copy(info)
            with path.open("xb") as target:
                normalized.file_size = history.write(
                    target, line_limit=MAX_REWRITE_JSONL_LINE_BYTES, byte_limit=min(limit, remaining),
                )
            remaining -= normalized.file_size
            bundle.files[info.filename] = normalized, path
        yield bundle, manifest


def import_sessions(
    input_path: str | Path,
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    overwrite: bool = False,
    target_project_path: str | Path | None = None,
    *,
    recover_incomplete: bool = False,
) -> SessionImportResult:
    """Import a .asxsession package into local Claude/Codex session folders."""
    claude_home = claude_home or default_claude_home()
    codex_home = codex_home or default_codex_home()
    target_project_text = _normalize_project_path(target_project_path)
    codex_candidates = []
    imported_sessions: set[str] = set()
    file_count = 0
    skipped_existing = 0
    skipped_invalid = 0
    imported_bytes = 0
    source_bytes = 0

    recovered = set()
    with _prepared_package(input_path, recover_incomplete) as (bundle, manifest):
        for session, file_entries in _package_conversations(bundle, manifest):
            if not isinstance(session, dict):
                skipped_invalid += 1
                continue
            provider = str(session.get("provider") or "").lower()
            if provider not in {"claude", "codex"}:
                skipped_invalid += 1
                continue

            home = _provider_home(provider, claude_home, codex_home)
            imported_main = False
            if not isinstance(file_entries, list):
                skipped_invalid += 1
                continue
            root_ready = provider != "codex" or len(file_entries) == 1
            for owner, file_entry in file_entries:
                if not isinstance(file_entry, dict):
                    skipped_invalid += 1
                    continue
                relative_path = str(file_entry.get("relative_path") or "")
                try:
                    info, file_limit = _package_file_info(bundle, owner, file_entry, source_bytes)
                    relative_path = _remap_relative_path(provider, relative_path, target_project_text)
                    destination = _safe_destination(home, relative_path)
                    destination_exists = _validate_local_import_destination(home, destination)
                except ValueError:
                    skipped_invalid += 1
                    continue

                codex_main = (
                    provider == "codex" and owner is session and file_entry.get("main") is True
                    and relative_path == session.get("relative_path") and destination.suffix.lower() == ".jsonl"
                )
                if not root_ready and not codex_main:
                    skipped_invalid += 1
                    continue
                if destination_exists and not overwrite:
                    if codex_main:
                        root_ready = root_ready or _existing_codex_root_matches(home, destination, None, session)
                        codex_candidates.append((session, info, destination, True))
                    skipped_existing += 1
                    continue
                if imported_bytes + info.file_size > MAX_PACKAGE_TOTAL_BYTES:
                    skipped_invalid += 1
                    continue

                imported_size = info.file_size
                mtime = file_entry.get("source_mtime") if provider == "codex" else None
                if target_project_text and destination.suffix.lower() == ".jsonl":
                    rewritten_size = _copy_rewritten_package_file_atomic(
                        bundle,
                        info,
                        destination,
                        target_project_text,
                        root=home,
                        overwrite=overwrite,
                        source_mtime=mtime,
                        max_output_bytes=min(
                            file_limit,
                            MAX_PACKAGE_TOTAL_BYTES - imported_bytes,
                        ),
                    )
                    written = rewritten_size is not None
                    if written:
                        imported_size = rewritten_size
                else:
                    written = _copy_package_file_atomic(
                        bundle,
                        info,
                        destination,
                        root=home,
                        overwrite=overwrite,
                        source_mtime=mtime,
                    )
                if not written:
                    skipped_existing += 1
                    continue
                imported_bytes += imported_size
                if info.filename in bundle.recovered:
                    recovered.add(session.get("relative_path", ""))
                source_bytes += bundle.budget_size(info)
                file_count += 1
                imported_main = imported_main or (owner is session and file_entry.get("main") is True)
                if codex_main:
                    root_ready = True
                    codex_candidates.append((session, info, destination, False))

            if imported_main:
                key = f"{provider}:{session.get('relative_path', '')}"
                imported_sessions.add(key)

        repaired_indexes = _finish_codex_index(bundle, codex_home, codex_candidates, target_project_text)

    return SessionImportResult(
        session_count=len(imported_sessions),
        file_count=file_count,
        skipped_existing=skipped_existing,
        skipped_invalid=skipped_invalid,
        repaired_indexes=repaired_indexes,
        recovered_codex_count=len(recovered),
    )


def import_sessions_to_ssh(
    ssh_name: str,
    input_path: str | Path,
    overwrite: bool = False,
    target_project_path: str | Path | None = None,
    *,
    recover_incomplete: bool = False,
) -> SessionImportResult:
    """Import a local .asxsession package into an SSH server's Claude/Codex folders."""
    profile, client = _connect_ssh(ssh_name)
    claude_home = _remote_provider_home(client, profile, "claude")
    codex_home = _remote_provider_home(client, profile, "codex")
    target_project_text = _normalize_remote_project_path(client, target_project_path)
    codex_candidates = []
    imported_sessions: set[str] = set()
    file_count = 0
    skipped_existing = 0
    skipped_invalid = 0
    imported_bytes = 0
    source_bytes = 0

    sftp = None
    try:
        sftp = client.open_sftp()
        recovered = set()
        with _prepared_package(input_path, recover_incomplete) as (bundle, manifest):
            for session, file_entries in _package_conversations(bundle, manifest):
                if not isinstance(session, dict):
                    skipped_invalid += 1
                    continue
                provider = str(session.get("provider") or "").lower()
                if provider not in {"claude", "codex"}:
                    skipped_invalid += 1
                    continue

                home = claude_home if provider == "claude" else codex_home
                imported_main = False
                if not isinstance(file_entries, list):
                    skipped_invalid += 1
                    continue
                root_ready = provider != "codex" or len(file_entries) == 1
                for owner, file_entry in file_entries:
                    if not isinstance(file_entry, dict):
                        skipped_invalid += 1
                        continue
                    relative_path = str(file_entry.get("relative_path") or "")
                    try:
                        info, file_limit = _package_file_info(bundle, owner, file_entry, source_bytes)
                        relative_path = _remap_relative_path(provider, relative_path, target_project_text)
                        destination = _safe_remote_destination(home, relative_path)
                    except ValueError:
                        skipped_invalid += 1
                        continue

                    if imported_bytes + info.file_size > MAX_PACKAGE_TOTAL_BYTES:
                        skipped_invalid += 1
                        continue
                    try:
                        destination_exists = _prepare_remote_import_destination(sftp, home, destination)
                    except ValueError:
                        skipped_invalid += 1
                        continue
                    codex_main = (
                        provider == "codex" and owner is session and file_entry.get("main") is True
                        and relative_path == session.get("relative_path") and destination.lower().endswith(".jsonl")
                    )
                    if not root_ready and not codex_main:
                        skipped_invalid += 1
                        continue
                    if destination_exists and not overwrite:
                        if codex_main:
                            root_ready = root_ready or _existing_codex_root_matches(home, destination, sftp, session)
                            codex_candidates.append((session, info, destination, True))
                        skipped_existing += 1
                        continue

                    imported_size = info.file_size
                    mtime = file_entry.get("source_mtime") if provider == "codex" else None
                    if target_project_text and destination.lower().endswith(".jsonl"):
                        rewritten_size = _copy_rewritten_package_file_to_remote(
                            sftp,
                            bundle,
                            info,
                            destination,
                            target_project_text,
                            root=home,
                            overwrite=overwrite,
                            file_mode=0o600,
                            source_mtime=mtime,
                            max_output_bytes=min(
                                file_limit,
                                MAX_PACKAGE_TOTAL_BYTES - imported_bytes,
                            ),
                        )
                        written = rewritten_size is not None
                        if written:
                            imported_size = rewritten_size
                    else:
                        written = _copy_package_file_to_remote(
                            sftp,
                            bundle,
                            info,
                            destination,
                            root=home,
                            overwrite=overwrite,
                            file_mode=0o600,
                            source_mtime=mtime,
                        )
                    if not written:
                        skipped_existing += 1
                        continue
                    imported_bytes += imported_size
                    if info.filename in bundle.recovered:
                        recovered.add(session.get("relative_path", ""))
                    source_bytes += bundle.budget_size(info)
                    file_count += 1
                    imported_main = imported_main or (owner is session and file_entry.get("main") is True)
                    if codex_main:
                        root_ready = True
                        codex_candidates.append((session, info, destination, False))

                if imported_main:
                    key = f"{provider}:{session.get('relative_path', '')}"
                    imported_sessions.add(key)
            repaired_indexes = _finish_codex_index(bundle, codex_home, codex_candidates, target_project_text, sftp=sftp)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass

    return SessionImportResult(
        session_count=len(imported_sessions),
        file_count=file_count,
        skipped_existing=skipped_existing,
        skipped_invalid=skipped_invalid,
        repaired_indexes=repaired_indexes,
        recovered_codex_count=len(recovered),
    )


def inspect_package(input_path: str | Path) -> SessionPackageSummary:
    """Read a migration package manifest without importing it."""
    with zipfile.ZipFile(input_path, "r") as bundle:
        manifest = _read_manifest(bundle)
        incomplete = {info.filename for info, history, _ in _package_histories(bundle, manifest) if history.missing}
        incomplete_count = 0
        providers: dict[str, int] = {}
        project_paths: list[str] = []
        seen_projects: set[str] = set()
        file_count = 0
        total_bytes = 0
        for session, file_entries in _package_conversations(bundle, manifest):
            if not isinstance(session, dict):
                continue
            provider = str(session.get("provider") or "unknown").lower()
            providers[provider] = providers.get(provider, 0) + 1
            project_path = str(session.get("project_path") or "")
            if project_path and project_path not in seen_projects:
                project_paths.append(project_path)
                seen_projects.add(project_path)
            if not isinstance(file_entries, list):
                continue
            if any(isinstance(e, dict) and str(e.get("archive_path")) in incomplete for _, e in file_entries):
                incomplete_count += 1
            for owner, file_entry in file_entries:
                if isinstance(file_entry, dict):
                    try:
                        info, _ = _package_file_info(bundle, owner, file_entry, total_bytes)
                    except ValueError:
                        continue
                    file_count += 1
                    total_bytes += info.file_size
        return SessionPackageSummary(
            incomplete_codex_count=incomplete_count,
            session_count=sum(providers.values()),
            file_count=file_count,
            total_bytes=total_bytes,
            providers=providers,
            project_paths=project_paths,
            content_mode=_normalize_content_mode(manifest.get("content_mode", CONTENT_MODE_FULL)),
            omitted_output_count=_nonnegative_manifest_int(manifest.get("omitted_output_count")),
            omitted_bytes=_nonnegative_manifest_int(manifest.get("omitted_bytes")),
        )


def format_size(size_bytes: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    value = float(size_bytes)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size_bytes} B"


def _normalize_content_mode(value: str) -> str:
    mode = str(value or CONTENT_MODE_FULL).strip().lower()
    if mode not in {CONTENT_MODE_FULL, CONTENT_MODE_COMPACT}:
        raise ValueError(f"不支持的会话迁移内容模式: {value}")
    return mode


def _nonnegative_manifest_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _publish_session_package(
    tmp_output: Path, output_path: Path, entries: list[dict[str, Any]], incomplete: bool,
) -> None:
    if entries and not incomplete:
        replace_with_retry(tmp_output, output_path)
        return
    # Only create a new file for a partial result. Checking exists() before
    # replace would still lose a backup created while this export was running.
    try:
        if os.name == "nt":
            os.rename(tmp_output, output_path)
        else:
            os.link(tmp_output, output_path)
    except FileExistsError as exc:
        if entries:
            raise ValueError("部分记录未能导出，已保留原迁移包。请刷新后分批导出或另存新文件。") from exc
    finally:
        tmp_output.unlink(missing_ok=True)


def _encode_manifest(manifest: dict[str, Any]) -> bytes:
    encoded = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise ValueError("会话迁移包 manifest 超过安全大小上限")
    return encoded


def _json_value_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8", errors="replace"))
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return len(str(value).encode("utf-8", errors="replace"))


def _compact_tool_output(value: Any, *, provider: str) -> tuple[Any, int]:
    original_size = _json_value_size(value)
    if original_size <= COMPACT_TOOL_OUTPUT_LIMIT_BYTES:
        return value, 0
    if isinstance(value, list):
        block_type = "text" if provider == "claude" else "input_text"
        replacement: Any = [{"type": block_type, "text": COMPACT_TOOL_OUTPUT_MARKER}]
    else:
        replacement = COMPACT_TOOL_OUTPUT_MARKER
    omitted_bytes = max(0, original_size - _json_value_size(replacement))
    return replacement, omitted_bytes


def _compact_session_item(item: dict[str, Any], provider: str) -> tuple[int, int]:
    omitted_output_count = 0
    omitted_bytes = 0

    if provider == "codex" and item.get("type") == "response_item":
        payload = item.get("payload")
        if isinstance(payload, dict) and payload.get("type") in {
            "function_call_output",
            "custom_tool_call_output",
        } and "output" in payload:
            replacement, removed = _compact_tool_output(payload.get("output"), provider=provider)
            if removed:
                payload["output"] = replacement
                omitted_output_count = 1
                omitted_bytes = removed

    if provider == "claude" and item.get("type") == "user":
        message = item.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result" or "content" not in block:
                    continue
                replacement, removed = _compact_tool_output(block.get("content"), provider=provider)
                if removed:
                    block["content"] = replacement
                    omitted_output_count += 1
                    omitted_bytes += removed

    # Claude currently duplicates many tool results in this top-level field.
    # Compacting only message.content would therefore leave the large payload
    # (and any secrets it contains) in the package a second time.
    if provider == "claude" and "toolUseResult" in item:
        replacement, removed = _compact_tool_output(item.get("toolUseResult"), provider=provider)
        if removed:
            item["toolUseResult"] = replacement
            omitted_output_count += 1
            omitted_bytes += removed

    return omitted_output_count, omitted_bytes


def _compact_session_jsonl_line(raw_line: bytes, provider: str) -> tuple[bytes, int, int]:
    try:
        item = json.loads(raw_line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw_line, 0, 0
    if not isinstance(item, dict):
        return raw_line, 0, 0

    omitted_output_count, omitted_bytes = _compact_session_item(item, provider)
    if not omitted_output_count:
        return raw_line, 0, 0

    if raw_line.endswith(b"\r\n"):
        newline = b"\r\n"
    elif raw_line.endswith(b"\n"):
        newline = b"\n"
    else:
        newline = b""
    compacted = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + newline
    return compacted, omitted_output_count, omitted_bytes


def _copy_session_jsonl(
    source,
    target,
    provider: str,
    *,
    compact: bool,
    max_output_bytes: int | None = None,
) -> tuple[int, int, int]:
    written_size = 0
    omitted_output_count = 0
    omitted_bytes = 0
    while True:
        raw_line = source.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1)
        if not raw_line:
            break
        if isinstance(raw_line, str):
            raw_line = raw_line.encode("utf-8")
        if len(raw_line) > MAX_REWRITE_JSONL_LINE_BYTES:
            raise SessionLineTooLargeError(
                f"精简迁移包的 JSONL 单行超过安全上限（{MAX_REWRITE_JSONL_LINE_BYTES} 字节），"
                "请使用完整包导出，导入时保留原项目路径。"
            )
        output_line = raw_line
        line_omitted_count = 0
        line_omitted_bytes = 0
        if compact:
            output_line, line_omitted_count, line_omitted_bytes = _compact_session_jsonl_line(
                raw_line,
                provider,
            )
        if max_output_bytes is not None and written_size + len(output_line) > max_output_bytes:
            raise ValueError("精简后的会话仍超过单文件或迁移包大小上限")
        target.write(output_line)
        written_size += len(output_line)
        omitted_output_count += line_omitted_count
        omitted_bytes += line_omitted_bytes
    return written_size, omitted_output_count, omitted_bytes


@contextmanager
def _open_package_writer(bundle: zipfile.ZipFile, archive_path: str, size: int):
    # ZipFile.open(name, "w") does not know the input size. Reserve the same
    # compression headroom as zipfile does for entries of known length.
    try:
        with bundle.open(archive_path, "w", force_zip64=size * 1.05 > zipfile.ZIP64_LIMIT) as target:
            yield target
    except SessionSourceChangedError:
        raise
    except Exception as exc:
        # Once a ZIP member has been opened its bytes and directory entry
        # cannot be removed. Never publish the partially written archive.
        raise SessionPackageWriteError("迁移包写入中断，已取消本次导出，请检查磁盘空间和源文件。") from exc


def _write_compact_stream_to_bundle(
    source,
    bundle: zipfile.ZipFile,
    archive_path: str,
    provider: str,
    *,
    max_output_bytes: int,
) -> tuple[int, int, int]:
    """Compact before opening the ZIP entry so an oversize result leaves no orphan data."""
    with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES, mode="w+b") as compacted:
        result = _copy_session_jsonl(
            source,
            compacted,
            provider,
            compact=True,
            max_output_bytes=max_output_bytes,
        )
        compacted.seek(0)
        with _open_package_writer(bundle, archive_path, result[0]) as target:
            shutil.copyfileobj(compacted, target)
        return result


def _write_binary_stream_to_bundle(
    source,
    bundle: zipfile.ZipFile,
    archive_path: str,
    *,
    expected_size: int,
) -> int:
    """Spool a changing remote source before creating its ZIP entry."""
    with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES, mode="w+b") as staged:
        written = _copy_binary_stream(source, staged, expected_size)
        staged.seek(0)
        with _open_package_writer(bundle, archive_path, written) as target:
            shutil.copyfileobj(staged, target)
        return written


def _package_file_limit(provider: str, relative_path: str, current_total: int, *, main: bool) -> int:
    """Only a validated Codex session JSONL can use the entire package budget."""
    _validate_provider_session_path(provider, relative_path)
    limit = min(MAX_PACKAGE_FILE_BYTES, MAX_PACKAGE_TOTAL_BYTES - current_total)
    if provider == "codex" and main and PurePosixPath(relative_path).suffix.lower() == ".jsonl":
        return limit
    return min(limit, MAX_REGULAR_PACKAGE_FILE_BYTES)


def _require_complete_codex_group(record: SessionRecord, entry: dict[str, Any]) -> None:
    if record.codex_auxiliary and len(entry["files"]) != 1 + len(record.codex_auxiliary):
        raise ValueError("Codex 主对话或关联文件无法完整导出，请检查文件和大小限制。已取消导出，原包不变。")


def _entry_has_main_file(entry: dict[str, Any]) -> bool:
    files = entry.get("files")
    return isinstance(files, list) and any(isinstance(item, dict) and item.get("main") for item in files)


def _list_claude_sessions(claude_home: Path) -> list[SessionRecord]:
    projects_dir = claude_home / "projects"
    if not _local_directory_is_safe(projects_dir):
        return []

    records: list[SessionRecord] = []
    for path in _iter_local_claude_session_files(projects_dir):
        try:
            _validate_local_source_file(path, projects_dir)
            records.append(_parse_claude_session(path, claude_home))
        except Exception:
            continue
    return records


def _list_codex_sessions(codex_home: Path) -> list[SessionRecord]:
    sessions_dir = codex_home / "sessions"
    if not _local_directory_is_safe(sessions_dir):
        return []

    index = _read_codex_index(codex_home)
    threads: list[_CodexThread] = []
    for path in (item for item in _iter_local_files(sessions_dir) if item.suffix == ".jsonl"):
        try:
            info = _validate_local_source_file(path, sessions_dir)
            with _open_validated_local_source(path, sessions_dir, info) as source:
                threads.append(_read_codex_thread(
                    source, path, _relative_to_home(path, codex_home), info, index,
                ))
        except Exception:
            continue
    return _group_codex_threads(threads)


def _list_remote_claude_sessions(sftp, claude_home: str, ssh_name: str) -> list[SessionRecord]:
    projects_dir = posixpath.join(claude_home, "projects")
    records: list[SessionRecord] = []
    projects_attr = _remote_lstat(sftp, projects_dir)
    if projects_attr is None or not _remote_attr_is_dir(projects_attr) or _remote_attr_is_link(projects_attr):
        return records
    for project_attr in _remote_listdir_attr(sftp, projects_dir):
        if not _safe_remote_child_name(getattr(project_attr, "filename", "")):
            continue
        project_dir = posixpath.join(projects_dir, project_attr.filename)
        actual_project_attr = _remote_lstat(sftp, project_dir, fallback_attr=project_attr)
        if (
            actual_project_attr is None
            or _remote_attr_is_link(actual_project_attr)
            or not _remote_attr_is_dir(actual_project_attr)
        ):
            continue
        for file_attr in _remote_listdir_attr(sftp, project_dir):
            if (
                not _safe_remote_child_name(getattr(file_attr, "filename", ""))
                or not file_attr.filename.endswith(".jsonl")
            ):
                continue
            path = posixpath.join(project_dir, file_attr.filename)
            actual_file_attr = _remote_lstat(sftp, path, fallback_attr=file_attr)
            if (
                actual_file_attr is None
                or _remote_attr_is_link(actual_file_attr)
                or not _remote_attr_is_file(actual_file_attr)
            ):
                continue
            try:
                records.append(_parse_remote_claude_session(
                    path,
                    claude_home,
                    ssh_name,
                    actual_file_attr,
                    _remote_read_text(sftp, path),
                ))
            except Exception:
                continue
            if len(records) >= MAX_REMOTE_SESSION_FILES:
                return records
    return records


def _list_remote_codex_sessions(sftp, codex_home: str, ssh_name: str) -> list[SessionRecord]:
    sessions_dir = posixpath.join(codex_home, "sessions")
    index = _read_remote_codex_index(sftp, codex_home)
    threads: list[_CodexThread] = []
    for path, attr in _remote_walk_files(sftp, sessions_dir, suffix=".jsonl", limit=MAX_REMOTE_SESSION_FILES):
        try:
            with sftp.open(path, "rb") as source:
                threads.append(_read_codex_thread(
                    source, path, _remote_relative_to_home(path, codex_home), attr, index, ssh_name,
                ))
        except Exception:
            continue
    return _group_codex_threads(threads)


def _parse_claude_session(path: Path, claude_home: Path) -> SessionRecord:
    session_id = path.stem
    project_key = path.parent.name
    relative_path = _relative_to_home(path, claude_home)
    title = ""
    summary = ""
    project_path = ""
    created_at = ""
    updated_at = _file_time_iso(path)
    model = ""
    message_count = 0
    generated_title = ""

    for item in _iter_jsonl(path):
        timestamp = str(item.get("timestamp") or "")
        created_at = created_at or timestamp
        updated_at = max(updated_at, timestamp) if timestamp else updated_at
        session_id = str(item.get("sessionId") or session_id)
        project_path = project_path or str(item.get("cwd") or "")

        if item.get("type") in {"user", "assistant"}:
            message_count += 1
        if item.get("type") == "user" and not summary:
            text = _extract_text(item.get("message", {}).get("content") if isinstance(item.get("message"), dict) else item)
            if not _is_context_message(text):
                summary = _clean_text(text)
                title = _title_from_summary(summary, f"Claude {session_id[:8]}")
        if item.get("type") == "assistant" and not model:
            message = item.get("message")
            if isinstance(message, dict):
                model = str(message.get("model") or "")
        if item.get("type") == "ai-title":
            generated_title = _session_generated_title(item) or generated_title

    title = generated_title or title
    title = title or f"Claude {session_id[:8]}"
    summary = summary or title
    return SessionRecord(
        key=f"claude:{relative_path}",
        provider="claude",
        session_id=session_id,
        title=title,
        summary=summary,
        source_path=path,
        relative_path=relative_path,
        project_key=project_key,
        project_path=project_path,
        created_at=created_at,
        updated_at=updated_at,
        size_bytes=path.stat().st_size,
        message_count=message_count,
        model=model,
    )


def _codex_preview_lines(source):
    """Bound preview reads even if a single tool result is several hundred MiB."""
    remaining = MAX_REMOTE_PARSE_BYTES
    for _ in range(MAX_SCAN_LINES):
        if remaining <= 0:
            break
        raw = source.readline(remaining)
        if not raw:
            break
        remaining -= len(raw)
        yield raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw


def _codex_id(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _codex_base_id(meta: dict[str, Any]) -> str:
    base = meta.get("history_base")
    return _codex_id(base.get("thread_id")).lower() if isinstance(base, dict) else ""


def _codex_relationship(meta: dict[str, Any]) -> tuple[str, str]:
    """Only explicit worker metadata links threads. User forks remain separate."""
    if meta.get("thread_source") == "user":
        return "", ""
    source = meta.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = _codex_id(meta.get("parent_thread_id"))
    if not parent and isinstance(spawn, dict):
        parent = _codex_id(spawn.get("parent_thread_id"))
    worker = subagent is not None or source == "subagent" or meta.get("thread_source") == "subagent"
    # A user fork can share parent metadata with an agent. Actual workers
    # also set forked_from_id, so honor that field only without a worker marker.
    if not worker and (not parent or _codex_id(meta.get("forked_from_id"))):
        return "", ""
    return parent, _codex_id(meta.get("session_id"))


def _read_codex_thread(
    source, path: Path | str, relative_path: str, attr, index: dict[str, dict[str, Any]], ssh_name: str = "",
) -> _CodexThread:
    thread_id = parent_id = root_id = ""
    title = summary = project_path = created_at = model = ""
    updated_at = _remote_file_time_iso(attr)
    message_count = 0
    have_meta = False
    segmented = False
    base_id = ""
    digest = b""
    for item in _iter_jsonl_lines(_codex_preview_lines(source)):
        timestamp = str(item.get("timestamp") or "")
        created_at = created_at or timestamp
        updated_at = max(updated_at, timestamp)
        payload = item.get("payload")
        if not isinstance(payload, dict):
            continue
        if item.get("type") == "session_meta" and not have_meta and payload:
            # Replayed/forked history may contain additional metadata. Only the
            # rollout's own header identifies its thread.
            have_meta = True
            segmented = codex_history.depends_on_history(item)
            if segmented:
                base_id = _codex_base_id(payload)
                digest = codex_history.header_digest(item)
            thread_id = _codex_thread_id(payload)
            parent_id, root_id = _codex_relationship(payload)
            project_path = str(payload.get("cwd") or "")
            model = str(payload.get("model") or payload.get("model_provider") or "")
            created_at = str(payload.get("timestamp") or created_at)
            if parent_id or root_id:
                # Workers often inherit the full opening prompt. Do not read it
                # over SFTP or mislabel them with their parent's title.
                title = _clean_text(str(payload.get("agent_nickname") or ""))
                break
        elif item.get("type") == "response_item" and payload.get("type") == "message":
            message_count += 1
            if payload.get("role") == "user" and not summary:
                text = _extract_text(payload.get("content"))
                if not _is_context_message(text):
                    summary = _clean_text(text)

    session_id = thread_id or _posix_stem(relative_path)
    indexed = index.get(session_id, {})
    indexed_title = _clean_text(str(indexed.get("thread_name") or ""))
    if indexed_title and not _is_context_message(indexed_title):
        title = indexed_title
    title = title or _title_from_summary(summary, f"Codex {session_id[:8]}")
    record = SessionRecord(
        key=(f"ssh:{ssh_name}:" if ssh_name else "") + f"codex:{relative_path}",
        provider="codex",
        session_id=session_id,
        title=title,
        summary=summary or title,
        source_path=Path(relative_path) if ssh_name else Path(path),
        relative_path=relative_path,
        project_path=project_path,
        created_at=created_at,
        updated_at=str(indexed.get("updated_at") or updated_at),
        size_bytes=int(getattr(attr, "st_size", 0) or 0),
        message_count=message_count,
        model=model,
        origin="ssh" if ssh_name else "local",
        ssh_name=ssh_name,
        remote_path=str(path) if ssh_name else "",
        codex_segmented=segmented,
        codex_header_digest=digest,
    )
    return _CodexThread(record, thread_id, parent_id, root_id, float(getattr(attr, "st_mtime", 0) or 0), base_id)


def _group_codex_threads(threads: list[_CodexThread]) -> list[SessionRecord]:
    """Resolve workers to visible roots, keeping every original file selectable."""
    # A copied predecessor may be larger or newer than the current page.
    # A user fork can also reference it, but must never change another thread's ranking.
    predecessors = {(t.thread_id, t.base_id) for t in threads if t.base_id}

    def rank(item):
        ids = codex_history.rollout_ids(PurePosixPath(item.record.relative_path).name) if predecessors else None
        older_page = bool(ids and (item.thread_id, ids[1]) in predecessors)
        return not older_page, item.mtime, item.record.size_bytes, item.record.key

    by_id: dict[str, _CodexThread] = {}
    for item in threads:
        if not item.thread_id:
            continue
        # All copies share the index timestamp. Use the actual file timestamp.
        previous = by_id.get(item.thread_id)
        if previous is None or rank(item) > rank(previous):
            by_id[item.thread_id] = item

    resolved: dict[str, _CodexThread | None] = {}

    def find_root(item: _CodexThread) -> _CodexThread | None:
        # Iterative, with path compression. Corrupt cycles or missing roots
        # must not hide otherwise recoverable conversations.
        seen: set[str] = set()
        while item.record.key not in resolved:
            if item.record.key in seen:
                root = None
                break
            seen.add(item.record.key)
            if not (item.parent_id or item.session_id):
                root = item
                break
            parent = by_id.get(item.parent_id)
            if parent is None:
                # A worker may outlive its immediate parent after archival.
                # Do not cross a known user fork to follow an inherited session ID.
                root = by_id.get(item.session_id)
                if root and (root.parent_id or root.session_id):
                    root = None
                break
            item = parent
        else:
            root = resolved[item.record.key]
        for key in seen:
            resolved[key] = root
        return root

    visible: list[SessionRecord] = []
    auxiliary: dict[str, list[SessionRecord]] = {}
    for item in threads:
        primary = by_id.get(item.thread_id, item)
        root = find_root(primary) or primary
        if root is item:
            visible.append(item.record)
        else:
            auxiliary.setdefault(root.record.key, []).append(replace(
                item.record, codex_is_child=primary is not root, codex_is_copy=primary is not item,
                codex_main_id=root.record.session_id,
            ))
    return [
        replace(record, codex_auxiliary=tuple(auxiliary[record.key])) if record.key in auxiliary else record
        for record in visible
    ]


def _parse_remote_claude_session(path: str, claude_home: str, ssh_name: str, attr, text: str) -> SessionRecord:
    session_id = _posix_stem(path)
    project_key = posixpath.basename(posixpath.dirname(path))
    relative_path = _remote_relative_to_home(path, claude_home)
    title = ""
    summary = ""
    project_path = ""
    created_at = ""
    updated_at = _remote_file_time_iso(attr)
    model = ""
    message_count = 0
    generated_title = ""

    for item in _iter_jsonl_text(text):
        timestamp = str(item.get("timestamp") or "")
        created_at = created_at or timestamp
        updated_at = max(updated_at, timestamp) if timestamp else updated_at
        session_id = str(item.get("sessionId") or session_id)
        project_path = project_path or str(item.get("cwd") or "")

        if item.get("type") in {"user", "assistant"}:
            message_count += 1
        if item.get("type") == "user" and not summary:
            text_value = _extract_text(item.get("message", {}).get("content") if isinstance(item.get("message"), dict) else item)
            if not _is_context_message(text_value):
                summary = _clean_text(text_value)
                title = _title_from_summary(summary, f"Claude {session_id[:8]}")
        if item.get("type") == "assistant" and not model:
            message = item.get("message")
            if isinstance(message, dict):
                model = str(message.get("model") or "")
        if item.get("type") == "ai-title":
            generated_title = _session_generated_title(item) or generated_title

    title = generated_title or title
    title = title or f"Claude {session_id[:8]}"
    summary = summary or title
    return SessionRecord(
        key=f"ssh:{ssh_name}:claude:{relative_path}",
        provider="claude",
        session_id=session_id,
        title=title,
        summary=summary,
        source_path=Path(relative_path),
        relative_path=relative_path,
        project_key=project_key,
        project_path=project_path,
        created_at=created_at,
        updated_at=updated_at,
        size_bytes=int(getattr(attr, "st_size", 0) or 0),
        message_count=message_count,
        model=model,
        origin="ssh",
        ssh_name=ssh_name,
        remote_path=path,
    )


def _iter_jsonl(path: Path):
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        yield from _iter_jsonl_lines(handle)


def _iter_jsonl_text(text: str):
    yield from _iter_jsonl_lines(str(text or "").splitlines())


def _iter_jsonl_lines(lines):
    for index, line in enumerate(lines):
        if index >= MAX_SCAN_LINES:
            break
        line = str(line or "").strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            yield parsed


def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_extract_text(item) for item in value if item is not None)
    if isinstance(value, dict):
        for key in ("text", "content", "message"):
            if key in value:
                text = _extract_text(value[key])
                if text:
                    return text
    return ""


def _clean_text(text: str, limit: int = 180) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + "…"


def _session_generated_title(item: dict[str, Any]) -> str:
    title = _clean_text(str(item.get("aiTitle") or item.get("title") or item.get("thread_name") or ""), limit=64)
    if not title or _is_context_message(title):
        return ""
    return title


def _is_context_message(text: str) -> bool:
    stripped = str(text or "").strip()
    lowered = stripped.lower()
    if not lowered:
        return True
    context_prefixes = (
        "<environment_context>",
        "<system_context>",
        "<developer_context>",
        "<user_editable_context>",
        "<hook_prompt",
        "<command-",
        "<local-command-",
        "<local-command-caveat>",
        "<task-notification>",
        "# agents.md instructions for ",
        "agents.md instructions for ",
        "# claude.md instructions for ",
        "claude.md instructions for ",
    )
    if lowered.startswith(context_prefixes):
        return True
    if lowered.startswith("caveat: the messages below were generated by the user while running local commands"):
        return True
    if lowered.startswith("please continue from where you left off. complete any remaining work."):
        return True
    if lowered.startswith("reconnecting...") and not any(char in lowered for char in "？?。.!"):
        return True
    return False


def _title_from_summary(summary: str, fallback: str) -> str:
    if not summary:
        return fallback
    title = summary.splitlines()[0].strip()
    return _clean_text(title, limit=64) or fallback


def _file_time_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()


def _relative_to_home(path: Path, home: Path) -> str:
    return path.resolve().relative_to(home.resolve()).as_posix()


def _absolute_lexical_path(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.fspath(path))))


def _path_is_link_or_reparse(path: Path, info: os.stat_result | None = None) -> bool:
    try:
        info = info or path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if int(getattr(info, "st_file_attributes", 0) or 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return True
    return False


def _local_directory_is_safe(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not _path_is_link_or_reparse(path, info)
    except OSError:
        return False


def _validate_local_source_file(path: Path, source_root: Path) -> os.stat_result:
    """Return lstat data only for a regular, non-reparse file below source_root."""
    path = _absolute_lexical_path(path)
    source_root = _absolute_lexical_path(source_root)
    try:
        relative = path.relative_to(source_root)
    except ValueError as exc:
        raise ValueError(f"会话源文件越界: {path}") from exc
    if not relative.parts or not _local_directory_is_safe(source_root):
        raise ValueError(f"会话源目录不安全: {source_root}")

    current = source_root
    for part in relative.parts[:-1]:
        current /= part
        try:
            info = current.lstat()
        except OSError as exc:
            raise ValueError(f"会话源目录不可访问: {current}") from exc
        if not stat.S_ISDIR(info.st_mode) or _path_is_link_or_reparse(current, info):
            raise ValueError(f"会话源目录包含链接或重解析点: {current}")

    try:
        file_info = path.lstat()
    except OSError as exc:
        raise ValueError(f"会话源文件不可访问: {path}") from exc
    if not stat.S_ISREG(file_info.st_mode) or _path_is_link_or_reparse(path, file_info):
        raise ValueError(f"会话源文件不是普通文件: {path}")

    resolved_root = source_root.resolve(strict=True)
    resolved_path = path.resolve(strict=True)
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"会话源文件真实路径越界: {path}") from exc
    return file_info


def _local_provider_session_root(home: Path, provider: str) -> Path:
    source_root_name = {"claude": "projects", "codex": "sessions"}.get(provider)
    if source_root_name is None:
        raise ValueError(f"不支持的会话来源: {provider}")
    return Path(home) / source_root_name


def _local_export_file_info(path: Path, home: Path, provider: str) -> tuple[str, os.stat_result]:
    source_root = _local_provider_session_root(home, provider)
    info = _validate_local_source_file(path, source_root)
    resolved_home = Path(home).resolve(strict=False)
    resolved_path = Path(path).resolve(strict=True)
    try:
        relative = resolved_path.relative_to(resolved_home).as_posix()
    except ValueError as exc:
        raise ValueError(f"会话源文件不在来源目录内: {path}") from exc
    _validate_provider_session_path(provider, relative)
    return relative, info


@contextmanager
def _open_validated_local_source(path: Path, source_root: Path, expected_info: os.stat_result):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    handle = None
    try:
        actual_info = os.fstat(descriptor)
        current_info = _validate_local_source_file(path, source_root)
        if (
            not stat.S_ISREG(actual_info.st_mode)
            or (actual_info.st_dev, actual_info.st_ino) != (current_info.st_dev, current_info.st_ino)
            or (expected_info.st_dev, expected_info.st_ino) != (actual_info.st_dev, actual_info.st_ino)
        ):
            raise ValueError(f"会话源文件在导出期间发生变化: {path}")
        handle = os.fdopen(descriptor, "rb")
        descriptor = -1
        yield handle
    finally:
        if handle is not None:
            handle.close()
        if descriptor >= 0:
            os.close(descriptor)


def _copy_binary_stream(source, target, expected_size: int) -> int:
    written = 0
    while True:
        chunk = source.read(min(1024 * 1024, expected_size - written + 1))
        if not chunk:
            return written
        written += len(chunk)
        if written > expected_size:
            raise SessionSourceChangedError("会话源文件在导出期间增大")
        target.write(chunk)


def _provider_home(provider: str, claude_home: Path, codex_home: Path) -> Path:
    if provider == "claude":
        return claude_home
    if provider == "codex":
        return codex_home
    raise ValueError(f"不支持的会话来源: {provider}")


def _validate_local_export_path(output_path: Path, claude_home: Path, codex_home: Path) -> None:
    """Keep an exported ZIP outside the live session trees.

    Replacing a selected JSONL file (or creating the ZIP inside a Claude
    support directory that is being archived) can destroy the source session
    or make the archive include its own temporary output.
    """
    resolved_output = Path(output_path).expanduser().resolve(strict=False)
    for home in (claude_home, codex_home):
        resolved_home = Path(home).expanduser().resolve(strict=False)
        if resolved_output == resolved_home or resolved_home in resolved_output.parents:
            raise ValueError("会话迁移包不能保存在 Claude/Codex 会话目录内")


def _connect_ssh(ssh_name: str):
    profiles = profile_manager.list_ssh_profiles()
    profile = next((item for item in profiles if item.name == ssh_name), None)
    if not profile:
        raise ValueError(f"未找到 SSH 服务器: {ssh_name}")
    return profile, ssh_manager.connect(profile)


def _remote_provider_home(client, profile, provider: str) -> str:
    raw_path = remote_config._remote_dir(profile, provider)
    return remote_config._expand_remote_path(client, raw_path)


def _normalize_project_path(value: str | Path | None) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return str(Path(text).expanduser().absolute())


def _normalize_remote_project_path(client, value: str | Path | None) -> str:
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    return remote_config._expand_remote_path(client, text)


def _claude_project_key_for_path(project_path: str) -> str:
    text = project_path.replace("/", "\\")
    if len(text) >= 2 and text[1] == ":":
        text = text[0].lower() + text[1:]
    return "".join(char if char.isascii() and char.isalnum() else "-" for char in text)


def _remap_relative_path(provider: str, relative_path: str, target_project_path: str) -> str:
    if provider != "claude" or not target_project_path:
        return relative_path
    pure = PurePosixPath(relative_path)
    parts = list(pure.parts)
    if len(parts) >= 3 and parts[0] == "projects":
        parts[1] = _claude_project_key_for_path(target_project_path)
        remapped = PurePosixPath(*parts).as_posix()
        _validate_provider_session_path(provider, remapped)
        return remapped
    return relative_path


def _rewrite_jsonl_cwd(data: bytes, target_project_path: str) -> bytes:
    source = BytesIO(bytes(data))
    target = BytesIO()
    _copy_rewritten_jsonl_stream(
        source,
        target,
        target_project_path,
        max_output_bytes=min(MAX_REGULAR_PACKAGE_FILE_BYTES, MAX_PACKAGE_FILE_BYTES, MAX_PACKAGE_TOTAL_BYTES),
    )
    return target.getvalue()


def _copy_rewritten_jsonl_stream(
    source,
    target,
    target_project_path: str,
    *,
    max_output_bytes: int,
) -> int:
    """Rewrite JSONL cwd values incrementally instead of loading the whole session."""
    written = 0
    mapping = None
    # Paramiko streams may be unbuffered. Avoid a round trip per short JSONL record.
    pending = bytearray()
    while True:
        raw_line = source.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1)
        if not raw_line:
            break
        if isinstance(raw_line, str):
            raw_bytes = raw_line.encode("utf-8")
        else:
            raw_bytes = bytes(raw_line)
        if len(raw_bytes) > MAX_REWRITE_JSONL_LINE_BYTES:
            raise ValueError(
                "项目重映射的 JSONL 单行超过安全上限"
                f"（{MAX_REWRITE_JSONL_LINE_BYTES} 字节）"
            )
        if isinstance(raw_line, str):
            line = raw_line.rstrip("\r\n")
        else:
            line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
        output_line = line
        if line.strip():
            try:
                item = json.loads(line.removeprefix("\ufeff"))
            except json.JSONDecodeError:
                pass
            else:
                if mapping is None and isinstance(item, dict) and item.get("type") == "session_meta":
                    meta = item.get("payload")
                    if isinstance(meta, dict) and isinstance(meta.get("cwd"), str):
                        mapping = _CodexProjectMapping(meta["cwd"], target_project_path)
                if mapping is not None:
                    mapping.rewrite_context(item)
                _rewrite_cwd_values(item, target_project_path, mapping)
                output_line = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        encoded = (output_line + "\n").encode("utf-8")
        if written + len(encoded) > max_output_bytes:
            raise ValueError("项目重映射后的会话文件超过迁移包大小上限")
        if len(pending) + len(encoded) > 256 * 1024:
            if pending:
                target.write(bytes(pending))
                pending.clear()
            target.write(encoded)
        else:
            pending.extend(encoded)
        written += len(encoded)
    if pending:
        target.write(bytes(pending))
    return written


class _CodexProjectMapping:
    """Map one rollout's workspace without editing command output or ordinary chat text."""

    def __init__(self, source: str, target: str):
        self.target = target
        self.path_type = PureWindowsPath if PureWindowsPath(source).drive else PurePosixPath
        self.source = self.path_type(source)
        self.enabled = self.source.is_absolute() and self.source != self.source.parent
        target_path = PureWindowsPath(target) if PureWindowsPath(target).drive else PurePosixPath(target)
        self.to_posix = self.path_type is PureWindowsPath and not isinstance(target_path, PureWindowsPath)
        self.target_uri = target_path.as_uri() if target_path.is_absolute() else ""
        self.source_uri = self.source.as_uri() if self.enabled else ""
        flags = re.IGNORECASE if self.path_type is PureWindowsPath else 0
        self.root = re.compile(re.escape(str(self.source)) + r"(?=[\\/]|<|$)", flags)

    def map_uri(self, value: str) -> str:
        if not self.source_uri or not self.target_uri:
            return value
        prefix = value[:len(self.source_uri)]
        suffix = value[len(self.source_uri):]
        if suffix and not suffix.startswith("/"):
            return value
        if prefix == self.source_uri or (
            self.path_type is PureWindowsPath and prefix.casefold() == self.source_uri.casefold()
        ):
            return self.target_uri.rstrip("/") + suffix if suffix else self.target_uri
        return value

    def _text(self, value: str, *, retained: bool = False) -> str:
        # Generated environment blocks contain XML path fields. Retained user
        # references can also begin with the original absolute file path.
        if not self.enabled:
            return value
        if retained and self.root.match(value):
            suffix = value[len(str(self.source)):]
            if self.to_posix:
                # Preserve any following prose, including code samples with backslashes.
                path, newline, rest = suffix.partition("\n")
                suffix = path.replace("\\", "/") + newline + rest
            return self.target + suffix
        if "<" in value:
            return self.root.sub(
                lambda match: self.target if match.start() and value[match.start() - 1] == ">" else match[0], value,
            )
        return value

    def rewrite_context(self, item):
        if not self.enabled or not isinstance(item, dict):
            return
        kind = item.get("type")
        payload = item.get("payload")
        if not isinstance(payload, dict):
            return
        if kind == "event_msg" and payload.get("type") == "item_completed":
            event = payload.get("item")
            if isinstance(event, dict) and isinstance(event.get("path"), str):
                event["path"] = self.map_uri(event["path"])
        if kind == "compacted":
            retained = payload.get("retained_context")
            if isinstance(retained, dict) and isinstance(retained.get("user_messages"), list):
                for msg in retained["user_messages"]:
                    if isinstance(msg, dict) and isinstance(msg.get("text"), str):
                        msg["text"] = self._text(msg["text"], retained=True)
            messages = payload.get("replacement_history")
        elif kind == "response_item":
            messages = [payload]
        else:
            return
        if isinstance(messages, list):
            for msg in messages:
                if not isinstance(msg, dict) or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                    continue
                for part in msg["content"]:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        if kind == "compacted" or "<environment_context>" in part["text"]:
                            part["text"] = self._text(part["text"], retained=kind == "compacted")


def _rewrite_cwd_values(value: Any, target_project_path: str, mapping=None) -> None:
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if key == "cwd" and isinstance(item, str):
                value[key] = mapping.map_uri(item) if mapping and item.startswith("file://") else target_project_path
            elif mapping and mapping.enabled and key == "runtime_workspace_roots" and isinstance(item, list):
                value[key] = [
                    target_project_path if isinstance(path, str) and mapping.path_type(path) == mapping.source else path
                    for path in item
                ]
            elif mapping and key == "filesystem" and isinstance(item, str):
                value[key] = mapping._text(item)
            else:
                _rewrite_cwd_values(item, target_project_path, mapping)
    elif isinstance(value, list):
        for item in value:
            _rewrite_cwd_values(item, target_project_path, mapping)


def _record_files(record: SessionRecord, *, include_support_files: bool = True):
    yield record.source_path
    if record.provider == "codex":
        yield from (child.source_path for child in record.codex_auxiliary)
    if include_support_files and record.provider == "claude":
        support_dir = record.source_path.with_suffix("")
        if support_dir.is_dir():
            yield from _iter_local_files(support_dir)


def _iter_local_claude_session_files(projects_root: Path):
    projects_root = _absolute_lexical_path(projects_root)
    if not _local_directory_is_safe(projects_root):
        return
    try:
        with os.scandir(projects_root) as projects:
            for project_entry in projects:
                if not _safe_local_child_name(project_entry.name):
                    continue
                project_dir = projects_root / project_entry.name
                if not _local_directory_is_safe(project_dir):
                    continue
                try:
                    with os.scandir(project_dir) as entries:
                        for entry in entries:
                            if not entry.name.endswith(".jsonl") or not _safe_local_child_name(entry.name):
                                continue
                            path = project_dir / entry.name
                            try:
                                _validate_local_source_file(path, projects_root)
                                yield path
                            except (OSError, ValueError):
                                continue
                except OSError:
                    continue
    except OSError:
        return


def _iter_local_files(root: Path):
    root = _absolute_lexical_path(root)
    if not _local_directory_is_safe(root):
        return
    try:
        walker = os.walk(root, onerror=lambda _error: None)
        for dirpath, dirnames, filenames in walker:
            current_dir = Path(dirpath)
            safe_dirnames: list[str] = []
            for dirname in dirnames:
                child = current_dir / dirname
                if not _safe_local_child_name(dirname) or not _local_directory_is_safe(child):
                    continue
                try:
                    child.resolve(strict=True).relative_to(root.resolve(strict=True))
                except (OSError, ValueError):
                    continue
                safe_dirnames.append(dirname)
            dirnames[:] = safe_dirnames
            for filename in filenames:
                if not _safe_local_child_name(filename):
                    continue
                path = current_dir / filename
                try:
                    _validate_local_source_file(path, root)
                    yield path
                except (OSError, ValueError):
                    continue
    except OSError:
        return


def _remote_record_files(sftp, record: SessionRecord, *, include_support_files: bool = True):
    if not record.remote_path:
        return
    yield record.remote_path
    if record.provider == "codex":
        yield from (child.remote_path for child in record.codex_auxiliary)
    if include_support_files and record.provider == "claude":
        support_dir = record.remote_path[:-6] if record.remote_path.endswith(".jsonl") else record.remote_path
        yield from (
            path
            for path, _attr in _remote_walk_files(
                sftp,
                support_dir,
                suffix="",
                limit=MAX_REMOTE_SESSION_FILES,
            )
        )


def _safe_destination(root: Path, relative_path: str) -> Path:
    pure = _validated_portable_relative_path(relative_path)
    lexical_root = _absolute_lexical_path(root)
    target = lexical_root / Path(*pure.parts)
    resolved_root = lexical_root.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    if resolved_target != resolved_root and resolved_root not in resolved_target.parents:
        raise ValueError(f"目标路径越界: {relative_path}")
    return target


def _validate_provider_session_path(provider: str, relative_path: str) -> None:
    """Restrict package writes to provider-owned session subtrees."""
    pure = _validated_portable_relative_path(relative_path)
    expected_root = {"claude": "projects", "codex": "sessions"}.get(provider)
    if (
        expected_root is None
        or len(pure.parts) < 2
        or pure.parts[0] != expected_root
    ):
        raise ValueError(f"不支持的 {provider} 会话路径: {relative_path}")


def _validated_portable_relative_path(relative_path: str) -> PurePosixPath:
    text = str(relative_path or "")
    if (
        not text
        or text != text.strip()
        or "\\" in text
        or ":" in text
        or any(ord(char) < 32 for char in text)
    ):
        raise ValueError(f"不安全的相对路径: {relative_path}")
    windows_path = PureWindowsPath(text)
    if windows_path.is_absolute() or windows_path.drive or windows_path.root:
        raise ValueError(f"不安全的 Windows 路径: {relative_path}")
    pure = PurePosixPath(text)
    if (
        pure.is_absolute()
        or not pure.parts
        or pure.as_posix() != text
        or any(not _safe_portable_path_component(part) for part in pure.parts)
    ):
        raise ValueError(f"不安全的相对路径: {relative_path}")
    return pure


def _safe_portable_path_component(part: str) -> bool:
    if part in {"", ".", ".."} or part.endswith((" ", ".")):
        return False
    base = part.split(".", 1)[0].rstrip(" .").upper()
    reserved = {"CON", "PRN", "AUX", "NUL"}
    reserved.update(f"COM{number}" for number in range(1, 10))
    reserved.update(f"LPT{number}" for number in range(1, 10))
    return base not in reserved


def _safe_local_child_name(name: str) -> bool:
    text = str(name or "")
    return (
        text not in {"", ".", ".."}
        and "/" not in text
        and "\\" not in text
        and "\x00" not in text
    )


def _safe_remote_destination(root: str, relative_path: str) -> str:
    pure = _validated_portable_relative_path(relative_path)
    target = posixpath.normpath(posixpath.join(root, *pure.parts))
    root_normalized = posixpath.normpath(root)
    if target != root_normalized and not target.startswith(root_normalized.rstrip("/") + "/"):
        raise ValueError(f"目标路径越界: {relative_path}")
    return target


def _remote_relative_to_home(path: str, home: str) -> str:
    raw_path = str(path or "")
    raw_home = str(home or "")
    if "\\" in raw_path or "\x00" in raw_path or "\\" in raw_home or "\x00" in raw_home:
        raise ValueError(f"远端路径格式不安全: {path}")
    normalized_path = posixpath.normpath(raw_path)
    normalized_home = posixpath.normpath(raw_home)
    if normalized_home == "/":
        return normalized_path.lstrip("/")
    prefix = normalized_home.rstrip("/") + "/"
    if normalized_path.startswith(prefix):
        return normalized_path[len(prefix):]
    raise ValueError(f"远端路径不在会话目录内: {path}")


def _safe_remote_child_name(name: str) -> bool:
    text = str(name or "")
    return (
        text not in {"", ".", ".."}
        and "/" not in text
        and "\\" not in text
        and "\x00" not in text
    )


def _remote_lstat(sftp, path: str, *, fallback_attr=None):
    lstat_method = getattr(sftp, "lstat", None)
    if callable(lstat_method):
        try:
            return lstat_method(path)
        except Exception as exc:
            if ssh_manager._is_not_found_error(exc):
                return None
            raise
    if fallback_attr is not None:
        return fallback_attr
    try:
        return sftp.stat(path)
    except Exception as exc:
        if ssh_manager._is_not_found_error(exc):
            return None
        raise


def _remote_attr_is_link(attr) -> bool:
    mode = getattr(attr, "st_mode", None)
    return bool(mode is not None and stat.S_ISLNK(mode))


def _remote_source_root(home: str, provider: str) -> str:
    source_root_name = {"claude": "projects", "codex": "sessions"}.get(provider)
    if source_root_name is None:
        raise ValueError(f"不支持的会话来源: {provider}")
    return posixpath.normpath(posixpath.join(home, source_root_name))


def _remote_path_is_within(path: str, root: str) -> bool:
    normalized_path = posixpath.normpath(path)
    normalized_root = posixpath.normpath(root)
    return normalized_path == normalized_root or normalized_path.startswith(normalized_root.rstrip("/") + "/")


def _validate_remote_source_file(sftp, path: str, source_root: str):
    normalized_path = posixpath.normpath(str(path or ""))
    normalized_root = posixpath.normpath(str(source_root or ""))
    if (
        "\\" in str(path or "")
        or "\x00" in str(path or "")
        or not _remote_path_is_within(normalized_path, normalized_root)
        or normalized_path == normalized_root
    ):
        raise ValueError(f"远端会话源文件越界: {path}")

    # Paramiko SFTP clients always expose lstat.  A small stat-only fallback is
    # kept for lightweight adapters, while real SSH exports take the no-follow
    # path below.
    if not callable(getattr(sftp, "lstat", None)):
        file_attr = sftp.stat(normalized_path)
        mode = getattr(file_attr, "st_mode", None)
        if mode is not None and not stat.S_ISREG(mode):
            raise ValueError(f"远端会话源不是普通文件: {path}")
        return file_attr

    root_attr = _remote_lstat(sftp, normalized_root)
    if root_attr is None or _remote_attr_is_link(root_attr) or not _remote_attr_is_dir(root_attr):
        raise ValueError(f"远端会话源目录不安全: {source_root}")

    relative = posixpath.relpath(normalized_path, normalized_root)
    current = normalized_root
    parts = relative.split("/")
    for part in parts[:-1]:
        if not _safe_remote_child_name(part):
            raise ValueError(f"远端会话源路径不安全: {path}")
        current = posixpath.join(current, part)
        attr = _remote_lstat(sftp, current)
        if attr is None or _remote_attr_is_link(attr) or not _remote_attr_is_dir(attr):
            raise ValueError(f"远端会话源目录包含链接: {current}")

    file_attr = _remote_lstat(sftp, normalized_path)
    if file_attr is None or _remote_attr_is_link(file_attr) or not _remote_attr_is_file(file_attr):
        raise ValueError(f"远端会话源不是普通文件: {path}")
    return file_attr


def _remote_export_file_info(sftp, path: str, home: str, provider: str):
    source_root = _remote_source_root(home, provider)
    info = _validate_remote_source_file(sftp, path, source_root)
    relative = _remote_relative_to_home(path, home)
    _validate_provider_session_path(provider, relative)
    return relative, info


def _validate_open_remote_source(sftp, path: str, source, expected_attr) -> None:
    if not callable(getattr(sftp, "lstat", None)):
        return
    current_attr = _remote_lstat(sftp, path)
    if current_attr is None or _remote_attr_is_link(current_attr) or not _remote_attr_is_file(current_attr):
        raise ValueError(f"远端会话源在导出期间变得不安全: {path}")
    opened_stat = getattr(source, "stat", None)
    if not callable(opened_stat):
        return
    opened_attr = opened_stat()
    if _remote_attr_is_link(opened_attr) or not _remote_attr_is_file(opened_attr):
        raise ValueError(f"远端会话源不是普通文件: {path}")
    expected_inode = getattr(expected_attr, "st_ino", None)
    current_inode = getattr(current_attr, "st_ino", None)
    opened_inode = getattr(opened_attr, "st_ino", None)
    if (
        expected_inode is not None
        and current_inode is not None
        and opened_inode is not None
        and not (expected_inode == current_inode == opened_inode)
    ):
        raise ValueError(f"远端会话源在导出期间发生变化: {path}")


def _remote_path_prefixes(path: str) -> list[str]:
    normalized = posixpath.normpath(path)
    absolute = normalized.startswith("/")
    current = "/" if absolute else ""
    result: list[str] = []
    for part in normalized.split("/"):
        if not part:
            continue
        current = posixpath.join(current, part) if current else part
        result.append(current)
    return result


def _prepare_remote_import_destination(sftp, root: str, destination: str) -> bool:
    root = posixpath.normpath(str(root or ""))
    destination = posixpath.normpath(str(destination or ""))
    if (
        not root
        or "\\" in root
        or "\x00" in root
        or not _remote_path_is_within(destination, root)
        or destination == root
    ):
        raise ValueError(f"远端会话目标路径越界: {destination}")

    for current in _remote_path_prefixes(posixpath.dirname(destination)):
        attr = _remote_lstat(sftp, current)
        if attr is None:
            if not _remote_path_is_within(current, root):
                raise ValueError(f"远端会话根目录的父目录不存在: {current}")
            try:
                sftp.mkdir(current)
            except Exception as exc:
                raise ValueError(f"无法创建远端会话目录: {current}") from exc
            try:
                sftp.chmod(current, 0o700)
            except Exception:
                pass
            attr = _remote_lstat(sftp, current)
        if attr is None or _remote_attr_is_link(attr) or not _remote_attr_is_dir(attr):
            raise ValueError(f"远端会话目录包含链接或不是目录: {current}")

    destination_attr = _remote_lstat(sftp, destination)
    if destination_attr is None:
        return False
    if _remote_attr_is_link(destination_attr) or not _remote_attr_is_file(destination_attr):
        raise ValueError(f"远端会话目标不是普通文件: {destination}")
    return True


def _commit_remote_temp_file(sftp, temp_path: str, destination: str, *, overwrite: bool) -> bool:
    if overwrite:
        ssh_manager._replace_remote_file(sftp, temp_path, destination)
        return True
    try:
        # SFTP v3 rename is create-if-absent; unlike posix-rename it must not
        # replace an existing destination, closing the initial-check race.
        sftp.rename(temp_path, destination)
        return True
    except Exception:
        destination_attr = _remote_lstat(sftp, destination)
        if destination_attr is not None:
            try:
                sftp.remove(temp_path)
            except Exception:
                pass
            if _remote_attr_is_link(destination_attr) or not _remote_attr_is_file(destination_attr):
                raise ValueError(f"远端会话目标在提交时变得不安全: {destination}")
            return False
        raise


def _safe_archive_path(archive_path: str) -> None:
    pure = _validated_portable_relative_path(archive_path)
    if not pure.parts or pure.parts[0] != "files":
        raise ValueError(f"不支持的包内路径: {archive_path}")


def _package_file_info(
    bundle: zipfile.ZipFile,
    session: dict[str, Any],
    file_entry: dict[str, Any],
    source_bytes: int,
) -> tuple[zipfile.ZipInfo, int]:
    archive_path = str(file_entry.get("archive_path") or "")
    _safe_archive_path(archive_path)
    relative_path = str(file_entry.get("relative_path") or "")
    file_limit = _package_file_limit(
        str(session.get("provider") or "").lower(), relative_path, 0,
        main=file_entry.get("main") is True and relative_path == session.get("relative_path"),
    )
    try:
        info = bundle.getinfo(archive_path)
    except KeyError as e:
        raise ValueError(f"会话迁移包缺少文件: {archive_path}") from e
    if info.is_dir():
        raise ValueError(f"会话迁移包条目不是文件: {archive_path}")
    # Count original ZIP sizes independently of expanded or shortened cwd values.
    budget_size = bundle.budget_size(info) if isinstance(bundle, _PreparedBundle) else info.file_size
    if not 0 <= info.file_size <= file_limit or source_bytes + budget_size > MAX_PACKAGE_TOTAL_BYTES:
        raise ValueError(f"会话迁移包文件过大: {archive_path}")
    return info, file_limit


def _validate_local_import_destination(root: Path, destination: Path) -> bool:
    root = _absolute_lexical_path(root)
    destination = _absolute_lexical_path(destination)
    try:
        relative_parent = destination.parent.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"本地会话目标路径越界: {destination}") from exc

    current = root
    for part in ((), *relative_parent.parts):
        if part:
            current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"无法检查本地会话目录: {current}") from exc
        if not stat.S_ISDIR(info.st_mode) or _path_is_link_or_reparse(current, info):
            raise ValueError(f"本地会话目录包含链接或重解析点: {current}")

    try:
        destination_info = destination.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"无法检查本地会话目标: {destination}") from exc
    if (
        not stat.S_ISREG(destination_info.st_mode)
        or _path_is_link_or_reparse(destination, destination_info)
    ):
        raise ValueError(f"本地会话目标不是普通文件: {destination}")
    return True


def _prepare_local_import_parent(root: Path, destination: Path) -> bool:
    existed = _validate_local_import_destination(root, destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    return _validate_local_import_destination(root, destination) or existed


def _commit_local_temp_file(temp_path: Path, destination: Path, *, overwrite: bool) -> bool:
    if overwrite:
        replace_with_retry(temp_path, destination)
        return True
    try:
        os.link(temp_path, destination)
    except FileExistsError:
        temp_path.unlink(missing_ok=True)
        return False
    temp_path.unlink(missing_ok=True)
    return True


def _write_local_bytes_atomic(
    destination: Path,
    data: bytes,
    *,
    root: Path,
    overwrite: bool,
) -> bool:
    _prepare_local_import_parent(root, destination)
    tmp_path = temp_path_for(destination)
    try:
        with tmp_path.open("xb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        _validate_local_import_destination(root, destination)
        return _commit_local_temp_file(tmp_path, destination, overwrite=overwrite)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _copy_package_file_atomic(
    bundle: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
    *,
    root: Path,
    overwrite: bool,
    source_mtime=None,
) -> bool:
    _prepare_local_import_parent(root, destination)
    tmp_path = temp_path_for(destination)
    try:
        with bundle.open(info, "r") as source, tmp_path.open("xb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        _restore_rollout_mtime(tmp_path, source_mtime)
        _validate_local_import_destination(root, destination)
        return _commit_local_temp_file(tmp_path, destination, overwrite=overwrite)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _copy_rewritten_package_file_atomic(
    bundle: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
    target_project_path: str,
    *,
    root: Path,
    overwrite: bool,
    max_output_bytes: int,
    source_mtime=None,
) -> int | None:
    _prepare_local_import_parent(root, destination)
    tmp_path = temp_path_for(destination)
    try:
        with bundle.open(info, "r") as source, tmp_path.open("xb") as target:
            written = _copy_rewritten_jsonl_stream(
                source,
                target,
                target_project_path,
                max_output_bytes=max_output_bytes,
            )
            target.flush()
            os.fsync(target.fileno())
        _restore_rollout_mtime(tmp_path, source_mtime)
        _validate_local_import_destination(root, destination)
        if not _commit_local_temp_file(tmp_path, destination, overwrite=overwrite):
            return None
        return written
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class _RemoteSessionWriter:
    """Check adapters reporting byte counts while accepting Paramiko's None."""

    def __init__(self, target):
        self.target = target

    def write(self, data: bytes) -> None:
        count = self.target.write(data)
        if count is not None and count != len(data):
            raise OSError("远端会话写入不完整，已取消提交")


def _verify_remote_session_temp(sftp, temp_path: str, expected_size: int) -> None:
    # Always check after close, including for buffered writes that reported success.
    attr = _remote_lstat(sftp, temp_path)
    if attr is None or _remote_attr_is_link(attr) or not _remote_attr_is_file(attr):
        raise OSError("远端会话临时文件缺失或不是普通文件，已取消提交")
    if getattr(attr, "st_size", None) != expected_size:
        raise OSError("远端会话临时文件大小不符，已取消提交")


def _copy_package_file_to_remote(
    sftp,
    bundle: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: str,
    *,
    root: str,
    overwrite: bool,
    file_mode: int | None = None,
    source_mtime=None,
) -> bool:
    _prepare_remote_import_destination(sftp, root, destination)
    temp_path = f"{destination}.tmp.{uuid.uuid4().hex}"
    try:
        with bundle.open(info, "r") as source, sftp.open(temp_path, "wb") as target:
            shutil.copyfileobj(source, _RemoteSessionWriter(target))
        _verify_remote_session_temp(sftp, temp_path, info.file_size)
        _restore_rollout_mtime(temp_path, source_mtime, sftp=sftp)
        if file_mode is not None:
            try:
                sftp.chmod(temp_path, file_mode)
            except Exception:
                pass
        _prepare_remote_import_destination(sftp, root, destination)
        if not _commit_remote_temp_file(sftp, temp_path, destination, overwrite=overwrite):
            return False
        if file_mode is not None:
            try:
                sftp.chmod(destination, file_mode)
            except Exception:
                pass
        return True
    except Exception:
        try:
            sftp.remove(temp_path)
        except Exception:
            pass
        raise


def _copy_rewritten_package_file_to_remote(
    sftp,
    bundle: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: str,
    target_project_path: str,
    *,
    root: str,
    overwrite: bool,
    max_output_bytes: int,
    file_mode: int | None = None,
    source_mtime=None,
) -> int | None:
    _prepare_remote_import_destination(sftp, root, destination)
    temp_path = f"{destination}.tmp.{uuid.uuid4().hex}"
    try:
        with bundle.open(info, "r") as source, sftp.open(temp_path, "wb") as target:
            written = _copy_rewritten_jsonl_stream(
                source,
                _RemoteSessionWriter(target),
                target_project_path,
                max_output_bytes=max_output_bytes,
            )
        _verify_remote_session_temp(sftp, temp_path, written)
        _restore_rollout_mtime(temp_path, source_mtime, sftp=sftp)
        if file_mode is not None:
            try:
                sftp.chmod(temp_path, file_mode)
            except Exception:
                pass
        _prepare_remote_import_destination(sftp, root, destination)
        if not _commit_remote_temp_file(sftp, temp_path, destination, overwrite=overwrite):
            return None
        if file_mode is not None:
            try:
                sftp.chmod(destination, file_mode)
            except Exception:
                pass
        return written
    except Exception:
        try:
            sftp.remove(temp_path)
        except Exception:
            pass
        raise


def _write_remote_bytes_atomic(
    sftp,
    destination: str,
    data: bytes,
    *,
    root: str,
    overwrite: bool,
    file_mode: int | None = None,
) -> bool:
    _prepare_remote_import_destination(sftp, root, destination)
    temp_path = f"{destination}.tmp.{uuid.uuid4().hex}"
    try:
        with sftp.open(temp_path, "wb") as handle:
            handle.write(data)
        if file_mode is not None:
            try:
                sftp.chmod(temp_path, file_mode)
            except Exception:
                pass
        _prepare_remote_import_destination(sftp, root, destination)
        if not _commit_remote_temp_file(sftp, temp_path, destination, overwrite=overwrite):
            return False
        if file_mode is not None:
            try:
                sftp.chmod(destination, file_mode)
            except Exception:
                pass
        return True
    except Exception:
        try:
            sftp.remove(temp_path)
        except Exception:
            pass
        raise


def _read_manifest(bundle: zipfile.ZipFile) -> dict[str, Any]:
    _ensure_unique_package_entries(bundle, {"manifest.json"})
    try:
        info = bundle.getinfo("manifest.json")
    except KeyError as e:
        raise ValueError("会话迁移包缺少 manifest.json") from e
    if info.is_dir():
        raise ValueError("会话迁移包 manifest 不是文件")
    if info.file_size > MAX_MANIFEST_BYTES:
        raise ValueError("会话迁移包 manifest 过大")
    try:
        manifest = json.loads(bundle.read(info).decode("utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError("会话迁移包 manifest 损坏") from e
    if not isinstance(manifest, dict) or manifest.get("format") != PACKAGE_FORMAT:
        raise ValueError("不是 API切换器会话迁移包")
    if manifest.get("version") != PACKAGE_VERSION:
        raise ValueError(f"不支持的会话迁移包版本: {manifest.get('version')}")
    if not isinstance(manifest.get("sessions"), list):
        raise ValueError("会话迁移包格式不完整")
    _ensure_unique_package_entries(bundle, {
        str(entry.get("archive_path")) for session in manifest["sessions"]
        if isinstance(session, dict) and isinstance(session.get("files"), list)
        for entry in session["files"] if isinstance(entry, dict)
    })
    return manifest


def _ensure_unique_package_entries(bundle: zipfile.ZipFile, names: set[str]) -> None:
    counts: dict[str, int] = {}
    for info in bundle.infolist():
        if info.filename in names:
            counts[info.filename] = counts.get(info.filename, 0) + 1
    duplicates = sorted(name for name, count in counts.items() if count > 1)
    if duplicates:
        raise ValueError("会话迁移包包含重复关键条目: " + ", ".join(duplicates))


def _read_codex_index(codex_home: Path) -> dict[str, dict[str, Any]]:
    index_path = codex_home / "session_index.jsonl"
    try:
        index_info = index_path.lstat()
    except OSError:
        return {}
    if not stat.S_ISREG(index_info.st_mode) or _path_is_link_or_reparse(index_path, index_info):
        return {}
    result: dict[str, dict[str, Any]] = {}
    try:
        with index_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("id"):
                    result[str(item["id"])] = item
    except OSError:
        return {}
    return result


def _read_remote_codex_index(sftp, codex_home: str) -> dict[str, dict[str, Any]]:
    index_path = posixpath.join(codex_home, "session_index.jsonl")
    index_attr = _remote_lstat(sftp, index_path)
    if index_attr is None or _remote_attr_is_link(index_attr) or not _remote_attr_is_file(index_attr):
        return {}
    return _parse_codex_index_text(_remote_read_text(sftp, index_path, missing_ok=True))


def _parse_codex_index_text(text: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for line in str(text or "").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("id"):
            result[str(item["id"])] = item
    return result


def _codex_thread_id(meta: dict[str, Any]) -> str:
    # Some workers and forks retain the session-level id alongside a distinct
    # thread_id. Use the thread identity for grouping and index restoration.
    explicit = _codex_id(meta.get("thread_id")) or _codex_id(meta.get("id"))
    if explicit:
        return explicit
    # A fork can retain its parent's session_id even when it is a user thread.
    source = meta.get("source")
    if (
        _codex_id(meta.get("forked_from_id")) or _codex_id(meta.get("parent_thread_id"))
        or meta.get("thread_source") == "subagent" or source == "subagent"
        or (isinstance(source, dict) and source.get("subagent") is not None)
    ):
        return ""
    return _codex_id(meta.get("session_id"))


@contextmanager
def _open_codex_import_file(home, path, sftp):
    """Never follow a redirected index or an existing rollout during recovery."""
    if sftp is None:
        info = _validate_local_source_file(path, home)
        opener = _open_validated_local_source(path, home, info)
    else:
        info = _validate_remote_source_file(sftp, path, home)
        opener = sftp.open(path, "rb")
    with opener as source:
        if (getattr(info, "st_nlink", None) or 1) > 1:
            raise ValueError("Codex 会话或索引存在多个硬链接")
        if sftp is not None:
            _validate_open_remote_source(sftp, path, source, info)
        yield source


def _known_codex_index_ids(home, sftp, wanted) -> set[str]:
    # Scan the complete append-only index. The SSH preview truncates large
    # files, which would mistake later titles for missing records.
    if sftp is None:
        path = home / "session_index.jsonl"
        if not _validate_local_import_destination(home, path):
            return set()
    else:
        path = posixpath.join(home, "session_index.jsonl")
        if not _prepare_remote_import_destination(sftp, home, path):
            return set()
    ids = set()
    with _open_codex_import_file(home, path, sftp) as source:
        while raw := source.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1):
            if len(raw) > MAX_REWRITE_JSONL_LINE_BYTES:
                raise ValueError("Codex 会话索引单行过大，无法安全核对")
            try:
                item = json.loads(raw.decode("utf-8-sig", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and (key := _codex_id(item.get("id"))) in wanted:
                ids.add(key)
                if len(ids) == len(wanted):
                    break
    return ids


class _CodexFileComparison:
    """Compare the import byte stream, including project rewrites, without a temp copy."""
    def __init__(self, existing):
        self.existing = existing

    def write(self, data):
        if self.existing.read(len(data)) != data:
            raise ValueError("目标会话已变化")


_REMOTE_CODEX_INDEX_APPEND_LOCK = threading.RLock()


def _finish_codex_index(bundle, home, candidates, project_path, *, sftp=None) -> int:
    if not candidates:
        return 0
    pending = {}
    retries = {_codex_id(session.get("session_id")) for session, _, _, skipped in candidates if skipped}
    known = _known_codex_index_ids(home, sftp, retries) if retries else set()
    remaining = MAX_PACKAGE_TOTAL_BYTES
    # Give a newly imported main file precedence over a skipped copy of it.
    repaired = set()
    for session, info, path, skipped in sorted(candidates, key=lambda item: item[3]):
        key = _codex_id(session.get("session_id"))
        if not key or key in known or key in pending:
            continue
        if skipped:
            if info.file_size > remaining:
                continue
            remaining -= info.file_size
        with bundle.open(info) as source:
            meta = _codex_header(source)
        thread_id = _codex_thread_id(meta)
        # Legacy files without a thread ID used their file stem as the index
        # key. A retry must also pass the byte-for-byte comparison below.
        if thread_id and thread_id != key:
            continue
        if skipped and not thread_id and key != _posix_stem(str(session.get("relative_path", ""))):
            continue
        if skipped:
            try:
                with _open_codex_import_file(home, path, sftp) as existing, bundle.open(info) as source:
                    comparison = _CodexFileComparison(existing)
                    if project_path:
                        _copy_rewritten_jsonl_stream(
                            source, comparison, project_path,
                            max_output_bytes=min(MAX_PACKAGE_FILE_BYTES, MAX_PACKAGE_TOTAL_BYTES),
                        )
                    else:
                        _copy_binary_stream(source, comparison, info.file_size)
                    if existing.read(1):
                        continue
            except (ValueError, OSError):
                continue  # An unrelated or inaccessible file cannot authorize repair.
            repaired.add(key)
        pending[key] = session

    if pending:
        # Recovery may take time. Recheck before append so an intervening
        # import or a title edited by the user takes precedence.
        lock = _CODEX_INDEX_APPEND_LOCK if sftp is None else _REMOTE_CODEX_INDEX_APPEND_LOCK
        with lock:
            existing_ids = _known_codex_index_ids(home, sftp, pending)
            missing = [item for key, item in pending.items() if key not in existing_ids]
            if missing:
                if sftp is None:
                    _update_codex_index(home, missing)
                else:
                    _update_remote_codex_index(sftp, home, missing)
                return len(repaired - existing_ids)
    return 0


def _update_codex_index(codex_home: Path, sessions: list[dict[str, Any]]) -> None:
    index_path = codex_home / "session_index.jsonl"
    payload = _codex_index_append_payload(sessions)
    if not payload:
        return
    with _CODEX_INDEX_APPEND_LOCK:
        existed = _prepare_local_import_parent(codex_home, index_path)
        if existed and index_path.stat().st_size:
            payload = b"\n" + payload
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(index_path, flags, 0o600)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("无法追加 Codex 会话索引")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _update_remote_codex_index(sftp, codex_home: str, sessions: list[dict[str, Any]]) -> None:
    index_path = posixpath.join(codex_home, "session_index.jsonl")
    payload = _codex_index_append_payload(sessions)
    if not payload:
        return
    existed = _prepare_remote_import_destination(sftp, codex_home, index_path)
    previous_size = 0
    if existed:
        attr = _remote_lstat(sftp, index_path)
        if attr is None or _remote_attr_is_link(attr) or not _remote_attr_is_file(attr):
            raise OSError("远端 Codex 索引已变更，请重新导入同一迁移包")
        previous_size = attr.st_size
        payload = b"\n" + payload
    with sftp.open(index_path, "ab") as handle:
        written = handle.write(payload)
    # Paramiko returns None. Check the closed file too, allowing other
    # clients to append additional lines in the meantime.
    attr = _remote_lstat(sftp, index_path)
    if (attr is None or _remote_attr_is_link(attr) or not _remote_attr_is_file(attr)
            or attr.st_size < previous_size + len(payload)
            or (written is not None and written != len(payload))):
        raise OSError("远端 Codex 索引写入不完整，请重新导入同一迁移包")
    try:
        sftp.chmod(index_path, 0o600)
    except Exception:
        pass


def _codex_index_append_payload(sessions: list[dict[str, Any]]) -> bytes:
    lines: list[str] = []
    for session in sessions:
        session_id = str(session.get("session_id") or "")
        if not session_id:
            continue
        item = {
            "id": session_id,
            "thread_name": session.get("title") or session.get("summary") or session_id,
            "updated_at": session.get("updated_at") or datetime.now(timezone.utc).isoformat(),
        }
        lines.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
    if not lines:
        return b""
    return ("\n".join(lines) + "\n").encode("utf-8")


def _remote_listdir_attr(sftp, path: str):
    try:
        return list(sftp.listdir_attr(path))
    except Exception:
        return []


def _remote_walk_files(sftp, root: str, suffix: str = "", limit: int = MAX_REMOTE_SESSION_FILES):
    root = posixpath.normpath(str(root or ""))
    root_attr = _remote_lstat(sftp, root)
    if root_attr is None or _remote_attr_is_link(root_attr) or not _remote_attr_is_dir(root_attr):
        return
    pending = deque([(root, root_attr)])
    visited: set[tuple[Any, ...]] = set()
    yielded = 0
    while pending and yielded < limit:
        current, current_attr = pending.popleft()
        identity = _remote_directory_identity(current, current_attr)
        if identity in visited:
            continue
        visited.add(identity)
        for attr in _remote_listdir_attr(sftp, current):
            filename = str(getattr(attr, "filename", "") or "")
            if not _safe_remote_child_name(filename):
                continue
            path = posixpath.normpath(posixpath.join(current, filename))
            if not _remote_path_is_within(path, root):
                continue
            actual_attr = _remote_lstat(sftp, path, fallback_attr=attr)
            if actual_attr is None or _remote_attr_is_link(actual_attr):
                continue
            if _remote_attr_is_dir(actual_attr):
                pending.append((path, actual_attr))
                continue
            if not _remote_attr_is_file(actual_attr):
                continue
            if suffix and not path.endswith(suffix):
                continue
            yielded += 1
            yield path, actual_attr
            if yielded >= limit:
                break


def _remote_directory_identity(path: str, attr) -> tuple[Any, ...]:
    device = getattr(attr, "st_dev", None)
    inode = getattr(attr, "st_ino", None)
    if device is not None and inode is not None:
        return ("inode", int(device), int(inode))
    return ("path", posixpath.normpath(path))


def _remote_attr_is_dir(attr) -> bool:
    mode = getattr(attr, "st_mode", None)
    return bool(mode is not None and stat.S_ISDIR(mode))


def _remote_attr_is_file(attr) -> bool:
    mode = getattr(attr, "st_mode", None)
    return bool(mode is not None and stat.S_ISREG(mode))


def _remote_is_dir(sftp, path: str) -> bool:
    try:
        return stat.S_ISDIR(getattr(sftp.stat(path), "st_mode", 0))
    except Exception:
        return False


def _remote_file_exists(sftp, path: str) -> bool:
    try:
        return stat.S_ISREG(getattr(sftp.stat(path), "st_mode", 0))
    except Exception:
        return False


def _remote_read_text(sftp, path: str, missing_ok: bool = False, max_bytes: int = MAX_REMOTE_PARSE_BYTES) -> str:
    try:
        with sftp.open(path, "rb") as handle:
            try:
                raw = handle.read(max_bytes + 1)
            except TypeError:
                raw = handle.read()
    except Exception:
        if missing_ok:
            return ""
        raise
    if isinstance(raw, str):
        return raw
    return bytes(raw[:max_bytes]).decode("utf-8-sig", errors="replace")


def _posix_stem(path: str) -> str:
    name = posixpath.basename(str(path or ""))
    return name.rsplit(".", 1)[0] if "." in name else name


def _remote_file_time_iso(attr) -> str:
    try:
        timestamp = float(getattr(attr, "st_mtime", 0) or 0)
        if timestamp > 0:
            return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    except Exception:
        pass
    return datetime.now(timezone.utc).isoformat()
