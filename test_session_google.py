"""Native resume fixtures. In a fresh target shell use gemini --resume / qwen --resume.

Only generated transcripts are used. No real client, accounts, or project files are read.
"""
import hashlib
import json
import os

import pytest

from core import session_google as adapter

SID = "62a21bf8-f27f-4274-a979-547607e0df5a"
CHILD = "review-89fa20df"
STAMP = "2026-04-27T11:48:00.000Z"
SOURCE = "/work/my-repo"
TARGET = r"C:\Users\Test\示例😀"
NAME = f"session-2026-04-27T11-48-{SID[:8]}.jsonl"


def _hash(path):
    return hashlib.sha256(path.encode()).hexdigest()


def _lines(*rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def _save(path, text):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(text.encode())
    return path


def _gemini(home, *, old=False, marker=True, child=False):
    header = {"sessionId": SID, "projectHash": _hash(SOURCE), "startTime": STAMP, "lastUpdated": STAMP,
              "directories": [SOURCE], "kind": "main"}
    user = {"type": "user", "timestamp": STAMP, "id": "u", "content": [{"text": "生成演示"}]}
    reply = {"type": "gemini", "timestamp": STAMP, "id": "a", "content": "输出\u2028结果", "model": "gemini-test"}
    base = home / "tmp" / ("my-repo" if marker else _hash(SOURCE))
    if marker:
        _save(base / ".project_root", SOURCE)
    if child:
        _save(base / "chats" / SID / f"{CHILD}.jsonl",
              _lines(dict(header, kind="subagent", sessionId=CHILD, subagentMetadata={"parentSessionId": SID}), user))
    if old:
        return _save(base / "chats" / NAME[:-1], json.dumps(dict(header, messages=[user, reply]), indent=2))
    return _save(base / "chats" / NAME,
                 _lines(header, user, reply, {"$patch": {"id": "a", "content": "修改"}},
                        {"$rewindTo": "a"}, dict(reply, id="again"), {"$set": {"summary": "原生标题"}}))


def _qwen(home):
    entry = {"sessionId": SID, "uuid": "user", "cwd": SOURCE, "type": "user", "timestamp": STAMP,
             "message": {"role": "user", "parts": [{"text": "检查项目"}]}}
    return _save(home / "projects" / "-work-my-repo" / "chats" / f"{SID}.jsonl",
                 _lines(entry, dict(entry, uuid="sub", isSidechain=True),
                        dict(entry, uuid="a", type="assistant", parentUuid="user", model="qwen-test",
                             message={"role": "model", "parts": [{"text": "已完成"}]}),
                        dict(entry, uuid="t", type="system", subtype="custom_title",
                             systemPayload={"customTitle": "自定义名称"})))


def test_gemini_native_roundtrip_children_and_local_slug(tmp_path):
    original, destination = tmp_path / "original", tmp_path / "destination"
    path = _gemini(original, child=True)
    _save(path.parent / SID / "settings.json", "not conversation data")
    _save(original / "oauth_creds.json", "not conversation data")
    [record] = adapter.discover("gemini", original)
    assert record.title == "原生标题" and record.summary == "生成演示"
    assert record.project_path == SOURCE and record.model == "gemini-test" and record.message_count == 2
    assert record.key == "gemini:tmp/my-repo/chats/" + NAME
    data = adapter.export_data(record, original)
    assert b"not conversation data" not in data
    files = adapter.restore_files("gemini", destination, SID, data)
    restored_bytes = files[f"tmp/{_hash(SOURCE)}/chats/{NAME}"]
    assert restored_bytes == path.read_bytes().replace("\u2028".encode(), br"\u2028")
    assert json.loads(restored_bytes.splitlines()[2])["content"] == "输出\u2028结果"
    assert not destination.exists()
    registry = _save(destination / "projects.json", json.dumps({"projects": {TARGET.lower(): "target-id"}}))
    remapped = adapter.restore_files("gemini", destination, SID, data, TARGET)
    assert set(remapped) == {"tmp/target-id/.project_root", f"tmp/target-id/chats/{NAME}",
                             f"tmp/target-id/chats/{SID}/{CHILD}.jsonl"}
    assert remapped["tmp/target-id/.project_root"].decode() == TARGET.lower()
    for name, content in remapped.items():
        if name.endswith(".jsonl"):
            header = json.loads(content.split(b"\n")[0])
            assert header["projectHash"] == _hash(TARGET)
            assert header["directories"] == [TARGET]
        _save(destination / name, content.decode())
    [restored] = adapter.discover("gemini", destination)
    assert restored.project_path == TARGET.lower()
    assert restored.session_id == SID and restored.title == record.title
    assert json.loads(registry.read_bytes()) == {"projects": {TARGET.lower(): "target-id"}}


def test_gemini_legacy_unmarked_and_deduplicate_converted_session(tmp_path):
    _gemini(tmp_path, old=True, marker=False)
    [record] = adapter.discover("gemini", tmp_path)
    assert record.project_path == SOURCE and record.title == "生成演示"
    data = adapter.export_data(record, tmp_path)
    files = adapter.restore_files("gemini", tmp_path, SID, data, SOURCE)
    assert json.loads(files[f"tmp/{_hash(SOURCE)}/chats/{NAME[:-1]}"])["messages"][-1]["content"] == "输出\u2028结果"
    _gemini(tmp_path, marker=False)
    [converted] = adapter.discover("gemini", tmp_path)
    assert converted.relative_path.endswith(".jsonl")


@pytest.mark.parametrize("old_package", [False, True])
def test_gemini_unmarked_project_remaps_only_hash_owner(tmp_path, old_package):
    path = _gemini(tmp_path, old=True, marker=False)
    doc = json.loads(path.read_bytes())
    doc["directories"] = ["/different", SOURCE, "/other"]
    _save(path, json.dumps(doc))
    [record] = adapter.discover("gemini", tmp_path)
    assert record.project_path == SOURCE
    payload = json.loads(adapter.export_data(record, tmp_path))
    if old_package:
        payload["project"] = ""
    original = adapter.restore_files("gemini", tmp_path / "fresh", SID, json.dumps(payload).encode())
    assert original[f"tmp/{_hash(SOURCE)}/.project_root"].decode() == SOURCE
    restored = adapter.restore_files("gemini", tmp_path, SID, json.dumps(payload).encode(), TARGET)
    [content] = [data for name, data in restored.items() if name.endswith(".json")]
    assert json.loads(content)["directories"] == ["/different", TARGET, "/other"]
    doc["directories"] = ["/different"]
    _save(path, json.dumps(doc))
    [unknown] = adapter.discover("gemini", tmp_path)
    assert not unknown.project_path


def test_gemini_legacy_backup_mtime_cannot_hide_latest_reply(tmp_path):
    path = _gemini(tmp_path)
    with path.open("ab") as output:
        output.write(_lines({"type": "gemini", "id": "last", "content": "最新回复"}).encode())
    old = _gemini(tmp_path, old=True)
    os.utime(old, (path.stat().st_mtime + 5,) * 2)
    [record] = adapter.discover("gemini", tmp_path)
    assert record.source_path == path
    data = adapter.export_data(record, tmp_path)
    assert "最新回复" in json.loads(data)["transcript"]


@pytest.mark.parametrize("alternate", ["new", "partial", "renamed"])
def test_gemini_conversion_finishes_during_export(tmp_path, monkeypatch, alternate):
    from core import session_migration as sm

    home = tmp_path / "source"
    old = _gemini(home, old=True)
    doc = json.loads(old.read_bytes())
    user, reply = doc.pop("messages")
    modern = old.with_suffix(".jsonl") if alternate != "renamed" else old.with_name("session-new.jsonl")
    if alternate != "new":
        _save(modern, _lines(doc, user))
    [record] = adapter.discover("gemini", home)
    assert record.source_path == old
    opts = dict(client_homes={"gemini": home}, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    package = tmp_path / "saved.asxsession"
    package.write_bytes(b"previous")
    original = sm._ExportBundle.writestr

    def finish_conversion(*args, **kwargs):
        _save(modern, _lines(doc, user, reply, dict(reply, id="latest", content="刚收到")))
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sm._ExportBundle, "writestr", finish_conversion)
        with pytest.raises(sm.SessionSourceChangedError):
            sm.export_sessions(package, [record.key], **opts)
    assert package.read_bytes() == b"previous"
    [updated] = adapter.discover("gemini", home)
    assert updated.source_path == modern
    assert sm.export_sessions(package, [updated.key], **opts).session_count == 1
    target = tmp_path / "destination"
    sm.import_sessions(package, client_homes={"gemini": target},
                       claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    assert "刚收到" in next(target.rglob(modern.name)).read_text(encoding="utf-8")


def test_gemini_old_hash_and_new_slug_cannot_collide_in_one_package(tmp_path):
    from core import session_migration as sm

    home = tmp_path / "source"
    _gemini(home, marker=False)
    _gemini(home, marker=True, child=True)
    records = adapter.discover("gemini", home)
    assert len(records) == 2
    package = tmp_path / "both.asxsession"
    with pytest.raises(ValueError, match="分开导出"):
        sm.export_sessions(package, [r.key for r in records], client_homes={"gemini": home},
                           claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    assert not package.exists()


def test_gemini_partial_or_divergent_conversion_does_not_hide_legacy(tmp_path):
    old = _gemini(tmp_path, old=True)
    path = _gemini(tmp_path)
    header, user = (json.loads(line) for line in path.read_bytes().splitlines()[:2])
    _save(path, _lines(header, user))
    [record] = adapter.discover("gemini", tmp_path)
    assert record.source_path == old
    _save(path, _lines(header, user, {"type": "gemini", "id": "a", "content": "不同分支"}))
    variants = adapter.discover("gemini", tmp_path)
    assert {r.source_path for r in variants} == {path, old}
    assert all("不同来源" in r.title for r in variants)
    for row in variants:
        assert json.loads(adapter.export_data(row, tmp_path))["transcript"].encode() == row.source_path.read_bytes()


@pytest.mark.parametrize("edit", [
    {"$rewindTo": "again"},
    {"$patch": {"id": "again", "content": "新的结论"}},
    {"$set": {"messages": [{"type": "user", "id": "other", "content": "重新开始"}]}},
])
def test_gemini_matching_prefix_before_edit_cannot_hide_other_history(tmp_path, edit):
    old = _gemini(tmp_path, old=True)
    path = _gemini(tmp_path)
    with path.open("ab") as output:
        output.write(_lines(edit).encode())
    variants = adapter.discover("gemini", tmp_path)
    assert {r.source_path for r in variants} == {path, old}
    assert all("不同来源" in r.title for r in variants)


def test_gemini_checkpoint_and_patch_affect_preview_not_source(tmp_path):
    path = _gemini(tmp_path)
    supplied = [{"type": "user", "id": "x", "content": "草稿"}, {"type": "user", "id": "y", "content": "预览"}]
    with path.open("ab") as out:
        out.write(_lines({"$set": {"messages": supplied}},
                         {"$patch": {"updates": [{"id": "y", "content": "替换后"}], "removeIds": ["x"]}}).encode())
    [record] = adapter.discover("gemini", tmp_path)
    assert record.summary == "替换后" and record.message_count == 1
    assert json.loads(adapter.export_data(record, tmp_path))["transcript"].encode() == path.read_bytes()


def test_gemini_matches_cli_for_command_only_and_sanitized_worker_ids(tmp_path):
    path = _gemini(tmp_path, child=True)
    header, user = (json.loads(line) for line in path.read_bytes().splitlines()[:2])
    _save(path, _lines(header, dict(user, content="/help")))
    assert not adapter.discover("gemini", tmp_path)
    with path.open("ab") as out:
        out.write(_lines({"$patch": {"id": "u", "content": "继续"}}).encode())
    agent = path.parent / SID / f"{CHILD}.jsonl"
    _save(agent, agent.read_bytes().decode().replace(CHILD, "review.worker"))
    agent.rename(agent.with_name("review_worker.jsonl"))
    [record] = adapter.discover("gemini", tmp_path)
    data = adapter.export_data(record, tmp_path)
    files = adapter.restore_files("gemini", tmp_path, SID, data)
    worker = files[f"tmp/my-repo/chats/{SID}/review_worker.jsonl"]
    assert json.loads(worker.splitlines()[0])["sessionId"] == "review.worker"


@pytest.mark.parametrize("target", ["", TARGET])
def test_qwen_unicode_line_and_paragraph_separators_preserve_message_boundaries(tmp_path, target):
    path = _qwen(tmp_path)
    text = "第一行\u2028第二行\u2029下一段"
    _save(path, path.read_bytes().decode().replace("检查项目", text))
    [record] = adapter.discover("qwen", tmp_path)
    data = adapter.export_data(record, tmp_path)
    [output] = adapter.restore_files("qwen", tmp_path, SID, data, target).values()
    lines = output.decode().splitlines()
    assert len(lines) == 4 and json.loads(lines[0])["message"]["parts"][0]["text"] == text


def test_qwen_native_roundtrip_first_cwd_and_utf16_remap(tmp_path):
    source = _qwen(tmp_path)
    _save(source.with_suffix(".ledger.jsonl"), "unrelated ledger")
    [record] = adapter.discover("qwen", tmp_path)
    assert record.project_path == SOURCE and record.title == "自定义名称"
    assert record.summary == "检查项目" and record.message_count == 2
    assert record.model == "qwen-test"
    data = adapter.export_data(record, tmp_path)
    assert b"unrelated ledger" not in data
    assert adapter.restore_files("qwen", tmp_path, SID, data) == {record.relative_path: source.read_bytes()}
    files = adapter.restore_files("qwen", tmp_path, SID, data, TARGET)
    [name] = files
    assert name == f"projects/c--users-test-----/chats/{SID}.jsonl"
    rows = [json.loads(row) for row in files[name].splitlines()]
    assert all(row["cwd"] == TARGET for row in rows)
    assert rows[1]["isSidechain"] and rows[2]["parentUuid"] == "user"


def test_qwen_sidechain_is_bundled_without_runtime_state(tmp_path):
    path = _qwen(tmp_path)
    sub = path.parent.parent / "subagents" / SID / "agent-review_42.jsonl"
    child = {"sessionId": SID, "uuid": "worker", "agentId": "review:42", "isSidechain": True,
             "type": "assistant", "cwd": SOURCE, "message": {"role": "model", "parts": [{"text": "done"}]}}
    _save(sub, _lines(child))
    _save(sub.with_suffix(".meta.json"), "ignore this")
    _save(sub.with_suffix(".jsonl.stream"), "ignore this")
    [record] = adapter.discover("qwen", tmp_path)
    data = adapter.export_data(record, tmp_path)
    assert b"ignore this" not in data
    files = adapter.restore_files("qwen", tmp_path, SID, data, "/target")
    assert len(files) == 2
    assert json.loads(files[f"projects/-target/subagents/{SID}/agent-review_42.jsonl"]) == dict(child, cwd="/target")
    _save(sub, _lines(dict(child, sessionId="other")))
    with pytest.raises(ValueError, match="子任务"):
        adapter.export_data(record, tmp_path)


@pytest.mark.parametrize(("provider", "fixture"), [("gemini", _gemini), ("qwen", _qwen)])
def test_refuse_partial_or_forged_sessions(provider, fixture, tmp_path, monkeypatch):
    path = fixture(tmp_path)
    [record] = adapter.discover(provider, tmp_path)
    data = adapter.export_data(record, tmp_path)
    payload = json.loads(data)
    for changes in ({"name": "../settings.json"}, {"name": "oauth_creds.json"},
                    {"transcript": payload["transcript"] + '{"partial":true}\n'},
                    {"project": "../../bad"}, {"children": ["{}"]}):
        with pytest.raises(ValueError):
            adapter.restore_files(provider, tmp_path, SID, json.dumps({**payload, **changes}).encode())
    with pytest.raises(ValueError):
        adapter.restore_files(provider, tmp_path, "not-this-id", data)
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_MAX_BYTES", 100)
        with pytest.raises(ValueError, match="64 MiB"):
            adapter.export_data(record, tmp_path)
    with path.open("ab") as output:
        output.write(b'{"incomplete":')
    with pytest.raises(ValueError):
        adapter.export_data(record, tmp_path)


def test_gemini_does_not_detach_or_accept_foreign_child(tmp_path):
    path = _gemini(tmp_path, child=True)
    [record] = adapter.discover("gemini", tmp_path)
    child = path.parent / SID / f"{CHILD}.jsonl"
    _save(child, child.read_bytes().decode().replace(SID, "other"))
    with pytest.raises(ValueError, match="子任务"):
        adapter.export_data(record, tmp_path)


def test_preview_limit_does_not_drop_large_message_or_latest_append(tmp_path, monkeypatch):
    path = _qwen(tmp_path)
    monkeypatch.setattr(adapter, "_PREVIEW_BYTES", 48)
    [record] = adapter.discover("qwen", tmp_path)
    latest = dict(json.loads(path.read_bytes().splitlines()[0]), uuid="last")
    with path.open("ab") as output:
        output.write(_lines(latest).encode())
    data = adapter.export_data(record, tmp_path)
    assert adapter.restore_files("qwen", tmp_path, SID, data)[record.relative_path] == path.read_bytes()


def test_usage_only_rows_and_source_changes_during_export(tmp_path, monkeypatch):
    from core.session_migration import SessionSourceChangedError

    path = _qwen(tmp_path)
    with path.open("ab") as output:
        output.write(_lines({"sessionId": SID, "uuid": "usage", "type": "assistant", "cwd": SOURCE,
                             "model": "qwen-test", "usageMetadata": {"totalTokenCount": 40}}).encode())
    [record] = adapter.discover("qwen", tmp_path)
    assert record.message_count == 2
    dump = adapter._dump

    def append_while_packing(payload):
        with path.open("ab") as handle:
            handle.write(b"\n")
        return dump(payload)

    monkeypatch.setattr(adapter, "_dump", append_while_packing)
    with pytest.raises(SessionSourceChangedError):
        adapter.export_data(record, tmp_path)


@pytest.mark.parametrize("provider", ["gemini", "qwen"])
@pytest.mark.parametrize("existing", [True, False])
def test_subagent_write_before_publish_keeps_original_package(tmp_path, monkeypatch, existing, provider):
    from core import session_clients, session_migration as sm

    source = {key: tmp_path / "source" / key for key in session_clients.LOCAL}
    if provider == "gemini":
        path = _gemini(source[provider])
        child = path.parent / SID / f"{CHILD}.jsonl"
        initial = _lines({"sessionId": CHILD, "projectHash": _hash(SOURCE), "kind": "subagent",
                          "subagentMetadata": {"parentSessionId": SID}},
                         {"type": "user", "id": "u", "content": "测试"})
        reply = _lines({"type": "gemini", "id": "last", "content": "新回复"})
    else:
        path = _qwen(source[provider])
        child = path.parent.parent / "subagents" / SID / f"agent-{CHILD}.jsonl"
        meta = {"sessionId": SID, "agentId": CHILD, "isSidechain": True, "cwd": SOURCE}
        initial = _lines(dict(meta, type="user", uuid="u", message={"parts": [{"text": "测试"}]}))
        reply = _lines(dict(meta, type="assistant", uuid="a", message={"parts": [{"text": "新回复"}]}))
    if existing:
        _save(child, initial)
    [record] = adapter.discover(provider, source[provider])
    original = sm._ExportBundle.writestr

    def append_while_writing(bundle, *args, **kwargs):
        if not child.exists():
            _save(child, initial)
        with child.open("ab") as output:
            output.write(reply.encode())
        return original(bundle, *args, **kwargs)

    monkeypatch.setattr(sm._ExportBundle, "writestr", append_while_writing)
    package = tmp_path / "test.asxsession"
    package.write_bytes(b"original")
    with pytest.raises(sm.SessionSourceChangedError):
        sm.export_sessions(package, [record.key], claude_home=tmp_path / "claude", codex_home=tmp_path / "codex",
                           client_homes=source)
    assert child.exists() and package.read_bytes() == b"original"


def test_mixed_package_native_restore_and_duplicate_skip(tmp_path):
    from core import session_clients, session_migration as sm

    source = {key: tmp_path / "source" / key for key in session_clients.LOCAL}
    target = {key: tmp_path / "target" / key for key in session_clients.LOCAL}
    isolated = {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}
    _gemini(source["gemini"], child=True)
    _qwen(source["qwen"])
    records = sm.list_sessions("all", client_homes=source, **isolated)
    package = tmp_path / "test.asxsession"
    result = sm.export_sessions(package, {s.key for s in records}, client_homes=source, **isolated)
    assert result.session_count == 2
    project = tmp_path / "target-project"
    params = {"client_homes": target, "target_project_path": project}
    assert sm.inspect_package(package, **params).providers == {"gemini": 1, "qwen": 1}
    restored = sm.import_sessions(package, **params, **isolated)
    assert restored.session_count == 2 and restored.file_count == 4
    assert sm.import_sessions(package, **params, **isolated).skipped_existing == 2
    reread = sm.list_sessions("all", client_homes=target, **isolated)
    assert {(s.provider, s.session_id) for s in reread} == {("qwen", SID), ("gemini", SID)}
    assert all(s.project_path.lower() == str(project.resolve()).lower() for s in reread)
