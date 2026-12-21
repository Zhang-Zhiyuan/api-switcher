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
def test_codex_export_round_trip_keeps_only_explicitly_selected_file(source, tmp_path, monkeypatch, compact, choice):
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
    assert exported.session_count == exported.file_count == 1
    assert not exported.skipped_keys and exported.omitted_output_count == int(compact)
    with zipfile.ZipFile(package) as bundle:
        [entry] = json.loads(bundle.read("manifest.json"))["sessions"]
        assert not any(key.startswith("codex_") for key in entry)
        if choice == "main":
            assert "sessions/child.jsonl" not in json.dumps(entry)
            assert "sessions/copy.jsonl" not in json.dumps(entry)
        [file] = entry["files"]
        assert file["main"] and file["relative_path"] == relative
        assert sorted(bundle.namelist()) == sorted(["manifest.json", file["archive_path"]])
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
    else:
        target_sftp = _SessionSFTP()
        _patch_session_ssh(monkeypatch, target_sftp)
        imported = migration.import_sessions_to_ssh("gpu", package)
        assert target_sftp.files[f"{target_sftp.home}/.codex/{relative}"] == data
        index = target_sftp.files[f"{target_sftp.home}/.codex/session_index.jsonl"]
    assert imported.session_count == imported.file_count == 1
    assert json.loads(index)["id"] == selected.session_id
