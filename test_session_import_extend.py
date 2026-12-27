"""Opt-in Codex continuation imports with local files and an in-memory SFTP server."""
import json
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core import session_migration as migration
import test_session_index_recovery as recovery
from test_session_migration_security import _write_session_package
from ui.tabs.session_migration_tab import SessionMigrationTab


target = recovery.target
MAIN = recovery.ROLLOUT
INDEX = recovery.INDEX
ORIGINAL = recovery.RAW
NEW = b'{"type":"event_msg","payload":{"text":"latest reply"}}\n'
TITLE = b'{"id":"main","thread_name":"preserve this title"}\n'


def _pack(target, content, thread="main"):
    _write_session_package(
        target.package, provider="codex", relative_path=MAIN, session_id=thread, content=content,
    )


@pytest.mark.parametrize("remap", [False, True])
def test_extend_requires_consent_and_preserves_title_on_repeat(target, remap):
    opts = {"target_project_path": target.project} if remap else {}
    assert target.run(**opts).session_count == 1
    old = target.read(MAIN)
    target.write(INDEX, TITLE)
    _pack(target, ORIGINAL + NEW)
    skipped = target.run(**opts)
    assert skipped.skipped_existing == 1 and skipped.extended_codex_count == 0
    assert target.read(MAIN) == old
    updated = target.run(extend_codex=True, **opts)
    assert (updated.session_count, updated.file_count, updated.extended_codex_count) == (0, 1, 1)
    assert updated.conflicting_codex_count == updated.skipped_existing == 0
    assert target.read(MAIN) == old + NEW
    repeated = target.run(extend_codex=True, **opts)
    assert repeated.skipped_existing == 1
    assert repeated.extended_codex_count == repeated.conflicting_codex_count == repeated.file_count == 0
    assert target.read(INDEX) == TITLE and target.read(MAIN) == old + NEW


@pytest.mark.parametrize(("before", "after", "thread"), [
    (ORIGINAL + NEW, ORIGINAL, "main"),
    (ORIGINAL.replace(b"original", b"branch-a"), ORIGINAL + NEW, "main"),
    (ORIGINAL, ORIGINAL + NEW, "other"),
    (ORIGINAL[:-1], ORIGINAL + NEW, "main"),
    (ORIGINAL, ORIGINAL + NEW[:-1], "main"),
    (ORIGINAL, ORIGINAL + ORIGINAL, "main"),
    (ORIGINAL.replace(b'"id"', b'"session_id"'), ORIGINAL.replace(b'"id"', b'"session_id"') + NEW, "main"),
])
def test_extension_conflicts_never_install_or_index(target, before, after, thread):
    target.write(MAIN, before)
    _pack(target, after, thread)
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == result.skipped_existing == 1
    assert result.extended_codex_count == result.session_count == result.file_count == 0
    assert target.read(MAIN) == before and target.read(INDEX) is None
    if target.sftp:
        assert not any(".tmp." in key for key in target.sftp.files)


def test_malformed_tail_is_rejected_before_extension_or_index_repair(target):
    target.write(MAIN, ORIGINAL)
    _pack(target, ORIGINAL + b"{invalid}\n")
    with pytest.raises(ValueError, match="末条记录"):
        migration.inspect_package(target.package)
    with pytest.raises(ValueError, match="末条记录"):
        target.run(extend_codex=True)
    assert target.read(MAIN) == ORIGINAL and target.read(INDEX) is None
    if target.sftp:
        assert not any(".tmp." in key for key in target.sftp.files)


@pytest.mark.parametrize("ordinal", [1, 3])
def test_extend_paginated_session_requires_continuous_ordinals(target, ordinal):
    old = b'{"type":"session_meta","ordinal":0,"payload":{"id":"main","history_mode":"paginated"}}\n'
    data = old + json.dumps({"type": "event_msg", "ordinal": ordinal, "payload": {"text": "next"}}).encode() + b"\n"
    target.write(MAIN, old)
    _pack(target, data)
    result = target.run(extend_codex=True)
    assert result.extended_codex_count == int(ordinal == 1)
    assert result.conflicting_codex_count == int(ordinal != 1)
    assert target.read(MAIN) == (data if ordinal == 1 else old)
    if ordinal == 1:
        assert json.loads(target.read(INDEX))["id"] == "main"


def test_extension_rechecks_destination_before_commit(target, monkeypatch):
    target.write(MAIN, ORIGINAL)
    _pack(target, ORIGINAL + NEW)
    original_opener = migration._open_codex_import_file
    concurrent = ORIGINAL + b'{"type":"event_msg","payload":{"text":"local reply"}}\n'

    @contextmanager
    def change_after_read(home, path, sftp):
        with original_opener(home, path, sftp) as src:
            yield src
        if str(path).endswith("rollout-main.jsonl"):
            target.write(MAIN, concurrent)

    monkeypatch.setattr(migration, "_open_codex_import_file", change_after_read)
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(MAIN) == concurrent and target.read(INDEX) is None


def test_extension_with_divergent_root_does_not_install_workers(target):
    target.write(MAIN, ORIGINAL.replace(b"original", b"branch-a"))
    _pack(target, ORIGINAL + NEW)
    with zipfile.ZipFile(target.package) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    worker = "sessions/worker.jsonl"
    manifest["sessions"][0]["files"].append({
        "relative_path": worker, "archive_path": "files/0/worker.jsonl", "main": False,
    })
    with zipfile.ZipFile(target.package, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("files/0/session.jsonl", ORIGINAL + NEW)
        archive.writestr("files/0/worker.jsonl", ORIGINAL.replace(b"main", b"worker"))
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(worker) is None


def test_extension_rejects_blanket_overwrite(target):
    with pytest.raises(ValueError, match="覆盖"):
        target.run(extend_codex=True, overwrite=True)


def test_remote_extension_requires_atomic_rename(monkeypatch, tmp_path):
    sftp = recovery._ReadableSFTP()
    recovery._patch_remote_import(monkeypatch, sftp)
    sftp.dirs.update({"/home/test/.codex", "/home/test/.codex/sessions"})
    remote = "/home/test/.codex/" + MAIN
    sftp.files[remote] = ORIGINAL
    sftp.posix_rename = None
    package = tmp_path / "update.asxsession"
    _pack(SimpleNamespace(package=package), ORIGINAL + NEW)
    result = migration.import_sessions_to_ssh("gpu", package, extend_codex=True)
    assert result.conflicting_codex_count == 1 and sftp.files == {remote: ORIGINAL}


@pytest.mark.parametrize("ssh_name", ["", "test-ssh"])
def test_ui_extension_requires_current_consent(monkeypatch, ssh_name):
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab._current_target_ssh_name = lambda: ssh_name
    actions, starts, alerts = [], [], []
    monkeypatch.setattr("ui.tabs.session_migration_tab.ConfirmDialog", lambda *a, **kw: actions.append(kw))
    monkeypatch.setattr("ui.tabs.session_migration_tab.show_toast", lambda *a, **kw: alerts.append(a))
    tab._start_import_task = lambda *a, **kw: starts.append(kw)
    consent = False
    tab._extend_codex_var = SimpleNamespace(get=lambda: consent)
    tab._import_preview_token = object()
    tab._show_import_confirmation("pkg", ssh_name, None, "preview", False, 1, tab._import_preview_token)
    assert "已有文件将跳过" in actions[-1]["summary"]
    assert actions[-1]["confirm_text"] == "导入会话"
    consent = True
    actions[-1]["on_confirm"]()
    assert alerts and not starts
    tab._import_preview_token = object()
    tab._show_import_confirmation("pkg", ssh_name, None, "preview", False, 1, tab._import_preview_token)
    assert "已启用补齐" in actions[-1]["summary"]
    assert actions[-1]["confirm_text"] == "导入并补齐"
    actions[-1]["on_confirm"]()
    assert starts[-1]["extend_codex"] is True


def test_ui_extension_counts_include_only_successes(monkeypatch):
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab.refresh = lambda: None
    alerts = []
    monkeypatch.setattr("ui.tabs.session_migration_tab.show_toast", lambda *a, **kw: alerts.append((a[1], kw)))
    tab._show_import_result(migration.SessionImportResult(
        session_count=0, file_count=1, skipped_existing=2, skipped_invalid=0,
        extended_codex_count=1, conflicting_codex_count=2,
    ))
    [(msg, kwargs)] = alerts
    assert "已补齐 1 条" in msg and "2 条 Codex 主对话未补齐" in msg
    assert kwargs["severity"] == "warning"
