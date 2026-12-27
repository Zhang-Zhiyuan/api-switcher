"""Verify the last messages, including after native rotation and compression."""
import json
import posixpath
import zipfile

import pytest
from backports import zstd

from core import codex_history, session_migration as sm
import test_session_index_recovery as recovery
from test_session_migration_security import _write_session_package
from test_codex_paginated_migration import CURRENT, FIRST, MIDDLE, _assert_flat, _header, _message, _path
from test_codex_session_grouping import source as source

target = recovery.target


def _export(ssh, dest, key, groups, mode="full"):
    if ssh:
        return sm.export_remote_sessions(ssh, dest, {key}, codex_groups=groups, content_mode=mode)
    return sm.export_sessions(dest, {key}, codex_groups=groups, content_mode=mode)


def _load(dest):
    with zipfile.ZipFile(dest) as z:
        [item] = json.loads(z.read("manifest.json"))["sessions"]
        [entry] = item["files"]
        assert entry["relative_path"] == item["relative_path"]
        assert entry["relative_path"].endswith(".jsonl")
        raw = z.read(entry["archive_path"])
        assert entry["size"] == len(raw)
        return item, raw


@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize("compressed_leaf", [False, True])
def test_selected_then_rotated_twice_includes_new_tail(source, tmp_path, mode, compressed_leaf):
    ssh, write = source
    prefix = _header(CURRENT) + _message(1, "first")
    write(_path(CURRENT), prefix)
    [old] = sm.list_sessions("codex", ssh_name=ssh)
    snapshot = sm.codex_export_groups([old], {old.key})
    second = _header(CURRENT, 2, CURRENT, len(prefix)) + _message(3, "second")
    write(_path(CURRENT).replace(".jsonl", "_" + FIRST + ".jsonl.zst"), zstd.compress(second))
    latest = _path(CURRENT).replace(".jsonl", "_" + MIDDLE + ".jsonl")
    leaf = _header(CURRENT, 4, FIRST, len(second)) + _message(5, "倒数第二条") + _message(6, "最后一条")
    write(latest + ".zst" if compressed_leaf else latest, zstd.compress(leaf) if compressed_leaf else leaf)
    dest = tmp_path / "new.asxsession"
    exp = _export(ssh, dest, old.key, snapshot, mode)
    assert not exp.skipped_keys
    item, raw = _load(dest)
    assert item["relative_path"] == latest
    _assert_flat(raw, ["first", "second", "倒数第二条", "最后一条"])
    restored = tmp_path / "out"
    assert sm.import_sessions(dest, codex_home=restored).session_count == 1
    assert (restored / latest).read_bytes() == raw
    [current] = sm.list_sessions("codex", ssh_name=ssh)
    assert current.relative_path.removesuffix(".zst") == latest
    # Intentionally choosing an older copy must remain possible.
    copies = sm.codex_export_groups([current], {old.key})
    _export(ssh, dest, old.key, copies, mode)
    _assert_flat(_load(dest)[1], ["first"])


def test_native_compressed_leaf_roundtrip_and_truncation(source, tmp_path):
    ssh, write = source
    original = _header(CURRENT) + _message(1, "prefix") + _message(2, "last")
    raw = zstd.compress(original)
    name = _path(CURRENT) + ".zst"
    write(name, raw)
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "standalone.asxsession"
    _export(ssh, dest, record.key, {})
    assert _load(dest)[1] == original
    write(name, raw[:-2])
    with pytest.raises(ValueError):
        _export(ssh, dest, record.key, {})
    assert _load(dest)[1] == original


def test_archived_zstd_reference_uses_uncompressed_cut(source, tmp_path):
    ssh, write = source
    prefix = _header(FIRST) + _message(1, "早期内容" * 100)
    write(_path(FIRST).replace("sessions/", "archived_sessions/") + ".zst",
          zstd.compress(prefix + _message(2, "other branch")))
    write(_path(CURRENT), _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "latest"))
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "old.asxsession"
    _export(ssh, dest, record.key, {})
    _assert_flat(_load(dest)[1], ["早期内容" * 100, "latest"])


def test_rotation_during_copy_protects_old_archive(source, tmp_path, monkeypatch):
    ssh, write = source
    prefix = _header(CURRENT) + _message(1, "earlier")
    write(_path(CURRENT), prefix)
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "old.asxsession"
    dest.write_bytes(b"old")
    encode = sm._encode_manifest

    def rotate(data):
        latest = _path(CURRENT).replace(".jsonl", "_" + MIDDLE + ".jsonl")
        write(latest, _header(CURRENT, 2, CURRENT, len(prefix)) + _message(3, "late"))
        return encode(data)

    monkeypatch.setattr(sm, "_encode_manifest", rotate)
    with pytest.raises(sm.SessionSourceChangedError, match="分页"):
        _export(ssh, dest, record.key, {})
    assert dest.read_bytes() == b"old"


def test_decompression_budget_prevents_publish(source, tmp_path, monkeypatch):
    ssh, write = source
    write(_path(CURRENT) + ".zst", zstd.compress(_header(CURRENT) + _message(1, "x" * 8192)))
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "bomb.asxsession"
    monkeypatch.setattr(sm, "MAX_PACKAGE_FILE_BYTES", 4096)
    with pytest.raises((sm.SessionSourceChangedError, codex_history.HistoryError)):
        _export(ssh, dest, record.key, {})
    assert not dest.exists()


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_stale_index_cannot_hide_last_record_timestamp(source, tmp_path, mode):
    ssh, write = source
    write("session_index.jsonl", json.dumps({
        "id": CURRENT, "thread_name": "custom", "updated_at": "2020-01-01T00:00:00Z",
    }).encode() + b"\n")
    row = json.loads(_message(2, "latest"))
    row["timestamp"] = "2026-12-22T12:34:56.000Z"
    raw = _header(CURRENT) + _message(1, "x" * 100000) + json.dumps(row).encode() + b"\n"
    write(_path(CURRENT), raw)
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "timestamp.asxsession"
    result = _export(ssh, dest, record.key, {}, mode)
    assert result.last_event_at == sm.inspect_package(dest).last_event_at == "2026-12-22T12:34:56+00:00"
    entry, _ = _load(dest)
    assert entry["updated_at"] == result.last_event_at and entry["title"] == "custom"


def test_partly_written_final_record_keeps_previous_export(source, tmp_path):
    ssh, write = source
    write(_path(CURRENT), _header(CURRENT) + _message(1, "start") + b'{"type":"event_msg","payload":')
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    dest = tmp_path / "previous.asxsession"
    dest.write_bytes(b"previous")
    with pytest.raises(sm.SessionSourceChangedError, match="尚未写完"):
        _export(ssh, dest, record.key, {})
    assert dest.read_bytes() == b"previous"


@pytest.mark.parametrize("state", ["older", "diverged", "compressed", "ambiguous"])
def test_extension_after_filename_change_never_leaves_two_main_files(target, state):
    if target.sftp:
        def listdir(directory):
            result = []
            for path in target.sftp.files:
                if posixpath.dirname(path) == directory:
                    info = target.sftp.lstat(path)
                    info.filename = posixpath.basename(path)
                    result.append(info)
            return result
        target.sftp.listdir_attr = listdir
    prior = f"sessions/rollout-{CURRENT}.jsonl"
    latest = f"sessions/rollout-{CURRENT}_{MIDDLE}.jsonl"
    start = _header(CURRENT) + _message(1, "first")
    package = start + _message(2, "last")
    if state == "diverged":
        start += _message(2, "target reply")
    if state == "compressed":
        prior += ".zst"
        start = zstd.compress(start)
    if state == "ambiguous":
        target.write(f"sessions/rollout-{CURRENT}_{FIRST}.jsonl", start)
    target.write(prior, start)
    _write_session_package(target.package, provider="codex", relative_path=latest, session_id=CURRENT, content=package)
    result = target.run(extend_codex=True)
    assert result.extended_codex_count == int(state == "older")
    assert result.conflicting_codex_count == int(state != "older")
    assert target.read(prior) == (package if state == "older" else start)
    assert target.read(latest) is None
