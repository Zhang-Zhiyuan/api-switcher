"""Offline Ultra transfers with a disposable home and a simulated SSH destination."""
import json
import zipfile

import pytest
from backports import zstd

from core import session_migration as sm
from test_codex_paginated_migration import CURRENT, FIRST, MIDDLE, _header, _message
from test_codex_session_grouping import source as source
import test_session_index_recovery as recovery
from test_session_migration_security import _write_session_package


target = recovery.target
ROOT = f"sessions/rollout-{CURRENT}.jsonl"
ROTATED = f"sessions/rollout-{CURRENT}_{MIDDLE}.jsonl"
START = _header(CURRENT) + _message(1, "启动")
LONGER = START + _message(2, "第一条新消息") + _message(3, "第二条新消息")


def _pack(target):
    _write_session_package(target.package, provider="codex", relative_path=ROOT,
                           session_id=CURRENT, content=LONGER)


@pytest.mark.parametrize("extend", [False, True])
@pytest.mark.parametrize("state", ["compressed", "rotated", "both"])
def test_import_cannot_update_a_shadowed_rollout_or_create_a_duplicate(target, state, extend):
    _pack(target)
    if state == "compressed":
        target.write(ROOT + ".zst", zstd.compress(START))
    else:
        target.write(ROTATED, START)
    if state == "both":
        target.write(ROOT, START)
    result = target.run(extend_codex=extend)
    success = state == "rotated" and extend
    assert result.file_count == result.extended_codex_count == int(success)
    assert result.conflicting_codex_count == int(extend and not success)
    assert target.read(ROOT) == (START if state == "both" else None)
    if state == "compressed":
        assert zstd.decompress(target.read(ROOT + ".zst")) == START
    else:
        assert target.read(ROTATED) == (LONGER if success else START)
    assert result.session_count == 0


def test_rotation_between_validation_and_commit_never_updates_old_page(target, monkeypatch):
    _pack(target)
    target.write(ROOT, START)
    verify = sm._CodexRollouts.still_current

    def rotate(self, path):
        target.write(ROTATED, START + _message(2, "本机新增"))
        return verify(self, path)

    monkeypatch.setattr(sm._CodexRollouts, "still_current", rotate)
    result = target.run(extend_codex=True)
    assert result.conflicting_codex_count == 1 and result.file_count == 0
    assert target.read(ROOT) == START and target.read(ROTATED).endswith(_message(2, "本机新增"))
    assert target.read(recovery.INDEX) is None


def _jsonl(**row):
    return json.dumps(row, ensure_ascii=False).encode() + b"\n"


def _worker(name, parent):
    return _jsonl(type="session_meta", payload={
        "id": name, "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent}}},
    }) + _jsonl(type="event_msg", payload={"text": "start"})


@pytest.mark.parametrize("during_export", [False, True])
def test_new_ultra_workers_after_list_refresh_do_not_disappear(source, tmp_path, monkeypatch, during_export):
    ssh, write = source
    write(ROOT, START)
    [record] = sm.list_sessions("codex", ssh_name=ssh)
    keys = {record.key}
    groups = sm.codex_export_groups([record], keys)
    dest = tmp_path / "selected.asxsession"
    dest.write_bytes(b"prior")
    child = f"sessions/rollout-{FIRST}.jsonl"
    nested = f"sessions/rollout-{MIDDLE}.jsonl"
    fork = "019d1010-0004-7123-8123-012345678904"
    other = "019d1010-0005-7123-8123-012345678905"

    def spawn():
        write(nested, _worker(MIDDLE, FIRST))
        write(child, _worker(FIRST, CURRENT))
        write(f"sessions/rollout-{fork}.jsonl", _jsonl(type="session_meta", payload={
            "id": fork, "thread_source": "user", "forked_from_id": CURRENT, "session_id": CURRENT,
        }))
        write(f"sessions/rollout-{other}.jsonl", _jsonl(type="session_meta", payload={
            "id": other, "thread_source": "subagent", "parent_thread_id": fork, "session_id": CURRENT,
        }))

    def export():
        if ssh:
            return sm.export_remote_sessions(ssh, dest, keys, codex_groups=groups)
        return sm.export_sessions(dest, keys, codex_groups=groups)

    if during_export:
        encode = sm._encode_manifest

        def rotate(manifest):
            spawn()
            return encode(manifest)

        monkeypatch.setattr(sm, "_encode_manifest", rotate)
        with pytest.raises(sm.SessionSourceChangedError, match="新增了子任务"):
            export()
        assert dest.read_bytes() == b"prior"
    else:
        spawn()
        assert export().session_count == 1
        with zipfile.ZipFile(dest) as archive:
            [session] = sm._read_manifest(archive)["sessions"]
            assert {f["relative_path"] for f in session["files"]} == {ROOT, child, nested}


@pytest.mark.parametrize("scenario", ["same", "both", "worker-only", "diverged"])
def test_ultra_extends_nested_workers_without_creating_extra_conversations(tmp_path, target, scenario):
    source = tmp_path / "sender"
    (source / "sessions").mkdir(parents=True)
    child, nested = "sessions/worker.jsonl", "sessions/subworker.jsonl"
    data = {ROOT: START, child: _worker("worker", CURRENT), nested: _worker("nested", "worker")}

    def send():
        for relative, raw in data.items():
            (source / relative).write_bytes(raw)
        [record] = sm.list_sessions("codex", codex_home=source)
        assert record.codex_child_count == 2
        sm.export_sessions(target.package, {record.key}, codex_home=source)

    send()
    assert target.run().session_count == 1
    if scenario == "diverged":
        target.write(nested, data[nested] + _message(2, "other machine"))
    prior = target.read(nested)
    if scenario in {"both", "diverged"}:
        data[ROOT] = LONGER
    if scenario != "same":
        data[child] += _message(2, "worker done")
        data[nested] += _message(2, "subworker done")
    send()
    assert target.run().file_count == 0
    result = target.run(extend_codex=True)
    assert result.extended_codex_count == int(scenario in {"both", "diverged"})
    assert result.extended_worker_count == {"same": 0, "diverged": 1}.get(scenario, 2)
    assert result.conflicting_worker_count == int(scenario == "diverged")
    assert result.unchanged_codex_count == {"same": 3, "worker-only": 1}.get(scenario, 0)
    assert result.session_count == result.conflicting_codex_count == 0
    assert target.read(ROOT) == data[ROOT] and target.read(child) == data[child]
    assert target.read(nested) == (prior if scenario == "diverged" else data[nested])
    assert target.run(extend_codex=True).file_count == 0
    assert json.loads(target.read(recovery.INDEX))["id"] == CURRENT


def test_matching_workers_do_not_turn_a_successful_update_into_a_warning(monkeypatch):
    from ui.tabs import session_migration_tab as ui

    tab = object.__new__(ui.SessionMigrationTab)
    tab.winfo_toplevel = lambda: "window"
    tab.refresh = lambda: None
    messages = []
    monkeypatch.setattr(ui, "show_toast", lambda _, text, **kw: messages.append((text, kw)))
    tab._show_import_result(sm.SessionImportResult(
        session_count=0, file_count=1, skipped_existing=28, skipped_invalid=0,
        extended_codex_count=1, unchanged_codex_count=28,
    ))
    [(text, kw)] = messages
    assert "补齐 1 条" in text and "28 个文件内容一致" in text
    assert "跳过" not in text and "severity" not in kw


@pytest.mark.parametrize("dest", [r"D:\Local\Paper", "/srv/paper"])
def test_user_file_references_are_consistent_in_visible_and_replayed_turns(dest):
    original = r"C:\Original\Paper"
    filename = r"\data\chapter 3.zip"
    prose = "\r\nuse this file, leave " + original + r"\literal.txt alone"
    path = original.lower() + filename
    expected = dest + (filename.replace("\\", "/") if dest.startswith("/") else filename)
    message = path + prose
    values = [message, original, path + " is a file", original + r"\..\outside.zip", "copy " + message]

    def parts(kind):
        return [{"type": kind, "text": value} for value in values] + [
            {"type": kind, "text": message, "text_elements": [{"byte_range": [0, 4]}]},
        ]

    data = _jsonl(type="session_meta", payload={"id": "main", "cwd": original})
    data += _jsonl(type="response_item", payload={"type": "message", "role": "user", "content": parts("input_text")})
    data += _jsonl(type="event_msg", payload={"type": "item_completed", "item": {
        "type": "UserMessage", "content": parts("text"),
    }})
    data += _jsonl(type="response_item", payload={"type": "message", "role": "assistant", "content": parts("text")})
    _, prompt, event, reply = [json.loads(line)["payload"] for line in sm._rewrite_jsonl_cwd(data, dest).splitlines()]
    for items in (prompt["content"], event["item"]["content"]):
        assert items[0]["text"] == expected + prose
        assert [part["text"] for part in items[1:]] == values[1:] + [message]
    assert reply["content"] == parts("text")
