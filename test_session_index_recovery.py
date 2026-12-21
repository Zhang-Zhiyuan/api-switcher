"""Codex retry and identity checks with disposable local and in-memory SSH homes."""
import json
from io import BytesIO
from types import SimpleNamespace

import pytest

from core import session_migration as migration
from test_session_migration_security import _ImportSFTP, _patch_remote_import, _write_session_package


ROLLOUT = "sessions/rollout-main.jsonl"
INDEX = "session_index.jsonl"
RAW = (
    b'{"type":"session_meta","payload":{"id":"main","cwd":"/before"}}\n'
    b'{"type":"event_msg","payload":{"text":"original"}}\n'
)


class _ReadableSFTP(_ImportSFTP):
    def open(self, path, mode):
        if mode == "rb":
            return BytesIO(self.files[path])
        return super().open(path, mode)


@pytest.fixture(params=["local", "ssh"])
def target(request, tmp_path, monkeypatch):
    package = tmp_path / "session.asxsession"
    _write_session_package(package, provider="codex", relative_path=ROLLOUT, session_id="main", content=RAW)
    home = tmp_path / "codex"
    monkeypatch.setattr(migration, "default_codex_home", lambda: home)
    monkeypatch.setattr(migration, "default_claude_home", lambda: tmp_path / "empty")
    if request.param == "ssh":
        sftp = _ReadableSFTP()
        _patch_remote_import(monkeypatch, sftp)
        monkeypatch.setattr(migration.remote_config, "_expand_remote_path", lambda client, path: path)
        sftp.dirs.update({"/home/test/.codex", "/home/test/.codex/sessions"})
        prefix = "/home/test/.codex/"
        return SimpleNamespace(
            run=lambda **kw: migration.import_sessions_to_ssh("gpu", package, **kw),
            read=lambda path: sftp.files.get(prefix + path),
            write=lambda path, data: sftp.files.__setitem__(prefix + path, data),
            append="_update_remote_codex_index", sftp=sftp, package=package, project="/after",
        )
    (home / "sessions").mkdir(parents=True)
    return SimpleNamespace(
        run=lambda **kw: migration.import_sessions(package, **kw),
        read=lambda path: (home / path).read_bytes() if (home / path).exists() else None,
        write=lambda path, data: (home / path).write_bytes(data),
        append="_update_codex_index", sftp=None, package=package, project=tmp_path / "after",
    )


@pytest.mark.parametrize("remap", [False, True])
def test_failed_index_write_is_repaired_without_replacing_rollout(target, remap, monkeypatch):
    options = {"target_project_path": target.project} if remap else {}
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("index unavailable")

        patch.setattr(migration, target.append, interrupted)
        with pytest.raises(OSError, match="index unavailable"):
            target.run(**options)
    original = target.read(ROLLOUT)
    assert original and target.read(INDEX) is None
    recovered = target.run(**options)
    assert recovered.file_count == 0 and recovered.skipped_existing == 1
    assert recovered.repaired_indexes == 1
    assert target.read(ROLLOUT) == original
    index = target.read(INDEX)
    assert json.loads(index)["id"] == "main"

    # A normal retry must not re-read the existing conversation or decompress
    # its package entry to compare potentially gigabytes of data.
    monkeypatch.setattr(migration, "_codex_preview_lines", lambda *_: pytest.fail("unexpected preview"))
    monkeypatch.setattr(migration, "_CodexFileComparison", lambda *_: pytest.fail("unexpected copy"))
    repeat = target.run(**options)
    assert repeat.skipped_existing == 1 and repeat.repaired_indexes == 0
    assert target.read(INDEX) == index


@pytest.mark.parametrize("case", ["changed", "appended", "id_conflict", "thread_conflict", "missing_id"])
def test_retry_does_not_associate_a_different_rollout(target, case):
    data = RAW
    if case == "changed":
        data = RAW.replace(b"original", b"modified")
    elif case == "appended":
        data += b'{"type":"event_msg"}\n'
    else:
        value = {"id_conflict": b'"id":"other"', "missing_id": b'"id":null',
                 "thread_conflict": b'"id":"main","thread_id":"other"'}[case]
        data = RAW.replace(b'"id":"main"', value)
        _write_session_package(
            target.package, provider="codex", relative_path=ROLLOUT, session_id="main", content=data,
        )
    target.write(ROLLOUT, data)
    result = target.run()
    assert result.skipped_existing == 1 and result.repaired_indexes == 0
    assert target.read(INDEX) is None
    assert target.read(ROLLOUT) == data


def test_import_preserves_existing_title_even_after_preview_limit(target, monkeypatch):
    index = b'{"id":"old"}\n' * 20 + b'{"id":"main","thread_name":"my title"}\n'
    target.write(INDEX, index)
    monkeypatch.setattr(migration, "MAX_REMOTE_PARSE_BYTES", 128)
    result = target.run()
    assert result.session_count == 1 and result.repaired_indexes == 0
    assert target.read(INDEX) == index
    assert target.run(overwrite=True).session_count == 1
    assert target.read(INDEX) == index


def test_fresh_import_creates_one_index_entry_without_counting_as_repaired(target):
    first = target.run()
    assert first.session_count == 1 and first.repaired_indexes == 0
    index = target.read(INDEX)
    assert json.loads(index)["id"] == "main"
    assert target.run(overwrite=True).repaired_indexes == 0
    assert target.read(INDEX) == index


def test_retry_of_legacy_rollout_requires_exact_stem_and_bytes(target):
    data = RAW.replace(b'"id":"main",', b"")
    _write_session_package(
        target.package, provider="codex", relative_path=ROLLOUT, session_id="rollout-main", content=data,
    )
    target.write(ROLLOUT, data + b"\n")
    assert target.run().repaired_indexes == 0 and target.read(INDEX) is None
    target.write(ROLLOUT, data)
    assert target.run().repaired_indexes == 1
    assert json.loads(target.read(INDEX))["id"] == "rollout-main"


def test_title_written_during_recovery_wins(target, monkeypatch):
    target.write(ROLLOUT, RAW)
    concurrent = b'{"id":"main","thread_name":"new title"}\n'
    compare = migration._CodexFileComparison.write

    def compare_then_rename(self, data):
        compare(self, data)
        target.write(INDEX, concurrent)

    monkeypatch.setattr(migration._CodexFileComparison, "write", compare_then_rename)
    assert target.run().repaired_indexes == 0
    assert target.read(INDEX) == concurrent


def test_retry_refuses_redirected_rollout(target, monkeypatch):
    target.write(ROLLOUT, RAW)
    if target.sftp is not None:
        target.sftp.links.add("/home/test/.codex/" + ROLLOUT)
    else:
        real_check = migration._path_is_link_or_reparse
        monkeypatch.setattr(migration, "_path_is_link_or_reparse",
                            lambda path, info=None: path.name == "rollout-main.jsonl" or real_check(path, info))
    assert target.run().skipped_invalid == 1
    assert target.read(INDEX) is None


def test_user_fork_without_thread_id_does_not_become_a_copy(tmp_path):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / ROLLOUT).write_bytes(RAW)
    (home / "sessions/fork.jsonl").write_bytes(
        b'{"type":"session_meta","payload":{"thread_source":"user","session_id":"main","forked_from_id":"main"}}\n'
    )
    records = migration.list_sessions("codex", codex_home=home, claude_home=tmp_path / "empty")
    assert {item.session_id for item in records} == {"main", "fork"}
    assert all(item.codex_copy_count == 0 for item in records)


@pytest.mark.parametrize("report_count", [False, True])
def test_remote_index_short_append_detected_and_recoverable(monkeypatch, report_count):
    sftp = _ReadableSFTP()
    home = "/home/test"
    path = home + "/" + INDEX
    original = b'{"id":"old"}\n'
    sftp.files[path] = original
    sessions = [{"session_id": "main"}]
    real_open = sftp.open

    def partial_append(filename, mode):
        handle = real_open(filename, mode)
        write = handle.write

        def partial(data):
            size = write(data[:5])
            return size if report_count else None

        handle.write = partial
        return handle

    with monkeypatch.context() as patch:
        patch.setattr(sftp, "open", partial_append)
        with pytest.raises(OSError, match="索引写入不完整"):
            migration._update_remote_codex_index(sftp, home, sessions)
    assert sftp.files[path].startswith(original)
    migration._update_remote_codex_index(sftp, home, sessions)
    assert migration._known_codex_index_ids(home, sftp, {"old", "main"}) == {"old", "main"}
