"""Session migration should use the same home as the active client."""
from io import BytesIO
from pathlib import Path

import pytest

from core import remote_config, session_migration as sm
from test_portable_migration import _SessionSFTP, _patch_session_ssh
from test_session_discovery_refresh import _rollout, _row


@pytest.fixture(params=["codex", "claude"])
def sample(request):
    if request.param == "codex":
        return "codex", "CODEX_HOME", "sessions/example.jsonl", _rollout("example")
    return "claude", "CLAUDE_CONFIG_DIR", "projects/sample/example.jsonl", _row(
        type="user", sessionId="example", message={"content": "from custom home"},
    )


def test_local_session_round_trip_follows_active_home(sample, tmp_path, monkeypatch):
    provider, variable, relative, data = sample
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    source = tmp_path / "源目录"
    destination = tmp_path / "目标目录"
    (source / relative).parent.mkdir(parents=True)
    (source / relative).write_bytes(data)
    monkeypatch.setenv(variable, str(source))
    [record] = sm.list_sessions(provider)
    assert record.source_path == source / relative
    package = tmp_path / "transfer.asxsession"
    sm.export_sessions(package, {record.key})
    monkeypatch.setenv(variable, str(destination))
    assert sm.list_sessions(provider) == []
    assert sm.import_sessions(package).session_count == 1
    assert (destination / relative).read_bytes() == data
    assert not (Path.home() / ("." + provider)).exists()
    assert sm.list_sessions(provider)[0].source_path == destination / relative
    with pytest.raises(ValueError, match="不能保存"):
        sm.export_sessions(Path.home() / ("." + provider) / relative, {record.key})


def _custom_remote(monkeypatch, variable, home):
    sftp = _SessionSFTP()
    client = _patch_session_ssh(monkeypatch, sftp)
    queries = []
    marker = getattr(remote_config, "_" + variable + "_MARKER")

    def execute(command, timeout=None):
        queries.append(command)
        data = marker + home if marker in command else sftp.home
        return None, BytesIO(data.encode()), None

    monkeypatch.setattr(client, "exec_command", execute)
    return sftp, queries


def test_remote_session_round_trip_resolves_only_selected_client(sample, tmp_path, monkeypatch):
    provider, variable, relative, data = sample
    source, queries = _custom_remote(monkeypatch, variable, "/data/source client")
    source.add_file("/data/source client/" + relative, data)
    [record] = sm.list_sessions(provider, ssh_name="gpu")
    assert len(queries) == 1
    bundle = tmp_path / "remote.asxsession"
    assert sm.export_remote_sessions("gpu", bundle, {record.key}).session_count == 1
    assert len(queries) == 1
    target, queries = _custom_remote(monkeypatch, variable, "/data/dest client")
    # Migration can create a client home, but must not create its ancestors.
    target.dirs.add("/data")
    assert sm.import_sessions_to_ssh("gpu", bundle).session_count == 1
    assert len(queries) == 1
    assert target.files["/data/dest client/" + relative] == data
    assert not any(path.startswith(target.home + "/") for path in target.files)


def test_explicit_remote_directory_wins_without_probing(sample, monkeypatch):
    provider, variable, relative, data = sample
    source, queries = _custom_remote(monkeypatch, variable, "/auto")
    profile = sm.profile_manager.list_ssh_profiles()[0]
    setattr(profile, "remote_" + provider + "_dir", "/custom")
    source.add_file("/custom/" + relative, data)
    [record] = sm.list_sessions(provider, ssh_name="gpu")
    assert record.remote_path == "/custom/" + relative
    assert not queries


def test_ssh_claude_export_does_not_reopen_unselected_sessions(tmp_path, monkeypatch):
    sftp = _SessionSFTP()
    _patch_session_ssh(monkeypatch, sftp)
    root = sftp.home + "/.claude/projects/demo/"
    for name in ("one", "two", "three"):
        sftp.add_file(root + name + ".jsonl", _row(type="user", sessionId=name))
    selected = next(r for r in sm.list_sessions("claude", ssh_name="gpu") if r.session_id == "two")
    reads = []
    original = sftp.open

    def read(path, mode):
        reads.append(path)
        return original(path, mode)

    monkeypatch.setattr(sftp, "open", read)
    result = sm.export_remote_sessions("gpu", tmp_path / "one.asxsession", {selected.key})
    assert result.session_count == 1
    assert set(reads) == {selected.remote_path}


@pytest.mark.parametrize("relative", [
    "projects/demo/../outside.jsonl", "projects/demo/a/subagents/child.jsonl",
    "projects/demo/not-a-session.txt", "projects/../../outside.jsonl",
])
def test_selected_ssh_claude_key_cannot_open_nested_or_external_file(monkeypatch, tmp_path, relative):
    sftp = _SessionSFTP()
    _patch_session_ssh(monkeypatch, sftp)
    sftp.add_file(sftp.home + "/.claude/" + relative, _row(type="user", sessionId="bad"))
    monkeypatch.setattr(sftp, "open", lambda *_: pytest.fail("unexpected file read"))
    bundle = tmp_path / "old.asxsession"
    bundle.write_bytes(b"old")
    with pytest.raises(ValueError, match="没有找到"):
        sm.export_remote_sessions("gpu", bundle, {"ssh:gpu:claude:" + relative})
    assert bundle.read_bytes() == b"old"
