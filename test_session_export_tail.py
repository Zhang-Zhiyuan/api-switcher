"""Verify actual source tails at publish time on local and in-memory SSH files."""
import json
import os
import zipfile
from contextlib import contextmanager
from io import BytesIO

import pytest
from backports import zstd

from core import session_migration as migration
import test_session_export_integrity as integrity
from test_codex_paginated_migration import CURRENT, FIRST, _header, _message as _page_message, _path
from test_portable_migration import _SessionSFTP, _patch_session_ssh


source = integrity.source


def _message(text):
    return (json.dumps({
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": [{"text": text}]},
    }, ensure_ascii=False) + "\n").encode()


@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize("changed", ["main", "worker"])
@pytest.mark.parametrize("partial", [
    b'{"type":"event_msg","payload":',
    b'{"type":"event_msg","payload":\n',
    b'{"type":"event_msg","payload":{"text":"' + b"x" * 70_000 + b'"}\r\n',
    b'{"type":"event_msg","payload":{"text":"' + b"x" * 300_000 + b'"}',
    b'{"type":"event_msg","payload":"' + b"x" * 300_000 + b'\n',
], ids=["small", "small-newline", "large-crlf", "large-unterminated", "large-newline"])
def test_interrupted_record_never_replaces_backup(source, tmp_path, mode, changed, partial):
    add, export = source
    raw = {
        "main": integrity._rollout("root") + _message("主对话"),
        "worker": integrity._rollout("worker", parent_thread_id="root") + _message("子任务"),
    }
    raw[changed] += partial
    keys = {name: add("codex", f"sessions/{name}.jsonl", data) for name, data in raw.items()}
    package = tmp_path / "prior.asxsession"
    package.write_bytes(b"keep previous")
    with pytest.raises(migration.SessionSourceChangedError, match="尚未写完"):
        export(package, {keys["main"]}, codex_groups={keys["main"]: (keys["worker"],)}, content_mode=mode)
    assert package.read_bytes() == b"keep previous"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_large_complete_record_without_newline_keeps_timestamp_and_bytes(source, tmp_path, mode):
    add, export = source
    row = json.loads(_message("超长回复" * 30_000))
    row["timestamp"] = "2026-12-27T08:30:00Z"
    data = integrity._rollout("root") + json.dumps(row, ensure_ascii=False).encode()
    root = add("codex", "sessions/main.jsonl", data)
    child = add("codex", "sessions/worker.jsonl", integrity._rollout("worker", parent_thread_id="root")
                + b'{"type":"event_msg","timestamp":"2026-12-27T09:00:00Z"}')
    package = tmp_path / "complete.asxsession"
    result = export(package, {root}, codex_groups={root: (child,)}, content_mode=mode)
    assert result.file_count == 2 and result.last_event_at == "2026-12-27T08:30:00+00:00"
    with zipfile.ZipFile(package) as bundle:
        assert bundle.read("files/0/sessions/main.jsonl") == data


@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("changed", ["main", "worker"])
def test_source_replaced_after_grouping_cannot_redirect_export(
    source, tmp_path, monkeypatch, mode, compressed, changed,
):
    add, export = source
    encode = zstd.compress if compressed else lambda value: value
    initial = {
        "main": integrity._rollout("root"),
        "worker": integrity._rollout("worker", parent_thread_id="root"),
    }
    paths = {name: f"sessions/{name}.jsonl" + (".zst" if compressed else "") for name in initial}
    keys = {name: add("codex", paths[name], encode(data)) for name, data in initial.items()}
    package = tmp_path / "previous.asxsession"
    package.write_bytes(b"keep previous")
    select = migration._export_selection

    def replace_after_preview(*args, **kwargs):
        result = select(*args, **kwargs)
        add("codex", paths[changed], encode(initial[changed].replace(b"root", b"fork")))
        return result

    monkeypatch.setattr(migration, "_export_selection", replace_after_preview)
    with pytest.raises(migration.SessionSourceChangedError, match="变化"):
        export(package, {keys["main"]}, codex_groups={keys["main"]: (keys["worker"],)}, content_mode=mode)
    assert package.read_bytes() == b"keep previous"


def test_direct_export_of_rotated_root_includes_current_worker(source, tmp_path):
    add, export = source
    prefix = _header(CURRENT) + _page_message(1, "old")
    old = add("codex", _path(CURRENT), prefix)
    rotated = _path(CURRENT).replace(".jsonl", "_" + FIRST + ".jsonl")
    add("codex", rotated, _header(CURRENT, 2, CURRENT, len(prefix)) + _page_message(3, "new"))
    worker = integrity._rollout("worker", parent_thread_id=CURRENT) + _message("子代理最新结果")
    add("codex", "sessions/worker.jsonl", worker)
    package = tmp_path / "direct.asxsession"
    result = export(package, {old})
    assert result.session_count == 1 and result.file_count == 2 and not result.skipped_keys
    with zipfile.ZipFile(package) as bundle:
        assert b"new" in bundle.read("files/0/" + rotated)
        assert bundle.read("files/0/sessions/worker.jsonl") == worker


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_shrink_beyond_preview_before_copy_keeps_backup(source, tmp_path, monkeypatch, mode):
    add, export = source
    path = "sessions/main.jsonl"
    prefix = integrity._rollout("root") + _message("earlier") * migration.MAX_SCAN_LINES
    key = add("codex", path, prefix + _message("latest") * 3)
    package = tmp_path / "prior.asxsession"
    package.write_bytes(b"previous")
    select = migration._export_selection

    def truncate_after_preview(*args, **kwargs):
        result = select(*args, **kwargs)
        add("codex", path, prefix)
        return result

    monkeypatch.setattr(migration, "_export_selection", truncate_after_preview)
    with pytest.raises(migration.SessionSourceChangedError, match="变化"):
        export(package, {key}, codex_groups={}, content_mode=mode)
    assert package.read_bytes() == b"previous"


def test_terminated_large_record_does_not_read_the_archive_again(source, tmp_path, monkeypatch):
    add, export = source
    raw = integrity._rollout("root") + _message("x" * (2 * 1024 * 1024))
    key = add("codex", "sessions/main.jsonl", raw)
    package = tmp_path / "large.asxsession"
    original = migration._ExportBundle.open

    def writes_only(bundle, name, mode="r", *args, **kwargs):
        assert mode == "w"
        return original(bundle, name, mode, *args, **kwargs)

    monkeypatch.setattr(migration._ExportBundle, "open", writes_only)
    export(package, {key}, codex_groups={})
    with zipfile.ZipFile(package) as bundle:
        assert bundle.read("files/0/sessions/main.jsonl") == raw


def test_non_json_legacy_tail_is_copied_exactly(source, tmp_path):
    add, export = source
    raw = integrity._rollout("root") + b"legacy non-JSON\n"
    key = add("codex", "sessions/main.jsonl", raw)
    package = tmp_path / "legacy.asxsession"
    export(package, {key}, codex_groups={})
    with zipfile.ZipFile(package) as bundle:
        assert bundle.read("files/0/sessions/main.jsonl") == raw


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_interrupted_remote_stream_cannot_publish_empty_manifest(tmp_path, monkeypatch, mode):
    class Disconnected(BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise EOFError("disconnected")
            return super().read(1)

        readline = read

    sftp = _SessionSFTP()
    _patch_session_ssh(monkeypatch, sftp)
    relative = "sessions/session.jsonl"
    remote = f"{sftp.home}/.codex/{relative}"
    sftp.add_file(remote, integrity._rollout("main") + _message("latest"))
    select = migration._export_selection

    def interrupt_after_preview(*args, **kwargs):
        result = select(*args, **kwargs)
        monkeypatch.setattr(sftp, "open", lambda path, mode: Disconnected(sftp.files[path]))
        return result

    monkeypatch.setattr(migration, "_export_selection", interrupt_after_preview)
    package = tmp_path / "failed.asxsession"
    with pytest.raises(migration.SessionSourceChangedError, match="中断"):
        migration.export_remote_sessions(
            "gpu", package, {"ssh:gpu:codex:" + relative}, content_mode=mode, codex_groups={},
        )
    assert not package.exists() and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize("changed", ["main", "worker"])
def test_changes_after_copy_abort_package_and_retry_includes_tail(source, tmp_path, monkeypatch, mode, changed):
    add, export = source
    data = {
        "main": integrity._rollout("root") + _message("开场"),
        "worker": integrity._rollout("worker", parent_thread_id="root") + _message("子任务"),
    }
    paths = {name: f"sessions/{name}.jsonl" for name in data}
    keys = {name: add("codex", paths[name], raw) for name, raw in data.items()}
    package = tmp_path / "tail.asxsession"

    def run():
        return export(package, {keys["main"]}, content_mode=mode, codex_groups={keys["main"]: (keys["worker"],)})

    assert run().file_count == 2
    backup = package.read_bytes()
    original = migration._encode_manifest
    updated = data[changed] + _message("倒数第二条") + _message("最后一条")

    def append_during_manifest(manifest):
        # The old file has already reached EOF and passed all per-stream checks.
        add("codex", paths[changed], updated)
        return original(manifest)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_encode_manifest", append_during_manifest)
        with pytest.raises(migration.SessionSourceChangedError, match="变化"):
            run()
    assert package.read_bytes() == backup
    assert not list(tmp_path.glob("*.tmp"))
    assert run().file_count == 2
    with zipfile.ZipFile(package) as bundle:
        assert bundle.read("files/0/" + paths[changed]) == updated


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_local_file_disappears_or_same_size_replacement_before_publish(tmp_path, monkeypatch, change):
    home = tmp_path / "source"
    current = home / "sessions" / "main.jsonl"
    current.parent.mkdir(parents=True)
    current.write_bytes(integrity._rollout("root") + _message("before"))
    package = tmp_path / "new.asxsession"
    original = migration._encode_manifest

    def change_during_manifest(manifest):
        if change == "removed":
            current.unlink()
        else:
            other = current.with_name("replacement.jsonl")
            other.write_bytes(integrity._rollout("root") + _message("latest"))
            info = current.stat()
            assert other.stat().st_size == info.st_size
            os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
            other.replace(current)
        return original(manifest)

    monkeypatch.setattr(migration, "_encode_manifest", change_during_manifest)
    with pytest.raises(migration.SessionSourceChangedError):
        migration.export_sessions(
            package, {"codex:sessions/main.jsonl"}, claude_home=tmp_path / "empty", codex_home=home, codex_groups={},
        )
    assert not package.exists() and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_zip_member_short_write_even_without_exception_aborts_package(source, tmp_path, monkeypatch, mode):
    add, export = source
    key = add("codex", "sessions/main.jsonl", integrity._rollout("root") + _message("latest"))
    package = tmp_path / "backup.asxsession"
    export(package, {key}, content_mode=mode, codex_groups={})
    previous = package.read_bytes()
    original = zipfile.ZipFile.open

    @contextmanager
    def incomplete_member(bundle, name, *args, **kwargs):
        with original(bundle, name, *args, **kwargs) as stream:
            if str(name).startswith("files/"):
                write = stream.write
                stream.write = lambda data: write(data[:-1])
            yield stream

    monkeypatch.setattr(zipfile.ZipFile, "open", incomplete_member)
    with pytest.raises(migration.SessionPackageWriteError, match="长度"):
        export(package, {key}, content_mode=mode, codex_groups={})
    assert package.read_bytes() == previous
    assert not list(tmp_path.glob("*.tmp"))
