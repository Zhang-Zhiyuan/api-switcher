"""Validate untrusted, incomplete and reordered packages on temporary and in-memory targets."""
import json
import zipfile

import pytest

from core import session_migration as sm
from test_codex_paginated_migration import FIRST, MIDDLE, CURRENT
from test_session_archive_import import _archive
from test_session_discovery_refresh import _rollout
import test_session_index_recovery as recovery
from ui.tabs.session_migration_tab import SessionMigrationTab

target = recovery.target


def _file(thread, *, parent=None, relative=None, body=None):
    meta = {"source": {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}} if parent else {}
    data = _rollout(thread, **meta) if body is None else body
    return {
        "archive_path": f"files/{thread}.jsonl", "relative_path": relative or f"sessions/rollout-{thread}.jsonl",
        "main": not parent, "size": len(data),
    }, data


def _package(target, groups, *, provider="codex", missing=()):
    sessions = []
    with zipfile.ZipFile(target.package, "w") as bundle:
        for name, files in groups:
            root = next((e["relative_path"] for e, _ in files if e["main"]), "sessions/missing.jsonl")
            sessions.append({
                "provider": provider, "session_id": name, "relative_path": root,
                "files": [entry for entry, _ in files],
            })
            for entry, data in files:
                if entry["archive_path"] not in missing:
                    bundle.writestr(entry["archive_path"], data)
        bundle.writestr("manifest.json", json.dumps({
            "format": sm.PACKAGE_FORMAT, "version": sm.PACKAGE_VERSION, "sessions": sessions,
        }))


@pytest.mark.parametrize("broken", ["crc", "truncated", "size", "outer_brace"])
def test_damaged_last_member_stops_before_any_commit(target, broken):
    good = _file(FIRST)
    data = _rollout(CURRENT) + b'{"type":"event_msg","payload":{"text":"' + b"z" * 300000 + b'end-mark"}}\n'
    if broken == "truncated":
        data = data[:-4]
    elif broken == "outer_brace":
        data = data[:-2] + b"\r\n"  # The last nested object still has its own closing brace.
    damaged = _file(CURRENT, body=data)
    if broken == "size":
        damaged[0]["size"] += 1
    _package(target, [(FIRST, [good]), (CURRENT, [damaged])])
    if broken == "crc":
        target.package.write_bytes(target.package.read_bytes().replace(b"end-mark", b"bad-mark"))
    for operation in (lambda: sm.inspect_package(target.package), target.run):
        with pytest.raises(ValueError, match="损坏|末条|长度"):
            operation()
        assert target.read(good[0]["relative_path"]) is None
        assert target.read(damaged[0]["relative_path"]) is None
        assert target.read(recovery.INDEX) is None


@pytest.mark.parametrize("missing", ["root", "worker", "no_main"])
def test_incomplete_group_does_not_leave_orphan_or_hide_healthy_neighbor(target, missing):
    main, worker, good = _file(FIRST), _file(MIDDLE, parent=FIRST), _file(CURRENT)
    group = [worker] if missing == "no_main" else [main, worker]
    skip = (main if missing == "root" else worker)[0]["archive_path"]
    _package(target, [(FIRST, group), (CURRENT, [good])], missing=() if missing == "no_main" else [skip])
    summary = sm.inspect_package(target.package)
    assert summary.session_count == summary.file_count == 1
    assert summary.invalid_group_count == 1
    result = target.run()
    assert result.file_count == result.session_count == 1
    assert result.skipped_invalid == len(group)
    assert target.read(main[0]["relative_path"]) is target.read(worker[0]["relative_path"]) is None
    assert target.read(good[0]["relative_path"]) == good[1]


def test_worker_listed_first_is_imported_after_root(target):
    main, worker = _file(FIRST), _file(MIDDLE, parent=FIRST)
    _package(target, [(FIRST, [worker, main])])
    result = target.run()
    assert result.session_count == 1 and result.file_count == 2 and not result.skipped_invalid
    assert target.read(worker[0]["relative_path"]) == worker[1]
    assert json.loads(target.read(recovery.INDEX))["id"] == FIRST


def test_separate_legacy_workers_stay_with_missing_declared_parent(target):
    main = _file(FIRST)
    child = _file(MIDDLE, parent=FIRST)
    grandchild = _file(CURRENT, parent=MIDDLE)
    fork = _file("fork", body=_rollout("fork", thread_source="user", parent_thread_id=FIRST, session_id=FIRST))
    child[0]["main"] = grandchild[0]["main"] = True
    _package(target, [
        (CURRENT, [grandchild]), (MIDDLE, [child]), (FIRST, [main]), ("fork", [fork]),
    ], missing=[main[0]["archive_path"]])
    summary = sm.inspect_package(target.package)
    assert summary.session_count == summary.invalid_group_count == summary.file_count == 1
    result = target.run()
    assert result.session_count == result.file_count == 1
    assert result.skipped_invalid == 3
    for entry, _ in (main, child, grandchild):
        assert target.read(entry["relative_path"]) is None
    assert target.read(fork[0]["relative_path"]) == fork[1]
    assert json.loads(target.read(recovery.INDEX))["id"] == "fork"


def test_long_complete_record_handles_split_escape_and_braces_in_output(target, monkeypatch):
    monkeypatch.setattr(sm, "MAX_REWRITE_JSONL_LINE_BYTES", 4096)
    prefix = _rollout(FIRST) + b'{"type":"response_item","payload":{"output":"'
    # Put an escaped quote across the verification reader's chunk boundary.
    raw = prefix + b"x" * (256 * 1024 - len(prefix) - 1) + b'\\"{{{' + b"x" * 300000 + b'"}}\n'
    assert json.loads(raw.splitlines()[-1])["payload"]["output"].count("{") == 3
    member = _file(FIRST, body=raw)
    _package(target, [(FIRST, [member])])
    assert sm.inspect_package(target.package).file_count == 1
    assert target.run().file_count == 1
    assert target.read(member[0]["relative_path"]) == raw


def test_codex_preview_reads_only_target_names_and_rechecks_at_import(target, monkeypatch):
    main, worker, other = _file(FIRST), _file(MIDDLE, parent=FIRST), _file(CURRENT)
    _package(target, [(FIRST, [main, worker]), (CURRENT, [other])])
    target.write(other[0]["relative_path"], other[1])
    _archive(target, MIDDLE, ".jsonl")
    ssh = "gpu" if target.sftp else ""
    with monkeypatch.context() as patch:
        patch.setattr(sm, "_open_codex_import_file", lambda *a, **k: pytest.fail("preview opened target data"))
        if target.sftp:
            patch.setattr(target.sftp, "open", lambda *a, **k: pytest.fail("preview performed SFTP I/O"))
        summary = sm.inspect_package(target.package, target_ssh_name=ssh)
        assert summary.existing_codex_count == summary.archived_codex_count == 1
        tab = object.__new__(SessionMigrationTab)
        text, incomplete = tab._package_preview(target.package, target_ssh_name=ssh)
        assert not incomplete and "已有 1" in text and "归档 1" in text
        assert target.read(main[0]["relative_path"]) is None
        assert target.read(recovery.INDEX) is None
    _archive(target, CURRENT, ".jsonl")
    result = target.run(extend_codex=True)
    assert result.archived_codex_count == 2 and result.file_count == 0


def test_project_remap_collision_detected_before_writing(target, tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "default_claude_home", lambda: tmp_path / "claude")
    one = _file(FIRST, relative="projects/a/same.jsonl")
    two = _file(CURRENT, relative="projects/b/same.jsonl")
    _package(target, [(FIRST, [one]), (CURRENT, [two])], provider="claude")
    assert sm.inspect_package(target.package).session_count == 2
    with pytest.raises(ValueError, match="同一目标"):
        sm.inspect_package(target.package, target_project_path=target.project)
    with pytest.raises(ValueError, match="同一目标"):
        target.run(target_project_path=target.project)
    assert not (tmp_path / "claude").exists()
    assert not target.sftp or not target.sftp.files


@pytest.mark.parametrize("case, reason", [("empty", "空会话"), ("duplicate", "同一目标")])
def test_invalid_second_destination_never_commits_first(target, case, reason):
    first = _file(FIRST)
    other = _file(CURRENT, body=b"") if case == "empty" else _file(CURRENT, relative=first[0]["relative_path"])
    _package(target, [(FIRST, [first]), (CURRENT, [other])])
    with pytest.raises(ValueError, match=reason):
        sm.inspect_package(target.package)
    with pytest.raises(ValueError, match=reason):
        target.run()
    assert target.read(first[0]["relative_path"]) is None
    assert target.read(recovery.INDEX) is None


def test_archived_only_ui_explains_recovery_before_confirmation(target):
    _package(target, [(FIRST, [_file(FIRST)])])
    _archive(target, FIRST, ".jsonl")
    tab = object.__new__(SessionMigrationTab)
    with pytest.raises(ValueError, match="取消归档.*补齐"):
        tab._package_preview(target.package, target_ssh_name="gpu" if target.sftp else "")


def test_legacy_no_newline_and_unlisted_files_do_not_break_preflight(target):
    raw = _rollout(FIRST).rstrip()
    _package(target, [(FIRST, [_file(FIRST, body=raw)])])
    with zipfile.ZipFile(target.package, "a") as bundle:
        bundle.writestr("unused", b"orphan-placeholder")
    target.package.write_bytes(target.package.read_bytes().replace(b"orphan-placeholder", b"unused-placeholder"))
    assert sm.inspect_package(target.package).file_count == 1
    assert target.run().file_count == 1
    assert target.read(f"sessions/rollout-{FIRST}.jsonl") == raw
