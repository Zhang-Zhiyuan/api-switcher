"""Isolated text fixtures and mixed-tool package checks."""
import hashlib
import json
import os
import zipfile
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

import pytest

from core import session_clients as clients
from core import session_migration as migration
from core import session_transcripts as transcripts


def _save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _lines(*rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


@pytest.fixture()
def sample(tmp_path, monkeypatch):
    roots = {p: tmp_path / p for p in clients.LOCAL}
    monkeypatch.setattr(clients, "archive_root", lambda: tmp_path / "archive")
    original = "/projects/alpha"
    project_id = hashlib.md5(original.encode(), usedforsecurity=False).hexdigest()
    root = roots["kimi"]
    _save(root / "kimi.json", json.dumps({"work_dirs": [{"path": original}], "token": "unrelated-secret"}))
    folder = root / "sessions" / project_id / "demo"
    _save(folder / "context.jsonl", _lines({"role": "_checkpoint", "id": 1},
                                           {"role": "user", "content": "Kimi 中文标题"},
                                           {"role": "assistant", "content": [{"type": "text", "text": "末条答复"}]}))
    _save(folder / "wire.jsonl", _lines({"type": "TurnEnd"}))
    _save(folder / "state.json", "unrelated-secret")
    _save(roots["copilot"] / "session-state/demo/events.jsonl", _lines(
        {"type": "session.start", "data": {"sessionId": "demo", "context": {"cwd": "/repo"}}},
        {"type": "user.message", "data": {"content": "hello"}},
        {"type": "tool.execution_complete", "data": {"output": "unrelated-secret"}},
        {"type": "assistant.message", "data": {"content": "末条答复"}}))
    _save(roots["cursor"] / "projects/repo/agent-transcripts/demo/demo.jsonl", _lines(
        {"role": "user", "message": {"content": [{"type": "text", "text": "问题"}]}},
        {"role": "assistant", "message": {"content": "末条答复"}}))
    _save(roots["cline"] / "tasks/demo/api_conversation_history.json", json.dumps([
        {"role": "user", "content": [{"type": "text", "text": "第一轮"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "input": "unrelated-secret"},
                                          {"type": "text", "text": "末条答复"}]}]))
    _save(roots["roo"] / "tasks/demo/ui_messages.json", json.dumps([
        {"say": "task", "text": "Roo 任务"}, {"say": "text", "text": "末条答复"}]))
    return roots


def _package(roots, path):
    records = migration.list_sessions("all", path.parent / "claude", path.parent / "codex", client_homes=roots)
    result = migration.export_sessions(path, [row.key for row in records], client_homes=roots)
    assert result.session_count == 5
    return records


def test_multiple_clients_roundtrip(tmp_path, sample, monkeypatch):
    package = tmp_path / "sessions.asxsession"
    records = {r.provider: r for r in _package(sample, package)}
    assert records["kimi"].project_path == "/projects/alpha"
    assert records["copilot"].project_path == "/repo"
    assert records["roo"].title == "Roo 任务"
    with zipfile.ZipFile(package) as z:
        assert len(z.namelist()) == 6
        assert all(b"unrelated-secret" not in z.read(name) for name in z.namelist())
    target = tmp_path / "destination"
    project = str(tmp_path / "新项目")
    options = dict(client_homes={"kimi": target}, target_project_path=project)
    summary = migration.inspect_package(package, **options)
    assert summary.providers == dict.fromkeys(records, 1)
    assert not target.exists() and not clients.archive_root().exists()
    imported = migration.import_sessions(package, **options)
    assert imported.session_count == 5 and imported.file_count == 10 and imported.archive_count == 4
    assert Path(imported.archive_path) == clients.archive_root()
    for key in ("cursor", "cline", "copilot", "roo"):
        [md] = (clients.archive_root() / key).glob("*.md")
        assert "末条答复" in md.read_text(encoding="utf-8")
    dst = target / "sessions" / hashlib.md5(project.encode(), usedforsecurity=False).hexdigest() / "demo"
    assert "末条答复" in (dst / "context.jsonl").read_text(encoding="utf-8")
    assert (dst / "wire.jsonl").exists() and not (dst / "state.json").exists()
    assert len(migration.list_sessions("kimi", client_homes=options["client_homes"])) == 1
    _save(dst / "context.jsonl", "local newer")
    second = migration.import_sessions(package, overwrite=True, **options)
    assert second.session_count == 0 and second.skipped_existing == 5
    assert (dst / "context.jsonl").read_text() == "local newer"
    monkeypatch.setattr(migration, "_connect_ssh", lambda *_: pytest.fail("must reject before remote preview"))
    with pytest.raises(ValueError, match="SSH"):
        migration.inspect_package(package, target_ssh_name="demo")


@pytest.mark.parametrize("bad", ["../auth.json", "kimi/tmp.asxdata", "other", "duplicate", "badid"])
def test_bad_member_fails_before_any_writes(tmp_path, sample, bad):
    package = tmp_path / "input.asxsession"
    _package(sample, package)
    changed = tmp_path / "evil.asxsession"
    with zipfile.ZipFile(package) as src, zipfile.ZipFile(changed, "w") as dst:
        manifest = json.loads(src.read("manifest.json"))
        last = manifest["sessions"][-1]
        if bad == "badid":
            last["session_id"] = "../../escape"
        elif bad == "duplicate":
            last["files"].append(last["files"][0])
        else:
            last["relative_path"] = last["files"][0]["relative_path"] = bad
        for name in src.namelist():
            dst.writestr(name, json.dumps(manifest) if name == "manifest.json" else src.read(name))
    for operation in (migration.inspect_package, migration.import_sessions):
        with pytest.raises(ValueError):
            operation(changed, client_homes={"kimi": tmp_path / "native"})
    assert not (tmp_path / "native").exists() and not clients.archive_root().exists()


def test_partial_group_rolled_back(tmp_path, sample, monkeypatch):
    package = tmp_path / "input.asxsession"
    [record] = migration.list_sessions("kimi", client_homes=sample)
    migration.export_sessions(package, {record.key}, client_homes=sample)
    original = migration._write_local_bytes_atomic

    def fail_second_file(dest, *args, **kwargs):
        if dest.name == "context.jsonl":
            raise OSError("simulated")
        return original(dest, *args, **kwargs)

    monkeypatch.setattr(migration, "_write_local_bytes_atomic", fail_second_file)
    target = tmp_path / "target"
    with pytest.raises(OSError, match="simulated"):
        migration.import_sessions(package, client_homes={"kimi": target})
    assert not list(target.rglob("*.jsonl"))


def test_orphaned_support_checked_before_mixed_writes(tmp_path, sample):
    package = tmp_path / "bundle.asxsession"
    _package(sample, package)
    project = tmp_path / "project"
    project_id = hashlib.md5(str(project).encode(), usedforsecurity=False).hexdigest()
    wire = tmp_path / "target/sessions" / project_id / "demo/wire.jsonl"
    _save(wire, "mismatch")
    options = dict(target_project_path=project / "../project", client_homes={"kimi": tmp_path / "target"})
    for operation in (migration.inspect_package, migration.import_sessions):
        with pytest.raises(ValueError, match="附属文件"):
            operation(package, **options)
    assert not clients.archive_root().exists()
    wire.write_bytes(next(sample["kimi"].rglob("wire.jsonl")).read_bytes())
    assert migration.import_sessions(package, **options).session_count == 5
    assert wire.with_name("context.jsonl").exists()


def test_cannot_replace_client_file_or_partial_package(tmp_path, sample, monkeypatch):
    [record] = migration.list_sessions("cursor", client_homes=sample)
    with pytest.raises(ValueError, match="Cursor"):
        migration.export_sessions(record.source_path, [record.key], client_homes=sample)
    path = tmp_path / "saved.asxsession"
    path.write_bytes(b"previous")
    original = clients.payload

    def changing(*args):
        data = original(*args)
        with record.source_path.open("a") as handle:
            handle.write('{"role":"user","message":{"content":"new"}}\n')
        return data

    monkeypatch.setattr(clients, "payload", changing)
    with pytest.raises(migration.SessionSourceChangedError):
        migration.export_sessions(path, [record.key], client_homes=sample)
    assert path.read_bytes() == b"previous"


def test_locked_client_does_not_hide_available_clients(tmp_path, sample, monkeypatch):
    module = clients.adapter("zcode")
    sample["zcode"].mkdir()
    monkeypatch.setattr(module, "discover", lambda *_: 1 / 0)
    records = migration.list_sessions("all", tmp_path / "claude", tmp_path / "codex", client_homes=sample)
    assert len(records) == 5 and records.unavailable == ["ZCode"]
    with pytest.raises(ValueError, match="ZCode"):
        migration.list_sessions("zcode", client_homes=sample)
    with pytest.raises(ValueError, match="本机"):
        migration.list_sessions("zcode", ssh_name="demo")


def test_old_flat_cursor_transcripts_and_malformed_lines(tmp_path, sample):
    _save(sample["cursor"] / "projects/repo/agent-transcripts/legacy.jsonl", _lines(
        {"role": "user", "content": "legacy"}))
    records = migration.list_sessions("cursor", client_homes=sample)
    assert len(records) == 2
    [record] = [r for r in records if r.session_id == "legacy"]
    with record.source_path.open("a") as handle:
        handle.write('{"role":"assistant"')
    with pytest.raises(ValueError):
        migration.export_sessions(tmp_path / "sample.asxsession", [record.key], client_homes=sample)


@pytest.mark.parametrize("provider", ["cursor", "copilot", "cline", "roo"])
def test_refresh_reuses_only_complete_summaries_and_export_always_reads(sample, monkeypatch, provider):
    reads = []
    original = transcripts._read

    def tracked(home, path, **kwargs):
        reads.append(path)
        return original(home, path, **kwargs)

    monkeypatch.setattr(transcripts, "_read", tracked)
    [record] = migration.list_sessions(provider, client_homes=sample)
    assert migration.list_sessions(provider, client_homes=sample) == [record]
    path = record.source_path
    assert reads == [path]
    assert "末条答复" in clients.payload(record, sample).decode()
    assert reads == [path, path]
    previous = path.stat()
    before, after = "末条答复", "最新回复"
    if path.suffix == ".json":
        before, after = json.dumps(before), json.dumps(after)
    _save(path, path.read_text(encoding="utf-8").replace(before, after))
    assert path.stat().st_size == previous.st_size
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
    [updated] = migration.list_sessions(provider, client_homes=sample)
    assert len(reads) == 3 and "最新回复" in clients.payload(updated, sample).decode()


def test_export_reads_last_reply_even_when_summary_stamp_is_reused(tmp_path, sample, monkeypatch):
    summaries = OrderedDict()
    monkeypatch.setattr(transcripts, "_SUMMARIES", summaries)
    [record] = migration.list_sessions("cline", client_homes=sample)
    path = record.source_path
    text = path.read_text(encoding="utf-8")
    _save(path, text.replace(json.dumps("末条答复"), json.dumps("最新回复")))
    assert path.stat().st_size == record.size_bytes
    # Model an equal-size rewrite on a filesystem with coarse timestamps.
    # Preserve all validation on the export path.
    [key] = summaries
    summaries[key] = transcripts._export_source_stamp(path.lstat()), record
    assert migration.list_sessions("cline", client_homes=sample)[0] is record
    package = tmp_path / "latest.asxsession"
    migration.export_sessions(package, [record.key], client_homes=sample)
    migration.import_sessions(package)
    archive = clients.archive_root() / "cline/cline-demo.json"
    assert json.loads(archive.read_bytes())["messages"][-1]["text"] == "最新回复"


def test_cold_json_read_is_bounded_by_actual_file_size(sample, monkeypatch):
    opened = transcripts._open_validated_local_source
    requests = []

    @contextmanager
    def observe(path, root, info):
        with opened(path, root, info) as stream:
            read = stream.read

            def tracked(size):
                requests.append(size)
                return read(size)

            monkeypatch.setattr(stream, "read", tracked)
            yield stream

    monkeypatch.setattr(transcripts, "_open_validated_local_source", observe)
    [record] = migration.list_sessions("cline", client_homes=sample)
    assert requests == [record.size_bytes + 1]


def test_invalid_or_partial_views_are_not_cached(tmp_path, monkeypatch):
    home = tmp_path / "cursor"
    path = home / "projects/repo/agent-transcripts/demo.jsonl"
    _save(path, _lines({"role": "user", "content": "题目"}) + _lines({"role": "assistant", "content": "X" * 300}))
    monkeypatch.setattr(transcripts, "_PREVIEW", 80)
    monkeypatch.setattr(transcripts, "_SUMMARIES", OrderedDict())
    [partial] = transcripts.discover("cursor", home)
    assert partial.message_count == 0 and not transcripts._SUMMARIES
    _save(path, "{")
    assert not transcripts.discover("cursor", home) and not transcripts._SUMMARIES
    _save(path, _lines({"role": "user", "content": "已写完"}))
    [complete] = transcripts.discover("cursor", home)
    assert complete.title == "已写完" and len(transcripts._SUMMARIES) == 1


def test_summary_cache_is_bounded_per_source_and_revalidates_paths(tmp_path, sample, monkeypatch):
    monkeypatch.setattr(transcripts, "_SUMMARIES", OrderedDict())
    monkeypatch.setattr(transcripts, "_SUMMARY_LIMIT", 2)
    first = sample["cline"]
    second = tmp_path / "other"
    _save(second / "tasks/demo/api_conversation_history.json", json.dumps([{"role": "user", "content": "B"}]))
    [a] = transcripts.discover("cline", first)
    [b] = transcripts.discover("cline", second)
    [c] = transcripts.discover("roo", first)
    assert a.title == c.title != b.title and c.provider == "roo"
    assert len(transcripts._SUMMARIES) == 2
    assert transcripts.discover("roo", first) == [c]

    def blocked(*_):
        raise ValueError("unsafe")

    monkeypatch.setattr(transcripts, "_validate_local_source_file", blocked)
    assert not transcripts.discover("roo", first)


@pytest.mark.parametrize("provider", ["cline", "roo"])
def test_completion_result_is_a_reply_but_other_tool_inputs_are_private(tmp_path, sample, provider):
    task = sample[provider] / "tasks/demo/api_conversation_history.json"
    completion = {"type": "tool_use", "name": "attempt_completion",
                  "input": {"result": "最终答复", "command": "private-command"}}
    _save(task, json.dumps([
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "第一步"},
            {"type": "tool_use", "name": "other", "input": {"result": "private-tool"}},
            {"type": "tool_use", "name": "attempt_completion", "input": None},
            completion,
        ]},
        {"role": "user", "content": [dict(completion, input={"result": "private-user"})]},
        {"role": "assistant", "content": [{"type": "text", "text": "最终答复"}, completion]},
    ]))
    [record] = migration.list_sessions(provider, client_homes=sample)
    out = tmp_path / "complete.asxsession"
    migration.export_sessions(out, [record.key], client_homes=sample)
    migration.import_sessions(out)
    archive = clients.archive_root() / provider / f"{provider}-demo.json"
    assert json.loads(archive.read_bytes())["messages"] == [
        {"role": "user", "text": "问题"},
        {"role": "assistant", "text": "第一步\n最终答复"},
        {"role": "assistant", "text": "最终答复"},
    ]


def test_new_kimi_wire_during_export_does_not_replace_prior_package(tmp_path, sample, monkeypatch):
    [record] = migration.list_sessions("kimi", client_homes=sample)
    wire = record.source_path.with_name("wire.jsonl")
    wire.unlink()
    previous = tmp_path / "old.asxsession"
    previous.write_bytes(b"previous")
    original = migration._ExportBundle.writestr

    def changing(*args, **kwargs):
        _save(wire, _lines({"type": "TurnEnd"}))
        return original(*args, **kwargs)

    monkeypatch.setattr(migration._ExportBundle, "writestr", changing)
    with pytest.raises(migration.SessionSourceChangedError):
        migration.export_sessions(previous, [record.key], client_homes=sample)
    assert previous.read_bytes() == b"previous"


def test_divergent_gemini_sources_must_be_exported_separately(tmp_path, sample):
    from test_session_google import _gemini

    _gemini(sample["gemini"], child=True)
    legacy = _gemini(sample["gemini"], old=True)
    data = json.loads(legacy.read_bytes())
    data["messages"][-1]["content"] = "另一份回答"
    _save(legacy, json.dumps(data))
    opts = dict(client_homes=sample, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    records = migration.list_sessions("gemini", **opts)
    assert len(records) == 2
    package = tmp_path / "merged.asxsession"
    with pytest.raises(ValueError, match="分开导出"):
        migration.export_sessions(package, [r.key for r in records], **opts)
    assert not package.exists()
    for record in records:
        assert migration.export_sessions(package, [record.key], **opts).session_count == 1
        summary = migration.inspect_package(package, client_homes={"gemini": tmp_path / "new"})
        assert summary.providers == {"gemini": 1}
