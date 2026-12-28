"""Exercise native history handoff in temporary homes with synthetic rollouts only."""
import json
import os
from pathlib import Path
import zipfile

import pytest

from core import codex_local_history as native, session_migration as migration
from ui.tabs.session_migration_tab import SessionMigrationTab


FIRST = "019d1010-0001-7123-8123-012345678901"
SECOND = "019d1010-0002-7123-8123-012345678902"
WORKER = "019d1010-0003-7123-8123-012345678903"


def _relative(thread):
    return f"sessions/2026/04/01/rollout-2026-04-01T09-00-00-{thread}.jsonl"


def _rollout(thread):
    meta = {"id": thread, "cwd": "/old/project", "history_mode": "paginated"}
    if thread == WORKER:
        meta.update(thread_source="subagent", parent_thread_id=FIRST)
    records = [
        ("session_meta", meta),
        ("event_msg", {"type": "user_message", "message": "first turn"}),
        ("event_msg", {"type": "agent_message", "message": "last response"}),
    ]
    return b"".join(json.dumps({
        "timestamp": f"2026-04-01T09:00:0{number}Z", "type": kind, "ordinal": number, "payload": payload,
    }).encode() + b"\n" for number, (kind, payload) in enumerate(records))


@pytest.fixture
def pair(tmp_path, monkeypatch):
    home = tmp_path / "default-codex"
    monkeypatch.setattr(migration, "default_codex_home", lambda: home)
    monkeypatch.setattr(migration, "default_claude_home", lambda: tmp_path / "unused-claude")
    package = tmp_path / "two-projects.asxsession"
    sessions = []
    with zipfile.ZipFile(package, "w") as bundle:
        for number, group in enumerate(((FIRST, WORKER), (SECOND,))):
            main = group[0]
            files = []
            for thread in group:
                relative = _relative(thread)
                archive = f"files/{number}/{relative}"
                raw = _rollout(thread)
                bundle.writestr(archive, raw)
                files.append({"relative_path": relative, "archive_path": archive, "main": thread == main,
                              "size": len(raw)})
            sessions.append({"provider": "codex", "session_id": main, "relative_path": _relative(main),
                             "title": f"Conversation {number}", "project_path": "/old/project", "files": files})
        bundle.writestr("manifest.json", json.dumps({
            "format": migration.PACKAGE_FORMAT, "version": migration.PACKAGE_VERSION, "sessions": sessions,
        }))
    return package, home


@pytest.mark.parametrize("pending", [0, 1, 2])
def test_native_history_receives_only_new_main_rollouts_once(pair, tmp_path, monkeypatch, pending):
    package, home = pair
    projects = {_relative(FIRST): tmp_path / "one", _relative(SECOND): tmp_path / "two"}
    calls = []

    def rebuild(home, fresh, staging):
        calls.append((home, fresh.copy(), staging.is_dir(), all(path.is_file() for path in fresh)))
        return 2 - pending, pending

    monkeypatch.setattr(migration.codex_local_history, "rebuild", rebuild)
    result = migration.import_sessions(package, codex_project_paths=projects)
    assert (result.session_count, result.file_count) == (2, 3)
    assert (result.indexed_codex_count, result.pending_codex_count) == (2 - pending, pending)
    [(actual_home, fresh, staged, published)] = calls
    assert actual_home == home and staged and published
    assert {path: key for path, (key, _) in fresh.items()} == {
        home / _relative(FIRST): FIRST, home / _relative(SECOND): SECOND,
    }
    assert all(isinstance(stamp, tuple) and stamp for _, stamp in fresh.values())
    assert (home / _relative(WORKER)).is_file()
    retry = migration.import_sessions(package, codex_project_paths=projects)
    assert (retry.file_count, retry.indexed_codex_count, retry.pending_codex_count) == (0, 0, 0)
    assert len(calls) == 1


def test_new_worker_of_existing_root_does_not_schedule_its_parent(pair, monkeypatch):
    package, home = pair
    existing = home / _relative(FIRST)
    existing.parent.mkdir(parents=True)
    original = _rollout(FIRST)
    existing.write_bytes(original)
    calls = []

    def rebuild(home, fresh, staging):
        calls.append(set(fresh))
        return len(fresh), 0

    monkeypatch.setattr(migration.codex_local_history, "rebuild", rebuild)
    result = migration.import_sessions(package)
    assert (result.session_count, result.file_count, result.indexed_codex_count) == (1, 2, 1)
    assert calls == [{home / _relative(SECOND)}]
    assert existing.read_bytes() == original
    assert (home / _relative(WORKER)).is_file()


def test_explicit_alternate_home_has_no_native_history_side_effects(pair, tmp_path, monkeypatch):
    package, home = pair
    monkeypatch.setattr(migration.codex_local_history, "rebuild", lambda *_a, **_k: pytest.fail("unexpected rebuild"))
    result = migration.import_sessions(package, codex_home=tmp_path / "alternate")
    assert (result.session_count, result.indexed_codex_count, result.pending_codex_count) == (2, 0, 0)
    assert not home.exists()


def test_pending_native_history_warns_even_when_every_rollout_was_written(monkeypatch):
    messages = []
    monkeypatch.setattr("ui.tabs.session_migration_tab.show_toast",
                        lambda _, text, **kw: messages.append((text, kw)))
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "window"
    tab.refresh = lambda: None
    tab._show_import_result(migration.SessionImportResult(
        session_count=2, file_count=3, skipped_existing=0, skipped_invalid=0,
        indexed_codex_count=1, pending_codex_count=1,
    ))
    [(text, style)] = messages
    assert style.get("severity") == "warning" and "历史" in text


def _root(home, thread=FIRST):
    path = home / _relative(thread)
    path.parent.mkdir(exist_ok=True, parents=True)
    row, tail = _rollout(thread).split(b"\n", 1)
    header = json.loads(row)
    header["payload"]["session_id"] = thread
    path.write_bytes(json.dumps(header).encode() + b"\n" + tail)
    return path


@pytest.mark.parametrize("extra", [
    {"history_base": {"thread_id": SECOND}}, {"subagent_history_start_ordinal": 12},
    {"thread_source": "subagent"}, {"session_id": SECOND}, {"parent_thread_id": SECOND},
    {"source": {"subagent": {"thread_spawn": {}}}},
])
def test_never_reprocess_inherited_prefixes(extra):
    meta = {"id": FIRST, "session_id": FIRST, "history_mode": "paginated", **extra}
    assert not native.standalone({"ordinal": 0, "payload": meta}, FIRST)


@pytest.mark.parametrize("mode", ["ok", "missing", "fail", "newer", "partial", "corrupt_trial", "no_cli"])
def test_native_rebuild_probes_a_copy_then_protects_concurrent_changes(tmp_path, monkeypatch, mode):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(home))
    root = _root(home)
    data = root.read_bytes()
    fresh = {root: (FIRST, migration._optional_export_stamp(root))}
    monkeypatch.setattr(native, "_executable", lambda: None if mode == "no_cli" else Path("codex"))
    published = set()
    calls = []

    def migrate(exe, dest, roots, *, apply):
        if not roots:
            return set()
        assert set(roots) == {FIRST}
        path = roots[FIRST]
        assert path == dest / _relative(FIRST)
        assert b"history_mode" not in path.read_bytes()
        calls.append((dest == home, apply))
        if not apply:
            # Access time can change on a simple read. It is not a write conflict.
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns + 2_000_000_000, st.st_mtime_ns))
            return set(roots)
        if dest == home:
            if mode == "fail":
                raise OSError("client stopped")
            if mode == "missing":
                path.unlink()
                raise OSError("client removed output")
            if mode == "newer":
                with path.open("ab") as fh:
                    fh.write(b"new reply\n")
                return set()
        output = data
        if (mode == "corrupt_trial" and dest != home) or (mode == "partial" and dest == home):
            output = output.replace(b"last response", b"bad! response")
        path.write_bytes(output)
        published.add(dest)
        return set(roots)

    def projection(dest, key):
        return (len(data), 3, 1) if dest in published else None

    monkeypatch.setattr(native, "_projection", projection)
    monkeypatch.setattr(native, "_migrate", migrate)
    result = native.rebuild(home, fresh, tmp_path)
    assert result == ((1, 0) if mode == "ok" else (0, 1))
    if mode in {"partial", "newer"}:
        [saved] = root.parent.glob("*.asx-backup")
        assert saved.read_bytes() == data
        assert (b"new reply" if mode == "newer" else b"bad! response") in root.read_bytes()
    else:
        assert root.read_bytes() == data
        assert list(root.parent.iterdir()) == [root]
    if mode in {"corrupt_trial", "no_cli"}:
        assert not any(real for real, _ in calls)
    elif mode == "ok":
        assert calls == [(False, True), (True, False), (True, True)]


def test_empty_filter_never_runs_unscoped_migration(tmp_path, monkeypatch):
    monkeypatch.setattr(native.subprocess, "run", lambda *a, **kw: pytest.fail("unscoped call"))
    assert native._migrate(Path("codex"), tmp_path, {}, apply=True) == set()


def test_newer_or_duplicate_root_is_never_migrated(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(home))
    root = _root(home)
    fresh = {root: (FIRST, migration._optional_export_stamp(root))}
    root.write_bytes(root.read_bytes() + b"new turn\n")
    monkeypatch.setattr(native, "_executable", lambda: Path("codex"))
    monkeypatch.setattr(native.subprocess, "run", lambda *a, **kw: pytest.fail("ambiguous import"))
    assert native.rebuild(home, fresh, tmp_path) == (0, 1)
    again = root.with_name(root.name.replace("09-00-00", "09-00-01"))
    again.write_bytes(root.read_bytes())
    fresh[again] = FIRST, migration._optional_export_stamp(again)
    assert native.rebuild(home, fresh, tmp_path) == (0, 1)


def test_explicit_continuation_refreshes_only_the_verified_older_index(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(home))
    monkeypatch.setattr(migration, "default_codex_home", lambda: home)
    monkeypatch.setattr(native, "_executable", lambda: Path("codex"))
    root = _root(home)
    old = root.read_bytes()
    # Native migration has normalized a missing null, while the source machine
    # still exports the original spelling. The existing prefix must be kept.
    reasoning = {"ordinal": 3, "type": "response_item", "payload": {"type": "reasoning", "summary": []}}
    source = old + json.dumps(reasoning).encode() + b"\n"
    reasoning["payload"]["content"] = None
    local = old + json.dumps(reasoning).encode() + b"\n"
    root.write_bytes(local)
    tail = b'{"ordinal":4,"type":"event_msg","payload":{"text":"new reply"}}\n'
    package = tmp_path / "extended.asxsession"
    rel = _relative(FIRST)
    entry = dict(main=True, relative_path=rel, archive_path="files/0/" + rel, size=len(source + tail))
    session = dict(provider="codex", relative_path=rel, session_id=FIRST, files=[entry])
    with zipfile.ZipFile(package, "w") as bundle:
        bundle.writestr(entry["archive_path"], source + tail)
        bundle.writestr("manifest.json", json.dumps(dict(format=migration.PACKAGE_FORMAT, version=1, sessions=[session])))
    projections = {home: (len(local), 4, 1)}
    calls = []

    def migrate(exe, dest, roots, *, apply):
        assert set(roots) == {FIRST}
        calls.append((dest == home, apply))
        if apply:
            roots[FIRST].write_bytes(local + tail)
            projections[dest] = (len(local + tail), 5, 2)
        return set(roots)

    monkeypatch.setattr(native, "_migrate", migrate)
    monkeypatch.setattr(native, "_projection", lambda dest, key: projections.get(dest))
    assert migration.import_sessions(package).file_count == 0
    assert not calls and root.read_bytes() == local
    result = migration.import_sessions(package, extend_codex=True)
    assert (result.extended_codex_count, result.indexed_codex_count, result.pending_codex_count) == (1, 1, 0)
    assert root.read_bytes() == local + tail
    assert calls == [(False, True), (True, False), (True, True)]
    calls.clear()
    assert migration.import_sessions(package, extend_codex=True).unchanged_codex_count == 1
    assert not calls and projections[home][2] == 2
    # Retrying an interrupted rebuild is allowed only at a real record boundary.
    projections[home] = (len(local) - 1, 4, 1)
    assert migration.import_sessions(package, extend_codex=True).pending_codex_count == 1
    assert not calls
    projections[home] = (len(local), 4, 1)
    assert migration.import_sessions(package, extend_codex=True).indexed_codex_count == 1
    assert projections[home][2] == 2


def test_native_equivalence_preserves_forks_and_rejects_modified_content():
    source = json.dumps({"type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": SECOND, "item": {"text": "one", "n": 1},
    }})
    local = source.replace(SECOND, FIRST)
    assert native.native_equivalent(source, local, FIRST, SECOND)
    assert not native.native_equivalent(source, local, FIRST, WORKER)
    assert not native.native_equivalent(source, local.replace("one", "two"), FIRST, SECOND)
    for changed in ("true", "1.0"):
        assert not native.native_equivalent(source, local.replace('"n": 1', '"n": ' + changed), FIRST, SECOND)
    with pytest.raises(ValueError):
        native.native_equivalent(source, local.replace('"n": 1', '"n": 2, "n": 1'), FIRST, SECOND)


def test_optional_offline_codex_import_then_append(tmp_path, monkeypatch):
    """Exercise the actual rollout converter, including its machine-local SQLite index."""
    binary = os.environ.get("API_SWITCHER_TEST_CODEX_CLI")
    if not binary:
        pytest.skip("Set API_SWITCHER_TEST_CODEX_CLI to test native Codex history migration")
    exe = Path(binary).resolve(strict=True)
    origin, target = tmp_path / "source", tmp_path / "destination"
    monkeypatch.setenv("CODEX_HOME", str(target))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(target))
    monkeypatch.setattr(native, "_executable", lambda: exe)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")

    relative = _relative(FIRST)
    source = origin / relative
    source.parent.mkdir(parents=True)
    rows = []

    def row(kind, **payload):
        rows.append(dict(timestamp=f"2026-04-01T09:00:{len(rows):02d}.000Z", type=kind, payload=payload))

    row("session_meta", id=FIRST, session_id=FIRST, timestamp="2026-04-01T09:00:00.000Z", cwd="C:/old/project",
        originator="synthetic_test", cli_version="0.180.0", source="vscode", model_provider="openai",
        base_instructions={"text": "offline test"})
    for n, turn in enumerate((SECOND, WORKER)):
        row("event_msg", type="task_started", turn_id=turn, started_at=1775034001 + 10*n,
            collaboration_mode_kind="default")
        row("response_item", type="message", role="user", content=[{"type": "input_text", "text": f"Q{n}"}])
        row("event_msg", type="user_message", message=f"Q{n}", images=[], local_images=[], text_elements=[])
        row("response_item", type="reasoning", summary=[], encrypted_content=None)
        row("response_item", type="message", role="assistant", content=[{"type": "output_text", "text": f"A{n}"}])
        row("event_msg", type="agent_message", message=f"A{n}")
        row("event_msg", type="task_complete", turn_id=turn, last_agent_message=f"A{n}", completed_at=1775034008 + 10*n)
    source.write_bytes(b"".join(json.dumps(item).encode() + b"\n" for item in rows))
    assert native._migrate(exe, origin, {FIRST: source}, apply=True) == {FIRST}
    numbered = [json.loads(line) for line in source.read_bytes().splitlines()]
    boundary = next(i for i, item in enumerate(numbered) if item["payload"].get("turn_id") == WORKER)
    for item in numbered:
        if item["payload"].get("type") == "reasoning" and item["payload"].get("content") is None:
            item["payload"].pop("content", None)
    package = tmp_path / "turns.asxsession"
    for length, turns in [(boundary, 1), (len(numbered), 2)]:
        data = b"".join(json.dumps(item).encode() + b"\n" for item in numbered[:length])
        file = dict(main=True, relative_path=relative, archive_path=f"files/0/{relative}", size=len(data))
        session = dict(provider="codex", session_id=FIRST, relative_path=relative, title="Offline", files=[file])
        with zipfile.ZipFile(package, "w") as bundle:
            bundle.writestr(file["archive_path"], data)
            bundle.writestr("manifest.json", json.dumps(dict(format=migration.PACKAGE_FORMAT, version=1, sessions=[session])))
        result = migration.import_sessions(package, extend_codex=turns > 1, target_project_path=tmp_path)
        assert result.indexed_codex_count == 1 and result.pending_codex_count == 0
        assert native._projection(target, FIRST) == ((target / relative).stat().st_size, length, turns)
        assert json.loads((target / relative).read_bytes().splitlines()[-1])["payload"]["last_agent_message"] == f"A{turns-1}"
