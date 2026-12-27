"""Exercise list limits with a tiny, in-memory SFTP server."""
from pathlib import Path

import pytest
from backports import zstd

from core import session_migration as sm
from test_codex_paginated_migration import CURRENT, FIRST, MIDDLE, _path
from test_portable_migration import _SessionSFTP, _patch_session_ssh
from test_session_discovery_refresh import _rollout, _row


@pytest.fixture
def server(monkeypatch):
    sftp = _SessionSFTP()
    _patch_session_ssh(monkeypatch, sftp)
    monkeypatch.setattr(sm, "MAX_REMOTE_SESSION_FILES", 3)
    reads = []
    original = sftp.open

    def track(path, mode):
        reads.append(path)
        return original(path, mode)

    monkeypatch.setattr(sftp, "open", track)
    return sftp, reads


def test_remote_workers_find_compressed_main_beyond_cutoff_and_round_trip(server, tmp_path):
    sftp, reads = server
    base = sftp.home + "/.codex/"
    # Equal mtimes are common on SSH. The three most recent filenames do
    # not include the main rollout, which started on the previous day.
    main = _rollout(FIRST) + _row(type="event_msg", payload={"text": "latest"})
    sftp.add_file(base + _path(FIRST) + ".zst", zstd.compress(main))
    sftp.add_file(base + _path(MIDDLE), _rollout(MIDDLE, parent_thread_id=FIRST))
    sftp.add_file(base + _path(CURRENT), _rollout(CURRENT, parent_thread_id=MIDDLE))
    sftp.add_file(base + "sessions/z.jsonl", _rollout("other"))
    old = base + "sessions/0000/rollout-019d1010-0000-7123-8123-012345678900.jsonl"
    sftp.add_file(old, _rollout("unrelated"))
    records = sm.list_sessions("codex", ssh_name="gpu")
    assert {row.session_id: row.codex_child_count for row in records} == {FIRST: 2, "other": 0}
    assert old not in reads and len(reads) == 4
    keys = {next(row.key for row in records if row.session_id == FIRST)}
    package = tmp_path / "one.asxsession"
    sm.export_remote_sessions("gpu", package, keys, codex_groups=sm.codex_export_groups(records, keys))
    dest = tmp_path / "target"
    sm.import_sessions(package, codex_home=dest, claude_home=tmp_path / "empty")
    [restored] = sm.list_sessions("codex", codex_home=dest, claude_home=tmp_path / "empty")
    assert restored.session_id == FIRST and restored.codex_child_count == 2
    assert restored.source_path.read_bytes() == main


def test_hidden_user_fork_takes_precedence_over_inherited_session_id(server):
    sftp, _ = server
    base = sftp.home + "/.codex/"
    sftp.add_file(base + _path(FIRST), _rollout(FIRST, thread_source="user", forked_from_id=MIDDLE))
    sftp.add_file(base + _path(MIDDLE), _rollout(MIDDLE))
    sftp.add_file(base + _path(CURRENT), _rollout(CURRENT, parent_thread_id=FIRST, session_id=MIDDLE))
    sftp.add_file(base + "sessions/z.jsonl", _rollout("other"))
    rows = sm.list_sessions("codex", ssh_name="gpu")
    assert {row.session_id: row.codex_child_count for row in rows} == {FIRST: 1, MIDDLE: 0, "other": 0}


@pytest.mark.parametrize("remote", [True, False])
def test_unreadable_fork_does_not_move_its_worker_to_original(server, tmp_path, monkeypatch, remote):
    sftp, _ = server
    home = tmp_path / "codex"
    for name, data in (
        (FIRST, _rollout(FIRST, thread_source="user", forked_from_id=MIDDLE)),
        (MIDDLE, _rollout(MIDDLE)),
        (CURRENT, _rollout(CURRENT, parent_thread_id=FIRST, session_id=MIDDLE)),
    ):
        if remote:
            sftp.add_file(sftp.home + "/.codex/" + _path(name), data)
        else:
            path = home / _path(name)
            path.parent.mkdir(parents=True)
            path.write_bytes(data)

    original = sm._read_codex_thread

    def locked(source, path, *args, **kwargs):
        if FIRST in str(path):
            raise PermissionError("busy")
        return original(source, path, *args, **kwargs)

    def groups():
        rows = sm.list_sessions("codex", codex_home=home, claude_home=tmp_path / "empty",
                                ssh_name="gpu" if remote else None)
        return {row.session_id: row.codex_child_count for row in rows}

    monkeypatch.setattr(sm, "_read_codex_thread", locked)
    assert groups() == {MIDDLE: 0, CURRENT: 0}
    monkeypatch.setattr(sm, "_read_codex_thread", original)
    assert groups() == {MIDDLE: 0, FIRST: 1}


def test_remote_claude_limit_uses_recent_files_across_projects(server, monkeypatch):
    sftp, reads = server
    base = sftp.home + "/.claude/projects/"
    for name in ("a", "b", "c", "d", "e"):
        sftp.add_file(base + name + "/" + name + ".jsonl", _row(type="user", sessionId=name))
    sftp.add_file(base + "d/d/subagents/nested.jsonl", _row(type="user", sessionId="nested"))
    original = sftp.listdir_attr

    def ordered(path):
        attrs = sorted(original(path), key=lambda attr: attr.filename)
        for attr in attrs:
            if attr.filename.endswith(".jsonl"):
                attr.st_mtime = ord(attr.filename[0]) if attr.filename != "a.jsonl" else 999
        return attrs

    monkeypatch.setattr(sftp, "listdir_attr", ordered)
    rows = sm.list_sessions("claude", ssh_name="gpu")
    assert {row.session_id for row in rows} == {"a", "d", "e"}
    assert len(reads) == 3


def test_temporary_index_lock_retries_titles_without_rereading_rollouts(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/main.jsonl").write_bytes(_rollout(FIRST))
    index = home / "session_index.jsonl"
    index.write_bytes(_row(id=FIRST, thread_name="用户改名"))
    original = Path.open
    blocked = True
    preview = sm._read_codex_thread
    reads = []

    def count_preview(*args, **kwargs):
        reads.append(args[1])
        return preview(*args, **kwargs)

    def locked(path, *args, **kwargs):
        if path == index and blocked:
            raise PermissionError("busy")
        return original(path, *args, **kwargs)

    def title():
        [row] = sm.list_sessions("codex", codex_home=home, claude_home=tmp_path / "empty")
        return row.title

    monkeypatch.setattr(Path, "open", locked)
    monkeypatch.setattr(sm, "_read_codex_thread", count_preview)
    assert title() != "用户改名"
    blocked = False
    assert title() == "用户改名" and len(reads) == 1


@pytest.mark.parametrize("timer_works", [True, False])
def test_session_render_defers_until_scroll_idle_or_survives_failed_timer(monkeypatch, timer_works):
    from ui.tabs import session_migration_tab as tab_module

    tab = object.__new__(tab_module.SessionMigrationTab)
    tab._record_render_generation = 1
    tab._record_render_after_id = None
    tab._cards_frame = object()
    rendered, timers = [], []
    tab._add_record_card = rendered.append
    monkeypatch.setattr(tab_module, "is_active_tab", lambda _: True)
    monkeypatch.setattr(tab_module, "scroll_idle_remaining_ms", lambda *a, **kw: 723)

    def schedule(ms, callback):
        timers.append((ms, callback))
        if not timer_works:
            raise RuntimeError("timer unavailable")
        return "pending"

    tab.after = schedule
    tab._render_record_batch(["row"], 1, 0)
    assert len(timers) == 1 and timers[0][0] == 723
    if timer_works:
        assert not rendered
        monkeypatch.setattr(tab_module, "scroll_idle_remaining_ms", lambda *a, **kw: 0)
        timers[0][1]()
    assert rendered == ["row"] and tab._record_render_after_id is None
