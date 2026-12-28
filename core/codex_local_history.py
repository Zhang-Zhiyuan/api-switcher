"""Recreate local turn indexes for imported or explicitly extended Codex roots."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from core import codex_history
from core.atomic_io import temp_path_for


_DATABASE = "thread_history_1.sqlite"
_ERRORS = (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, RecursionError)


def _executable():
    # Never resolve an executable relative to the project, ZIP or current directory.
    if os.name == "nt":
        extensions = Path.home() / ".vscode" / "extensions"
        candidates = []
        for folder in extensions.glob("openai.chatgpt-*-win32-*"):
            match = re.fullmatch(r"openai\.chatgpt-(\d+\.\d+\.\d+)-win32-(x64|arm64)", folder.name)
            if match:
                arch = "x86_64" if match[2] == "x64" else "aarch64"
                exe = folder / "bin" / f"windows-{arch}" / "codex.exe"
                if exe.is_file() and exe.resolve() == exe:
                    candidates.append((tuple(map(int, match[1].split("."))), exe))
        if candidates:
            return max(candidates)[1]
    for folder in os.get_exec_path():
        base = Path(folder)
        if not base.is_absolute() or base.resolve() == Path.cwd().resolve():
            continue
        exe = base / ("codex.exe" if os.name == "nt" else "codex")
        if exe.is_file() and os.access(exe, os.X_OK):
            return exe
    return None


def _migrate(exe, home, roots, *, apply):
    """Only the native migrator writes SQLite. An empty ID filter would affect all threads."""
    if not roots:
        return set()
    args = [str(exe), "migrate-rollouts", "--json"]
    if apply:
        args.append("--apply")
    for key in roots:
        args.extend(("--thread", key))
    env = dict(os.environ, CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home),
               CODEX_DISABLE_UPDATE_CHECK="1", OTEL_SDK_DISABLED="true")
    result = subprocess.run(
        args, cwd=exe.parent, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True, timeout=240,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("outcomes"), list):
        return set()
    matched = set()
    for item in data["outcomes"]:
        if not isinstance(item, dict) or not isinstance(item.get("thread_id"), str):
            return set()
        key = item["thread_id"]
        if key not in roots or not isinstance(item.get("rollout_path"), str):
            return set()
        if Path(item["rollout_path"]).resolve() != roots[key]:
            return set()
        if item.get("status") == ("migrated" if apply else "eligible"):
            matched.add(key)
    return matched


def _projection(home, key):
    db = home / _DATABASE
    if not db.exists():
        return None
    if db.resolve() != db or not db.is_file():
        raise ValueError("Codex 历史库路径无效")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
        return con.execute(
            "SELECT next_rollout_byte_offset, next_rollout_ordinal, "
            "(SELECT count(*) FROM thread_turns WHERE thread_id=?) "
            "FROM thread_history_projection_state WHERE thread_id=?", (key, key),
        ).fetchone()


def standalone(head, key):
    # Forks may be real user conversations. Worker rollouts, on the other hand,
    # can lose their inherited prefix if the legacy migrator processes them.
    if not head or type(head.get("ordinal")) is not int or head["ordinal"] != 0:
        return False
    meta = head["payload"]
    source = meta.get("source")
    return (meta.get("history_mode") == "paginated" and not codex_history.depends_on_history(head)
            and meta.get("id") == meta.get("session_id") == meta.get("thread_id", key) == key
            and not meta.get("parent_thread_id") and "subagent_history_start_ordinal" not in meta
            and meta.get("thread_source") != "subagent" and source != "subagent"
            and not (isinstance(source, dict) and "subagent" in source))


def _write_legacy(source, destination, key, limit):
    with source.open("rb") as src, destination.open("xb") as output:
        row = json.loads(src.readline(limit + 1))
        if not isinstance(row, dict) or row.get("type") != "session_meta" or not isinstance(row.get("payload"), dict):
            raise ValueError("无效会话头")
        if not standalone(row, key):
            raise ValueError("不是独立主对话")
        del row["payload"]["history_mode"]
        output.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        shutil.copyfileobj(src, output, 1024 * 1024)
        output.flush()
        os.fsync(output.fileno())
    shutil.copystat(source, destination)


def _strict_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Codex 记录含重复字段")
    return obj


def _record(raw):
    # Preserve numeric spelling, including the distinction between true, 1 and 1.0.
    def number(value):
        return (value,)

    def reject(value):
        raise ValueError("Codex 记录含无效数值")

    return json.loads(raw, object_pairs_hook=_strict_object, parse_int=number, parse_float=number,
                      parse_constant=reject)


def native_equivalent(source, converted, key, parent):
    """The same narrow equivalence applies to verification and later continuation imports."""
    old, new = _record(source), _record(converted)
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if old == new:
        return True
    payload = old.get("payload")
    if not isinstance(payload, dict):
        return False
    # Codex emits explicit null for absent reasoning content, and attributes
    # completion events inherited from a fork's parent to the new thread.
    if old.get("type") == "response_item" and payload.get("type") == "reasoning" and "content" not in payload:
        payload["content"] = None
    elif (old.get("type") == "event_msg" and payload.get("type") == "item_completed"
          and isinstance(parent, str) and parent and payload.get("thread_id") == parent):
        payload["thread_id"] = key
    return old == new


def _intact(home, original, converted, key, limit):
    """Check the native round trip on a disposable copy before touching the new root."""
    projection = _projection(home, key)
    if not projection or not projection[2] or projection[0] != converted.stat().st_size:
        return False
    with original.open("rb") as src, converted.open("rb") as dst:
        parent = None
        for n in range(projection[1]):
            before, after = src.readline(limit + 1), dst.readline(limit + 1)
            if not before or not after or max(len(before), len(after)) > limit:
                return False
            if not n:
                header = json.loads(before)
                if not isinstance(header, dict) or not isinstance(header.get("payload"), dict):
                    return False
                parent = header["payload"].get("forked_from_id")
            if before != after and not native_equivalent(before, after, key, parent):
                return False
        return not src.read(1) and not dst.read(1)


def _identity(path):
    # Dry runs read the file and can change atime. Linking a backup changes
    # ctime. Neither operation changes the file ID, size or nanosecond mtime.
    st = path.lstat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _stage(path, key, current, limit):
    temp = temp_path_for(path)
    backup = temp_path_for(path).with_suffix(".asx-backup")
    try:
        _write_legacy(path, temp, key, limit)
        original, prepared = _identity(path), _identity(temp)
        if not current(key):
            return None
        os.link(path, backup)
        try:
            if _identity(path) != original or _identity(backup) != original:
                backup.unlink()
                return None
            os.replace(temp, path)
        except BaseException:
            if path.exists() and os.path.samefile(backup, path):
                backup.unlink(missing_ok=True)
            raise
        return backup, original, prepared
    finally:
        temp.unlink(missing_ok=True)


def _finish(path, saved, verified):
    backup, original, prepared = saved
    if not path.exists():
        os.link(backup, path)  # Exclusive restore, never replace a concurrent writer.
        backup.unlink()
    elif _identity(path) == prepared:
        os.replace(backup, path)
    elif verified and _identity(backup) == original:
        backup.unlink()
        return True
    # If either version changed unexpectedly, keep both for recovery.
    return False


def _batch(home, staging, exe, roots, current, limit, prior):
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        sandbox = Path(tmp).resolve()
        trial = {}
        for key, path in roots.items():
            if current(key) and _projection(home, key) == prior[key]:
                copy = sandbox / path.relative_to(home)
                copy.parent.mkdir(parents=True, exist_ok=True)
                _write_legacy(path, copy, key, limit)
                trial[key] = copy
        simulated = _migrate(exe, sandbox, trial, apply=True)
        ready = {k: roots[k] for k in simulated if _intact(sandbox, roots[k], trial[k], k, limit)}
        if not ready:
            return 0
        # Roll back only our unmodified legacy inputs, never a file that Codex
        # has already migrated or one that received a concurrent update.
        backups, verified = {}, set()
        done = 0
        try:
            for key, path in ready.items():
                if _projection(home, key) == prior[key] and current(key):
                    saved = _stage(path, key, current, limit)
                    if saved:
                        backups[key] = saved
            paths = {k: roots[k] for k in backups}
            eligible = _migrate(exe, home, paths, apply=False)
            valid = {k: roots[k] for k in eligible if _identity(roots[k]) == backups[k][2]
                     and _identity(backups[k][0]) == backups[k][1] and _projection(home, k) == prior[k]}
            migrated = _migrate(exe, home, valid, apply=True)
            for k in migrated:
                if (_projection(home, k) == _projection(sandbox, k)
                        and _intact(home, backups[k][0], roots[k], k, limit)):
                    verified.add(k)
        finally:
            for key, saved in backups.items():
                try:
                    done += _finish(roots[key], saved, key in verified)
                except OSError:
                    continue  # Keep this backup. Other roots still need independent cleanup.
        return done


def _prefix_boundary(path, prior, limit):
    """An old index must end exactly at a record of the declared next ordinal."""
    offset, ordinal, _ = prior
    if not (0 < offset < path.stat().st_size and ordinal > 0):
        return False
    with path.open("rb") as stream:
        stream.seek(offset - 1)
        if stream.read(1) != b"\n":
            return False
        row = json.loads(stream.readline(limit + 1))
    return isinstance(row, dict) and type(row.get("ordinal")) is int and row["ordinal"] == ordinal


def rebuild(home, fresh, staging, *, extensions=frozenset()):
    """Only newly written roots and verified continuations opted into by the user qualify."""
    from core import session_migration as sm

    limit = sm.MAX_REWRITE_JSONL_LINE_BYTES
    home = sm._absolute_lexical_path(home)
    roots, ambiguous, prior = {}, set(), {}
    pending = done = 0
    for path, (key, _) in fresh.items():
        if not path.name.endswith(".jsonl"):
            continue
        try:
            parts = path.relative_to(home).parts
            with sm._open_codex_import_file(home, path, None) as stream:
                head = codex_history.read_header(stream, limit)
            if not head or head["payload"].get("history_mode") != "paginated":
                continue
            if (not key or not standalone(head, key) or len(parts) != 5 or parts[0] != "sessions"
                    or not path.name.endswith(f"-{key}.jsonl")
                    or codex_history.rollout_ids(path.name) != (key, key) or key in roots):
                ambiguous.add(key)
            roots[key] = path
        except _ERRORS:
            pending += 1
    for key in ambiguous:
        del roots[key]
        pending += 1
    if not roots:
        return 0, pending

    def current(key):
        path = roots[key]
        return (path.resolve() == path and path.stat().st_nlink == 1
                and sm._export_source_stamp(path.lstat()) == fresh[path][1])

    try:
        exe = _executable()
        sql_home = Path(os.environ.get("CODEX_SQLITE_HOME") or home)
        if home.resolve() != home or sql_home.resolve() != home:
            return 0, pending + len(roots)
    except _ERRORS:
        return 0, pending + len(roots)
    for key, path in roots.items():
        try:
            if current(key):
                state = _projection(home, key)
                if state and state[0] == path.stat().st_size and state[2] > 0:
                    continue  # Already up to date. Never republish an unchanged, healthy thread.
                if state is None or (path in extensions and _prefix_boundary(path, state, limit)):
                    prior[key] = state
        except _ERRORS:
            pass
        pending += 1
    if exe:
        keys = list(prior)
        for pos in range(0, len(keys), 32):
            batch = {k: roots[k] for k in keys[pos:pos + 32]}
            try:
                done += _batch(home, staging, exe, batch, current, limit, prior)
            except _ERRORS:
                continue  # Unverified batches are reported separately from imported files.
    return done, pending - done
