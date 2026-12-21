"""Codex migration treats related rollouts as one conversation by default."""
import json
import os
import zipfile

import pytest

from core import session_migration as migration
from test_portable_migration import _SessionSFTP, _patch_session_ssh


def _line(item):
    return (json.dumps(item) + "\n").encode()


def _rollout(**meta):
    return _line({"type": "session_meta", "payload": {"cwd": "/project", **meta}}) + _line({
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": [{"text": "Same first question"}]},
    })


@pytest.fixture(params=[False, True], ids=["local", "ssh"])
def source(request, monkeypatch, tmp_path):
    home = tmp_path / "source"
    monkeypatch.setattr(migration, "default_codex_home", lambda: home)
    monkeypatch.setattr(migration, "default_claude_home", lambda: tmp_path / "empty")
    if request.param:
        sftp = _SessionSFTP()
        _patch_session_ssh(monkeypatch, sftp)
        return "gpu", lambda path, data: sftp.add_file(f"{sftp.home}/.codex/{path}", data)

    def write(path, data):
        file = home / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        os.utime(file, (1779000000, 1779000000))  # Same mtime as the simulated SFTP files.

    return None, write


def test_only_resolvable_codex_children_fold_into_the_root(source):
    ssh, write = source
    metadata = {
        "grandchild": {"parent_thread_id": "child"},
        "child": {"source": {"subagent": {"thread_spawn": {"parent_thread_id": "main"}}}},
        "review": {"source": {"subagent": "review"}, "session_id": "main"},
        "main": {},
        "independent": {},
        "fork": {"forked_from_id": "main"},
        "ordinary": {"session_id": "main"},
        "orphan": {"parent_thread_id": "missing"},
        "a": {"parent_thread_id": "b"},
        "b": {"parent_thread_id": "a"},
    }
    for name, extra in metadata.items():
        write(f"sessions/{name}.jsonl", _rollout(id=name, **extra))
    # File stems are fallback display IDs, not evidence of duplicate threads.
    for day in ("01", "02"):
        write(f"sessions/{day}/same.jsonl", _rollout())

    children = {"child", "grandchild", "review"}
    visible = migration.list_sessions("codex", ssh_name=ssh)
    assert {item.session_id for item in visible} == (set(metadata) - children) | {"same"}
    assert len(visible) == len(metadata) - len(children) + 2
    main = next(item for item in visible if item.session_id == "main")
    assert main.codex_child_count == 3 and not main.codex_is_child
    expanded = migration.list_sessions("codex", ssh_name=ssh, include_codex_auxiliary=True)
    assert len({item.key for item in expanded}) == len(metadata) + 2
    assert {item.session_id for item in expanded if item.codex_is_child} == children
    assert {item.codex_main_id for item in expanded if item.codex_is_child} == {"main"}
    assert not any(item.codex_is_copy for item in expanded)
    assert {item.key for item in migration.list_sessions("codex", ssh_name=ssh)} == {item.key for item in visible}


def test_replayed_history_cannot_overwrite_thread_identity_or_hide_user_forks(source):
    ssh, write = source
    write("sessions/main.jsonl", _rollout(id="main", thread_source="user"))
    fork = _rollout(id="fork", thread_source="user", forked_from_id="main", parent_thread_id="main")
    write("sessions/fork.jsonl", b"\xef\xbb\xbf" + fork + _rollout(id="main"))
    write("sessions/sub.jsonl", _rollout(
        id="sub", session_id="main", parent_thread_id="archived", thread_source="subagent",
    ))
    write("sessions/worker.jsonl", _rollout(
        id="review", session_id="main", source={"subagent": {"other": "review"}},
    ))
    visible = migration.list_sessions("codex", ssh_name=ssh)
    assert {item.session_id: item.codex_child_count for item in visible} == {"main": 2, "fork": 0}


def test_user_forks_remain_visible_even_with_inherited_worker_metadata(source):
    ssh, write = source
    spawned = {"subagent": {"thread_spawn": {"parent_thread_id": "main"}}}
    write("sessions/main.jsonl", _rollout(id="main", thread_source="user"))
    write("sessions/user.jsonl", _rollout(id="user", thread_source="user", source=spawned))
    write("sessions/fork.jsonl", _rollout(id="fork", parent_thread_id="main", forked_from_id="main"))
    write("sessions/worker.jsonl", _rollout(
        id="worker", source=spawned, thread_source="subagent", session_id="main", forked_from_id="main",
    ))
    visible = migration.list_sessions("codex", ssh_name=ssh)
    assert {item.session_id: item.codex_child_count for item in visible} == {"main": 1, "user": 0, "fork": 0}


def test_nested_workers_scale_without_recursion_and_read_only_the_header(source):
    ssh, write = source
    write("sessions/main.jsonl", _rollout(id="main"))
    # Descendants first, so following parent links recursively could exceed
    # Python's stack before the root is reached.
    for i in range(1050):
        parent = str(i + 1) if i < 1049 else "main"
        write(f"sessions/{i:04d}.jsonl", _rollout(id=str(i), parent_thread_id=parent))
    [root] = migration.list_sessions("codex", ssh_name=ssh)
    assert root.codex_child_count == 1050
    assert all(item.message_count == 0 for item in root.codex_auxiliary)


def test_copy_selection_uses_file_mtime_before_size_even_with_a_shared_index(tmp_path):
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    for name, mtime, padding in (("older", 1, 500), ("smaller", 2, 0), ("winner", 2, 100)):
        file = sessions / f"{name}.jsonl"
        file.write_bytes(_rollout(id="main", extra="x" * padding))
        os.utime(file, (1779000000 + mtime,) * 2)
    (home / "session_index.jsonl").write_bytes(_line({
        "id": "main", "thread_name": "Indexed", "updated_at": "2026-10-01T00:00:00Z",
    }) * 2)
    [main] = migration.list_sessions("codex", claude_home=tmp_path / "empty", codex_home=home)
    assert main.source_path.name == "winner.jsonl" and main.title == "Indexed"
    assert main.codex_copy_count == 2 and not main.codex_is_copy


@pytest.mark.parametrize("compact", [False, True], ids=["default-full", "compact"])
@pytest.mark.parametrize("choice", ["main", "child", "copy"])
def test_codex_export_round_trip_keeps_workers_under_one_main(source, tmp_path, monkeypatch, compact, choice):
    ssh, write = source
    monkeypatch.setattr(migration, "COMPACT_TOOL_OUTPUT_LIMIT_BYTES", 32)
    files = {
        "main": _rollout(id="root", extra="longer than copy"),
        "copy": _rollout(id="root"),
        "child": _rollout(id="worker", parent_thread_id="root"),
    }
    for name, content in files.items():
        files[name] = content + _line({
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": name, "output": "x" * 512},
        })
        write(f"sessions/{name}.jsonl", files[name])

    def listing(**options):
        if ssh:
            return migration.list_remote_sessions(ssh, "codex", **options)
        return migration.list_sessions("codex", **options)

    [root] = listing()
    assert root.relative_path == "sessions/main.jsonl"
    assert (root.codex_child_count, root.codex_copy_count) == (1, 1)
    expanded = listing(include_codex_auxiliary=True)
    relative = f"sessions/{choice}.jsonl"
    [selected] = [item for item in expanded if item.relative_path == relative]
    assert selected.codex_is_copy == (choice == "copy")
    assert selected.codex_is_child == (choice == "child")

    package = tmp_path / "one.asxsession"
    options = {"content_mode": migration.CONTENT_MODE_COMPACT} if compact else {}
    if ssh:
        exported = migration.export_remote_sessions(ssh, package, {selected.key}, **options)
    else:
        exported = migration.export_sessions(package, {selected.key}, **options)
    count = 2 if choice == "main" else 1
    assert exported.session_count == 1 and exported.file_count == count
    assert not exported.skipped_keys and exported.omitted_output_count == count * int(compact)
    summary = migration.inspect_package(package)
    assert summary.session_count == 1 and summary.file_count == count and summary.providers == {"codex": 1}
    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert not any(key.startswith("codex_") for key in entry)
        if choice == "main":
            worker = entry["files"][1]
            assert not worker["main"] and worker["relative_path"] == "sessions/child.jsonl"
            worker_data = bundle.read(worker["archive_path"])
            if compact:
                assert json.loads(worker_data.splitlines()[2])["payload"]["output"] == migration.COMPACT_TOOL_OUTPUT_MARKER
            else:
                assert worker_data == files["child"]
            assert "sessions/copy.jsonl" not in json.dumps(entry)
        file = entry["files"][0]
        assert file["main"] and file["relative_path"] == relative
        assert len(entry["files"]) == count
        assert sorted(bundle.namelist()) == sorted(["manifest.json", *(f["archive_path"] for f in entry["files"])])
        data = bundle.read(file["archive_path"])
    if compact:
        assert data.splitlines()[:2] == files[choice].splitlines()[:2]
        payload = json.loads(data.splitlines()[2])["payload"]
        assert payload["call_id"] == choice and payload["output"] == migration.COMPACT_TOOL_OUTPUT_MARKER
    else:
        assert data == files[choice]

    if ssh:
        target = tmp_path / "dest"
        imported = migration.import_sessions(package, codex_home=target)
        assert (target / relative).read_bytes() == data
        index = (target / "session_index.jsonl").read_bytes()
        [restored] = migration.list_sessions("codex", codex_home=target)
    else:
        target_sftp = _SessionSFTP()
        _patch_session_ssh(monkeypatch, target_sftp)
        imported = migration.import_sessions_to_ssh("gpu", package)
        assert target_sftp.files[f"{target_sftp.home}/.codex/{relative}"] == data
        index = target_sftp.files[f"{target_sftp.home}/.codex/session_index.jsonl"]
        [restored] = migration.list_sessions("codex", ssh_name="gpu")
    assert restored.session_id == selected.session_id and restored.codex_child_count == count - 1
    assert imported.session_count == 1 and imported.file_count == count
    assert json.loads(index)["id"] == selected.session_id


def test_shared_session_metadata_does_not_absorb_a_user_fork_or_its_worker(source):
    ssh, write = source
    write("sessions/root.jsonl", _rollout(id="root", thread_source="user"))
    write("sessions/fork.jsonl", _rollout(
        id="root", session_id="root", thread_id="fork", thread_source="user", forked_from_id="root",
    ))
    write("sessions/worker.jsonl", _rollout(
        id="root", session_id="root", thread_id="worker", thread_source="subagent", parent_thread_id="fork",
    ))
    records = migration.list_sessions("codex", ssh_name=ssh)
    assert {row.session_id: row.codex_child_count for row in records} == {"root": 0, "fork": 1}


def test_explicit_worker_and_root_are_packed_once_and_stay_grouped_after_remap(source, tmp_path):
    ssh, write = source
    write("sessions/main.jsonl", _rollout(id="root"))
    write("sessions/nested/task.jsonl", _rollout(id="worker", parent_thread_id="root"))
    write("sessions/nested/deep.jsonl", _rollout(id="deep", parent_thread_id="worker"))
    rows = migration.list_sessions("codex", ssh_name=ssh, include_codex_auxiliary=True)
    keys = {row.key for row in rows}
    package = tmp_path / "group.asxsession"
    groups = migration.codex_export_groups(rows, keys)
    if ssh:
        result = migration.export_remote_sessions(ssh, package, keys, codex_groups=groups)
    else:
        result = migration.export_sessions(package, keys, codex_groups=groups)
    assert (result.session_count, result.file_count, result.skipped_keys) == (1, 3, [])
    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert len(entry["files"]) == 3 and sum(f["main"] for f in entry["files"]) == 1
    target = tmp_path / "destination"
    project = tmp_path / "new"
    imported = migration.import_sessions(package, codex_home=target, target_project_path=project)
    assert (imported.session_count, imported.file_count) == (1, 3)
    [root] = migration.list_sessions("codex", codex_home=target)
    assert root.codex_child_count == 2 and root.session_id == "root"
    assert {r.project_path for r in (root, *root.codex_auxiliary)} == {str(project.resolve())}
    (target / "sessions/nested/task.jsonl").unlink()
    repeat = migration.import_sessions(package, codex_home=target, target_project_path=project)
    assert (repeat.session_count, repeat.file_count, repeat.skipped_existing) == (0, 1, 2)
    assert json.loads((target / "session_index.jsonl").read_bytes())["id"] == "root"
    [root] = migration.list_sessions("codex", codex_home=target)
    assert root.codex_child_count == 2


def test_stale_worker_link_cannot_smuggle_an_unrelated_conversation(source, tmp_path):
    ssh, write = source
    write("sessions/main.jsonl", _rollout(id="root"))
    write("sessions/task.jsonl", _rollout(id="worker", parent_thread_id="root"))
    [root] = migration.list_sessions("codex", ssh_name=ssh)
    keys = {root.key}
    groups = migration.codex_export_groups([root], keys)
    write("sessions/task.jsonl", _rollout(id="private", thread_source="user"))
    package = tmp_path / "protected.asxsession"
    package.write_bytes(b"previous backup")
    with pytest.raises(migration.SessionSourceChangedError):
        if ssh:
            migration.export_remote_sessions(ssh, package, keys, codex_groups=groups)
        else:
            migration.export_sessions(package, keys, codex_groups=groups)
    assert package.read_bytes() == b"previous backup"


def test_import_order_cannot_promote_an_older_copy(tmp_path):
    source = tmp_path / "source"
    folder = source / "sessions"
    folder.mkdir(parents=True)
    for name, timestamp in [("new", 1779000100), ("old", 1779000000)]:
        file = folder / f"{name}.jsonl"
        file.write_bytes(_rollout(id="root", padding="x" * (500 if name == "old" else 0)))
        os.utime(file, (timestamp, timestamp))
    rows = migration.list_sessions("codex", codex_home=source, include_codex_auxiliary=True)
    package = tmp_path / "copies.asxsession"
    result = migration.export_sessions(package, {row.key for row in rows}, codex_home=source)
    assert (result.session_count, result.file_count) == (1, 2)
    target = tmp_path / "destination"
    imported = migration.import_sessions(package, codex_home=target)
    assert (imported.session_count, imported.file_count) == (1, 2)
    [root] = migration.list_sessions("codex", codex_home=target)
    assert root.relative_path == "sessions/new.jsonl" and root.codex_copy_count == 1
