"""SFTP must never publish a short or truncated session file."""

import json
import stat
from io import BytesIO

import pytest

from core import session_migration as migration
from test_session_migration_security import (
    _ImportSFTP,
    _RemoteWriter,
    _patch_remote_import,
    _write_session_package,
)


RELATIVE = "sessions/rollout-demo.jsonl"
DESTINATION = "/home/test/.codex/" + RELATIVE
CONTENT = b'{"type":"session_meta","payload":{"id":"imported-session","cwd":"/old"}}\n' + b'{"event":"keep"}\n' * 18000


class _FaultWriter(_RemoteWriter):
    def write(self, data):
        if self.sftp.fault == "short":
            return super().write(data[:-1])
        count = super().write(data)
        return None if self.sftp.fault == "returns_none" else count

    def __exit__(self, exc_type, *args):
        super().__exit__(exc_type, *args)
        if not exc_type and self.sftp.fault == "truncate":
            self.sftp.files[self.path] = self.sftp.files[self.path][:-1]


class _FaultSFTP(_ImportSFTP):
    def __init__(self, fault):
        super().__init__()
        self.fault = fault
        self.dirs.update({"/home/test/.codex", "/home/test/.codex/sessions"})

    def open(self, path, mode):
        if mode == "rb":
            return BytesIO(self.files[path])
        if path.startswith(DESTINATION + ".tmp."):
            return _FaultWriter(self, path, mode)
        return super().open(path, mode)

    def lstat(self, path):
        attr = super().lstat(path)
        if self.fault == "link" and path.startswith(DESTINATION + ".tmp."):
            attr.st_mode = stat.S_IFLNK | 0o777
        return attr


@pytest.fixture
def package(tmp_path, monkeypatch):
    path = tmp_path / "demo.asxsession"
    _write_session_package(path, provider="codex", relative_path=RELATIVE, content=CONTENT)
    monkeypatch.setattr(migration.remote_config, "_expand_remote_path", lambda _client, value: value)
    return path


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("project", [None, "/new/project"])
@pytest.mark.parametrize("fault,reason", [
    ("short", "写入不完整"),
    ("truncate", "大小不符"),
    ("link", "普通文件"),
])
def test_unverified_temp_never_replaces_destination(monkeypatch, package, overwrite, project, fault, reason):
    sftp = _FaultSFTP(fault)
    if overwrite:
        sftp.files[DESTINATION] = b"previous session"
    original = sftp.files.copy()
    _patch_remote_import(monkeypatch, sftp)
    with pytest.raises(OSError, match=reason):
        migration.import_sessions_to_ssh("fake", package, overwrite=overwrite, target_project_path=project)
    assert sftp.files == original  # No partial destination, leaked temp or index append.


@pytest.mark.parametrize("project", [None, "/new/project"])
def test_buffered_writer_returning_none_commits_verified_size(monkeypatch, package, project):
    sftp = _FaultSFTP("returns_none")
    sftp.files[DESTINATION] = b"previous session"
    _patch_remote_import(monkeypatch, sftp)
    result = migration.import_sessions_to_ssh("fake", package, overwrite=True, target_project_path=project)
    assert result.session_count == result.file_count == 1
    expected = CONTENT.replace(b"/old", b"/new/project") if project else CONTENT
    assert sftp.files[DESTINATION] == expected
    assert json.loads(sftp.files["/home/test/.codex/session_index.jsonl"])["id"] == "imported-session"
