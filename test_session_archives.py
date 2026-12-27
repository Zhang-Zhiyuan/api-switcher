"""Changed content, untrusted paths, and clean-machine restore checks."""
import hashlib
import json

import pytest

from core import session_archives as archives, session_clients as clients, session_migration as migration


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "archive"
    monkeypatch.setattr(clients, "archive_root", lambda: base)
    root = tmp_path / "cursor"
    transcript = root / "projects/demo/agent-transcripts/thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"role":"user","content":"首条问题"}\n', encoding="utf-8")
    return base, root, transcript


def _export(tmp_path, provider, home, name="test"):
    opts = dict(claude_home=tmp_path / "claude", codex_home=tmp_path / "codex", client_homes={provider: home})
    [record] = migration.list_sessions(provider, **opts)
    out = tmp_path / (name + ".asxsession")
    migration.export_sessions(out, [record.key], **opts)
    return out


def test_same_id_new_replies_get_distinct_revisions_only_once(env, tmp_path):
    base, home, transcript = env
    original = _export(tmp_path, "cursor", home, "old")
    assert migration.import_sessions(original).archive_count == 1
    [first] = archives.list_archives()
    old = first.path.read_bytes()
    with transcript.open("a", encoding="utf-8") as fp:
        fp.write('{"role":"assistant","content":"最后一条回复"}\n')
    newer = _export(tmp_path, "cursor", home)
    assert migration.inspect_package(newer).revision_count == 1
    assert not (base / "cursor/versions").exists()
    result = migration.import_sessions(newer)
    assert result.archive_count == result.revision_count == 1
    for pkg in (newer, original):
        assert migration.inspect_package(pkg).identical_archive_count == 1
        result = migration.import_sessions(pkg)
        assert result.identical_archive_count == 1 and result.file_count == 0
    assert first.path.read_bytes() == old
    rows = archives.list_archives()
    assert len(rows) == 2
    assert archives.grouped_archives(rows, "cursor 首条") == [rows]
    assert archives.grouped_archives(rows, "thread") == [rows]
    assert not archives.grouped_archives(rows, "other")
    assert "最后一条回复" in archives.read_excerpt(next(r.path for r in rows if r.revision))


def test_user_edits_remain_untouched_on_reimport(env, tmp_path):
    base, home, _ = env
    package = _export(tmp_path, "cursor", home)
    migration.import_sessions(package)
    [first] = archives.list_archives()
    first.path.write_text("personal notes")
    assert migration.import_sessions(package, overwrite=True).revision_count == 1
    assert first.path.read_text() == "personal notes"
    newer = next(r for r in archives.list_archives() if r.revision)
    newer.path.write_text("new notes")
    with pytest.raises(ValueError, match="改动"):
        migration.import_sessions(package)
    assert newer.path.read_text() == "new notes"


def test_official_numbered_files_revise_as_one_group(env):
    base = env[0]
    source = {f"opencode/v2/ses_root/{i:04d}-ses_{name}.json": json.dumps(
        {"info": {"title": "My title", "id": "ses_" + name}}).encode()
        for i, name in enumerate(("root", "child"), 1)}
    for path, data in source.items():
        (base / path).parent.mkdir(exist_ok=True, parents=True)
        (base / path).write_bytes(data)
    assert archives.plan(base, "opencode", source)[1] == "identical"
    without_child = dict(list(source.items())[:1])
    assert archives.plan(base, "opencode", without_child)[1] == "revision"
    changed = dict(source)
    changed[list(changed)[1]] += b"\n"
    revised, status = archives.plan(base, "opencode", changed)
    assert status == "revision" and len(revised) == 2
    assert all(path.startswith("opencode/versions/") for path in revised)
    [item] = archives.list_archives()
    assert item.title == "My title" and item.session_id == "ses_root"


def test_long_document_preview_is_bounded_and_includes_tail(env):
    base = env[0]
    md = base / "zcode/zcode-abc.md"
    md.parent.mkdir(parents=True)
    md.write_text("## 主对话\n\n    项目迁移\n\n" + "测" * 100000 + "结尾", encoding="utf-8")
    [record] = archives.list_archives()
    assert record.title == "项目迁移"
    text = archives.read_excerpt(record.path)
    assert "预览仅显示" in text and len(text) < 50000 and text.endswith("结尾")
    with pytest.raises(ValueError):
        archives.read_excerpt(env[2])


def test_orphan_numbered_file_never_joins_a_different_opencode_snapshot(env):
    base = env[0]
    old = base / "opencode/v1/sesRoot/0002-sesOld.json"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    revised, status = archives.plan(base, "opencode", {"opencode/v1/sesRoot/0001-sesRoot.json": b"{}"})
    assert status == "revision"
    for name, data in revised.items():
        path = base / name
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
    [row] = archives.list_archives()
    assert row.session_id == "sesRoot" and row.path.parent != old.parent and old.read_bytes() == b"old"


def test_explicit_database_location(tmp_path, monkeypatch):
    path = tmp_path / "sessions.sqlite"
    monkeypatch.setenv("ZCODE_SESSION_DB_PATH", str(path))
    assert clients.home("zcode") == path
    for suffix in ("", "-wal", "-shm", "-journal"):
        with pytest.raises(ValueError, match="ZCode"):
            clients.validate_output(tmp_path / (path.name + suffix), None)
    monkeypatch.setenv("ZCODE_SESSION_DB_PATH", "relative.sqlite")
    monkeypatch.delenv("ZCODE_SESSION_DB", raising=False)
    assert clients.home("zcode").name == ".zcode"


def _kimi(tmp_path, *, legacy=False):
    home = tmp_path / "kimi"
    key = hashlib.md5(b"/src", usedforsecurity=False).hexdigest()
    folder = home / "sessions" / key
    path = folder / ("abc.jsonl" if legacy else "abc/context.jsonl")
    path.parent.mkdir(parents=True)
    path.write_text('{"role":"user","content":"test"}\n', encoding="utf-8")
    if not legacy:
        path.with_name("state.json").write_text(json.dumps({
            "custom_title": "标题", "approval": {"yolo": True}, "additional_dirs": ["not-portable"],
            "todos": ["unrelated"],
        }), encoding="utf-8")
    return _export(tmp_path, "kimi", home)


@pytest.mark.parametrize("legacy", [False, True])
def test_kimi_registers_only_explicit_projects_and_strips_permissions(tmp_path, legacy):
    package = _kimi(tmp_path, legacy=legacy)
    target = tmp_path / "other"
    project = tmp_path / "New 项目"
    opts = dict(client_homes={"kimi": target}, target_project_path=project)
    index = target / "kimi.json"
    assert migration.inspect_package(package, **opts).providers == {"kimi": 1}
    assert not index.exists()
    migration.import_sessions(package, **opts)
    rows = json.loads(index.read_bytes())["work_dirs"]
    assert rows == [{"path": str(project.resolve()), "kaos": "local"}]
    [record] = migration.list_sessions("kimi", client_homes=opts["client_homes"])
    assert record.project_path == str(project.resolve()) and record.title == ("test" if legacy else "标题")
    if not legacy:
        assert json.loads(record.source_path.with_name("state.json").read_bytes()) == {"version": 1, "custom_title": "标题"}
    assert migration.import_sessions(package, **opts).existing_client_count == 1
    assert json.loads(index.read_bytes())["work_dirs"] == rows
    unregistered = tmp_path / "original-path"
    migration.import_sessions(package, client_homes={"kimi": unregistered})
    assert not (unregistered / "kimi.json").exists()


def test_kimi_preserves_other_projects_and_rejects_ambiguous_index(tmp_path):
    package = _kimi(tmp_path)
    target = tmp_path / "destination"
    target.mkdir()
    index = target / "kimi.json"
    opts = dict(client_homes={"kimi": target}, target_project_path=tmp_path / "work")
    malformed = b'{"work_dirs":[],"work_dirs":[]}'
    index.write_bytes(malformed)
    with pytest.raises(ValueError, match="索引"):
        migration.import_sessions(package, **opts)
    assert index.read_bytes() == malformed and not (target / "sessions").exists()
    original = {"work_dirs": [{"path": "/before", "last_session_id": "keep"}], "custom": 1}
    index.write_text(json.dumps(original))
    migration.import_sessions(package, **opts)
    after = json.loads(index.read_bytes())
    assert after["work_dirs"][:1] == original["work_dirs"] and after["custom"] == 1
