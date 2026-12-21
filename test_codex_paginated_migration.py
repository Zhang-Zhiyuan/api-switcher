"""Paginated rollouts from temporary folders and in-memory SSH servers only."""
import json
import zipfile
from io import BytesIO

import pytest

from core import codex_history, session_migration as migration
import test_codex_session_grouping as grouping
import test_session_index_recovery as recovery
from test_session_migration_security import _write_session_package


source = grouping.source
destination = recovery.target
FIRST = "019d1010-0001-7123-8123-012345678901"
MIDDLE = "019d1010-0002-7123-8123-012345678902"
CURRENT = "019d1010-0003-7123-8123-012345678903"


def _path(thread):
    day = {FIRST: "01", MIDDLE: "02", CURRENT: "03"}[thread]
    return f"sessions/2026/04/{day}/rollout-2026-04-{day}T09-00-00-{thread}.jsonl"


def _row(ordinal, kind, payload):
    data = {"type": kind, "ordinal": ordinal, "payload": payload}
    return (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")


def _header(thread, start=0, previous=None, offset=0):
    meta = {"id": thread, "session_id": thread, "cwd": "/project", "history_mode": "paginated"}
    if previous:
        meta["history_base"] = {
            "thread_id": previous, "end_ordinal_exclusive": start, "end_byte_offset": offset,
        }
    return _row(start, "session_meta", meta)


def _message(ordinal, text):
    return _row(ordinal, "response_item", {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
    })


def _assert_flat(raw, messages):
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [row["ordinal"] for row in rows] == list(range(len(rows)))
    assert rows[0]["type"] == "session_meta"
    assert rows[0]["payload"]["id"] == CURRENT
    assert rows[0]["payload"]["session_id"] == CURRENT
    assert all("history_base" not in row["payload"] for row in rows if row["type"] == "session_meta")
    assert [row["payload"]["content"][0]["text"] for row in rows
            if row["payload"].get("type") == "message"] == messages
    return rows


def _export(ssh, package, **options):
    # The UI supplies an empty worker snapshot for an ordinary main thread.
    key = f"codex:{_path(CURRENT)}"
    if ssh:
        return migration.export_remote_sessions(
            ssh, package, {f"ssh:{ssh}:{key}"}, provider="codex", codex_groups={}, **options,
        )
    return migration.export_sessions(package, {key}, codex_groups={}, **options)


@pytest.mark.parametrize("compact", [False, True], ids=["full", "compact"])
def test_paginated_export_flattens_only_referenced_prefixes(source, tmp_path, monkeypatch, compact):
    ssh, write = source
    # UTF-8 byte offsets are local to each predecessor, even when that file
    # itself starts at a nonzero ordinal. Each branch continued past its fork.
    prefix = _header(FIRST) + _message(1, "第一段")
    prefix += _row(2, "response_item", {
        "type": "function_call_output", "call_id": "first-call", "output": "x" * 512,
    })
    middle = _header(MIDDLE, 3, FIRST, len(prefix)) + _message(4, "第二段")
    tail = _header(CURRENT, 5, MIDDLE, len(middle)) + _message(6, "第三段")
    write(_path(FIRST), prefix + _message(3, "unrelated-first-branch"))
    write(_path(MIDDLE), middle + _message(5, "unrelated-middle-branch"))
    write(_path(CURRENT), tail)
    monkeypatch.setattr(migration, "COMPACT_TOOL_OUTPUT_LIMIT_BYTES", 128)
    package = tmp_path / "flat.asxsession"
    result = _export(ssh, package, content_mode="compact" if compact else "full")
    assert result.session_count == result.file_count == 1
    assert result.omitted_output_count == int(compact)
    summary = migration.inspect_package(package)
    assert summary.incomplete_codex_count == 0 and summary.file_count == summary.session_count == 1

    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert entry["session_id"] == CURRENT
        [file] = entry["files"]
        assert file["main"] and file["relative_path"] == _path(CURRENT)
        assert len(bundle.namelist()) == 2
        raw = bundle.read(file["archive_path"])
        assert file["size"] == len(raw) == result.total_bytes
    rows = _assert_flat(raw, ["第一段", "第二段", "第三段"])
    [tool] = [row["payload"] for row in rows if row["payload"].get("type") == "function_call_output"]
    assert tool["call_id"] == "first-call"
    assert tool["output"] == (migration.COMPACT_TOOL_OUTPUT_MARKER if compact else "x" * 512)

    home = tmp_path / "restored"
    project = tmp_path / "moved"
    imported = migration.import_sessions(package, codex_home=home, target_project_path=project)
    assert imported.session_count == imported.file_count == 1 and imported.recovered_codex_count == 0
    restored = _assert_flat((home / _path(CURRENT)).read_bytes(), ["第一段", "第二段", "第三段"])
    assert restored[0]["payload"]["cwd"] == str(project.resolve())
    assert json.loads((home / recovery.INDEX).read_bytes())["id"] == CURRENT
    assert not (home / _path(FIRST)).exists() and not (home / _path(MIDDLE)).exists()


@pytest.mark.parametrize("fault", ["missing", "wrong-id", "truncated-prefix"])
def test_missing_or_invalid_history_prevents_replacing_backup(source, tmp_path, fault):
    ssh, write = source
    prefix = _header(MIDDLE if fault == "wrong-id" else FIRST) + _message(1, "earlier")
    if fault != "missing":
        write(_path(FIRST), prefix[:-5] if fault == "truncated-prefix" else prefix)
    write(_path(CURRENT), _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "latest"))
    package = tmp_path / "existing.asxsession"
    package.write_bytes(b"previous backup")
    with pytest.raises(ValueError):
        _export(ssh, package)
    assert package.read_bytes() == b"previous backup"


def test_legacy_tail_requires_explicit_recovery_and_is_idempotent(destination):
    tail = _header(CURRENT, 51, MIDDLE, 4096) + _message(52, "retained") + _message(53, "latest")
    _write_session_package(
        destination.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT, content=tail,
    )
    summary = migration.inspect_package(destination.package)
    assert summary.incomplete_codex_count == 1
    with pytest.raises(ValueError):
        destination.run()
    assert destination.read(_path(CURRENT)) is None and destination.read(recovery.INDEX) is None

    options = {"recover_incomplete": True, "target_project_path": destination.project}
    imported = destination.run(**options)
    assert imported.session_count == imported.file_count == imported.recovered_codex_count == 1
    raw = destination.read(_path(CURRENT))
    rows = _assert_flat(raw, ["retained", "latest"])
    assert rows[0]["payload"]["cwd"] == str(destination.project)
    index = destination.read(recovery.INDEX)
    assert json.loads(index)["id"] == CURRENT
    repeated = destination.run(**options)
    assert repeated.session_count == repeated.file_count == repeated.recovered_codex_count == 0
    assert repeated.skipped_existing == 1
    assert destination.read(_path(CURRENT)) == raw and destination.read(recovery.INDEX) == index


@pytest.mark.parametrize("preamble", [b"", b"legacy text\n{}\r\n\t\n"])
def test_unpaginated_full_export_remains_byte_exact(source, tmp_path, preamble):
    ssh, write = source
    original = preamble + (
        json.dumps({"type": "session_meta", "payload": {"id": CURRENT, "cwd": "/ordinary"}}).encode()
        + b'\r\n{"type":"event_msg", "payload":{"text":"keep spacing"}}\r\n'
    )
    write(_path(CURRENT), original)
    package = tmp_path / "ordinary.asxsession"
    result = _export(ssh, package)
    assert result.session_count == result.file_count == 1
    assert migration.inspect_package(package).incomplete_codex_count == 0
    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert bundle.read(entry["files"][0]["archive_path"]) == original


def test_empty_preamble_counts_toward_prefix_bytes_not_ordinals(source, tmp_path):
    ssh, write = source
    prefix = b"\xef\xbb\xbf\r\n \t\n" + _header(FIRST) + _message(1, "earlier")
    write(_path(FIRST), prefix + _message(2, "other branch"))
    write(_path(CURRENT), b"\n\n" + _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "latest"))
    package = tmp_path / "empty-prefix.asxsession"
    assert _export(ssh, package).session_count == 1
    with zipfile.ZipFile(package) as bundle:
        _assert_flat(bundle.read("files/0/" + _path(CURRENT)), ["earlier", "latest"])


def test_empty_preamble_cannot_hide_incomplete_history(destination):
    tail = b"\xef\xbb\xbf\n\t \r\n" + _header(CURRENT, 5, MIDDLE, 4096) + _message(6, "latest")
    _write_session_package(
        destination.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT, content=tail,
    )
    assert migration.inspect_package(destination.package).incomplete_codex_count == 1
    with pytest.raises(codex_history.HistoryError):
        destination.run()
    assert destination.read(_path(CURRENT)) is None
    assert destination.run(recover_incomplete=True).recovered_codex_count == 1
    _assert_flat(destination.read(_path(CURRENT)), ["latest"])


@pytest.mark.parametrize("prefix", [b"legacy line\n", b'{"type":"session_meta","payload":{}}\n', _message(0, "keep")])
def test_nonempty_prefix_never_silently_drops_records_before_paginated_header(destination, prefix):
    tail = prefix + _header(CURRENT, 5, MIDDLE, 4096) + _message(6, "latest")
    _write_session_package(
        destination.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT, content=tail,
    )
    with pytest.raises(codex_history.HistoryError, match="非空记录"):
        migration.inspect_package(destination.package)
    for recover in (False, True):
        with pytest.raises(codex_history.HistoryError, match="非空记录"):
            destination.run(recover_incomplete=recover)
    assert destination.read(_path(CURRENT)) is None and destination.read(recovery.INDEX) is None


def test_rollout_suffix_selects_archived_segment_without_changing_logical_id(source, tmp_path):
    ssh, write = source
    physical = _path(CURRENT).replace(".jsonl", "_" + FIRST + ".jsonl")
    prefix = _header(CURRENT) + _message(1, "oldest")
    write(physical.replace("sessions/", "archived_sessions/"), prefix + _message(2, "other branch"))
    write(_path(CURRENT), _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "latest"))
    package = tmp_path / "suffix.asxsession"
    assert _export(ssh, package).session_count == 1
    with zipfile.ZipFile(package) as bundle:
        _assert_flat(bundle.read("files/0/" + _path(CURRENT)), ["oldest", "latest"])


def test_large_predecessor_with_same_mtime_cannot_hide_latest_page(source, tmp_path):
    ssh, write = source
    first = _path(CURRENT)
    latest = first.replace(".jsonl", "_" + MIDDLE + ".jsonl")
    prefix = _header(CURRENT) + _message(1, "oldest")
    write(first, prefix + _message(2, "not inherited " * 200))
    write(latest, _header(CURRENT, 2, CURRENT, len(prefix)) + _message(3, "latest"))
    [record] = migration.list_sessions("codex", ssh_name=ssh)
    assert record.relative_path == latest and record.codex_copy_count == 1
    package = tmp_path / "current.asxsession"
    if ssh:
        result = migration.export_remote_sessions(ssh, package, {record.key}, provider="codex", codex_groups={})
    else:
        result = migration.export_sessions(package, {record.key}, codex_groups={})
    assert result.file_count == result.session_count == 1
    with zipfile.ZipFile(package) as bundle:
        _assert_flat(bundle.read("files/0/" + latest), ["oldest", "latest"])


def test_legacy_provider_case_cannot_hide_missing_page(destination):
    _write_session_package(
        destination.package, provider="Codex", relative_path=_path(CURRENT), session_id=CURRENT,
        content=_header(CURRENT, 51, MIDDLE, 4096) + _message(52, "last"),
    )
    assert migration.inspect_package(destination.package).incomplete_codex_count == 1
    with pytest.raises(codex_history.HistoryError):
        destination.run()
    assert destination.read(_path(CURRENT)) is None
    assert destination.run(recover_incomplete=True).recovered_codex_count == 1


@pytest.mark.parametrize("stamp", [None, 1779000000])
def test_importing_legacy_pages_as_copies_keeps_leaf_current(tmp_path, stamp):
    first = _path(CURRENT)
    latest = first.replace(".jsonl", "_" + MIDDLE + ".jsonl")
    prefix = _header(CURRENT) + _message(1, "oldest")
    parts = [(first, prefix + _message(2, "not inherited " * 200)),
             (latest, _header(CURRENT, 2, CURRENT, len(prefix)) + _message(3, "latest"))]
    package = tmp_path / "legacy.asxsession"
    sessions = []
    with zipfile.ZipFile(package, "w") as bundle:
        for i, (relative, data) in enumerate(parts):
            archive = f"files/{i}/{relative}"
            bundle.writestr(archive, data)
            entry = dict(relative_path=relative, archive_path=archive, main=True, source_mtime=stamp)
            sessions.append(dict(relative_path=relative, files=[entry], provider="codex", session_id=CURRENT,
                                 title=f"part {i}"))
        bundle.writestr("manifest.json", json.dumps(dict(
            format=migration.PACKAGE_FORMAT, version=migration.PACKAGE_VERSION, sessions=sessions,
        )))
    dest = tmp_path / "restored"
    assert migration.inspect_package(package).session_count == 1
    result = migration.import_sessions(package, codex_home=dest)
    assert (result.session_count, result.file_count) == (1, 2)
    [record] = migration.list_sessions("codex", codex_home=dest)
    assert record.relative_path == latest and record.title == "part 1"
    assert (dest / first).read_bytes() == parts[0][1]
    _assert_flat((dest / latest).read_bytes(), ["oldest", "latest"])


def test_duplicate_session_zip_member_is_rejected_before_writing(destination):
    data = _header(CURRENT) + _message(1, "original")
    _write_session_package(
        destination.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT, content=data,
    )
    with pytest.warns(UserWarning, match="Duplicate name"), zipfile.ZipFile(destination.package, "a") as bundle:
        bundle.writestr("files/0/session.jsonl", _header(CURRENT) + _message(1, "replacement"))
    with pytest.raises(ValueError, match="重复"):
        destination.run()
    assert destination.read(_path(CURRENT)) is None


def test_changed_reference_after_selection_cannot_replace_backup(source, tmp_path, monkeypatch):
    ssh, write = source
    for key in (FIRST, MIDDLE):
        prefix = _header(key) + _message(1, key)
        write(_path(key), prefix)
    write(_path(CURRENT), _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "last"))
    select = migration._export_selection

    def change_after_scan(*args, **kwargs):
        result = select(*args, **kwargs)
        write(_path(CURRENT), _header(CURRENT, 2, MIDDLE, len(prefix)) + _message(3, "last"))
        return result

    monkeypatch.setattr(migration, "_export_selection", change_after_scan)
    package = tmp_path / "selection.asxsession"
    package.write_bytes(b"previous backup")
    with pytest.raises(codex_history.HistoryError, match="头部"):
        _export(ssh, package)
    assert package.read_bytes() == b"previous backup"


def test_recovery_rejects_ordinal_gap_before_creating_files(destination):
    tail = _header(CURRENT, 51, MIDDLE, 4096) + _message(53, "gap")
    _write_session_package(
        destination.package, provider="codex", relative_path=_path(CURRENT), session_id=CURRENT, content=tail,
    )
    with pytest.raises(ValueError, match="序号"):
        destination.run(recover_incomplete=True)
    assert destination.read(_path(CURRENT)) is None
    assert destination.read(recovery.INDEX) is None


@pytest.mark.parametrize("changed", [FIRST, CURRENT], ids=["ancestor", "leaf"])
def test_replaced_header_after_chain_validation_cannot_publish(source, tmp_path, monkeypatch, changed):
    ssh, write = source
    prefix = _header(FIRST) + _message(1, "earlier")
    tail = _header(CURRENT, 2, FIRST, len(prefix)) + _message(3, "later")
    write(_path(FIRST), prefix)
    write(_path(CURRENT), tail)
    original = codex_history.History.write

    def replace_before_copy(history, *args, **kwargs):
        raw = prefix if changed == FIRST else tail
        # Same length and ordinals. Even a stream without stat must detect this.
        write(_path(changed), raw.replace(changed.encode(), MIDDLE.encode()))
        return original(history, *args, **kwargs)

    monkeypatch.setattr(codex_history.History, "write", replace_before_copy)
    package = tmp_path / "existing.asxsession"
    package.write_bytes(b"previous backup")
    with pytest.raises(codex_history.HistoryError):
        _export(ssh, package)
    assert package.read_bytes() == b"previous backup"


def test_same_header_and_size_cannot_hide_local_file_replacement(tmp_path):
    path = tmp_path / "segment.jsonl"
    raw = _header(CURRENT) + _message(1, "before")
    path.write_bytes(raw)
    leaf = codex_history.Source(path.name, lambda: path.open("rb"), len(raw))
    limits = {"line_limit": 4096, "byte_limit": 8192}
    with leaf.open() as handle:
        header = codex_history.read_header(handle, 4096)
    history = codex_history.History.resolve(leaf, header, lambda _: None, **limits)
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(raw.replace(b"before", b"change"))
    replacement.replace(path)
    with pytest.raises(codex_history.HistoryError, match="变化"):
        history.write(BytesIO(), **limits)


def test_prefix_offset_inside_a_record_is_not_rounded_to_the_next_line(source, tmp_path):
    ssh, write = source
    prefix = _header(FIRST) + _message(1, "early")
    write(_path(FIRST), prefix + _message(2, "other branch"))
    # Stopping just before LF still leaves parseable JSON.
    write(_path(CURRENT), _header(CURRENT, 2, FIRST, len(prefix) - 1) + _message(3, "latest"))
    with pytest.raises(codex_history.HistoryError):
        _export(ssh, tmp_path / "bad-offset.asxsession")


@pytest.mark.parametrize(("boundary", "expected"), [(2, 2), (4, 3), (6, 4)])
def test_worker_boundary_only_moves_for_headers_before_it(boundary, expected):
    prefix = _header(FIRST) + _message(1, "one") + _message(2, "two")
    middle = _header(MIDDLE, 3, FIRST, len(prefix)) + _message(4, "three")
    header = json.loads(_header(CURRENT, 5, MIDDLE, len(middle)))
    header["payload"]["subagent_history_start_ordinal"] = boundary
    tail = _row(5, "session_meta", header["payload"]) + _message(6, "four")
    files = {FIRST: prefix, MIDDLE: middle, CURRENT: tail}

    def lookup(thread):
        return codex_history.Source(_path(thread).split("/")[-1], lambda: BytesIO(files[thread]), len(files[thread]))

    limits = {"line_limit": 4096, "byte_limit": 8192}
    history = codex_history.History.resolve(lookup(CURRENT), header, lookup, **limits)
    output = BytesIO()
    history.write(output, **limits)
    rows = _assert_flat(output.getvalue(), ["one", "two", "three", "four"])
    assert rows[0]["payload"]["subagent_history_start_ordinal"] == expected
