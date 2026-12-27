"""Exercise local preview reuse and SFTP listing with disposable rollouts only."""
from io import BytesIO
import json
import os

import pytest

from core import session_migration as sm
from test_portable_migration import _SessionSFTP


def _row(**fields):
    return json.dumps(fields, ensure_ascii=False).encode() + b"\n"


def _rollout(thread, **fields):
    return _row(type="session_meta", payload={"id": thread, **fields})


@pytest.fixture
def preview(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    for name in ("a", "b", "c"):
        (home / "sessions" / f"{name}.jsonl").write_bytes(_rollout(name))
    opened = []
    read = sm._read_codex_thread

    def counted(*args, **kwargs):
        opened.append(args[2])
        return read(*args, **kwargs)

    monkeypatch.setattr(sm, "_read_codex_thread", counted)
    sm.clear_local_session_cache()

    def scan():
        opened.clear()
        return {r.session_id: r for r in sm.list_sessions("codex", codex_home=home, claude_home=tmp_path / "other")}

    yield home, opened, scan
    sm.clear_local_session_cache()


def test_changed_rollout_reuses_others_but_regroups_workers_and_refreshes_titles(preview):
    home, opened, scan = preview
    assert len(scan()) == len(opened) == 3
    (home / "sessions/c.jsonl").write_bytes(_rollout("c", parent_thread_id="b"))
    records = scan()
    assert set(records) == {"a", "b"} and records["b"].codex_child_count == 1
    assert opened == ["sessions/c.jsonl"]
    index = home / "session_index.jsonl"
    index.write_bytes(_row(id="b", thread_name="新标题"))
    assert scan()["b"].title == "新标题" and not opened
    index.unlink()
    assert scan()["b"].title != "新标题" and not opened
    (home / "sessions/b.jsonl").unlink()
    assert set(scan()) == {"a", "c"} and not opened
    sm.clear_local_session_cache()
    assert len(scan()) == len(opened) == 2


def test_file_replacement_with_same_size_and_mtime_invalidates_preview(preview):
    home, opened, scan = preview
    assert set(scan()) == {"a", "b", "c"}
    path = home / "sessions/c.jsonl"
    stamp = path.stat().st_mtime_ns
    temp = home / "replacement"
    temp.write_bytes(_rollout("z"))
    os.utime(temp, ns=(stamp, stamp))
    temp.replace(path)
    assert set(scan()) == {"a", "b", "z"}
    assert opened == ["sessions/c.jsonl"]


def test_combined_view_reuses_unchanged_previews_across_clients(preview, monkeypatch):
    home, opened, _ = preview
    claude = home.parent / "claude"
    project = claude / "projects" / "sample"
    project.mkdir(parents=True)
    path = project / "claude.jsonl"
    path.write_bytes(_row(type="user", sessionId="one", message={"content": "first"}))
    calls = []
    original = sm._parse_claude_session

    def parse(*args):
        calls.append(args[0])
        return original(*args)

    def view():
        return sm.list_sessions("all", codex_home=home, claude_home=claude)

    monkeypatch.setattr(sm, "_parse_claude_session", parse)
    assert len(view()) == 4 and calls == [path] and len(opened) == 3
    (home / "sessions/a.jsonl").write_bytes(_rollout("a", model="demo"))
    assert len(view()) == 4 and calls == [path] and len(opened) == 4
    path.write_bytes(_row(type="user", sessionId="one", message={"content": "second"}))
    assert any(row.summary == "second" for row in view())
    assert calls == [path, path] and len(opened) == 4


def test_transient_read_failure_does_not_hide_session_on_next_refresh(preview, monkeypatch):
    _, opened, scan = preview
    original = sm._read_codex_thread
    failed = False

    def interrupted(*args, **kwargs):
        nonlocal failed
        if not failed and args[2] == "sessions/a.jsonl":
            failed = True
            raise PermissionError("locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(sm, "_read_codex_thread", interrupted)
    assert set(scan()) == {"b", "c"}
    assert set(scan()) == {"a", "b", "c"} and opened == ["sessions/a.jsonl"]


def test_large_remote_index_prefers_latest_complete_names(monkeypatch):
    sftp = _SessionSFTP()
    home = sftp.home + "/.codex"
    data = _row(id="main", thread_name="old") + _row(id="other", thread_name="x" * 300)
    data += _row(id="main", thread_name="最新标题") + b'{"id":"other"'
    sftp.add_file(home + "/session_index.jsonl", data)
    monkeypatch.setattr(sm, "MAX_REMOTE_PARSE_BYTES", 128)
    reads = []

    class Counter(BytesIO):
        def read(self, size=-1):
            raw = super().read(size)
            reads.append(len(raw))
            return raw

    monkeypatch.setattr(sftp, "open", lambda path, mode: Counter(sftp.files[path]))
    index = sm._read_remote_codex_index(sftp, home)
    assert index["main"]["thread_name"] == "最新标题" and "other" not in index
    assert sum(reads) <= 129


def test_remote_preview_limit_selects_newest_even_if_old_folder_listed_first(monkeypatch):
    sftp = _SessionSFTP()
    home = sftp.home + "/.codex"
    for name in ("old", "changed", "latest", "other"):
        sftp.add_file(f"{home}/sessions/{name}/rollout.jsonl", _rollout(name))
    listdir = sftp.listdir_attr

    def ordered(directory):
        attrs = sorted(listdir(directory), key=lambda a: a.filename, reverse=True)
        for attr in attrs:
            if attr.filename.endswith(".jsonl"):
                attr.st_mtime = {"old": 100, "other": 102, "changed": 300, "latest": 400}[directory.split("/")[-1]]
        return attrs

    monkeypatch.setattr(sftp, "listdir_attr", ordered)
    monkeypatch.setattr(sm, "MAX_REMOTE_SESSION_FILES", 2)
    result = sm._list_remote_codex_sessions(sftp, home, "test")
    assert {row.session_id for row in result} == {"changed", "latest"}
