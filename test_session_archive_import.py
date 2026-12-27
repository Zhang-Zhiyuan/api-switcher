"""Exercise Codex's shared active/archive identity namespace without touching live homes."""
import json
import os
from pathlib import Path

import pytest

from core import session_migration as sm
import test_session_index_recovery as recovery
from test_codex_paginated_migration import FIRST, MIDDLE, CURRENT, _path, _message
from test_session_discovery_refresh import _rollout
from test_session_migration_security import _write_session_package
from ui.tabs.session_migration_tab import SessionMigrationTab


target = recovery.target


def _archive(target, thread, suffix=""):
    if target.sftp:
        target.sftp.dirs.add("/home/test/.codex/archived_sessions")
    else:
        (sm.default_codex_home() / "archived_sessions").mkdir(exist_ok=True)
    path = f"archived_sessions/rollout-{thread.upper()}{suffix}"
    target.write(path, b"protected")
    return path


@pytest.mark.parametrize("options", [{}, {"extend_codex": True}, {"overwrite": True}])
@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.zst", f"_{FIRST}.jsonl"])
def test_archived_thread_is_never_silently_duplicated(target, options, suffix):
    path = _archive(target, CURRENT, suffix)
    target.write(recovery.INDEX, b'{"id":"other"}\n')
    _write_session_package(
        target.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT,
        content=_rollout(CURRENT) + _message(1, "latest"),
    )
    result = target.run(**options)
    assert target.read(_path(CURRENT)) is None
    assert result.file_count == result.session_count == result.repaired_indexes == 0
    assert result.archived_codex_count == 1
    assert target.read(path) == b"protected"
    assert target.read(recovery.INDEX) == b'{"id":"other"}\n'


@pytest.mark.parametrize("archived", [FIRST, MIDDLE])
def test_skip_whole_conflicting_group_but_import_unrelated_fork(target, tmp_path, archived, monkeypatch):
    home = tmp_path / "source"
    directory = home / "sessions"
    directory.mkdir(parents=True)
    for thread, data in (
        (FIRST, _rollout(FIRST)),
        (MIDDLE, _rollout(MIDDLE, source={"subagent": {"thread_spawn": {"parent_thread_id": FIRST}}})),
        (CURRENT, _rollout(CURRENT, session_id=FIRST, forked_from_id=FIRST, source="cli")),
    ):
        (directory / f"rollout-{thread}.jsonl").write_bytes(data + _message(1, "latest"))
    records = sm.list_sessions("codex", codex_home=home)
    assert len(records) == 2
    export = sm.export_sessions(target.package, {row.key for row in records}, codex_home=home)
    assert export.file_count == 3
    path = _archive(target, archived, ".jsonl")
    scans = []
    original = sm._CodexRollouts._paths

    def count(self, folder):
        scans.append(folder)
        return original(self, folder)

    monkeypatch.setattr(sm._CodexRollouts, "_paths", count)
    result = target.run(extend_codex=True)
    assert result.file_count == result.session_count == 1
    assert result.archived_codex_count == 1
    assert scans.count("archived_sessions") == 1
    assert target.read(path) == b"protected"
    assert not target.read(f"sessions/rollout-{FIRST}.jsonl")
    assert not target.read(f"sessions/rollout-{MIDDLE}.jsonl")
    assert target.read(f"sessions/rollout-{CURRENT}.jsonl")
    assert json.loads(target.read(recovery.INDEX))["id"] == CURRENT


def test_renamed_rollout_checks_header_id(target):
    _archive(target, CURRENT, ".jsonl")
    _write_session_package(
        target.package, provider="codex", relative_path=recovery.ROLLOUT,
        session_id=CURRENT, content=_rollout(CURRENT),
    )
    assert target.run().archived_codex_count == 1
    assert target.read(recovery.ROLLOUT) is None


def test_renamed_rollout_does_not_duplicate_active_copy(target):
    existing = f"sessions/rollout-{CURRENT}.jsonl"
    target.write(existing, _rollout(CURRENT))
    _write_session_package(
        target.package, provider="codex", relative_path=recovery.ROLLOUT,
        session_id=CURRENT, content=_rollout(CURRENT) + _message(1, "latest"),
    )
    assert target.run().skipped_existing == 1
    assert target.read(recovery.ROLLOUT) is None
    result = target.run(extend_codex=True)
    assert result.extended_codex_count == 1
    assert target.read(existing).endswith(_message(1, "latest"))
    assert target.read(recovery.ROLLOUT) is None


def test_failed_listing_is_not_an_empty_archive(target, monkeypatch):
    path = _archive(target, CURRENT, ".jsonl")
    obj, method = (target.sftp, "listdir_attr") if target.sftp else (os, "scandir")
    original = getattr(obj, method)

    def denied(directory):
        if not isinstance(directory, int) and Path(directory).name == "archived_sessions":
            raise PermissionError("unreadable")
        return original(directory)

    _write_session_package(
        target.package, provider="codex", relative_path=_path(CURRENT),
        session_id=CURRENT, content=_rollout(CURRENT),
    )
    monkeypatch.setattr(obj, method, denied)
    with pytest.raises(sm.SessionSourceChangedError, match="目录"):
        target.run()
    assert target.read(path) == b"protected"
    assert target.read(_path(CURRENT)) is None
    assert not target.read(recovery.INDEX)


def test_overwrite_cannot_create_second_active_copy(target):
    existing = f"sessions/rollout-{CURRENT}.jsonl"
    target.write(existing, _rollout(CURRENT))
    _write_session_package(
        target.package, provider="codex", relative_path=_path(CURRENT),
        session_id=CURRENT, content=_rollout(CURRENT) + _message(1, "different"),
    )
    result = target.run(overwrite=True)
    assert result.file_count == 0 and result.skipped_existing == 1
    assert target.read(_path(CURRENT)) is None
    assert target.read(existing) == _rollout(CURRENT)


def test_archive_notice_even_on_partial_success(monkeypatch):
    alerts = []
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab.refresh = lambda: None
    monkeypatch.setattr("ui.tabs.session_migration_tab.show_toast", lambda _, msg, **kw: alerts.append((msg, kw)))
    tab._show_import_result(sm.SessionImportResult(1, 1, 0, 0, archived_codex_count=2))
    [(message, options)] = alerts
    assert "2 组" in message and "取消归档" in message and "补齐" in message
    assert options["severity"] == "warning"
