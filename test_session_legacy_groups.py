"""A v1 package can declare every Codex worker as a separate main file."""
import json
import zipfile

import pytest

from core import session_migration as migration
import test_session_index_recovery as recovery


INDEX = recovery.INDEX
destination = recovery.target


# Old exports are sorted by activity, so a worker can precede both ancestors.
GROUP = {
    "grandchild": {"parent_thread_id": "child"},
    "child": {"source": {"subagent": {"thread_spawn": {"parent_thread_id": "main"}}}},
    "main": {"thread_source": "user"},
}


def _legacy_package(path, records):
    files = {}
    sessions = []
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for number, (key, meta) in enumerate(records.items()):
            relative = f"sessions/rollout-{key}.jsonl"
            archive = f"files/{number}/{relative}"
            payload = {"id": key, "cwd": "/project", **meta}
            data = (json.dumps({"type": "session_meta", "payload": payload}) + "\n").encode()
            data += b'{"type":"response_item","payload":{"type":"message","role":"user","content":"same"}}\n'
            files[relative] = data
            bundle.writestr(archive, data)
            sessions.append({
                "provider": "codex", "session_id": key, "relative_path": relative, "project_path": "/project",
                "title": "Parent title" if key == "main" else "Same opening prompt",
                "files": [{"relative_path": relative, "archive_path": archive, "main": True, "size": len(data)}],
            })
        bundle.writestr("manifest.json", json.dumps({
            "format": migration.PACKAGE_FORMAT, "version": 1, "sessions": sessions,
        }))
    return files


def _index(destination):
    return [json.loads(line) for line in destination.read(INDEX).splitlines() if line.strip()]


def test_legacy_group_preview_and_import_count_one_conversation_but_preserve_all_files(destination):
    files = _legacy_package(destination.package, GROUP)
    summary = migration.inspect_package(destination.package)
    assert summary.session_count == 1 and summary.providers == {"codex": 1}
    assert summary.file_count == 3 and summary.total_bytes == sum(map(len, files.values()))

    result = destination.run()
    assert (result.session_count, result.file_count, result.repaired_indexes) == (1, 3, 0)
    assert result.skipped_existing == result.skipped_invalid == 0
    assert {name: destination.read(name) for name in files} == files
    [root] = _index(destination)
    assert root["id"] == "main" and root["thread_name"] == "Parent title"

    index = destination.read(INDEX)
    retry = destination.run()
    assert (retry.session_count, retry.file_count, retry.repaired_indexes) == (0, 0, 0)
    assert retry.skipped_existing == 3 and destination.read(INDEX) == index


def test_legacy_retry_after_interrupted_index_write_only_repairs_root(destination, monkeypatch):
    files = _legacy_package(destination.package, GROUP)

    def interrupted(*args):
        raise OSError("append interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(migration, destination.append, interrupted)
        with pytest.raises(OSError, match="append interrupted"):
            destination.run()
    assert {name: destination.read(name) for name in files} == files
    assert destination.read(INDEX) is None
    retry = destination.run()
    assert (retry.session_count, retry.file_count, retry.repaired_indexes) == (0, 0, 1)
    assert [entry["id"] for entry in _index(destination)] == ["main"]
    assert destination.run().repaired_indexes == 0
    assert len(_index(destination)) == 1


def test_legacy_import_of_missing_workers_does_not_count_existing_root_again(destination):
    files = _legacy_package(destination.package, GROUP)
    root = "sessions/rollout-main.jsonl"
    destination.write(root, files[root])
    index = b'{"id":"main","thread_name":"Custom title"}\n'
    destination.write(INDEX, index)
    result = destination.run()
    assert (result.session_count, result.file_count, result.repaired_indexes) == (0, 2, 0)
    assert result.skipped_existing == 1 and destination.read(INDEX) == index
    assert {name: destination.read(name) for name in files} == files


def test_existing_unrelated_root_does_not_receive_workers(destination):
    _legacy_package(destination.package, GROUP)
    unrelated = b'{"type":"session_meta","payload":{"id":"unrelated"}}\n'
    destination.write("sessions/rollout-main.jsonl", unrelated)
    result = destination.run()
    assert (result.file_count, result.skipped_existing, result.skipped_invalid) == (0, 1, 2)
    assert destination.read("sessions/rollout-main.jsonl") == unrelated
    assert destination.read("sessions/rollout-child.jsonl") is None
    assert destination.read(INDEX) is None


@pytest.mark.parametrize(("records", "roots"), [
    ({"child": GROUP["child"]}, {"child"}),
    ({**GROUP, "fork": {"thread_source": "user", "forked_from_id": "main", "parent_thread_id": "main"},
      "independent": {}, "orphan": {"parent_thread_id": "absent"}},
     {"main", "fork", "independent", "orphan"}),
    ({"a": {"parent_thread_id": "b"}, "b": {"parent_thread_id": "a"}}, {"a", "b"}),
], ids=["standalone-worker", "fork-and-unrelated", "cycle"])
def test_legacy_grouping_keeps_independent_and_unresolved_records(destination, records, roots):
    files = _legacy_package(destination.package, records)
    summary = migration.inspect_package(destination.package)
    assert summary.session_count == len(roots) and summary.providers == {"codex": len(roots)}
    result = destination.run()
    assert result.session_count == len(roots) and result.file_count == len(files)
    assert sorted(entry["id"] for entry in _index(destination)) == sorted(roots)
    assert {name: destination.read(name) for name in files} == files
