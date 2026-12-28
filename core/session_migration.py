"""Local Claude Code and Codex session discovery and migration."""
from __future__ import annotations

import hashlib
import heapq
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
import zlib
from copy import copy
from collections import OrderedDict, deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from core.atomic_io import replace_with_retry, temp_path_for
from core import codex_history, codex_local_history, profile_manager, remote_config, session_archives, session_clients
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
    tuple[tuple | None, tuple[SessionRecord, ...], dict[tuple, _CodexThread | SessionRecord]],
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
    codex_preview: tuple[int, bytes] | None = field(default=None, repr=False, compare=False)
    # Local-only observations used when a newer format supersedes an older log.
    _conversion_sources: tuple[tuple[Path, tuple], ...] = field(default=(), repr=False, compare=False)

    @property
    def codex_child_count(self) -> int:
        return sum(record.codex_is_child and not record.codex_is_copy for record in self.codex_auxiliary)

    @property
    def codex_copy_count(self) -> int:
        return sum(record.codex_is_copy for record in self.codex_auxiliary)

    def to_manifest(self) -> dict[str, Any]:
        # A worker contributes a file, never a second title, preview or index row.
        data = {f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith(("codex_", "_"))}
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
    summary_follows_title: bool = False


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
    last_event_at: str = ""


@dataclass(frozen=True)
class SessionImportResult:
    session_count: int
    file_count: int
    skipped_existing: int
    skipped_invalid: int
    repaired_indexes: int = 0
    recovered_codex_count: int = 0
    extended_codex_count: int = 0
    conflicting_codex_count: int = 0
    extended_worker_count: int = 0
    conflicting_worker_count: int = 0
    unchanged_codex_count: int = 0
    archived_codex_count: int = 0
    archive_count: int = 0
    archive_path: str = ""
    revision_count: int = 0
    identical_archive_count: int = 0
    existing_client_count: int = 0
    indexed_codex_count: int = 0
    pending_codex_count: int = 0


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
    last_event_at: str = ""
    invalid_group_count: int = 0
    archived_codex_count: int = 0
    existing_codex_count: int = 0
    revision_count: int = 0
    identical_archive_count: int = 0
    existing_client_count: int = 0
    codex_conversations: tuple[tuple[str, str, str, str], ...] = ()


def default_claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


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
        return (provider, str(relative).replace("\\", "/"), _export_source_stamp(info))
    except OSError:
        return None


def _local_codex_sources(codex_home):
    home = _absolute_lexical_path(codex_home)
    for path, info in _iter_validated_local_files(home / "sessions", metadata_only=True):
        if path.name.endswith(codex_history.ROLLOUT_SUFFIXES):
            relative = path.relative_to(home).as_posix()
            yield ("codex", relative, _export_source_stamp(info)), (path, info)


def _local_session_snapshot(provider: str, claude_home: Path, codex_home: Path):
    provider = str(provider or "all").lower()
    parts = []
    claude_sources = {}
    codex_sources = {}
    if provider in {"all", "claude"}:
        projects_dir = Path(claude_home) / "projects"
        if _local_directory_is_safe(projects_dir):
            for path in sorted(_iter_local_claude_session_files(projects_dir)):
                signature = _session_file_signature(path, claude_home, "claude")
                if signature is not None:
                    parts.append(signature)
                    claude_sources[signature] = path
    if provider in {"all", "codex"}:
        codex_home = Path(codex_home)
        index_signature = _session_file_signature(codex_home / "session_index.jsonl", codex_home, "codex-index")
        if index_signature is not None:
            parts.append(index_signature)
        codex_sources.update(_local_codex_sources(codex_home))
        parts.extend(sorted(codex_sources))
    return tuple(parts), claude_sources, codex_sources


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
    client_homes: dict[str, Path] | None = None,
) -> list[SessionRecord]:
    """Return conversations newest first, with Codex worker rollouts folded by default."""
    provider = (provider or "all").lower()
    if ssh_name:
        return list_remote_sessions(ssh_name, provider, include_codex_auxiliary=include_codex_auxiliary)

    if provider in session_clients.LOCAL:
        result = session_clients.discover((provider,), client_homes)
    else:
        records = _list_core_sessions(provider, claude_home, codex_home, include_codex_auxiliary)
        # An explicit pair of sandbox roots must not pull in the user's other clients.
        if provider != "all" or (client_homes is None and (claude_home or codex_home)):
            return records
        providers = tuple(key for key in session_clients.LOCAL if client_homes is None or key in client_homes)
        result = session_clients.discover(providers, client_homes)
        result.extend(records)
    result.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
    return result


def _list_core_sessions(provider, claude_home, codex_home, include_codex_auxiliary):
    claude_home = claude_home or default_claude_home()
    codex_home = codex_home or default_codex_home()
    cache_key = _local_session_cache_key(provider, claude_home, codex_home)
    signature, claude_sources, codex_sources = _local_session_snapshot(provider, claude_home, codex_home)
    with _LOCAL_SESSION_CACHE_LOCK:
        cached = _LOCAL_SESSION_CACHE.get(cache_key)
        previous = cached[2] if cached else {}
        # A failed preview may simply be a file locked by a writer. Retry it
        # even when the directory and file timestamps have not changed.
        if cached and cached[0] == signature and len(previous) == len(claude_sources) + len(codex_sources):
            _LOCAL_SESSION_CACHE.move_to_end(cache_key)
            return _session_view(cached[1], include_codex_auxiliary)

    records: list[SessionRecord] = []
    previews = {}
    if provider in {"all", "claude"}:
        records.extend(_list_claude_sessions(claude_home, claude_sources, previous, previews))
    if provider in {"all", "codex"}:
        index = _read_codex_index(codex_home)
        if index is None:
            # Keep the expensive previews, but retry a locked title index on
            # the next refresh even if its size and modification time match.
            signature = None
        records.extend(_list_codex_sessions(
            codex_home, sources=codex_sources, previous=previous, previews=previews, index=index or {},
        ))

    records = sorted(records, key=lambda item: item.updated_at or item.created_at, reverse=True)
    with _LOCAL_SESSION_CACHE_LOCK:
        _LOCAL_SESSION_CACHE.pop(cache_key, None)
        _LOCAL_SESSION_CACHE[cache_key] = (signature, tuple(records), previews)
        while len(_LOCAL_SESSION_CACHE) > LOCAL_SESSION_CACHE_MAX_ENTRIES:
            _LOCAL_SESSION_CACHE.popitem(last=False)
    return _session_view(records, include_codex_auxiliary)


def list_remote_sessions(
    ssh_name: str, provider: str = "all", *, include_codex_auxiliary: bool = False,
) -> list[SessionRecord]:
    """Return Claude Code and/or Codex sessions from an SSH server."""
    provider = (provider or "all").lower()
    if provider in session_clients.LOCAL:
        raise ValueError("该工具目前仅支持本机迁移包，请在源电脑导出。")
    profile, client = _connect_ssh(ssh_name)
    claude_home, codex_home = _remote_session_homes(client, profile, {provider})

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


class _CodexExportGroups(dict):
    """Remember explicit copy selections even if the user also selected a live thread."""

    def __init__(self):
        super().__init__()
        self.copies: set[str] = set()
        self.known_ids: set[str] = set()


def codex_export_groups(records, keys: set[str]) -> dict[str, tuple[str, ...]]:
    """Freeze the worker paths shown under each selected conversation, excluding copies."""
    groups = _CodexExportGroups()
    for record in records:
        for item in (record, *getattr(record, "codex_auxiliary", ())):
            if getattr(item, "provider", "") == "codex":
                groups.known_ids.add(_codex_id(getattr(item, "session_id", "")).lower())
            if item.key in keys and getattr(item, "codex_is_copy", False):
                groups.copies.add(item.key)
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


class _CodexPreviewReader:
    """Fingerprint only the bounded preview used for grouping, before any compaction."""

    def __init__(self, source, expected=None):
        self.source = source
        self.expected = expected
        self.size = 0
        self.digest = hashlib.sha256()

    def _observe(self, data):
        if self.expected is None:
            self.digest.update(data)
            self.size += len(data)
        elif self.size < self.expected[0]:
            part = memoryview(data)[:self.expected[0] - self.size]
            self.digest.update(part)
            self.size += len(part)
            if not data or (self.size == self.expected[0] and self.digest.digest() != self.expected[1]):
                raise SessionSourceChangedError("Codex 会话内容或子任务归属在选择后发生变化，请刷新后重新导出")
        return data

    def readline(self, size):
        return self._observe(self.source.readline(size))

    def read(self, size):
        return self._observe(self.source.read(size))


def _selected_codex_records(
    keys: set[str], codex_home: Path | str, *, ssh_name: str = "", sftp=None, catalog=None,
) -> list[SessionRecord]:
    """Re-read selected headers so a stale UI snapshot cannot attach an unrelated file."""
    prefix = f"ssh:{ssh_name}:codex:" if ssh_name else "codex:"
    if sftp is not None and len(keys) > MAX_REMOTE_SESSION_FILES:
        raise ValueError("选择的远端会话过多，请分批导出")
    index = (
        _read_remote_codex_index(sftp, str(codex_home)) if sftp is not None
        else _read_codex_index(Path(codex_home)) or {}
    )
    threads = []
    for key in sorted(keys):
        relative = key[len(prefix):]
        try:
            _validate_provider_session_path("codex", relative)
            if not relative.endswith(codex_history.ROLLOUT_SUFFIXES):
                continue
            if sftp is None:
                home = Path(codex_home)
                path = home / relative
                root = home / "sessions"
                info = _validate_local_source_file(path, root)
                with _open_validated_local_source(path, root, info) as source:
                    thread = _read_codex_thread(source, path, relative, info, index, "", True)
            else:
                path = posixpath.join(str(codex_home), relative)
                _, info = _remote_export_file_info(sftp, path, str(codex_home), "codex")
                with sftp.open(path, "rb") as source:
                    _validate_open_remote_source(sftp, path, source, info)
                    thread = _read_codex_thread(source, path, relative, info, index, ssh_name, True)
        except (codex_history.HistoryError, SessionSourceChangedError):
            raise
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


def _export_selection(keys, codex_home, codex_groups, list_records, *, provider="all", ssh_name="", sftp=None,
                      claude_home=None):
    """Resolve a logical selection once, keeping only explicitly selected duplicate files."""
    prefix = (f"ssh:{ssh_name}:" if ssh_name else "") + "codex:sessions/"
    codex_keys = {key for key in keys if key.startswith(prefix)} if provider in {"all", "codex"} else set()
    other_keys = keys - codex_keys
    selected = []
    catalog = None
    rollouts = _CodexRollouts(codex_home, sftp)
    explicit_copies = getattr(codex_groups, "copies", set())
    if (other_keys and sftp is not None and claude_home
            and all(key.startswith(f"ssh:{ssh_name}:claude:projects/") for key in other_keys)):
        selected.extend(_selected_remote_claude_records(sftp, claude_home, ssh_name, other_keys))
    elif other_keys:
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
        # A selection is a logical conversation. Codex can rotate its file
        # after the list has been displayed, including for a selected worker.
        key_prefix = prefix.removesuffix("sessions/")
        remap = rollouts.current_keys((codex_keys | members) - explicit_copies, key_prefix)
        if remap and catalog is not None:
            # A direct caller may still hold the predecessor's key. The new
            # catalog lists workers only under its successor, never a copy.
            successors = {remap[key] for key in codex_keys if key in remap}
            latest_groups = codex_export_groups(catalog, successors)
            if latest_groups:
                for key in codex_keys:
                    if remap.get(key) in latest_groups:
                        expected.setdefault(key, set()).update(latest_groups[remap[key]])
                members = set().union(*expected.values())
                # Include the newly discovered workers in the rotation check.
                rechecked = rollouts.current_keys((codex_keys | members) - explicit_copies, key_prefix)
                if any(rechecked.get(key) != remap.get(key) for key in codex_keys):
                    raise SessionSourceChangedError("选择期间 Codex 分页发生变化，请刷新后重新导出")
                remap = rechecked
        if rollouts.watched and isinstance(codex_groups, _CodexExportGroups):
            # Check new native IDs only. Ultra can start another worker after
            # the list was displayed, even if the main page did not rotate.
            owners = {}
            for root in codex_keys - explicit_copies:
                for key in (root, *expected.get(root, ())):
                    ids = codex_history.rollout_ids(PurePosixPath(key).name)
                    if ids:
                        owners[ids[0]] = root
            for root, thread, relative in rollouts.new_workers(rollouts.active.items(), codex_groups.known_ids, owners):
                expected.setdefault(root, set()).add(key_prefix + relative)
                members.add(key_prefix + relative)
                rollouts.watched.add(thread)
        if remap:
            def latest(key):
                return remap.get(key, key)
            codex_keys = {latest(key) for key in codex_keys}
            members = {latest(key) for key in members}
            expected = {latest(key): {latest(child) for child in children} for key, children in expected.items()}
            keys = other_keys | codex_keys
        roots = _selected_codex_records(
            codex_keys | members, codex_home, ssh_name=ssh_name, sftp=sftp, catalog=catalog,
        )
        confirmed = codex_export_groups(roots, codex_keys)
        if any(not children.issubset(confirmed.get(root, ())) for root, children in expected.items()):
            raise SessionSourceChangedError("Codex 子任务已缺失或归属发生变化，请刷新列表后重新导出")
        selected.extend(roots)
    selected.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
    found = {item.key for item in _session_view(selected, True)}
    return selected, sorted(keys - found), rollouts


def _local_rollout_names(root: Path):
    """Index names only. A failed listing must not look like an empty home."""
    root = _absolute_lexical_path(root)
    try:
        root.lstat()
    except FileNotFoundError:
        return
    pending = [root]
    while pending:
        directory = pending.pop()
        if not _local_directory_is_safe(directory):
            raise SessionSourceChangedError("无法安全核对本机 Codex 目录，请检查权限或目录链接")
        try:
            directory.resolve(strict=True).relative_to(root.resolve(strict=True))
            with os.scandir(directory) as contents:
                for item in contents:
                    if not _safe_local_child_name(item.name):
                        continue
                    if item.is_dir(follow_symlinks=False):
                        child = directory / item.name
                        if not _path_is_link_or_reparse(child, item.stat(follow_symlinks=False)):
                            pending.append(child)
                        continue
                    ids = codex_history.rollout_ids(item.name)
                    if not ids or not item.is_file(follow_symlinks=False):
                        continue
                    # Windows provides these flags with the directory listing.
                    # The file itself is validated again before any read/write.
                    attrs = getattr(item.stat(follow_symlinks=False), "st_file_attributes", 0)
                    if not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        yield directory / item.name, ids
        except (OSError, ValueError) as exc:
            raise SessionSourceChangedError("未能读取完整本机目录，无法核对最新会话") from exc


class _CodexRollouts:
    """Keep filename indexes per transfer. Only open related pages."""

    def __init__(self, home, sftp):
        self.home, self.sftp = home, sftp
        self.active = self.index = None
        self.import_index = None
        self.archived_ids = None
        self.watched = set()

    def _paths(self, directory):
        if self.sftp is None:
            yield from _local_rollout_names(Path(self.home) / directory)
        else:
            folder = posixpath.join(self.home, directory)
            # Name-only scans must not silently stop at the preview limit:
            # directories containing the newest segment are often listed last.
            limit = MAX_REMOTE_SESSION_FILES * 20
            for n, (path, _) in enumerate(_remote_walk_files(
                self.sftp, folder, suffix=codex_history.ROLLOUT_SUFFIXES, names_only=True, limit=limit + 1,
            )):
                if n >= limit:
                    raise SessionSourceChangedError("远端会话过多，无法完整核对最新分页")
                ids = codex_history.rollout_ids(posixpath.basename(path))
                if ids:
                    yield path, ids

    def has_archived_thread(self, bundle, entries):
        # Codex looks up a thread by ID across both directories. Writing an
        # active copy beside an archive can leave the old turns visible.
        # Check the entire family before writing even its first member.
        if self.archived_ids is None:
            self.archived_ids = {logical for _, (logical, _) in self._paths("archived_sessions")}
        if not self.archived_ids:
            return False
        for _, entry in entries:
            if not isinstance(entry, dict):
                continue
            # A user fork may share its parent's session_id but has its own
            # thread ID. A renamed package file still has its header ID.
            link = bundle.links.get(str(entry.get("archive_path") or ""))
            if link and link[0].lower() in self.archived_ids:
                return True
            ids = codex_history.rollout_ids(PurePosixPath(str(entry.get("relative_path") or "")).name)
            if ids and ids[0] in self.archived_ids:
                return True
        return False

    def import_destination(self, destination, exists, thread, link=None):
        """Never write an old page or install a second copy beside a compressed rollout."""
        ids = codex_history.rollout_ids(Path(destination).name)
        if not ids and link and link[0]:
            # Legacy packages can have a nonstandard filename. Look up the
            # exact ID in the header, never its inherited session or parent.
            parsed = codex_history.rollout_ids(f"rollout-{link[0]}.jsonl")
            if parsed and parsed[0] == link[0].lower():
                ids = parsed
        if not ids:
            return destination, exists
        if self.import_index is None:
            self.import_index = {}
            for path, (logical, _) in self._paths("sessions"):
                self.import_index.setdefault(logical, set()).add(path)
        candidates = self.import_index.get(ids[0], set())
        if exists:
            candidates = candidates | {destination}
        if not candidates:
            return destination, False
        if len(candidates) != 1:
            return None, True
        candidate = next(iter(candidates))
        if str(candidate).endswith(".zst"):
            return None, True
        if candidate != destination and (not thread or ids[0] != _codex_id(thread.get("session_id")).lower()):
            return None, True
        return candidate, True

    def still_current(self, destination):
        # A new sibling page can appear without changing the old page's stat.
        ids = codex_history.rollout_ids(Path(destination).name)
        return not ids or {p for p, pair in self._paths("sessions") if pair[0] == ids[0]} == {destination}

    def new_workers(self, paths, known, owners):
        """Do not follow an inherited session ID across a user fork."""
        children = {}
        for path, (logical, _) in paths:
            if logical in known or logical in owners:
                continue
            try:
                with _open_codex_import_file(self.home, path, self.sftp) as raw, codex_history.decoded(
                    raw, str(path),
                ) as stream:
                    header = codex_history.read_header(stream, MAX_REWRITE_JSONL_LINE_BYTES)
            except (OSError, ValueError, EOFError):
                continue
            if not header or _codex_thread_id(header["payload"]).lower() != logical:
                continue
            parent, group = _codex_relationship(header["payload"])
            if parent or group:
                children.setdefault((parent or group).lower(), []).append((logical, path))
        pending = list(owners.items())
        found = set()
        while pending:
            parent, root = pending.pop()
            for thread, path in children.pop(parent, ()):
                if thread in found:
                    raise SessionSourceChangedError("新增的 Codex 子任务已有多个分页，请刷新后重新导出")
                found.add(thread)
                relative = (_relative_to_home(path, self.home) if self.sftp is None
                            else _remote_relative_to_home(path, self.home))
                yield root, thread, relative
                pending.append((thread, root))

    def current_keys(self, keys, prefix):
        wanted = {}
        for key in keys:
            relative = key[len(prefix):]
            ids = codex_history.rollout_ids(PurePosixPath(relative).name)
            if ids:
                _validate_provider_session_path("codex", relative)
                wanted[key] = ids
        if not wanted:
            return {}
        self.active = dict(self._paths("sessions"))
        self.watched = {ids[0] for ids in wanted.values()}
        paths = {}
        for path, ids in self.active.items():
            if ids[0] in self.watched:
                paths.setdefault(ids[0], []).append((path, ids[1]))
        changes = {}
        for key, (logical, physical) in wanted.items():
            children = {}
            locations = {}
            for path, part in paths.get(logical, ()):
                rel = (_relative_to_home(path, self.home) if self.sftp is None
                       else _remote_relative_to_home(path, self.home))
                if part in locations:
                    raise SessionSourceChangedError("Codex 同一分页存在多个文件，请确认来源后刷新")
                locations[part] = prefix + rel
                if part == physical:
                    continue
                with _open_codex_import_file(self.home, path, self.sftp) as raw, codex_history.decoded(raw, rel) as stream:
                    head = codex_history.read_header(stream, MAX_REWRITE_JSONL_LINE_BYTES)
                if not head or _codex_thread_id(head["payload"]).lower() != logical:
                    raise SessionSourceChangedError("无法验证 Codex 新分页的归属，请刷新后重试")
                base = _codex_base_id(head["payload"])
                if base:
                    children.setdefault(base, []).append(part)
            seen = set()
            while physical in children:
                if physical in seen or len(children[physical]) != 1:
                    raise SessionSourceChangedError("Codex 分页存在循环或多个分支，请刷新并重新选择")
                seen.add(physical)
                physical = children[physical][0]
            if physical in locations and locations[physical] != key:
                if not seen and locations[physical].removesuffix(".zst") != key.removesuffix(".zst"):
                    raise SessionSourceChangedError("Codex 会话路径发生变化，请刷新并重新选择")
                changes[key] = locations[physical]
        return changes

    def verify(self):
        if self.watched:
            def selected_paths(items):
                return {p for p, ids in items if ids[0] in self.watched}
            current = dict(self._paths("sessions"))
            if selected_paths(self.active.items()) != selected_paths(current.items()):
                raise SessionSourceChangedError("打包期间 Codex 分页发生变化，请刷新后重新导出")
            new = ((path, ids) for path, ids in current.items() if path not in self.active)
            if any(self.new_workers(new, set(), dict.fromkeys(self.watched))):
                raise SessionSourceChangedError("打包期间 Codex 新增了子任务，请刷新列表后重新导出")

    def __call__(self, rollout_id):
        if self.index is None:
            if self.active is None:
                self.active = dict(self._paths("sessions"))
            self.index = {}
            for pages in (self.active.items(), self._paths("archived_sessions")):
                for path, ids in pages:
                    self.index.setdefault(ids[1], []).append(path)
        matches = self.index.get(rollout_id, ())
        if len(matches) > 1:
            raise codex_history.HistoryError("同一 Codex 历史分段有多个来源，无法安全合并")
        if not matches:
            return None
        path = matches[0]
        name = Path(path).name
        attr = (_validate_local_source_file(path, Path(self.home)) if self.sftp is None
                else _validate_remote_source_file(self.sftp, path, self.home))

        @contextmanager
        def open_segment():
            with _open_codex_import_file(self.home, path, self.sftp) as raw, codex_history.decoded(raw, name) as handle:
                yield handle

        return codex_history.Source(name, open_segment, None if name.endswith(".zst") else attr.st_size)


def _write_compressed(bundle, archive_path, path, home, size, lookup, raw, expected, *, compact, limit):
    # Codex records byte offsets in the decoded JSONL, never in the .zst file.
    # Stage a compressed leaf once, bounded even when a frame has no content size.
    bound = MAX_PACKAGE_TOTAL_BYTES if compact or expected.codex_segmented else limit
    with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES) as decoded:
        with codex_history.decoded(raw, str(path)) as stream:
            if expected.codex_preview:
                stream = _CodexPreviewReader(stream, expected.codex_preview)
            written = _copy_binary_stream(stream, decoded, bound)
        if not written or raw.tell() != size:
            raise SessionSourceChangedError("未完整读取压缩会话，请刷新后重试")
        decoded.seek(0)
        if expected.codex_segmented:
            return _write_paginated(
                bundle, archive_path, path, home, written, lookup, decoded, expected, compact=compact, limit=limit,
            )
        if compact:
            return _write_compact_stream_to_bundle(
                decoded, bundle, archive_path, "codex", max_output_bytes=limit, expected_size=written,
            )
        with _open_package_writer(bundle, archive_path, written) as target:
            shutil.copyfileobj(decoded, target)
        return written, 0, 0


def _write_paginated(bundle, archive_path, path, home, size, lookup, handle, expected, *, sftp=None, compact, limit):
    staged = str(path).endswith(".jsonl.zst")
    source = codex_history.Source(
        Path(path).name, lambda: nullcontext(handle) if staged else _open_codex_import_file(home, path, sftp), size,
    )
    try:
        header = codex_history.read_header(handle, MAX_REWRITE_JSONL_LINE_BYTES)
        if staged:
            handle.seek(0)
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
                    prepared, bundle, archive_path, "codex", max_output_bytes=limit, expected_size=size,
                )
            with _open_package_writer(bundle, archive_path, size) as target:
                shutil.copyfileobj(prepared, target)
            return size, 0, 0
    except codex_history.HistoryError:
        raise
    except (OSError, ValueError, EOFError) as exc:
        raise codex_history.HistoryError("无法完整读取 Codex 分页历史，已取消导出") from exc


def _export_source_stamp(info) -> tuple:
    """Snapshot available stat fields, excluding access time changed by our own reads."""
    return tuple(getattr(info, key, None) for key in (
        "st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_mtime", "st_ctime_ns",
        "st_file_attributes",
    ))


def _optional_export_stamp(path):
    """Remember missing sidecars too. A new file can contain the latest reply."""
    try:
        return _export_source_stamp(path.lstat())
    except FileNotFoundError:
        return None


def _verify_export_sources(snapshots, *, sftp=None) -> None:
    # A long-running export can finish copying the root well before its newest
    # messages land on disk. Check the earliest files last, just before publish.
    for path, expected in reversed(snapshots):
        try:
            if sftp is None:
                current = _optional_export_stamp(path)
            else:
                info = _remote_lstat(sftp, path)
                current = _export_source_stamp(info) if info is not None else None
        except (OSError, ValueError, EOFError) as exc:
            raise SessionSourceChangedError("无法复核会话源文件，已取消导出，请刷新后重试。") from exc
        if current != expected:
            raise SessionSourceChangedError("会话在打包期间发生变化，已取消导出。请等待写入完成后刷新重试。")


def export_sessions(
    output_path: str | Path,
    selected_keys: set[str] | list[str] | tuple[str, ...],
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    content_mode: str = CONTENT_MODE_FULL,
    *,
    codex_groups: dict[str, tuple[str, ...]] | None = None,
    client_homes: dict[str, Path] | None = None,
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
    session_clients.validate_output(output_path.expanduser().resolve(strict=False), client_homes)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    extra = {key for key in keys if key.partition(":")[0] in session_clients.LOCAL}
    selected, skipped_keys, history_lookup = _export_selection(
        keys - extra, codex_home, codex_groups,
        lambda: list_sessions("all", claude_home=claude_home, codex_home=codex_home),
    )
    if extra:
        providers = sorted({key.partition(":")[0] for key in extra})
        found = [item for item in session_clients.discover(providers, client_homes) if item.key in extra]
        if len(found) != len(extra) or {item.key for item in found} != extra:
            raise SessionSourceChangedError("会话已移动、重复或暂时不可读，请刷新后重新选择。")
        # Divergent Gemini backups can share a native session ID and child log
        # directory. Keep both selectable, but never create an ambiguous package.
        gemini_ids = set()
        for item in found:
            if item.provider == "gemini":
                # Gemini's legacy hash and newer project slug can both map to
                # the same destination. The on-disk folder isn't an identity.
                identity = item.session_id.casefold()
                if identity in gemini_ids:
                    raise ValueError("同一 Gemini 会话有不同来源，请只选一个版本，或分开导出。")
                gemini_ids.add(identity)
        selected.extend(found)
        if extra == keys:
            content_mode = CONTENT_MODE_FULL
    if not selected:
        raise ValueError("没有找到可导出的会话")

    manifest_entries: list[dict[str, Any]] = []
    skipped_support_files = 0
    file_count = 0
    total_bytes = 0
    omitted_output_count = 0
    omitted_bytes = 0

    tmp_output = temp_path_for(output_path)
    snapshots = []
    try:
        with _ExportBundle(tmp_output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for index, record in enumerate(selected):
                if record.provider in session_clients.LOCAL:
                    snapshots.append((record.source_path, _export_source_stamp(record.source_path.lstat())))
                    if record.provider == "kimi" and record.source_path.name == "context.jsonl":
                        wire = record.source_path.with_name("wire.jsonl")
                        snapshots.append((wire, _optional_export_stamp(wire)))
                    if record.provider == "opencode" or (
                        record.provider == "zcode" and record.relative_path.startswith("cli/db/")
                    ):
                        # SQLite can append new messages without touching the main file.
                        wal = record.source_path.with_name(record.source_path.name + "-wal")
                        snapshots.append((wal, _optional_export_stamp(wal)))
                    data = session_clients.payload(record, client_homes, snapshots)
                    relative = session_clients.package_path(record.provider, record.key)
                    if len(data) > _package_file_limit(record.provider, relative, total_bytes, main=True):
                        raise ValueError("会话超过迁移包大小限制，请分批导出。")
                    member = f"files/{index}/{relative}"
                    entry = record.to_manifest()
                    entry.update(source_path="", relative_path=relative, size_bytes=len(data), files=[
                        {"relative_path": relative, "archive_path": member, "size": len(data), "main": True},
                    ])
                    bundle.writestr(member, data)
                    manifest_entries.append(entry)
                    total_bytes += len(data)
                    file_count += 1
                    del data
                    continue
                home = _provider_home(record.provider, claude_home, codex_home)
                segments = {r.relative_path: r for r in (record, *record.codex_auxiliary) if r.provider == "codex"}
                entry = record.to_manifest()
                bundle.codex_member = record.provider == "codex"
                if record.provider == "codex":
                    entry["relative_path"] = record.relative_path.removesuffix(".zst")
                entry["files"] = []

                for file_path in _record_files(
                    record,
                    include_support_files=content_mode == CONTENT_MODE_FULL,
                ):
                    is_main = file_path == record.source_path
                    bundle.main_entry = entry if is_main else None
                    try:
                        relative_path, file_info = _local_export_file_info(
                            file_path,
                            home,
                            record.provider,
                        )
                        size = int(file_info.st_size)
                        source_stamp = _export_source_stamp(file_info)
                    except (OSError, ValueError):
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    segment = segments.get(relative_path)
                    if segment and segment.codex_preview and size < segment.size_bytes:
                        raise SessionSourceChangedError("Codex 会话在选择后发生变化，已取消导出，请刷新后重试")
                    compressed = segment is not None and relative_path.endswith(".jsonl.zst")
                    if compressed:
                        relative_path = relative_path.removesuffix(".zst")
                    compact_main = content_mode == CONTENT_MODE_COMPACT and (is_main or record.provider == "codex")
                    output_limit = _package_file_limit(
                        record.provider, relative_path, total_bytes,
                        main=is_main and relative_path == entry["relative_path"],
                    )
                    if output_limit <= 0 or (not compact_main and not compressed and not 0 <= size <= output_limit):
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
                            if not compressed and segment and segment.codex_preview:
                                source = _CodexPreviewReader(source, segment.codex_preview)
                            if compressed:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compressed(
                                    bundle, archive_path, file_path, home, size, history_lookup,
                                    source, segment, compact=compact_main, limit=output_limit,
                                )
                            elif segment and segment.codex_segmented:
                                written_size, file_omitted_count, file_omitted_bytes = _write_paginated(
                                    bundle, archive_path, file_path, home, size, history_lookup,
                                    source, segment, compact=compact_main, limit=output_limit,
                                )
                            elif compact_main:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compact_stream_to_bundle(
                                    source,
                                    bundle,
                                    archive_path,
                                    record.provider,
                                    max_output_bytes=output_limit,
                                    expected_size=size,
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
                    snapshots.append((file_path, source_stamp))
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
        history_lookup.verify()
        _verify_export_sources(snapshots)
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
        last_event_at=_single_event_time(manifest_entries),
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
    session_clients.validate_output(output_path.expanduser().resolve(strict=False), None)
    provider = (provider or "all").lower()
    if provider in session_clients.LOCAL:
        raise ValueError("该工具仅支持本机导出迁移包。")
    profile, client = _connect_ssh(ssh_name)
    if provider == "all":
        for kind in ("claude", "codex"):
            if all(key.startswith(f"ssh:{ssh_name}:{kind}:") for key in keys):
                provider = kind
                break
    claude_home, codex_home = _remote_session_homes(client, profile, {provider})
    output_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_entries: list[dict[str, Any]] = []
    skipped_support_files = 0
    file_count = 0
    total_bytes = 0
    omitted_output_count = 0
    omitted_bytes = 0
    tmp_output = temp_path_for(output_path)
    snapshots = []
    sftp = None
    try:
        sftp = client.open_sftp()
        selected, skipped_keys, history_lookup = _export_selection(
            keys, codex_home, codex_groups, lambda: list_remote_sessions(ssh_name, provider),
            provider=provider, ssh_name=ssh_name, sftp=sftp, claude_home=claude_home,
        )
        if not selected:
            raise ValueError("没有找到可导出的会话")
        with _ExportBundle(tmp_output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for index, record in enumerate(selected):
                home = claude_home if record.provider == "claude" else codex_home
                segments = {r.relative_path: r for r in (record, *record.codex_auxiliary) if r.provider == "codex"}
                entry = record.to_manifest()
                bundle.codex_member = record.provider == "codex"
                if record.provider == "codex":
                    entry["relative_path"] = record.relative_path.removesuffix(".zst")
                entry["source"] = "ssh"
                entry["ssh_name"] = ssh_name
                entry["files"] = []

                for remote_path in _remote_record_files(
                    sftp,
                    record,
                    include_support_files=content_mode == CONTENT_MODE_FULL,
                ):
                    is_main = remote_path == record.remote_path
                    bundle.main_entry = entry if is_main else None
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
                    source_stamp = _export_source_stamp(info)
                    segment = segments.get(relative_path)
                    if segment and segment.codex_preview and size < segment.size_bytes:
                        raise SessionSourceChangedError("Codex 会话在选择后发生变化，已取消导出，请刷新后重试")
                    compressed = segment is not None and relative_path.endswith(".jsonl.zst")
                    if compressed:
                        relative_path = relative_path.removesuffix(".zst")
                    compact_main = content_mode == CONTENT_MODE_COMPACT and (is_main or record.provider == "codex")
                    output_limit = _package_file_limit(
                        record.provider, relative_path, total_bytes,
                        main=is_main and relative_path == entry["relative_path"],
                    )
                    if output_limit <= 0 or (not compact_main and not compressed and not 0 <= size <= output_limit):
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
                            if not compressed and segment and segment.codex_preview:
                                source = _CodexPreviewReader(source, segment.codex_preview)
                            if compressed:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compressed(
                                    bundle, archive_path, remote_path, home, size, history_lookup,
                                    source, segment, compact=compact_main, limit=output_limit,
                                )
                            elif segment and segment.codex_segmented:
                                written_size, file_omitted_count, file_omitted_bytes = _write_paginated(
                                    bundle, archive_path, remote_path, home, size, history_lookup,
                                    source, segment, sftp=sftp, compact=compact_main, limit=output_limit,
                                )
                            elif compact_main:
                                written_size, file_omitted_count, file_omitted_bytes = _write_compact_stream_to_bundle(
                                    source,
                                    bundle,
                                    archive_path,
                                    record.provider,
                                    max_output_bytes=output_limit,
                                    expected_size=size,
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
                    except (SessionSourceChangedError, SessionLineTooLargeError, SessionPackageWriteError,
                            codex_history.HistoryError):
                        raise
                    except Exception:
                        if written_size is not None:
                            raise
                        if is_main:
                            break
                        skipped_support_files += 1
                        continue
                    snapshots.append((remote_path, source_stamp))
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
        history_lookup.verify()
        _verify_export_sources(snapshots, sftp=sftp)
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
        last_event_at=_single_event_time(manifest_entries),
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
    ]
    if len(candidates) < 2:
        return {}
    threads = []
    absent = {}
    preview_bytes = 0
    for number, session in candidates:
        relative = session.get("relative_path")
        declared = _codex_id(session.get("session_id"))
        files = session.get("files")
        if not declared:
            continue
        if not isinstance(relative, str) or not relative.endswith(".jsonl"):
            continue
        if not isinstance(files, list):
            absent[declared] = number
            continue
        mains = [f for f in files if isinstance(f, dict) and f.get("main") is True]
        if len(mains) != 1 or mains[0].get("relative_path") != relative:
            absent[declared] = number
            continue
        try:
            info, _ = _package_file_info(bundle, session, mains[0], preview_bytes)
        except ValueError:
            absent[declared] = number
            continue
        with bundle.open(info) as source:
            meta = _codex_header(source)
            preview_bytes += source.tell()
        thread_id = _codex_thread_id(meta)
        if not thread_id or thread_id != declared:
            continue
        parent, root = _codex_relationship(meta)
        record = SessionRecord(
            key=str(number), provider="codex", session_id=thread_id, title="", summary="",
            source_path=Path(relative), relative_path=relative, size_bytes=info.file_size,
        )
        # Older manifests list the most recent activity first.
        threads.append(_CodexThread(record, thread_id, parent, root, -number, _codex_base_id(meta)))
    # A v1 manifest can list workers as separate main entries. If the package
    # declared their parent but lost its file, keep that family together so
    # the plan skips it. A genuinely standalone export has no such declaration.
    for thread_id in absent.keys() - {t.thread_id for t in threads}:
        number = absent[thread_id]
        missing = SessionRecord(
            key=str(number), provider="codex", session_id=thread_id, title="", summary="",
            source_path=Path(), relative_path="",
        )
        threads.append(_CodexThread(missing, thread_id, "", "", -number))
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


def _existing_codex_root_matches(home, path, sftp, session, *, project=None) -> bool:
    """Do not attach workers to an unrelated file occupying the same path."""
    expected = _codex_id(session.get("session_id"))
    try:
        with _open_codex_import_file(home, path, sftp) as source:
            meta = _codex_header(source)
            if project and (not isinstance(meta.get("cwd"), str) or Path(meta["cwd"]) != Path(project)):
                return False
            return bool(expected) and _codex_thread_id(meta) == expected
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


def _package_histories(bundle, manifest, links=None, projects=None):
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
                if links is not None and header:
                    meta = header["payload"]
                    links[info.filename] = (_codex_thread_id(meta), *_codex_relationship(meta))
                    if projects is not None and isinstance(meta.get("cwd"), str) and len(meta["cwd"]) <= 32767:
                        projects[info.filename] = meta["cwd"]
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
        self.links = {}
        self.projects = {}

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


@dataclass
class _PackagePlan:
    conversations: list = field(default_factory=list)
    file_count: int = 0
    total_bytes: int = 0
    invalid_entries: int = 0
    invalid_groups: int = 0


@contextmanager
def _open_session_package(input_path):
    try:
        with zipfile.ZipFile(input_path, "r") as original:
            yield original
    except (zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError("迁移包损坏，无法通过完整性检查。请重新传输或导出。") from exc


def _verify_session_member(original, info, provider, entry):
    # Reading through EOF lets zipfile check the CRC even for a member whose
    # header was readable. Never decompress unlisted or out-of-budget files.
    if "size" in entry and entry["size"] != info.file_size:
        raise ValueError("迁移包文件长度与清单不一致，请重新导出。")
    if not info.file_size and (entry.get("main") is True or provider == "codex"):
        raise ValueError("迁移包中有空会话文件，请从原机重新导出。")
    tail = _TailWriter(None, info.file_size)
    with original.open(info) as source:
        while block := source.read(256 * 1024):
            tail.write(block)
    if tail.remaining:
        raise ValueError("迁移包文件长度不完整，请重新传输或导出。")
    if str(entry["relative_path"]).lower().endswith(".jsonl"):
        try:
            tail.check(original, info.filename, info.file_size, codex_member=provider == "codex")
        except SessionSourceChangedError as exc:
            raise ValueError("迁移包中的会话末条记录不完整。请在原机等待回复结束后重新导出。") from exc


def _package_plan(bundle, manifest, *, remap=False, remote=False):
    """Check the whole input before writes. Keep unrelated valid groups usable."""
    plan = _PackagePlan()
    mapped = set()
    for session, entries in _package_conversations(bundle, manifest):
        entries = entries or []
        local_only = isinstance(session, dict) and str(session.get("provider")).lower() in session_clients.LOCAL
        if local_only and remote:
            raise ValueError("该包包含仅支持本机的工具。请在目标电脑本机导入，SSH 仅支持 Claude Code 和 Codex CLI。")
        mains = [
            pair for pair in entries if pair[0] is session and isinstance(pair[1], dict)
            and pair[1].get("main") is True
        ]
        checked = []
        size = 0
        try:
            if local_only and len(entries) != 1:
                raise ValueError("该工具每条会话应只有一个数据文件")
            if len(mains) != 1 or mains[0][1].get("relative_path") != session.get("relative_path"):
                raise ValueError("主会话条目缺失或不唯一")
            for owner, entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("文件条目无效")
                info, _ = _package_file_info(bundle, owner, entry, plan.total_bytes + size)
                size += bundle.budget_size(info)
                checked.append((entry, bundle.bundle.getinfo(info.filename)))
        except ValueError:
            if local_only:
                raise
            plan.invalid_groups += 1
            plan.invalid_entries += max(1, len(entries))
            continue
        provider = str(session["provider"]).lower()
        for entry, original_info in checked:
            # Remapping collapses all Claude projects to the same directory.
            name = _remap_relative_path(provider, entry["relative_path"], "/target" if remap else "")
            key = name if remote else os.path.normcase(name)
            if key in mapped:
                if remap and provider == "claude":
                    raise ValueError("多个 Claude 文件会写入同一目标路径。请分项目导入或取消项目映射。")
                raise ValueError("迁移包中的多个文件会写入同一目标路径，请分开导出。")
            mapped.add(key)
            _verify_session_member(bundle.bundle, original_info, provider, entry)
        # Old packages sometimes list a worker before its main conversation.
        root = mains[0]
        ordered = [root, *(pair for pair in entries if pair is not root)]
        plan.conversations.append((session, ordered))
        plan.file_count += len(ordered)
        plan.total_bytes += size
    return plan


@contextmanager
def _prepared_package(input_path, recover_incomplete, *, remap=False, remote=False):
    with _open_session_package(input_path) as original, tempfile.TemporaryDirectory(prefix="asx-history-") as tmp:
        manifest = _read_manifest(original)
        bundle = _PreparedBundle(original)
        bundle.staging = Path(tmp)
        remaining = MAX_PACKAGE_TOTAL_BYTES
        histories = _package_histories(original, manifest, bundle.links, bundle.projects)
        for number, (info, history, limit) in enumerate(histories):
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
        yield bundle, _package_plan(bundle, manifest, remap=remap, remote=remote)


def _extension_stamp(home, path, sftp):
    attr = (_validate_local_source_file(path, home) if sftp is None
            else _validate_remote_source_file(sftp, path, home))
    if (getattr(attr, "st_nlink", None) or 1) != 1:
        raise ValueError("无法确认 Codex 文件身份")
    return tuple(getattr(attr, name, None) for name in (
        "st_size", "st_dev", "st_ino", "st_mtime_ns", "st_mtime", "st_ctime_ns",
    ))


def _is_codex_continuation(staged, old_size, session):
    """The prefix must end between records, never inside the last JSON value."""
    expected = _codex_id(session.get("session_id"))
    ids = codex_history.rollout_ids(PurePosixPath(session["relative_path"]).name)
    if not expected or (ids and ids[0] != expected.lower()):
        return False
    staged.seek(0)
    offset = ordinal = 0
    numbered = False
    while raw := staged.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1):
        if len(raw) > MAX_REWRITE_JSONL_LINE_BYTES or not raw.endswith(b"\n"):
            return False
        if offset < old_size < offset + len(raw):
            return False
        row = json.loads(raw)
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            return False
        if offset == 0:
            meta = row.get("payload")
            if row["type"] != "session_meta" or not isinstance(meta, dict):
                return False
            # session_id alone may be shared by an unrelated fork.
            explicit = {_codex_id(meta.get(key)) for key in ("thread_id", "id")} - {""}
            if explicit != {expected} or codex_history.depends_on_history(row):
                return False
            numbered = "ordinal" in row or meta.get("history_mode") == "paginated"
        elif row["type"] == "session_meta" and offset >= old_size:
            return False
        if numbered and (type(row.get("ordinal")) is not int or row["ordinal"] != ordinal):
            return False
        offset += len(raw)
        ordinal += 1
    return offset >= old_size > 0


def _codex_prefix_matches(staged, size, home, destination, sftp):
    staged.seek(0)
    with _open_codex_import_file(home, destination, sftp) as existing:
        remaining = size
        while remaining:
            block = existing.read(min(remaining, 256 * 1024))
            if not block or block != staged.read(len(block)):
                return False
            remaining -= len(block)
        return not existing.read(1)


def _codex_json_record(raw):
    # Preserve member order and duplicate keys. Numeric spelling is significant:
    # Python's ordinary JSON equality conflates 1, 1.0 and true.
    def number(text):
        return (text,)

    def reject_constant(_):
        raise ValueError("Codex 会话包含非标准 JSON 数值")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=tuple, parse_int=number,
                      parse_float=number, parse_constant=reject_constant)


def _restore_codex_page_prefix(staged, size, session, home, destination, sftp, limit):
    """History.write re-encodes earlier pages. Keep every target byte, including whitespace."""
    name = PurePosixPath(session["relative_path"]).name
    ids = codex_history.rollout_ids(name)
    if not ids or ids[0] != _codex_id(session.get("session_id")).lower():
        return None
    staged.seek(0)
    head = codex_history.read_header(staged, MAX_REWRITE_JSONL_LINE_BYTES)
    if not head or head["payload"].get("history_mode") != "paginated" or codex_history.depends_on_history(head):
        return None
    native_root = sftp is None and codex_local_history.standalone(head, ids[0])
    parent = head["payload"].get("forked_from_id")
    staged.seek(0)
    with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES) as restored:
        # Avoid one SFTP request per JSONL record. Compare in lockstep so that
        # a fork, a missing line or even a changed header rejects the update.
        with _open_codex_import_file(home, destination, sftp) as existing:
            if _copy_binary_stream(existing, restored, size) != size:
                return None
        restored.seek(0)
        while old := restored.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1):
            new = staged.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1)
            if (max(len(old), len(new)) > MAX_REWRITE_JSONL_LINE_BYTES
                    or not old.endswith(b"\n") or not new.endswith(b"\n")):
                return None
            if old == new:
                continue
            if native_root:
                if not codex_local_history.native_equivalent(new, old, ids[0], parent):
                    return None
            elif _codex_json_record(old) != _codex_json_record(new):
                return None
        written = size + _copy_binary_stream(staged, restored, limit - size)
        restored.seek(0)
        staged.seek(0)
        if _copy_binary_stream(restored, staged, written) != written:
            return None
        staged.truncate()
        return written


def _extend_codex_main(bundle, info, session, home, destination, project_path, limit, *, sftp=None,
                       still_current=None, source_project_path=None):
    """Return new size, zero for identical content, or None when unsafe to extend."""
    if info.filename in bundle.recovered or info.file_size > limit:
        return None
    remote = sftp is not None
    temp = f"{destination}.tmp.{uuid.uuid4().hex}" if remote else temp_path_for(destination)
    created = False
    try:
        before = _extension_stamp(home, destination, sftp)
        size = before[0]
        if not isinstance(size, int) or not 0 < size <= limit:
            return None
        # Prepare the exact remapped bytes first. Local writes are staged in
        # the destination directory, SSH uploads use a private local spool.
        with (tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES)
              if remote else temp.open("xb+")) as staged:
            created = not remote
            with bundle.open(info) as source:
                if project_path:
                    written = _copy_rewritten_jsonl_stream(
                        source, staged, project_path, max_output_bytes=limit, source_project_path=source_project_path,
                    )
                else:
                    written = _copy_binary_stream(source, staged, info.file_size)
                    if written != info.file_size:
                        return None
            if staged.tell() != written:
                return None
            if (written < size or not _is_codex_continuation(staged, size, session)
                    or not _codex_prefix_matches(staged, size, home, destination, sftp)):
                written = _restore_codex_page_prefix(staged, size, session, home, destination, sftp, limit)
                if written is None or not _is_codex_continuation(staged, size, session):
                    return None
            if written == size:
                return 0 if _extension_stamp(home, destination, sftp) == before else None
            if remote:
                # Never fall back to moving an active destination out of the way.
                if not callable(getattr(sftp, "posix_rename", None)):
                    return None
                staged.seek(0)
                with sftp.open(temp, "wxb") as upload:
                    created = True
                    sftp.chmod(temp, 0o600)
                    shutil.copyfileobj(staged, _RemoteSessionWriter(upload), 256 * 1024)
                _verify_remote_session_temp(sftp, temp, written)
                # The target may have changed during a long upload, even on
                # servers with only whole-second mtime resolution.
                if not _codex_prefix_matches(staged, size, home, destination, sftp):
                    return None
            else:
                staged.flush()
                os.fsync(staged.fileno())
            temp_stamp = _extension_stamp(home, temp, sftp)
            if temp_stamp[0] != written:
                return None
            if not remote:
                opened = os.fstat(staged.fileno())
                if (opened.st_dev, opened.st_ino) != temp_stamp[1:3]:
                    return None
        # Windows may only finalize our temp's write time on close.
        if still_current is not None and not still_current():
            return None
        if (_extension_stamp(home, temp, sftp)[:3] != temp_stamp[:3]
                or _extension_stamp(home, destination, sftp) != before):
            return None
        if remote:
            sftp.posix_rename(temp, destination)
        else:
            if not _validate_local_import_destination(home, destination):
                return None
            # A locked conversation may receive new replies while we wait.
            # Do not blindly retry replacement after the final stamp check.
            temp.replace(destination)
        created = False
        return written
    except (ValueError, OSError, EOFError, RecursionError):
        return None
    finally:
        if created:
            if remote:
                try:
                    sftp.remove(temp)
                except OSError:
                    pass
            else:
                temp.unlink(missing_ok=True)


def _extension_workers(bundle, session, entries):
    """Follow only unambiguous worker links back to this package's main thread."""
    root = _codex_id(session.get("session_id"))
    if not root or len(entries) < 2:
        return {}
    by_id = {}
    main_found = False
    for owner, entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("archive_path") or "")
        thread, parent, group = bundle.links.get(key, ("", "", ""))
        if owner is session and entry.get("main") is True:
            main_found = thread == root and entry.get("relative_path") == session.get("relative_path")
        elif thread and thread != root:
            by_id[thread] = None if thread in by_id else (key, parent, group)
    if not main_found:
        return {}
    children = {}
    for thread, link in by_id.items():
        if link:
            key, parent, group = link
            # An archived parent may be absent. Never cross a known user fork.
            ancestor = parent if parent == root or parent in by_id else group
            if ancestor:
                children.setdefault(ancestor, []).append((key, thread))
    workers = {}
    pending = [root]
    while pending:
        parent = pending.pop()
        for key, thread in children.pop(parent, ()):
            workers[key] = thread
            pending.append(thread)
    return workers


def _check_client_support(base, dest, content, shared):
    """Reuse only identical orphaned support files and matching project markers."""
    info = _validate_local_source_file(dest, base)
    with _open_validated_local_source(dest, base, info) as fp:
        if shared:
            from core.session_google import _normalized
            existing = fp.read(16385).decode("utf-8-sig").strip()
            if _normalized(existing) != content.decode():
                raise ValueError("Gemini 项目归属已改变，请刷新后重试。")
        elif info.st_size != len(content) or fp.read(len(content) + 1) != content:
            raise ValueError("目标已有不同的会话附属文件，请核对后再导入。")


def _client_import_plan(bundle, plan, project, homes, *, stage=False):
    """Validate every client before any writes. Stage one logical conversation at a time."""
    prepared = {}
    mapped = {}
    checked_kimi = False
    total = plan.total_bytes
    for session, entries in plan.conversations:
        provider = str(session["provider"]).lower()
        if provider not in session_clients.LOCAL:
            continue
        info = bundle.getinfo(entries[0][1]["archive_path"])
        with bundle.open(info) as source:
            base, files = session_clients.restore_files(
                provider, session.get("session_id"), source.read(), project, homes,
            )
        total += max(0, sum(map(len, files.values())) - info.file_size)
        if total > MAX_PACKAGE_TOTAL_BYTES:
            raise ValueError("展开后的会话超过迁移包大小限制，请分批导入。")
        disposition = "native"
        if provider in session_clients.ARCHIVE:
            files, disposition = session_archives.plan(base, provider, files)
        elif provider == "kimi" and project and not checked_kimi:
            from core.session_transcripts import register_kimi_project
            register_kimi_project(base, project, preview=True)
            checked_kimi = True
        group = []
        for index, (name, content) in enumerate(files.items()):
            destination = _safe_destination(base, name)
            shared = provider == "gemini" and destination.name == ".project_root"
            if destination in mapped:
                if not shared or mapped[destination] != content:
                    raise ValueError("多条会话指向同一文件，请分开导入。")
            mapped[destination] = content if shared else None
            existing = _validate_local_import_destination(base, destination)
            if index == 0:
                main_exists = existing
                if existing and disposition == "native":
                    disposition = "existing"
            elif existing and not main_exists:
                _check_client_support(base, destination, content, shared)
            if stage:
                path = bundle.staging / f"client-{len(prepared)}-{len(group)}"
                path.write_bytes(content)
                group.append((destination, path, shared))
        prepared[id(session)] = base, group, disposition
        del files
    return prepared


def _restore_client_group(base, group, disposition, *, kimi_project=""):
    """Never replace an active transcript. Publish the main file last."""
    pending = []
    if kimi_project:
        from core.session_transcripts import register_kimi_project
    for index, (dest, path, shared) in enumerate(group):
        existing = _validate_local_import_destination(base, dest)
        if disposition == "identical":
            if not existing:
                raise ValueError("导入期间原归档已移动，请重新导入。")
            _check_client_support(base, dest, path.read_bytes(), False)
            continue
        if existing:
            if disposition in {"new", "revision"}:
                raise ValueError("导入期间出现新的同名归档，请重新导入。")
            if index == 0:
                if kimi_project:
                    register_kimi_project(base, kimi_project)
                return 0, 0
            _check_client_support(base, dest, path.read_bytes(), shared)
            continue
        pending.append((dest, path))
    created = []
    amount = 0
    try:
        for dest, path in reversed(pending):
            content = path.read_bytes()
            if not _write_local_bytes_atomic(dest, content, root=base, overwrite=False):
                raise FileExistsError("导入期间会话文件已出现，请重试。")
            created.append((dest, _export_source_stamp(dest.lstat())))
            amount += len(content)
        if kimi_project:
            register_kimi_project(base, kimi_project)
    except Exception:
        for dest, stamp in reversed(created):
            try:
                if _export_source_stamp(_validate_local_source_file(dest, base)) == stamp:
                    dest.unlink()
            except (OSError, ValueError):
                pass
        raise
    return len(created), amount


def _codex_conversation(bundle, session, file_entries) -> tuple[str, str, str, str]:
    """Use the validated logical main, including for legacy exports with separate workers."""
    main = file_entries[0][1]["archive_path"]
    return (
        session["relative_path"],
        _codex_id(session.get("session_id")) or bundle.links.get(main, ("",))[0],
        _codex_id(session.get("title")),
        _codex_id(session.get("project_path")) or bundle.projects.get(main, ""),
    )


def _codex_target_directory(value: str | Path) -> Path:
    text = str(value).strip() if isinstance(value, (str, Path)) else ""
    path = Path(text)
    if (not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts
            or any(ord(ch) < 32 for ch in text)):
        raise ValueError("Codex 项目目录必须使用本机绝对路径")
    if os.name == "nt" and any(
        not _safe_portable_path_component(part) or any(c in part for c in '<>:"|?*')
        for part in path.parts[1:] if part != ".."
    ):
        raise ValueError("Codex 项目目录包含无效的路径名称")
    try:
        target = path.resolve()
        if target != path:
            raise ValueError("Codex 项目目录已重定向，请选择真实目录")
        existing = target
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        if not existing.is_dir():
            raise ValueError("Codex 项目路径必须指向目录")
        return target
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法解析 Codex 项目目录") from exc


def _codex_project_targets(bundle, plan, paths) -> dict[str, tuple[str, str]]:
    """Resolve every assignment before publishing any files. A worker inherits its root's target."""
    if paths is None:
        return {}
    if not plan.conversations or any(str(s["provider"]).lower() != "codex" for s, _ in plan.conversations):
        raise ValueError("按对话指定项目目录仅支持纯 Codex 迁移包")
    if not isinstance(paths, dict) or set(paths) != {s["relative_path"] for s, _ in plan.conversations}:
        raise ValueError("请为迁移包中的每条 Codex 主对话各指定一个项目目录")
    targets = {}
    threads = {}
    for session, entries in plan.conversations:
        relative, session_id, _, source = _codex_conversation(bundle, session, entries)
        target = _codex_target_directory(paths[relative])
        if session_id and not _codex_id(session.get("session_id")):
            # Keep the in-memory manifest consistent with the preview for index repair and extension.
            session["session_id"] = session_id
        identifiers = {session_id}
        for _, entry in entries:
            identifiers.add(bundle.links.get(entry["archive_path"], ("",))[0])
            ids = codex_history.rollout_ids(PurePosixPath(entry["relative_path"]).name)
            if ids:
                identifiers.add(ids[0])
        for key in identifiers:
            if key and threads.setdefault(key.casefold(), target) != target:
                raise ValueError("同一个 Codex 线程不能指定不同的项目目录")
        targets[relative] = (str(target), source)
    return targets


def import_sessions(
    input_path: str | Path,
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    overwrite: bool = False,
    target_project_path: str | Path | None = None,
    *,
    recover_incomplete: bool = False,
    extend_codex: bool = False,
    client_homes: dict[str, Path] | None = None,
    codex_project_paths: dict[str, str | Path] | None = None,
) -> SessionImportResult:
    """Restore native sessions or publish individual files in the local archive."""
    if codex_project_paths is not None and target_project_path is not None:
        raise ValueError("按对话指定项目目录不能与统一项目目录同时使用")
    if extend_codex and overwrite:
        raise ValueError("补齐 Codex 对话不能与强制覆盖同时使用")
    extended = conflicts = 0
    extended_workers = worker_conflicts = unchanged = 0
    archived = 0
    claude_home = claude_home or default_claude_home()
    codex_home = codex_home or default_codex_home()
    target_project_text = _normalize_project_path(target_project_path)
    codex_candidates = []
    imported_sessions: set[str] = set()
    file_count = 0
    skipped_existing = 0
    imported_bytes = 0
    source_bytes = 0

    recovered = set()
    target_rollouts = _CodexRollouts(codex_home, None)
    fresh_roots, extensions = {}, set()
    indexed = pending = 0
    archive_count = revision_count = identical_archives = existing_clients = 0
    kimi_target = target_project_text
    with _prepared_package(input_path, recover_incomplete, remap=bool(target_project_text)) as (bundle, plan):
        targets = _codex_project_targets(bundle, plan, codex_project_paths)
        clients = _client_import_plan(bundle, plan, target_project_text, client_homes, stage=True)
        skipped_invalid = plan.invalid_entries
        for session, file_entries in plan.conversations:
            provider = str(session.get("provider") or "").lower()
            if provider in session_clients.LOCAL:
                source_bytes += bundle.getinfo(file_entries[0][1]["archive_path"]).file_size
                base, group, disposition = clients[id(session)]
                count, amount = _restore_client_group(
                    base, group, disposition, kimi_project=kimi_target if provider == "kimi" else "",
                )
                if provider == "kimi":
                    kimi_target = ""
                if count:
                    file_count += count
                    imported_bytes += amount
                    imported_sessions.add(session["relative_path"])
                    archive_count += int(provider in session_clients.ARCHIVE)
                    revision_count += int(disposition == "revision")
                else:
                    skipped_existing += 1
                    identical_archives += int(disposition == "identical")
                    existing_clients += int(disposition in {"existing", "native"})
                continue
            home = _provider_home(provider, claude_home, codex_home)
            group_target, source_project = targets.get(session["relative_path"], (target_project_text, None))
            imported_main = False
            if provider == "codex" and target_rollouts.has_archived_thread(bundle, file_entries):
                archived += 1
                continue
            root_ready = provider != "codex" or len(file_entries) == 1
            workers = _extension_workers(bundle, session, file_entries) if extend_codex and provider == "codex" else {}
            for owner, file_entry in file_entries:
                relative_path = str(file_entry.get("relative_path") or "")
                try:
                    info, file_limit = _package_file_info(bundle, owner, file_entry, source_bytes)
                    relative_path = _remap_relative_path(provider, relative_path, group_target)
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
                thread = session if extend_codex and codex_main else None
                if info.filename in workers:
                    thread = {"session_id": workers[info.filename], "relative_path": relative_path}
                if provider == "codex":
                    destination, destination_exists = target_rollouts.import_destination(
                        destination, destination_exists, thread, bundle.links.get(info.filename),
                    )
                    if destination is None:
                        skipped_existing += 1
                        if codex_main:
                            conflicts += int(extend_codex)
                            break
                        worker_conflicts += int(thread is not None)
                        continue
                if destination_exists and thread:
                    amount = _extend_codex_main(
                        bundle, info, thread, home, destination, group_target,
                        min(file_limit, MAX_PACKAGE_TOTAL_BYTES - imported_bytes),
                        source_project_path=source_project,
                        still_current=lambda path=destination: target_rollouts.still_current(path),
                    )
                    source_bytes += bundle.budget_size(info)
                    if amount is None:
                        skipped_existing += 1
                        if codex_main:
                            conflicts += 1
                            break  # Never attach new workers to a divergent root.
                        worker_conflicts += 1
                        continue
                    if codex_main:
                        root_ready = True
                        codex_candidates.append((session, info, destination, amount == 0))
                        # Only an explicit continuation that passed the full prefix
                        # check may also repair a previously missing or stale index.
                        extensions.add(destination)
                        fresh_roots[destination] = (_codex_id(session.get("session_id")), _optional_export_stamp(destination))
                    if amount:
                        extended += int(codex_main)
                        extended_workers += int(not codex_main)
                        imported_bytes += amount
                        file_count += 1
                    else:
                        unchanged += 1
                        skipped_existing += 1
                    continue
                if destination_exists and not overwrite:
                    if codex_main:
                        root_ready = root_ready or _existing_codex_root_matches(
                            home, destination, None, session, project=group_target if targets else None,
                        )
                        codex_candidates.append((session, info, destination, True))
                    skipped_existing += 1
                    continue
                if imported_bytes + info.file_size > MAX_PACKAGE_TOTAL_BYTES:
                    skipped_invalid += 1
                    continue

                imported_size = info.file_size
                mtime = file_entry.get("source_mtime") if provider == "codex" else None
                if group_target and destination.suffix.lower() == ".jsonl":
                    rewritten_size = _copy_rewritten_package_file_atomic(
                        bundle,
                        info,
                        destination,
                        group_target,
                        source_project_path=source_project,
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
                    if not destination_exists and not overwrite and info.filename not in bundle.recovered:
                        fresh_roots[destination] = (_codex_id(session.get("session_id")), _optional_export_stamp(destination))

            if imported_main:
                key = f"{provider}:{session.get('relative_path', '')}"
                imported_sessions.add(key)

        repaired_indexes = _finish_codex_index(
            bundle, codex_home, codex_candidates, target_project_text, codex_targets=targets,
        )
        if fresh_roots and codex_home == default_codex_home():
            indexed, pending = codex_local_history.rebuild(
                codex_home, fresh_roots, bundle.staging, **({"extensions": extensions} if extensions else {}),
            )

    return SessionImportResult(
        session_count=len(imported_sessions),
        file_count=file_count,
        skipped_existing=skipped_existing,
        skipped_invalid=skipped_invalid,
        repaired_indexes=repaired_indexes,
        indexed_codex_count=indexed,
        pending_codex_count=pending,
        recovered_codex_count=len(recovered),
        extended_codex_count=extended,
        conflicting_codex_count=conflicts,
        extended_worker_count=extended_workers,
        conflicting_worker_count=worker_conflicts,
        unchanged_codex_count=unchanged,
        archived_codex_count=archived,
        archive_count=archive_count,
        archive_path=str(session_clients.archive_root()) if archive_count else "",
        revision_count=revision_count,
        identical_archive_count=identical_archives,
        existing_client_count=existing_clients,
    )


def import_sessions_to_ssh(
    ssh_name: str,
    input_path: str | Path,
    overwrite: bool = False,
    target_project_path: str | Path | None = None,
    *,
    recover_incomplete: bool = False,
    extend_codex: bool = False,
) -> SessionImportResult:
    """Import a local .asxsession package into an SSH server's Claude/Codex folders."""
    if extend_codex and overwrite:
        raise ValueError("补齐 Codex 对话不能与强制覆盖同时使用")
    extended = conflicts = 0
    extended_workers = worker_conflicts = unchanged = 0
    archived = 0
    profile, client = _connect_ssh(ssh_name)
    target_project_text = _normalize_remote_project_path(client, target_project_path)
    codex_candidates = []
    imported_sessions: set[str] = set()
    file_count = 0
    skipped_existing = 0
    imported_bytes = 0
    source_bytes = 0

    sftp = None
    try:
        recovered = set()
        with _prepared_package(
            input_path, recover_incomplete, remap=bool(target_project_text), remote=True,
        ) as (bundle, plan):
            skipped_invalid = plan.invalid_entries
            providers = {str(s["provider"]).lower() for s, _ in plan.conversations}
            claude_home, codex_home = _remote_session_homes(client, profile, providers)
            sftp = client.open_sftp()
            target_rollouts = _CodexRollouts(codex_home, sftp)
            for session, file_entries in plan.conversations:
                provider = str(session.get("provider") or "").lower()
                home = claude_home if provider == "claude" else codex_home
                imported_main = False
                if provider == "codex" and target_rollouts.has_archived_thread(bundle, file_entries):
                    archived += 1
                    continue
                root_ready = provider != "codex" or len(file_entries) == 1
                workers = _extension_workers(bundle, session, file_entries) if extend_codex and provider == "codex" else {}
                for owner, file_entry in file_entries:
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
                    thread = session if extend_codex and codex_main else None
                    if info.filename in workers:
                        thread = {"session_id": workers[info.filename], "relative_path": relative_path}
                    if provider == "codex":
                        destination, destination_exists = target_rollouts.import_destination(
                            destination, destination_exists, thread, bundle.links.get(info.filename),
                        )
                        if destination is None:
                            skipped_existing += 1
                            if codex_main:
                                conflicts += int(extend_codex)
                                break
                            worker_conflicts += int(thread is not None)
                            continue
                    if destination_exists and thread:
                        amount = _extend_codex_main(
                            bundle, info, thread, home, destination, target_project_text,
                            min(file_limit, MAX_PACKAGE_TOTAL_BYTES - imported_bytes), sftp=sftp,
                            still_current=lambda path=destination: target_rollouts.still_current(path),
                        )
                        source_bytes += bundle.budget_size(info)
                        if amount is None:
                            skipped_existing += 1
                            if codex_main:
                                conflicts += 1
                                break  # Never attach new workers to a divergent root.
                            worker_conflicts += 1
                            continue
                        if codex_main:
                            root_ready = True
                            codex_candidates.append((session, info, destination, amount == 0))
                        if amount:
                            extended += int(codex_main)
                            extended_workers += int(not codex_main)
                            imported_bytes += amount
                            file_count += 1
                        else:
                            unchanged += 1
                            skipped_existing += 1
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
        extended_codex_count=extended,
        conflicting_codex_count=conflicts,
        extended_worker_count=extended_workers,
        conflicting_worker_count=worker_conflicts,
        unchanged_codex_count=unchanged,
        archived_codex_count=archived,
    )


def _preview_codex_target(bundle, conversations, ssh_name):
    """Classify groups by name only, without opening target conversations or creating directories."""
    if ssh_name is None:
        return 0, 0
    groups = [entries for s, entries in conversations if str(s["provider"]).lower() == "codex"]
    if not groups:
        return 0, 0
    sftp = None
    archived = existing = 0
    try:
        if ssh_name:
            profile, client = _connect_ssh(ssh_name)
            home = _remote_provider_home(client, profile, "codex")
            sftp = client.open_sftp()
        else:
            home = default_codex_home()
        rollouts = _CodexRollouts(home, sftp)
        for entries in groups:
            if rollouts.has_archived_thread(bundle, entries):
                archived += 1
                continue
            _, main = entries[0]
            relative = main["relative_path"]
            path = _safe_remote_destination(home, relative) if ssh_name else _safe_destination(home, relative)
            # The native filename index covers normal rollouts. Legacy names
            # can additionally occupy their exact nonstandard path.
            exists = False
            if not codex_history.rollout_ids(PurePosixPath(relative).name):
                exists = _remote_lstat(sftp, path) is not None if ssh_name else os.path.lexists(path)
            _, found = rollouts.import_destination(path, exists, None, bundle.links.get(main["archive_path"]))
            existing += int(found)
        return existing, archived
    finally:
        if sftp is not None:
            sftp.close()


def inspect_package(
    input_path: str | Path, *, target_ssh_name: str | None = None, target_project_path: str | Path | None = None,
    client_homes: dict[str, Path] | None = None,
) -> SessionPackageSummary:
    """Check a package. None skips the target check, an empty name selects the local client."""
    with _open_session_package(input_path) as original:
        manifest = _read_manifest(original)
        bundle = _PreparedBundle(original)
        incomplete = {
            info.filename for info, history, _ in _package_histories(original, manifest, bundle.links, bundle.projects)
            if history.missing
        }
        plan = _package_plan(
            bundle, manifest, remap=bool(str(target_project_path or "").strip()), remote=bool(target_ssh_name),
        )
        dispositions = []
        if not target_ssh_name:
            clients = _client_import_plan(bundle, plan, _normalize_project_path(target_project_path), client_homes)
            dispositions = [status for _, _, status in clients.values()]
        existing, archived = _preview_codex_target(bundle, plan.conversations, target_ssh_name)
        incomplete_count = 0
        providers: dict[str, int] = {}
        codex_conversations = []
        project_paths: list[str] = []
        seen_projects: set[str] = set()
        for session, file_entries in plan.conversations:
            provider = str(session.get("provider") or "unknown").lower()
            providers[provider] = providers.get(provider, 0) + 1
            if provider == "codex":
                codex_conversations.append(_codex_conversation(bundle, session, file_entries))
            project_path = str(session.get("project_path") or "")
            if project_path and project_path not in seen_projects:
                project_paths.append(project_path)
                seen_projects.add(project_path)
            if any(e["archive_path"] in incomplete for _, e in file_entries):
                incomplete_count += 1
        return SessionPackageSummary(
            codex_conversations=tuple(codex_conversations),
            invalid_group_count=plan.invalid_groups,
            revision_count=dispositions.count("revision"),
            identical_archive_count=dispositions.count("identical"),
            existing_client_count=dispositions.count("existing"),
            existing_codex_count=existing,
            archived_codex_count=archived,
            incomplete_codex_count=incomplete_count,
            last_event_at=_single_event_time([s for s, _ in plan.conversations]),
            session_count=sum(providers.values()),
            file_count=plan.file_count,
            total_bytes=plan.total_bytes,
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
    expected_size: int | None = None,
) -> tuple[int, int, int]:
    consumed = 0
    written_size = 0
    omitted_output_count = 0
    omitted_bytes = 0
    while True:
        try:
            raw_line = source.readline(MAX_REWRITE_JSONL_LINE_BYTES + 1)
        except (OSError, EOFError) as exc:
            raise SessionSourceChangedError("读取会话源文件时中断，已取消导出，请刷新后重试。") from exc
        if not raw_line:
            break
        if isinstance(raw_line, str):
            raw_line = raw_line.encode("utf-8")
        consumed += len(raw_line)
        if expected_size is not None and consumed > expected_size:
            raise SessionSourceChangedError("会话源文件在导出期间增大，请等待写入完成后重试。")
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
    if expected_size is not None and consumed != expected_size:
        raise SessionSourceChangedError("精简前未完整读取会话源文件，已取消导出，请刷新后重试。")
    return written_size, omitted_output_count, omitted_bytes


def _event_time(value) -> str:
    if isinstance(value, str) and len(value) <= 48:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
    return ""


def _single_event_time(entries) -> str:
    if len(entries) == 1 and isinstance(entries[0], dict):
        return _event_time(entries[0].get("last_event_at"))
    return ""


class _ExportBundle(zipfile.ZipFile):
    main_entry: dict | None = None
    codex_member: bool = False


class _TailWriter:
    """Observe an export stream or validate a package member without buffering the full file."""
    limit = 256 * 1024
    _object_markers = re.compile(rb'\\.?|["{}]')

    def __init__(self, target, size):
        self.target = target
        self.remaining = size
        self.tail = bytearray()
        self.unterminated = 0
        self.object_line = False
        self.depth = 0
        self.quoted = self.escape = False

    def _track_long_object(self, data, start):
        # A nested payload can end with '}' even if the enclosing event was
        # truncated. Count only braces outside strings, including escapes
        # split across chunks, without buffering or re-reading huge outputs.
        start += int(self.escape)
        self.escape = False
        for marker in self._object_markers.finditer(data, start):
            token = marker[0]
            if token == b'"':
                self.quoted = not self.quoted
            elif token == b"\\":
                self.escape = True
            elif not self.quoted and token in (b"{", b"}"):
                self.depth += 1 if token == b"{" else -1

    def write(self, data):
        count = self.target.write(data) if self.target is not None else len(data)
        self.remaining -= len(data)
        if self.remaining < self.limit:
            self.tail.extend(data[self.remaining - self.limit:])
        # Ignore a terminal newline when locating the start of the last
        # record. Its opening brace may be many chunks before the window.
        start = data.rfind(b"\n", 0, -1) + 1
        if start or not self.unterminated:
            self.object_line = data[start:start + 128].lstrip().startswith(b"{")
            self.depth = 0
            self.quoted = self.escape = False
        terminated = data.endswith(b"\n")
        if (self.object_line and not (terminated and self.remaining)
                and (self.depth or self.remaining + len(data) - start > self.limit)):
            self._track_long_object(data, start)
        if terminated:
            self.unterminated = 0
        elif start:
            self.unterminated = len(data) - start
        else:
            self.unterminated += len(data)
        return count

    def check(self, bundle, archive_path, size, *, codex_member=None):
        entry = getattr(bundle, "main_entry", None)
        if codex_member is None:
            codex_member = bundle.codex_member
        _, separator, line = self.tail.rstrip().rpartition(b"\n")
        incomplete = "会话最后一条记录尚未写完，请等待回复结束后重新导出"
        if self.unterminated > self.limit:
            # Recheck only unusually long unterminated JSON objects. Never
            # reread the live source or materialize an unbounded tool result.
            if not self.object_line:
                return
            if self.unterminated > MAX_REWRITE_JSONL_LINE_BYTES:
                raise SessionSourceChangedError("会话末行过长且没有换行，无法确认是否写完，请等待回复结束后重试")
            with bundle.open(archive_path) as saved:
                saved.seek(size - self.unterminated)
                line = saved.read(self.unterminated)
        elif not self.unterminated and not separator and size > self.limit:
            # Keep large newline-terminated results on the single-pass path.
            if codex_member and self.object_line and (self.depth or self.quoted or not line.endswith(b"}")):
                raise SessionSourceChangedError(incomplete)
            return
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            if (self.unterminated or codex_member) and line.lstrip().startswith(b"{"):
                raise SessionSourceChangedError(incomplete)
            return
        if entry is not None and isinstance(row, dict):
            stamp = _event_time(row.get("timestamp"))
            if stamp:
                entry["last_event_at"] = entry["updated_at"] = stamp


@contextmanager
def _open_package_writer(bundle: zipfile.ZipFile, archive_path: str, size: int):
    # ZipFile.open(name, "w") does not know the input size. Reserve the same
    # compression headroom as zipfile does for entries of known length.
    try:
        writer = None
        with bundle.open(archive_path, "w", force_zip64=size * 1.05 > zipfile.ZIP64_LIMIT) as target:
            if isinstance(bundle, _ExportBundle) and (bundle.main_entry is not None or bundle.codex_member):
                writer = _TailWriter(target, size)
                yield writer
            else:
                yield target
        if bundle.getinfo(archive_path).file_size != size:
            raise SessionPackageWriteError("迁移包条目写入长度不符，已取消导出，请检查磁盘空间后重试。")
        if writer is not None:
            writer.check(bundle, archive_path, size)
    except (SessionSourceChangedError, SessionPackageWriteError):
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
    expected_size: int | None = None,
) -> tuple[int, int, int]:
    """Compact before opening the ZIP entry so an oversize result leaves no orphan data."""
    with tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_MAX_MEMORY_BYTES, mode="w+b") as compacted:
        result = _copy_session_jsonl(
            source,
            compacted,
            provider,
            compact=True,
            max_output_bytes=max_output_bytes,
            expected_size=expected_size,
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
        if written != expected_size:
            raise SessionSourceChangedError("未完整读取远端会话源文件，已取消导出，请刷新后重试。")
        staged.seek(0)
        with _open_package_writer(bundle, archive_path, written) as target:
            shutil.copyfileobj(staged, target)
        return written


def _package_file_limit(provider: str, relative_path: str, current_total: int, *, main: bool) -> int:
    """Only a validated Codex session JSONL can use the entire package budget."""
    _validate_provider_session_path(provider, relative_path)
    limit = min(MAX_PACKAGE_FILE_BYTES, MAX_PACKAGE_TOTAL_BYTES - current_total)
    if provider in session_clients.LOCAL:
        return min(limit, MAX_REGULAR_PACKAGE_FILE_BYTES, session_clients.MAX_CLIENT_BYTES)
    if provider == "codex" and main and PurePosixPath(relative_path).suffix.lower() == ".jsonl":
        return limit
    return min(limit, MAX_REGULAR_PACKAGE_FILE_BYTES)


def _require_complete_codex_group(record: SessionRecord, entry: dict[str, Any]) -> None:
    if record.codex_auxiliary and len(entry["files"]) != 1 + len(record.codex_auxiliary):
        raise ValueError("Codex 主对话或关联文件无法完整导出，请检查文件和大小限制。已取消导出，原包不变。")


def _entry_has_main_file(entry: dict[str, Any]) -> bool:
    files = entry.get("files")
    return isinstance(files, list) and any(isinstance(item, dict) and item.get("main") for item in files)


def _list_claude_sessions(claude_home: Path, sources, previous, previews) -> list[SessionRecord]:
    projects_dir = claude_home / "projects"
    if not _local_directory_is_safe(projects_dir):
        return []

    records: list[SessionRecord] = []
    for stamp, path in sources.items():
        try:
            record = previous.get(stamp)
            if record is None:
                _validate_local_source_file(path, projects_dir)
                record = _parse_claude_session(path, claude_home)
            previews[stamp] = record
            records.append(record)
        except Exception:
            continue
    return records


def _list_codex_sessions(codex_home: Path, *, sources=None, previous=None, previews=None, index=None) -> list[SessionRecord]:
    sessions_dir = codex_home / "sessions"
    if not _local_directory_is_safe(sessions_dir):
        return []

    if index is None:
        index = _read_codex_index(codex_home) or {}
    threads: list[_CodexThread] = []
    unavailable: set[str] = set()
    items = sources.items() if sources is not None else _local_codex_sources(codex_home)
    for stamp, (path, info) in items:
        try:
            # Cache the ungrouped preview, never a prior title override or
            # worker assignment. Either may change independently of the file.
            thread = previous.get(stamp) if previous is not None else None
            if thread is None:
                # Metadata scans do not open files. Recheck the complete path
                # immediately before reading, including each parent directory.
                info = _validate_local_source_file(path, sessions_dir)
                with _open_validated_local_source(path, sessions_dir, info) as source:
                    thread = _read_codex_thread(source, path, stamp[1], info, {})
            if previews is not None and _export_source_stamp(info) == stamp[2]:
                previews[stamp] = thread
            threads.append(_apply_codex_index(thread, index))
            if thread.thread_id:
                continue
        except Exception:
            pass
        ids = codex_history.rollout_ids(path.name)
        if ids:
            unavailable.add(ids[0])
    return _group_codex_threads(threads, listed_ids=unavailable)


def _selected_remote_claude_records(sftp, home, ssh_name, keys):
    """Read only selected project files over the existing transfer channel."""
    if len(keys) > MAX_REMOTE_SESSION_FILES:
        raise ValueError("选择的远端会话过多，请分批导出")
    for key in sorted(keys):
        relative = key.removeprefix(f"ssh:{ssh_name}:claude:")
        try:
            parts = _validated_portable_relative_path(relative).parts
            if len(parts) != 3 or parts[0] != "projects" or not parts[2].endswith(".jsonl"):
                continue
            path = posixpath.join(home, *parts)
            _, attr = _remote_export_file_info(sftp, path, home, "claude")
            yield _parse_remote_claude_session(path, home, ssh_name, attr, _remote_read_text(sftp, path))
        except (OSError, EOFError, ValueError):
            continue


def _remote_claude_candidates(sftp, claude_home: str):
    projects_dir = posixpath.join(claude_home, "projects")
    projects_attr = _remote_lstat(sftp, projects_dir)
    if projects_attr is None or not _remote_attr_is_dir(projects_attr) or _remote_attr_is_link(projects_attr):
        return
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
            if _remote_attr_is_file(file_attr) and not _remote_attr_is_link(file_attr):
                yield posixpath.join(project_dir, file_attr.filename), file_attr


def _recent_remote_files(candidates):
    # SFTP directory order is arbitrary. Rank on directory metadata before
    # opening previews, including when the newest file is in the last folder.
    return heapq.nlargest(
        MAX_REMOTE_SESSION_FILES, candidates,
        key=lambda pair: (getattr(pair[1], "st_mtime", None) or 0, pair[0]),
    )


def _list_remote_claude_sessions(sftp, claude_home: str, ssh_name: str) -> list[SessionRecord]:
    records: list[SessionRecord] = []
    for path, listed in _recent_remote_files(_remote_claude_candidates(sftp, claude_home)):
        try:
            attr = _remote_lstat(sftp, path, fallback_attr=listed)
            if not _remote_attr_is_file(attr) or _remote_attr_is_link(attr):
                continue
            records.append(_parse_remote_claude_session(
                path, claude_home, ssh_name, attr, _remote_read_text(sftp, path),
            ))
        except Exception:
            continue
    return records


def _list_remote_codex_sessions(sftp, codex_home: str, ssh_name: str) -> list[SessionRecord]:
    sessions_dir = posixpath.join(codex_home, "sessions")
    index = _read_remote_codex_index(sftp, codex_home)
    threads: list[_CodexThread] = []
    # A fresh worker may belong to a much older rollout. Retain only native
    # filenames for lookups, never paths supplied by a worker's metadata.
    paths: dict[str, list[str]] = {}

    def candidates():
        for path, listed in _remote_walk_files(
            sftp, sessions_dir, suffix=codex_history.ROLLOUT_SUFFIXES, names_only=True,
            limit=MAX_REMOTE_SESSION_FILES * 20 + 1,
        ):
            ids = codex_history.rollout_ids(posixpath.basename(path))
            if ids:
                paths.setdefault(ids[0], []).append(path)
            yield path, listed

    recent = _recent_remote_files(candidates())
    for path, listed in recent:
        try:
            attr = _remote_lstat(sftp, path, fallback_attr=listed)
            if not _remote_attr_is_file(attr) or _remote_attr_is_link(attr):
                continue
            with sftp.open(path, "rb") as source:
                threads.append(_read_codex_thread(
                    source, path, _remote_relative_to_home(path, codex_home), attr, index, ssh_name,
                ))
        except Exception:
            continue
    if len(recent) == MAX_REMOTE_SESSION_FILES:
        _load_remote_codex_parents(
            sftp, codex_home, ssh_name, index, threads, paths, {path for path, _ in recent},
        )
    return _group_codex_threads(threads, listed_ids=paths.keys())


def _load_remote_codex_parents(sftp, home, ssh_name, index, threads, paths, seen):
    """Bound extra reads to one preview window, following only actual ancestors."""
    known = {thread.thread_id for thread in threads}
    pending = deque(threads)
    budget = MAX_REMOTE_SESSION_FILES
    while pending and budget:
        worker = pending.popleft()
        parent = worker.parent_id
        if not parent or (parent not in known and parent.lower() not in paths):
            parent = worker.session_id
        if not parent or parent in known:
            continue
        known.add(parent)
        for path in paths.get(parent.lower(), ()):
            if not budget:
                return
            if path in seen:
                continue
            budget -= 1
            try:
                relative, attr = _remote_export_file_info(sftp, path, home, "codex")
                with sftp.open(path, "rb") as source:
                    thread = _read_codex_thread(source, path, relative, attr, index, ssh_name)
            except (OSError, EOFError, ValueError, codex_history.HistoryError):
                continue
            if thread.thread_id == parent:
                threads.append(thread)
                pending.append(thread)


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


def _read_codex_thread(source, path, relative_path, attr, index, ssh_name="", capture_preview=False):
    with codex_history.decoded(source, relative_path) as stream:
        if capture_preview:
            stream = _CodexPreviewReader(stream)
        thread = _parse_codex_thread(stream, path, relative_path, attr, index, ssh_name)
        if capture_preview and not thread.record.codex_segmented:
            preview = stream.size, stream.digest.digest()
            thread = replace(thread, record=replace(thread.record, codex_preview=preview))
        return thread


def _apply_codex_index(thread, index):
    record = thread.record
    indexed = index.get(record.session_id)
    if not indexed:
        return thread
    title = _clean_text(str(indexed.get("thread_name") or ""))
    if not title or _is_context_message(title):
        title = record.title
    return replace(thread, record=replace(
        record, title=title, summary=title if thread.summary_follows_title else record.summary,
        updated_at=max(str(indexed.get("updated_at") or ""), record.updated_at),
    ))


def _parse_codex_thread(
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

    session_id = thread_id or _posix_stem(relative_path.removesuffix(".zst"))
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
        updated_at=updated_at,
        size_bytes=int(getattr(attr, "st_size", 0) or 0),
        message_count=message_count,
        model=model,
        origin="ssh" if ssh_name else "local",
        ssh_name=ssh_name,
        remote_path=str(path) if ssh_name else "",
        codex_segmented=segmented,
        codex_header_digest=digest,
    )
    thread = _CodexThread(record, thread_id, parent_id, root_id, float(getattr(attr, "st_mtime", 0) or 0),
                          base_id, summary_follows_title=not summary)
    return _apply_codex_index(thread, index)


def _group_codex_threads(threads: list[_CodexThread], *, listed_ids=()) -> list[SessionRecord]:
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
                # An unreadable parent is not an archived parent. It could be
                # a user fork that inherited the original session ID.
                root = None if item.parent_id.lower() in listed_ids else by_id.get(item.session_id)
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
        try:
            chunk = source.read(min(1024 * 1024, expected_size - written + 1))
        except (OSError, EOFError) as exc:
            raise SessionSourceChangedError("读取会话源文件时中断，已取消导出，请刷新后重试。") from exc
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
    for home in (claude_home, codex_home, Path.home() / ".claude", Path.home() / ".codex"):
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
    raw_path = remote_config._remote_dir(profile, provider, client)
    return remote_config._expand_remote_path(client, raw_path)


def _remote_session_homes(client, profile, providers) -> tuple[str, str]:
    """Resolve only clients in this operation, using the same overrides as account sync."""
    def resolve(kind):
        return _remote_provider_home(client, profile, kind) if "all" in providers or kind in providers else ""

    return resolve("claude"), resolve("codex")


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
    source_project_path: str | None = None,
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
                    if source_project_path is not None and isinstance(meta, dict) and not _codex_id(meta.get("cwd")):
                        meta["cwd"] = source_project_path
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


def codex_project_path(value: str) -> str:
    """Compare local Win32 drive paths with or without Codex's extended path prefix."""
    return value[4:] if re.match(r"^(?:\\\\\?\\|//\?/)[A-Za-z]:[\\/]", value) else value


class _CodexProjectMapping:
    """Map one rollout's workspace without editing command output or ordinary chat text."""

    def __init__(self, source: str, target: str):
        self.target = target
        source = codex_project_path(source)
        self.path_type = PureWindowsPath if PureWindowsPath(source).drive else PurePosixPath
        self.source = self.path_type(source)
        self.enabled = self.source.is_absolute() and self.source != self.source.parent
        target_path = PureWindowsPath(target) if PureWindowsPath(target).drive else PurePosixPath(target)
        self.to_posix = self.path_type is PureWindowsPath and not isinstance(target_path, PureWindowsPath)
        self.target_uri = target_path.as_uri() if target_path.is_absolute() else ""
        self.source_uri = self.source.as_uri() if self.enabled else ""
        flags = re.IGNORECASE if self.path_type is PureWindowsPath else 0
        drive = self.path_type is PureWindowsPath and self.source.drive.endswith(":")
        prefix = r"(?:\\\\\?\\|//\?/)?" if drive else ""
        self.root = re.compile(prefix + re.escape(str(self.source)) + r"(?=[\\/]|<|$)", flags)
        # Retained Codex memory uses drive paths in user notes and forward
        # slashes in Markdown links. Match only a complete project prefix.
        self.memory_root = None
        if (self.enabled and self.source.drive.endswith(":") and isinstance(target_path, PureWindowsPath)
                and target_path.is_absolute()):
            alternatives = "|".join(re.escape(path) for path in (str(self.source), self.source.as_posix()))
            self.memory_root = re.compile(r"(?<![\\/])" + prefix + "(?:" + alternatives + r")(?=[\\/]|<|$)", flags)
            self.memory_link_target = target_path.as_posix()

    def _memory_text(self, text, *, links_only=False):
        if not self.memory_root:
            return text if links_only else self._text(text, retained=True)

        def replace(match):
            link = text[max(0, match.start() - 2):match.start()] == "]("
            if links_only and not link:
                return match[0]
            if match.start() and text[match.start()-1] != ">" and text[match.end():match.end()+1] not in ("/", "\\"):
                return match[0]
            if ".." in text[match.end():match.end()+4096] and re.match(
                r"[^)\n\r]*?[\\/]\.\.(?=[\\/]|[)\s]|$)", text[match.end():match.end()+4096],
            ):
                return match[0]
            return self.memory_link_target if "/" in match[0] else self.target

        return self.memory_root.sub(replace, text)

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
        if retained and (match := self.root.match(value)):
            suffix = value[match.end():]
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

    def _map_file_reference(self, part):
        """Map an attachment on its own first line, keeping the rest of the prompt intact."""
        if not isinstance(part, dict) or part.get("text_elements"):
            return
        text = part.get("text")
        if not isinstance(text, str) or not (match := self.root.match(text)):
            return
        first, sep, rest = text.partition("\n")
        path = first.removesuffix("\r")
        suffix = path[match.end():]
        if not suffix.startswith(("/", "\\")) or re.search(r'[\x00-\x1f<>:"|?*]', suffix):
            return
        if ".." in self.path_type(suffix).parts or not re.search(r"\.[\w-]{1,16}$", suffix):
            return
        if self.to_posix:
            suffix = suffix.replace("\\", "/")
        part["text"] = self.target + suffix + first[len(path):] + sep + rest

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
            if isinstance(event, dict) and event.get("type") == "UserMessage" and isinstance(event.get("content"), list):
                for part in event["content"]:
                    if isinstance(part, dict) and part.get("type") == "text":
                        self._map_file_reference(part)
        if kind == "compacted":
            retained = payload.get("retained_context")
            if isinstance(retained, dict):
                for field in ("user_messages", "assistant_messages"):
                    if isinstance(retained.get(field), list):
                        for msg in retained[field]:
                            if isinstance(msg, dict) and isinstance(msg.get("text"), str) and not msg.get("text_elements"):
                                msg["text"] = self._memory_text(msg["text"], links_only=field == "assistant_messages")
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
                        if kind == "response_item" and part.get("type") == "input_text":
                            self._map_file_reference(part)
                        if not part.get("text_elements") and (kind == "compacted" or "<environment_context>" in part["text"]):
                            part["text"] = (self._memory_text(part["text"]) if kind == "compacted"
                                            else self._text(part["text"]))


def _rewrite_cwd_values(value: Any, target_project_path: str, mapping=None) -> None:
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if key == "cwd" and isinstance(item, str):
                value[key] = mapping.map_uri(item) if mapping and item.startswith("file://") else target_project_path
            elif mapping and mapping.enabled and key == "runtime_workspace_roots" and isinstance(item, list):
                value[key] = [
                    target_project_path if isinstance(path, str) and mapping.path_type(codex_project_path(path)) == mapping.source else path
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
    for path, _ in _iter_validated_local_files(root):
        yield path


def _iter_validated_local_files(root: Path, *, metadata_only=False):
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
                    if metadata_only:
                        # Parent directories have already been checked by the
                        # walker. A cache hit only needs this leaf's identity.
                        info = path.lstat()
                        if stat.S_ISREG(info.st_mode) and not _path_is_link_or_reparse(path, info):
                            yield path, info
                    else:
                        yield path, _validate_local_source_file(path, root)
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
    if session_clients.valid_member(provider, relative_path):
        return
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
    source_project_path: str | None = None,
) -> int | None:
    _prepare_local_import_parent(root, destination)
    tmp_path = temp_path_for(destination)
    try:
        with bundle.open(info, "r") as source, tmp_path.open("xb") as target:
            written = _copy_rewritten_jsonl_stream(
                source,
                target,
                target_project_path,
                source_project_path=source_project_path,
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


def _read_codex_index(codex_home: Path) -> dict[str, dict[str, Any]] | None:
    """An absent index is normal. A transient read failure must not be cached."""
    index_path = codex_home / "session_index.jsonl"
    try:
        index_info = index_path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    if not stat.S_ISREG(index_info.st_mode) or _path_is_link_or_reparse(index_path, index_info):
        return {}
    result: dict[str, dict[str, Any]] = {}
    try:
        with index_path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("id"):
                    result[str(item["id"])] = item
    except OSError:
        return None
    return result


def _read_remote_codex_index(sftp, codex_home: str) -> dict[str, dict[str, Any]]:
    index_path = posixpath.join(codex_home, "session_index.jsonl")
    index_attr = _remote_lstat(sftp, index_path)
    if index_attr is None or _remote_attr_is_link(index_attr) or not _remote_attr_is_file(index_attr):
        return {}
    # Names are appended and the last complete record for an ID wins. Read
    # one extra byte so a record starting exactly at the cutoff is retained.
    size = int(getattr(index_attr, "st_size", 0) or 0)
    if size <= MAX_REMOTE_PARSE_BYTES:
        return _parse_codex_index_text(_remote_read_text(
            sftp, index_path, missing_ok=True, max_bytes=MAX_REMOTE_PARSE_BYTES,
        ))
    try:
        with sftp.open(index_path, "rb") as source:
            source.seek(size - MAX_REMOTE_PARSE_BYTES - 1)
            tail = source.read(MAX_REMOTE_PARSE_BYTES + 1)
        return _parse_codex_index_text(tail.partition(b"\n")[2].decode("utf-8", errors="replace"))
    except (AttributeError, OSError, EOFError, ValueError):
        return {}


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


def _finish_codex_index(bundle, home, candidates, project_path, *, sftp=None, codex_targets=None) -> int:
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
                    target, source_project = (codex_targets or {}).get(session["relative_path"], (project_path, None))
                    if target:
                        _copy_rewritten_jsonl_stream(
                            source, comparison, target, source_project_path=source_project,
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


def _remote_walk_files(sftp, root: str, suffix: str | tuple[str, ...] = "", limit: int = MAX_REMOTE_SESSION_FILES,
                       *, names_only=False):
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
        if names_only:
            try:
                contents = sftp.listdir_attr(current)
            except (OSError, EOFError, AttributeError) as exc:
                raise SessionSourceChangedError("未能读取完整远端目录，无法核对最新会话") from exc
        else:
            contents = _remote_listdir_attr(sftp, current)
        for attr in contents:
            filename = str(getattr(attr, "filename", "") or "")
            if not _safe_remote_child_name(filename):
                continue
            path = posixpath.normpath(posixpath.join(current, filename))
            if not _remote_path_is_within(path, root):
                continue
            # A name-only scan never opens file data. Selected sources go
            # through full no-follow validation before their contents are read.
            actual_attr = attr if names_only and _remote_attr_is_file(attr) else _remote_lstat(sftp, path, fallback_attr=attr)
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
