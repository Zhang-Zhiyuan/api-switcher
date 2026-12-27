"""Continuation imports after native Codex rotation, using only synthetic data."""
import json
import posixpath
import zipfile
from pathlib import Path

import pytest

from core import session_migration as migration
from test_codex_paginated_migration import CURRENT, MIDDLE, _assert_flat, _header, _message, _row
import test_session_index_recovery as recovery


target = recovery.target
PRIOR = f"sessions/rollout-{CURRENT}.jsonl"
LATEST = f"sessions/rollout-{CURRENT}_{MIDDLE}.jsonl"


@pytest.fixture
def paged(target, tmp_path):
    if target.sftp:
        def listdir(directory):
            for path in target.sftp.files:
                if posixpath.dirname(path) == directory:
                    attr = target.sftp.lstat(path)
                    attr.filename = posixpath.basename(path)
                    yield attr
        target.sftp.listdir_attr = listdir

    source = tmp_path / "origin"
    (source / "sessions").mkdir(parents=True)

    def export(relative, data):
        (source / relative).write_bytes(data)
        result = migration.export_sessions(
            target.package, {"codex:" + relative}, codex_home=source,
            claude_home=tmp_path / "unused", codex_groups={},
        )
        assert result.session_count == result.file_count == 1

    # The initial unsegmented file retains its original formatting. Once
    # rotated, the real export path through History.write re-encodes it.
    start = _header(CURRENT) + _message(1, "开头") + _row(2, "event_msg", {"n": 1})
    start = start.replace("开头".encode(), b"\\u5f00\\u5934").replace(b"\n", b"\r\n")
    start = start.replace(b'"n": 1', b'"n": ' + b" " * 512 + b"1")
    export(PRIOR, start)
    assert target.run().session_count == 1
    assert target.read(PRIOR) == start
    export(LATEST, _header(CURRENT, 3, CURRENT, len(start)) + _message(4, "最后一条"))
    with zipfile.ZipFile(target.package) as bundle:
        [session] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert session["relative_path"] == LATEST
        raw = bundle.read(session["files"][0]["archive_path"])
    assert len(raw) < len(start)  # Byte size cannot decide which copy is newer.
    _assert_flat(raw, ["开头", "最后一条"])
    return target, start, raw


def test_real_page_rollover_preserves_exact_prefix_and_appends_once(paged):
    target, start, raw = paged
    index = target.read(recovery.INDEX)
    result = target.run(extend_codex=True)
    assert result.extended_codex_count == result.file_count == 1
    assert result.conflicting_codex_count == 0
    expected = start + raw.splitlines(keepends=True)[-1]
    assert target.read(PRIOR) == expected and target.read(LATEST) is None
    _assert_flat(expected, ["开头", "最后一条"])
    again = target.run(extend_codex=True)
    assert again.extended_codex_count == again.conflicting_codex_count == again.file_count == 0
    assert target.read(PRIOR) == expected and target.read(recovery.INDEX) == index


@pytest.mark.parametrize("change", ["message", "header", "bool", "float", "duplicate", "partial", "newer"])
def test_real_page_rollover_rejects_changed_prefix(paged, change):
    target, start, _ = paged
    altered = {
        "message": start.replace(b"\\u5f00", b"\\u5f01"),
        "header": start.replace(b"/project", b"/elsewhere"),
        "bool": start.replace(b"1}}", b"true}}"),
        "float": start.replace(b"1}}", b"1.0}}"),
        "duplicate": start.replace(b'"n":', b'"n":0,"n":'),
        "partial": start.rstrip(),
        "newer": start + _message(3, "目标端续聊"),
    }[change]
    assert altered != start
    target.write(PRIOR, altered)
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(PRIOR) == altered and target.read(LATEST) is None


def test_preserved_prefix_cannot_exceed_output_limit(paged, monkeypatch):
    target, start, _ = paged
    monkeypatch.setattr(migration, "MAX_PACKAGE_TOTAL_BYTES", len(start))
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(PRIOR) == start and target.read(LATEST) is None


def test_changed_during_upload_or_windows_lock_is_preserved(paged, monkeypatch):
    target, start, _ = paged
    changed = start.replace(b"\\u5f00", b"\\u5f01")
    if target.sftp:
        verify = migration._verify_remote_session_temp

        def changed_after_upload(*args):
            verify(*args)
            target.write(PRIOR, changed)

        monkeypatch.setattr(migration, "_verify_remote_session_temp", changed_after_upload)
    else:
        replace = Path.replace

        def busy_once(path, destination):
            if target.read(PRIOR) == start:
                target.write(PRIOR, changed)
                raise PermissionError("busy")
            return replace(path, destination)

        monkeypatch.setattr(Path, "replace", busy_once)

    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(PRIOR) == changed and target.read(LATEST) is None
