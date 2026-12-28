"""Exercise the large-session paths with scaled limits and in-memory SSH."""

import json
import zipfile
from io import BytesIO

import pytest

from core import session_migration as migration
from test_session_migration_security import _ImportSFTP, _patch_remote_import


RELATIVE = "sessions/rollout-demo.jsonl"
REMOTE = f"/home/test/.codex/{RELATIVE}"
KEY = f"codex:{RELATIVE}"
DATA = (
    b'{"type":"session_meta","payload":{"id":"demo","cwd":"/old"}}\n'
    + b'{"type":"event_msg","payload":{"text":"keep"}}\n' * 50
    + b'{"type":"response_item","payload":{"type":"function_call_output","output":"'
    + b"x" * 800 + b'"}}\n'
)


class _BoundedReader(BytesIO):
    def read(self, size=-1):
        assert 0 < size <= 1024 * 1024
        return super().read(size)

    def readline(self, size=-1):
        assert 0 < size <= migration.MAX_REWRITE_JSONL_LINE_BYTES + 1
        return super().readline(size)


class _SessionSFTP(_ImportSFTP):
    def open(self, path, mode):
        if mode == "rb":
            return _BoundedReader(self.files[path])
        return super().open(path, mode)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    home = tmp_path / "source"
    source = home / RELATIVE
    source.parent.mkdir(parents=True)
    source.write_bytes(DATA)
    record = migration.SessionRecord(
        key=KEY, provider="codex", session_id="demo", title="Demo", summary="",
        relative_path=RELATIVE, source_path=source, size_bytes=len(DATA), remote_path=REMOTE,
    )
    monkeypatch.setattr(migration, "default_codex_home", lambda: home)
    monkeypatch.setattr(migration, "default_claude_home", lambda: tmp_path / "claude")
    monkeypatch.setattr(migration, "list_sessions", lambda *args, **kwargs: [record])
    monkeypatch.setattr(migration, "list_remote_sessions", lambda *args, **kwargs: [record])
    monkeypatch.setattr(migration, "MAX_REGULAR_PACKAGE_FILE_BYTES", 512)
    monkeypatch.setattr(migration, "EXPORT_SPOOL_MAX_MEMORY_BYTES", 64)
    monkeypatch.setattr(migration, "COMPACT_TOOL_OUTPUT_LIMIT_BYTES", 256)
    monkeypatch.setattr(migration.remote_config, "_expand_remote_path", lambda client, path: path)
    sftp = _SessionSFTP()
    sftp.dirs.update({"/home/test/.codex", "/home/test/.codex/sessions"})
    sftp.files[REMOTE] = DATA
    _patch_remote_import(monkeypatch, sftp)
    return sftp


def test_default_session_limits():
    assert migration._package_file_limit("codex", RELATIVE, 0, main=True) == 2 * 1024**3
    assert migration._package_file_limit("codex", RELATIVE, 1, main=True) == 2 * 1024**3 - 1
    assert migration._package_file_limit("codex", RELATIVE, 0, main=False) == 512 * 1024**2
    assert migration._package_file_limit("claude", "projects/a.jsonl", 0, main=True) == 512 * 1024**2


@pytest.mark.parametrize(("dest", "uri"), [
    (r"D:\New User\paper", "file:///D:/New%20User/paper"),
    ("/srv/new user/paper", "file:///srv/new%20user/paper"),
])
def test_codex_project_mapping_keeps_workspace_history_and_file_links_consistent(dest, uri):
    old = r"C:\Old User\paper"
    old_uri = "file:///c:/Old%20User/paper"
    roots = {"cwd": old, "runtime_workspace_roots": [old.lower(), old + "-archive"]}
    context = f"<environment_context><cwd>{old}</cwd></environment_context>"
    history = {"role": "user", "content": [{"text": context}, {"text": old + "/draft.md"}]}
    entries = [
        ("session_meta", {"id": "main", **roots}),
        ("event_msg", {"type": "thread_settings_applied", "thread_settings": roots}),
        ("world_state", {"state": {"environments": {"filesystem": f"<path>{old}</path>"}}}),
        ("response_item", {"type": "message", "role": "user", "content": [{"text": context}, {"text": old}]}),
        ("event_msg", {"type": "item_completed", "item": {
            "cwd": old_uri, "path": old_uri + "/draft.md", "aggregated_output": old, "command": old,
        }}),
        ("compacted", {"replacement_history": [history], "retained_context": {
            "user_messages": [{"text": old + "/draft.md"}, {"text": old + "-archive/draft.md"}],
        }}),
        ("event_msg", {"type": "item_completed", "item": {"path": old_uri + "-archive/draft.md"}}),
        ("response_item", {"type": "function_call_output", "output": old}),
    ]
    raw = b"".join(json.dumps({"type": kind, "payload": body}).encode() + b"\n" for kind, body in entries)
    data = migration._rewrite_jsonl_cwd(raw, dest)
    meta, settings, world, message, event, compact, outside, output = [
        json.loads(line)["payload"] for line in data.splitlines()
    ]
    for obj in (meta, settings["thread_settings"]):
        assert obj["cwd"] == dest and obj["runtime_workspace_roots"] == [dest, old + "-archive"]
    assert world["state"]["environments"]["filesystem"] == f"<path>{dest}</path>"
    assert message["content"] == [{"text": context.replace(old, dest)}, {"text": old}]
    assert event["item"] == {"cwd": uri, "path": uri + "/draft.md", "aggregated_output": old, "command": old}
    assert compact["replacement_history"][0]["content"] == [
        {"text": context.replace(old, dest)}, {"text": dest + "/draft.md"},
    ]
    assert compact["retained_context"]["user_messages"] == [
        {"text": dest + "/draft.md"}, {"text": old + "-archive/draft.md"},
    ]
    assert outside["item"]["path"] == old_uri + "-archive/draft.md"
    assert output["output"] == old


def test_windows_extended_drive_paths_match_short_forms_in_the_same_conversation():
    old, long = r"C:\Old\project", r"\\?\C:\Old\project"
    dest = r"D:\new\project"
    records = [
        ("session_meta", {"id": "main", "cwd": long, "runtime_workspace_roots": [old, long, old + "-v2"]}),
        ("response_item", {"role": "user", "content": [
            {"type": "input_text", "text": long + r"\file.md"},
            {"type": "input_text", "text": f"<environment_context><cwd>{old}</cwd></environment_context>"},
        ]}),
        ("compacted", {"retained_context": {
            "user_messages": [{"text": long + r"\chapter.md"}],
            "assistant_messages": [{"text": "[chapter](C:/Old/project/chapter.md)"}],
        }}),
        ("event_msg", {"type": "item_completed", "item": {"path": "file:///C:/Old/project/chapter.md"}}),
    ]
    data = b"".join(json.dumps(dict(type=k, payload=v)).encode() + b"\n" for k, v in records)
    head, chat, compacted, event = [json.loads(line)["payload"]
                                   for line in migration._rewrite_jsonl_cwd(data, dest).splitlines()]
    assert head["runtime_workspace_roots"] == [dest, dest, old + "-v2"]
    assert chat["content"][0]["text"] == dest + r"\file.md"
    assert f"<cwd>{dest}</cwd>" in chat["content"][1]["text"]
    assert compacted["retained_context"]["user_messages"][0]["text"] == dest + r"\chapter.md"
    assert compacted["retained_context"]["assistant_messages"][0]["text"] == "[chapter](D:/new/project/chapter.md)"
    assert event["item"]["path"] == "file:///D:/new/project/chapter.md"


def test_multi_project_compacted_memory_maps_inline_paths_and_markdown_but_keeps_raw_chat():
    old = r"C:\Old User\paper"
    new = old + r"\local"
    note = "请看" + old + r"\data\chapter.zip"
    links = "[正文](C:/Old User/paper/notes.md) [其他](C:/Old User/paper-backup/notes.md)"
    memory = {"user_messages": [{"text": note}, {"text": note, "text_elements": [1]}],
              "assistant_messages": [{"text": links + " " + old + r"\literal.txt"}]}
    message = {"role": "user", "content": [{"text": note}]}
    records = [
        ("session_meta", {"id": "main", "cwd": old}),
        ("compacted", {"retained_context": memory, "replacement_history": [message]}),
        ("response_item", message),
        ("response_item", {"type": "function_call_output", "output": note}),
    ]
    data = b"".join(json.dumps({"type": k, "payload": v}).encode() + b"\n" for k, v in records)
    _, compact, original, tool = [
        json.loads(line)["payload"] for line in migration._rewrite_jsonl_cwd(data, new).splitlines()
    ]
    context = compact["retained_context"]
    assert context["user_messages"] == [{"text": note.replace(old, new)}, memory["user_messages"][1]]
    assert context["assistant_messages"][0]["text"] == (
        "[正文](C:/Old User/paper/local/notes.md) [其他](C:/Old User/paper-backup/notes.md) " + old + r"\literal.txt"
    )
    assert compact["replacement_history"][0]["content"][0]["text"] == note.replace(old, new)
    assert original == message and tool["output"] == note


def test_bom_and_windows_paths_in_compacted_references_move_to_posix():
    old = r"C:\Old User\paper"
    data = b"\xef\xbb\xbf" + json.dumps({"type": "session_meta", "payload": {"cwd": old}}).encode()
    retained = {"user_messages": [{"text": old + "\\src\\main.py\n" + r"preserve \test"}]}
    data += b"\n" + json.dumps({"type": "compacted", "payload": {"retained_context": retained}}).encode()
    meta, compact = [json.loads(line)["payload"] for line in migration._rewrite_jsonl_cwd(
        data, "/srv/paper",
    ).splitlines()]
    assert meta["cwd"] == "/srv/paper"
    assert compact["retained_context"]["user_messages"][0]["text"] == "/srv/paper/src/main.py\npreserve \\test"


@pytest.mark.parametrize("ssh", [False, True])
@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize("rewrite", [False, True])
def test_large_session_round_trip(tmp_path, isolated, monkeypatch, ssh, mode, rewrite):
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 2048)
    package = tmp_path / "session.asxsession"
    if ssh:
        result = migration.export_remote_sessions("fake", package, {KEY}, content_mode=mode)
    else:
        result = migration.export_sessions(package, {KEY}, content_mode=mode)
    assert result.skipped_keys == [] and result.session_count == 1
    assert result.omitted_output_count == int(mode == "compact")
    summary = migration.inspect_package(package)
    assert summary.file_count == 1 and summary.total_bytes == result.total_bytes > zipfile.ZIP64_LIMIT
    with zipfile.ZipFile(package) as archive:
        assert archive.getinfo(f"files/0/{RELATIVE}").extract_version >= 45

    if ssh:
        del isolated.files[REMOTE]
        target = "/new" if rewrite else None
        imported = migration.import_sessions_to_ssh("fake", package, target_project_path=target)
        data = isolated.files[REMOTE]
    else:
        home = tmp_path / "destination"
        target = str((tmp_path / "new").resolve()) if rewrite else None
        imported = migration.import_sessions(package, codex_home=home, target_project_path=target)
        data = (home / RELATIVE).read_bytes()
    assert imported.session_count == imported.file_count == 1
    assert imported.skipped_invalid == 0
    assert json.loads(data.splitlines()[0])["payload"]["cwd"] == (target or "/old")
    assert (b"x" * 800 in data) == (mode == "full")
    if mode == "full" and not rewrite:
        assert data == DATA


@pytest.mark.parametrize("provider,relative,main,declared", [
    ("codex", RELATIVE, False, RELATIVE),
    ("codex", RELATIVE, 1, RELATIVE),
    ("codex", RELATIVE, True, "sessions/another.jsonl"),
    ("codex", "sessions/file.bin", True, "sessions/file.bin"),
    ("codex", "sessions/../escape.jsonl", True, "sessions/../escape.jsonl"),
    ("claude", "projects/p/demo.jsonl", True, "projects/p/demo.jsonl"),
])
def test_large_file_exception_requires_valid_codex_main(tmp_path, isolated, provider, relative, main, declared):
    package = tmp_path / "invalid.asxsession"
    entry = {"archive_path": "files/0/item.jsonl", "relative_path": relative, "main": main, "size": 1}
    manifest = {
        "format": migration.PACKAGE_FORMAT, "version": migration.PACKAGE_VERSION,
        "sessions": [{"provider": provider, "relative_path": declared, "files": [entry]}],
    }
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr(entry["archive_path"], DATA)
    assert migration.inspect_package(package).file_count == 0
    assert migration.import_sessions(package, codex_home=tmp_path / "out").skipped_invalid == 1
    assert migration.import_sessions_to_ssh("fake", package).skipped_invalid == 1


@pytest.mark.parametrize("limit", ["MAX_PACKAGE_TOTAL_BYTES", "MAX_PACKAGE_FILE_BYTES"])
def test_lowered_hard_limits_apply_to_both_directions(tmp_path, monkeypatch, isolated, limit):
    package = tmp_path / "limit.asxsession"
    monkeypatch.setattr(migration, limit, len(DATA))
    assert migration.export_sessions(package, {KEY}).total_bytes == len(DATA)
    original = package.read_bytes()
    monkeypatch.setattr(migration, limit, len(DATA) - 1)
    assert migration.inspect_package(package).file_count == 0
    assert migration.import_sessions(package).skipped_invalid == 1
    assert migration.import_sessions_to_ssh("fake", package).skipped_invalid == 1
    assert migration.export_sessions(package, {KEY}).skipped_keys == [KEY]
    assert package.read_bytes() == original
    assert migration.export_remote_sessions("fake", package, {KEY}).skipped_keys == [KEY]
    assert package.read_bytes() == original


def test_shorter_project_path_does_not_replenish_package_input_budget(tmp_path, monkeypatch, isolated):
    package = tmp_path / "combined.asxsession"
    content = b'{"cwd":"/old' + b"a" * 600 + b'"}\n'
    manifest = {"format": migration.PACKAGE_FORMAT, "version": migration.PACKAGE_VERSION, "sessions": []}
    with zipfile.ZipFile(package, "w") as archive:
        for index in range(2):
            relative = f"sessions/{index}.jsonl"
            path = f"files/{index}/{relative}"
            entry = {"relative_path": relative, "archive_path": path, "main": True}
            manifest["sessions"].append({"provider": "codex", "relative_path": relative, "files": [entry]})
            archive.writestr(path, content)
        archive.writestr("manifest.json", json.dumps(manifest))
    monkeypatch.setattr(migration, "MAX_PACKAGE_TOTAL_BYTES", len(content) * 2 - 1)
    assert migration.inspect_package(package).file_count == 1
    for result in (
        migration.import_sessions(package, target_project_path=tmp_path / "new"),
        migration.import_sessions_to_ssh("fake", package, target_project_path="/new"),
    ):
        assert result.file_count == 1 and result.skipped_invalid == 1


def test_project_path_growth_obeys_output_limit_and_preserves_existing_file(tmp_path, monkeypatch, isolated):
    package = tmp_path / "growth.asxsession"
    migration.export_sessions(package, {KEY})
    monkeypatch.setattr(migration, "MAX_PACKAGE_FILE_BYTES", len(DATA))
    with pytest.raises(ValueError, match="项目重映射"):
        migration.import_sessions_to_ssh("fake", package, overwrite=True, target_project_path="/much-longer-path")
    assert isolated.files == {REMOTE: DATA}


@pytest.mark.parametrize("ssh", [False, True])
def test_overlong_line_leaves_existing_package_intact(tmp_path, monkeypatch, isolated, ssh):
    monkeypatch.setattr(migration, "MAX_REWRITE_JSONL_LINE_BYTES", 128)
    package = tmp_path / "existing.asxsession"
    package.write_bytes(b"keep previous package")
    with pytest.raises(migration.SessionLineTooLargeError, match="单行.*完整包"):
        if ssh:
            migration.export_remote_sessions("fake", package, {KEY}, content_mode="compact")
        else:
            migration.export_sessions(package, {KEY}, content_mode="compact")
    assert package.read_bytes() == b"keep previous package"
