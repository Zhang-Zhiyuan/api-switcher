"""Local per-conversation project assignments, using only synthetic migration packages."""
import json
import zipfile

import pytest

from core import session_migration as migration


ALPHA = "sessions/rollout-alpha.jsonl"
BETA = "sessions/rollout-beta.jsonl"
CHILD = "sessions/rollout-child.jsonl"


def _package(tmp_path, *, legacy=False, extra=False, duplicate=False, mixed=False, missing=False, partial=False):
    path = tmp_path / "pair.asxsession"
    sessions = []
    with zipfile.ZipFile(path, "w") as bundle:
        for relative, key in [(CHILD, "child"), (ALPHA, "alpha"), (BETA, "alpha" if duplicate else "beta")]:
            payload = {"id": key}
            if relative == CHILD:
                payload["parent_thread_id"] = "alpha"
            elif not (missing and relative == BETA):
                payload["cwd"] = "/old/same"
            records = [{"type": "session_meta", "payload": payload},
                       {"type": "event_msg", "payload": {"text": "leave /old/same unchanged"}}]
            if extra:
                records.append({"type": "event_msg", "payload": {"text": "new"}})
            if mixed and relative == BETA:
                relative = "projects/old/beta.jsonl"
            archive = f"files/{len(sessions)}/{relative}"
            raw = "".join(json.dumps(row) + "\n" for row in records).encode()
            bundle.writestr(archive, raw)
            sessions.append({
                "provider": "claude" if relative.startswith("projects/") else "codex",
                "relative_path": relative, "session_id": key, "title": "Same title",
                "files": [{"main": True, "relative_path": relative, "archive_path": archive, "size": len(raw)}],
            })
        if not legacy:
            worker = sessions.pop(0)["files"][0]
            worker["main"] = False
            sessions[0]["files"].insert(0, worker)
        if partial:
            del sessions[0]["session_id"], sessions[0]["title"]
            sessions[1]["files"] = []
        manifest = {"format": migration.PACKAGE_FORMAT, "version": 1, "sessions": sessions}
        bundle.writestr("manifest.json", json.dumps(manifest))
    return path


def _restore(tmp_path, paths, **kwargs):
    return migration.import_sessions(
        tmp_path / "pair.asxsession", claude_home=tmp_path / "claude", codex_home=tmp_path / "codex",
        codex_project_paths=paths, **kwargs,
    )


def _rows(path):
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


@pytest.mark.parametrize("legacy", [False, True])
def test_assign_by_root_even_with_identical_projects_and_titles(tmp_path, legacy):
    summary = migration.inspect_package(_package(tmp_path, legacy=legacy))
    assert summary.codex_conversations == (
        (ALPHA, "alpha", "Same title", "/old/same"),
        (BETA, "beta", "Same title", "/old/same"),
    )
    home = tmp_path / "codex"
    paths = {BETA: str(tmp_path / "B"), ALPHA: tmp_path / "A"}
    result = _restore(tmp_path, paths)
    assert (result.session_count, result.file_count) == (2, 3)
    for relative in (ALPHA, BETA, CHILD):
        head, message = _rows(home / relative)
        assert head["payload"]["cwd"] == str(paths[BETA if relative == BETA else ALPHA])
        assert message["payload"]["text"] == "leave /old/same unchanged"
    assert not (tmp_path / "A").exists() and not (tmp_path / "B").exists()
    index = home / "session_index.jsonl"
    index.unlink()
    assert _restore(tmp_path, paths).repaired_indexes == 2
    assert sorted(row["id"] for row in _rows(index)) == ["alpha", "beta"]
    _package(tmp_path, legacy=legacy, extra=True)
    result = _restore(tmp_path, paths, extend_codex=True)
    assert (result.extended_codex_count, result.extended_worker_count) == (2, 1)
    assert all(_rows(home / rel)[-1]["payload"]["text"] == "new" for rel in (ALPHA, BETA, CHILD))
    assert _restore(tmp_path, paths, extend_codex=True).file_count == 0
    assert len(_rows(index)) == 2


def test_only_valid_root_requires_assignment_using_its_header_identity(tmp_path):
    summary = migration.inspect_package(_package(tmp_path, partial=True))
    assert summary.codex_conversations == ((ALPHA, "alpha", "", "/old/same"),)
    assert summary.invalid_group_count == 1
    paths = {ALPHA: tmp_path / "project"}
    result = _restore(tmp_path, paths)
    assert (result.session_count, result.file_count) == (1, 2)
    assert not (tmp_path / "codex" / BETA).exists()
    assert [row["id"] for row in _rows(tmp_path / "codex" / "session_index.jsonl")] == ["alpha"]
    _package(tmp_path, partial=True, extra=True)
    result = _restore(tmp_path, paths, extend_codex=True)
    assert (result.extended_codex_count, result.extended_worker_count) == (1, 1)


def test_no_original_cwd_and_no_new_worker_for_an_existing_different_project(tmp_path):
    summary = migration.inspect_package(_package(tmp_path, missing=True))
    assert summary.codex_conversations[-1][-1] == ""
    paths = {ALPHA: tmp_path / "A", BETA: tmp_path / "B"}
    _restore(tmp_path, paths)
    home = tmp_path / "codex"
    assert _rows(home / BETA)[0]["payload"]["cwd"] == str(paths[BETA])
    (home / CHILD).unlink()
    _restore(tmp_path, {**paths, ALPHA: tmp_path / "other"})
    assert not (home / CHILD).exists()
    assert _rows(home / ALPHA)[0]["payload"]["cwd"] == str(paths[ALPHA])


@pytest.mark.parametrize("case", [
    "missing", "unknown", "worker", "relative", "empty", "file", "parent", "mixed", "both", "id", "traversal",
])
def test_invalid_assignments_rejected_before_any_writes(tmp_path, case):
    package = _package(tmp_path, duplicate=case == "id", mixed=case == "mixed")
    paths = {ALPHA: tmp_path / "A", BETA: tmp_path / "B"}
    if case == "missing":
        del paths[BETA]
    elif case in {"unknown", "worker"}:
        paths[CHILD if case == "worker" else "unknown"] = tmp_path / "extra"
    elif case == "traversal":
        paths[BETA] = tmp_path / "A" / ".." / "elsewhere"
    elif case in {"relative", "empty", "file", "parent"}:
        paths[BETA] = {"relative": "folder", "empty": "", "file": package, "parent": package / "child"}[case]
    with pytest.raises(ValueError, match="项目目录|项目路径|纯 Codex|主对话|绝对路径"):
        _restore(tmp_path, paths, target_project_path=tmp_path if case == "both" else None)
    assert not (tmp_path / "codex").exists()
    assert not (tmp_path / "claude").exists()
