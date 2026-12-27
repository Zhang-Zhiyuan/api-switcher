"""Round-trip a single mixed-tool package between two disposable user homes."""
from collections import Counter
from contextlib import closing
import json
import sqlite3
import zipfile

import pytest

from core import session_archives, session_clients, session_migration as sm
from test_session_clients import sample as sample
from test_session_export_integrity import _rollout
from test_session_export_tail import _message
from test_session_google import _gemini, _qwen
from test_session_opencode import _seed
from test_session_ultra_roundtrip import CURRENT, FIRST, MIDDLE, _worker
from test_session_zcode import home as home


@pytest.mark.parametrize("mode", [sm.CONTENT_MODE_FULL, sm.CONTENT_MODE_COMPACT])
def test_all_tools_keep_native_threads_and_archive_versions_separate(tmp_path, sample, home, mode):
    sample["zcode"] = home
    _gemini(sample["gemini"], old=True)
    _gemini(sample["gemini"], child=True)
    _qwen(sample["qwen"])
    sample["opencode"].mkdir()
    with closing(sqlite3.connect(sample["opencode"] / "opencode.db")) as db:
        _seed(db, "v2", group=True)
    claude = tmp_path / "claude"
    transcript = claude / "projects/demo/session-cl95.jsonl"
    transcript.parent.mkdir(parents=True)
    question = {"type": "user", "sessionId": transcript.stem, "cwd": "/project",
                "message": {"role": "user", "content": "Claude question"}}
    transcript.write_text(json.dumps(question) + "\n", encoding="utf-8")
    codex = tmp_path / "codex"
    logs = codex / "sessions"
    logs.mkdir(parents=True)
    (logs / f"rollout-{CURRENT}.jsonl").write_bytes(_rollout(CURRENT, cwd="/project") + _message("Codex tail"))
    (logs / f"rollout-{FIRST}.jsonl").write_bytes(_worker(FIRST, CURRENT))
    (logs / f"rollout-{MIDDLE}.jsonl").write_bytes(_worker(MIDDLE, FIRST))

    source = dict(claude_home=claude, codex_home=codex, client_homes=sample)
    selected = [r for r in sm.list_sessions("all", **source) if r.session_id != "ses_else"]
    assert Counter(r.provider for r in selected) == Counter(session_clients.CLIENTS.keys())
    keys = {r.key for r in selected}
    package = tmp_path / "mixed.asxsession"
    exported = sm.export_sessions(package, keys, content_mode=mode, codex_groups=sm.codex_export_groups(selected, keys),
                                  **source)
    assert exported.session_count == 11 and not exported.skipped_keys
    with zipfile.ZipFile(package) as bundle:
        assert bundle.testzip() is None
        assert all(b"unrelated-secret" not in bundle.read(name) for name in bundle.namelist())
        assert b"_conversion_sources" not in bundle.read("manifest.json")

    dest = tmp_path / "destination"
    homes = {key: dest / key for key in sample}
    target = dict(claude_home=dest / "claude", codex_home=dest / "codex", client_homes=homes)
    project = tmp_path / "新项目 示例"
    project.mkdir()
    summary = sm.inspect_package(package, client_homes=homes, target_project_path=project)
    assert summary.providers == dict.fromkeys(session_clients.CLIENTS, 1)
    assert not dest.exists() and not session_clients.archive_root().exists()
    result = sm.import_sessions(package, target_project_path=project, **target)
    assert result.session_count == 11 and result.archive_count == 6 and result.skipped_invalid == 0
    native = sm.list_sessions("all", **target)
    assert Counter(r.provider for r in native) == Counter(set(session_clients.CLIENTS) - session_clients.ARCHIVE)
    [root] = [r for r in native if r.provider == "codex"]
    assert root.codex_child_count == 2 and b"Codex tail" in root.source_path.read_bytes()
    archives = session_archives.list_archives()
    assert Counter(r.provider for r in archives) == Counter(session_clients.ARCHIVE)
    assert sm.import_sessions(package, target_project_path=project, **target).file_count == 0
    assert session_archives.list_archives() == archives
