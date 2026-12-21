"""Single-conversation export should not scan unrelated previews or publish orphan files."""
from io import BytesIO
import json
import zipfile

import pytest

from core import session_migration as migration
from test_portable_migration import _SessionSFTP, _patch_session_ssh


@pytest.fixture(params=["local", "ssh"])
def source(request, tmp_path, monkeypatch):
    home = tmp_path / "source"
    for provider in ("codex", "claude"):
        monkeypatch.setattr(migration, f"default_{provider}_home", lambda p=provider: home / p)
    ssh = request.param == "ssh"
    sftp = _SessionSFTP() if ssh else None
    if ssh:
        _patch_session_ssh(monkeypatch, sftp)

    def add(provider, path, raw):
        if ssh:
            sftp.add_file(f"{sftp.home}/.{provider}/{path}", raw)
        else:
            file = home / provider / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(raw)
        return ("ssh:gpu:" if ssh else "") + f"{provider}:{path}"

    def export(package, keys, **kwargs):
        if ssh:
            return migration.export_remote_sessions("gpu", package, keys, **kwargs)
        return migration.export_sessions(package, keys, **kwargs)

    return add, export


def _rollout(thread, **extra):
    return (json.dumps({"type": "session_meta", "payload": {"id": thread, **extra}}) + "\n").encode()


def test_selection_snapshot_only_previews_the_selected_conversation(source, tmp_path, monkeypatch):
    add, export = source
    for i in range(20):
        add("codex", f"sessions/task{i}.jsonl", _rollout(str(i), parent_thread_id="unrelated"))
    raw = _rollout("root")
    key = add("codex", "sessions/2026/12/main.jsonl", raw)
    preview = migration._read_codex_thread
    scanned = []

    def record_preview(*args):
        scanned.append(args[2])
        return preview(*args)

    monkeypatch.setattr(migration, "_read_codex_thread", record_preview)
    package = tmp_path / "single.asxsession"
    exported = export(package, {key}, codex_groups={})
    assert scanned == ["sessions/2026/12/main.jsonl"]
    assert exported.session_count == exported.file_count == 1
    with zipfile.ZipFile(package) as bundle:
        assert bundle.read("files/0/sessions/2026/12/main.jsonl") == raw


@pytest.mark.parametrize("explicit", [False, True], ids=["stale-snapshot", "partial-selection"])
def test_unselected_user_fork_cannot_redirect_its_worker_to_original(source, tmp_path, explicit):
    add, export = source
    root = add("codex", "sessions/root.jsonl", _rollout("root", thread_source="user"))
    add("codex", "sessions/fork.jsonl", _rollout("fork", thread_source="user", forked_from_id="root"))
    worker = add("codex", "sessions/task.jsonl", _rollout("task", parent_thread_id="root"))
    groups = {} if explicit else {root: (worker,)}
    # Only the fork is the worker's parent. Its original session_id survives.
    add("codex", "sessions/task.jsonl", _rollout(
        "task", parent_thread_id="fork", thread_source="subagent", session_id="root",
    ))
    package = tmp_path / "protected.asxsession"
    package.write_bytes(b"previous backup")
    with pytest.raises(migration.SessionSourceChangedError, match="归属"):
        export(package, {root, worker} if explicit else {root}, codex_groups=groups)
    assert package.read_bytes() == b"previous backup"


@pytest.mark.parametrize("parent,snapshot,scans", [
    ("root", True, 0), ("archived", True, 1), ("archived", False, 1),
])
def test_worker_parent_fallback_checks_catalog_only_when_needed(source, tmp_path, monkeypatch, parent, snapshot, scans):
    add, export = source
    root = add("codex", "sessions/root.jsonl", _rollout("root"))
    worker = add("codex", "sessions/task.jsonl", _rollout(
        "task", parent_thread_id=parent, thread_source="subagent", session_id="root",
    ))
    add("codex", "sessions/unrelated.jsonl", _rollout("unrelated"))
    original = migration._codex_selection_catalog
    calls = []

    def catalog(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(migration, "_codex_selection_catalog", catalog)
    package = tmp_path / "group.asxsession"
    result = export(package, {root}, codex_groups={root: (worker,)} if snapshot else None)
    assert len(calls) == scans
    assert result.session_count == 1 and result.file_count == 2
    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert {item["relative_path"] for item in entry["files"]} == {"sessions/root.jsonl", "sessions/task.jsonl"}


def test_partial_selection_cannot_overwrite_a_backup(source, tmp_path):
    add, export = source
    key = add("codex", "sessions/one.jsonl", _rollout("one"))
    missing = key.replace("one.jsonl", "gone.jsonl")
    unsafe = key.replace("one.jsonl", "../auth.jsonl")
    add("codex", "auth.jsonl", _rollout("outside"))
    package = tmp_path / "original.asxsession"
    package.write_bytes(b"previous")
    with pytest.raises(ValueError, match="已保留原迁移包"):
        export(package, {key, missing, unsafe})
    assert package.read_bytes() == b"previous"
    new = tmp_path / "partial.asxsession"
    exported = export(new, {key, missing, unsafe})
    assert exported.session_count == exported.file_count == 1
    assert set(exported.skipped_keys) == {missing, unsafe}


def test_oversized_main_cannot_leak_support_files_into_zip(source, tmp_path, monkeypatch):
    add, export = source
    key = add("claude", "projects/demo/big.jsonl", b'{"type":"user","sessionId":"big"}\n')
    add("claude", "projects/demo/big/output.txt", b"private")
    monkeypatch.setattr(migration, "MAX_PACKAGE_FILE_BYTES", 12)
    package = tmp_path / "out.asxsession"
    result = export(package, {key})
    assert result.skipped_keys == [key]
    assert result.file_count == result.total_bytes == 0
    with zipfile.ZipFile(package) as archive:
        assert archive.namelist() == ["manifest.json"]


def test_missing_support_reported_and_previous_backup_preserved(source, tmp_path, monkeypatch):
    add, export = source
    key = add("claude", "projects/demo/one.jsonl", b'{"type":"user","sessionId":"one"}\n')
    add("claude", "projects/demo/one/output.txt", b"x" * 256)
    monkeypatch.setattr(migration, "MAX_PACKAGE_FILE_BYTES", 128)
    package = tmp_path / "out.asxsession"
    result = export(package, {key})
    assert result.file_count == result.session_count == result.skipped_support_files == 1
    package.write_bytes(b"previous")
    with pytest.raises(ValueError, match="已保留原迁移包"):
        export(package, {key})
    assert package.read_bytes() == b"previous"


@pytest.mark.parametrize("mode", ["compact", "full"])
def test_zip_write_error_aborts_whole_package(source, tmp_path, monkeypatch, mode):
    add, export = source
    key = add("codex", "sessions/one.jsonl", _rollout("one"))
    package = tmp_path / "old.asxsession"
    package.write_bytes(b"previous")
    original_open = zipfile.ZipFile.open

    class BrokenWriter(BytesIO):
        def write(self, data):
            super().write(data[:1])
            raise OSError("write interrupted")

    def broken_open(bundle, name, *args, **kwargs):
        if str(name).startswith("files/"):
            return BrokenWriter()
        return original_open(bundle, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", broken_open)
    with pytest.raises(migration.SessionPackageWriteError):
        export(package, {key}, content_mode=mode)
    assert package.read_bytes() == b"previous"
    assert not [path for path in tmp_path.iterdir() if path.is_file() and path != package]
