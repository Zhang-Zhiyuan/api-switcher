"""Synthetic ZCode CLI + desktop stores. No installed client required."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import pytest

from core import session_zcode as zcode


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "智谱 #1"
    db = root / "cli/db/db.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE session(id PRIMARY KEY,title,directory,time_created,time_updated,parent_id,task_type,time_deleted);
            CREATE TABLE message(id PRIMARY KEY,session_id,data,time_created,sequence);
            CREATE TABLE part(id PRIMARY KEY,session_id,message_id,data,time_created,sequence);
            CREATE TABLE session_task_link(parent_session_id,child_session_id);
            CREATE TABLE session_purge(session_id);
            INSERT INTO session VALUES('root','原始','/work',1000,2000,NULL,'interactive',NULL);
            INSERT INTO message VALUES('m1','root','{"role":"user"}',1000,0);
            INSERT INTO part VALUES('p1','root','m1','{"type":"text","text":"问题"}',1000,0);
        """)
    return root


def _legacy(home, sid):
    path = home / f"v2/sessions/aabbcc123456/{sid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "meta": {"taskId": sid, "title": "旧版", "workspacePath": "/original"},
        "messages": [{"role": "user", "content": "旧记录"}, {"role": "assistant", "content": "旧回复"}],
    }), encoding="utf-8")
    return path


def test_desktop_and_cli_one_record_per_conversation(home):
    db = home / "cli/db/db.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            INSERT INTO session VALUES
                ('child','子代理','/work',1000,3000,'root','subagent_child',NULL),
                ('nested','嵌套','/work',1000,4000,NULL,'workflow_child',NULL),
                ('fork','另开','/work',1000,2000,'root','fork',NULL),
                ('deleted','已删','/work',1000,2000,NULL,'interactive',3000),
                ('hidden','已隐藏','/work',1000,2000,NULL,'interactive',NULL),
                ('purged','已清除','/work',1000,2000,NULL,'interactive',NULL);
            INSERT INTO session_task_link VALUES('child','nested');
            INSERT INTO session_purge VALUES('purged'),('obsolete');
            INSERT INTO message VALUES
                ('m2','root','{"role":"assistant"}',900,1),
                ('m3','child','{"role":"user","content":"子任务"}',1000,0),
                ('m4','nested','{"role":"assistant","content":"嵌套任务"}',1000,0),
                ('m5','fork','{"role":"user","content":"unrelated"}',1000,0),
                ('m6','deleted','{"role":"user","content":"deleted"}',1000,0),
                ('m7','hidden','{"role":"user","content":"hidden"}',1000,0),
                ('m8','purged','{"role":"user","content":"purged"}',1000,0);
            INSERT INTO part VALUES
                ('p2','root','m2','{"type":"text","text":"回答"}',1001,1),
                ('p3','root','m2','{"type":"text","text":"第一行"}',1002,0),
                ('p4','root','m2','{"type":"tool","text":"secret"}',1003,2),
                ('p5','root','m2','{"type":"text","ignored":true,"text":"secret"}',1003,3);
        """)
    for sid in ("root", "hidden", "deleted", "purged", "obsolete"):
        _legacy(home, sid)
    with closing(sqlite3.connect(home / "v2/tasks-index.sqlite")) as conn:
        conn.executescript("""
            CREATE TABLE tasks(task_id PRIMARY KEY,title,workspace_path,model,deleted);
            INSERT INTO tasks VALUES('root','新名称','/desktop','glm',0),('hidden','旧名称','/desktop','glm',1);
        """)
    original = db.read_bytes()
    records = {r.session_id: r for r in zcode.discover("zcode", home)}
    assert set(records) == {"root", "fork"}
    root = records["root"]
    assert (root.title, root.project_path, root.model) == ("新名称", "/desktop", "glm")
    assert root.message_count == 4 and root.updated_at.startswith("1970-01-01T00:00:04")
    data = zcode.export_data(root, home)
    assert b"unrelated" not in data and b"secret" not in data
    threads = json.loads(data)["threads"]
    assert [(t["id"], t["parent"]) for t in threads] == [("root", ""), ("child", "root"), ("nested", "child")]
    assert [m["text"] for m in threads[0]["messages"]] == ["问题", "第一行回答"]
    files = zcode.restore_files("zcode", home, "root", data, "/new")
    assert set(files) == {"zcode-root.md", "zcode-root.json"}
    assert json.loads(files["zcode-root.json"])["project_path"] == "/new"
    assert "嵌套任务" in files["zcode-root.md"].decode()
    assert db.read_bytes() == original


def test_wal_latest_committed_reply_and_stale_record(home):
    with closing(sqlite3.connect(home / "cli/db/db.sqlite")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        record, = zcode.discover("zcode", home)
        conn.executescript("""
            INSERT INTO message VALUES('m2','root','{"role":"assistant"}',2000,1);
            INSERT INTO part VALUES('p2','root','m2','{"type":"text","text":"刚收到"}',2000,0);
        """)
        assert (home / "cli/db/db.sqlite-wal").exists()
        data = zcode.export_data(record, home)
        assert json.loads(data)["threads"][0]["messages"][-1]["text"] == "刚收到"
        conn.executescript("UPDATE session SET time_deleted=3000;")
        with pytest.raises(ValueError):
            zcode.export_data(record, home)


def test_reply_committed_to_wal_while_packaging_keeps_previous_package(tmp_path, home, monkeypatch):
    from core import session_migration as sm

    output = tmp_path / "session.asxsession"
    output.write_bytes(b"previous")
    opts = dict(client_homes={"zcode": home}, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    original = sm._ExportBundle.writestr
    with closing(sqlite3.connect(home / "cli/db/db.sqlite")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        [record] = sm.list_sessions("zcode", **opts)

        def changing(bundle, name, *args, **kwargs):
            if name != "manifest.json":
                conn.executescript("""
                    INSERT INTO message VALUES('latest','root','{"role":"assistant"}',2000,1);
                    INSERT INTO part VALUES('tail','root','latest','{"type":"text","text":"latest"}',2000,0);
                """)
            return original(bundle, name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sm._ExportBundle, "writestr", changing)
            with pytest.raises(sm.SessionSourceChangedError):
                sm.export_sessions(output, [record.key], **opts)
        assert output.read_bytes() == b"previous"
        assert sm.export_sessions(output, [record.key], **opts).session_count == 1


def test_runtime_instructions_and_copied_parent_history_are_not_user_messages(home):
    with closing(sqlite3.connect(home / "cli/db/db.sqlite")) as conn:
        conn.executescript("""
            INSERT INTO message VALUES
                ('m2','root','{"role":"user","source":"subagent_message","content":"private"}',2000,1),
                ('m3','root','{"role":"user","semantics":{"kind":"compact_summary"},"content":"private"}',2000,2),
                ('m4','root','{"role":"assistant","semantics":{"uiVisibility":"hidden"},"content":"private"}',2000,3),
                ('m5','root','{"role":"user","content":"private"}',2000,4),
                ('m6','root','{"role":"assistant","semantics":{"kind":"assistant_response",
                  "uiVisibility":"visible","transcriptVisibility":"visible","providerVisibility":"visible"}}',2000,5);
            INSERT INTO part VALUES
                ('p2','root','m5','{"type":"text","metadata":{"visibility":"model-only"},"text":"private"}',2000,0),
                ('p3','root','m6','{"type":"text","text":"正常回答"}',2000,0);
        """)
    record, = zcode.discover("zcode", home)
    data = zcode.export_data(record, home)
    assert b"private" not in data
    assert [m["text"] for m in json.loads(data)["threads"][0]["messages"]] == ["问题", "正常回答"]


def test_package_round_trip_and_streamed_blocks(tmp_path, home, monkeypatch):
    from core import session_clients, session_migration as migration

    with closing(sqlite3.connect(home / "cli/db/db.sqlite")) as conn:
        conn.executescript("""
            INSERT INTO message VALUES('m2','root','{"role":"assistant"}',2000,1);
            INSERT INTO part VALUES
                ('p2','root','m2','{"type":"text","text":"结束","blockIndex":1}',2000,0),
                ('p3','root','m2','{"type":"text","text":"开始","blockIndex":0}',2001,1);
        """)
    archive = tmp_path / "archive"
    monkeypatch.setattr(session_clients, "archive_root", lambda: archive)
    homes = {k: tmp_path / k for k in session_clients.LOCAL}
    homes["zcode"] = home
    core_homes = dict(claude_home=tmp_path / "claude", codex_home=tmp_path / "codex", client_homes=homes)
    record, = migration.list_sessions("zcode", **core_homes)
    path = migration.export_sessions(tmp_path / "z.asxsession", [record.key], **core_homes).path
    assert migration.inspect_package(path, client_homes=homes).providers == {"zcode": 1}
    result = migration.import_sessions(path, **core_homes)
    assert result.archive_count == 1
    assert "开始结束" in (archive / "zcode/zcode-root.md").read_text(encoding="utf-8")
    assert not (home / "zcode-root.md").exists()
    assert migration.import_sessions(path, **core_homes).skipped_existing > 0


def test_legacy_json_and_invalid_files(tmp_path):
    root = tmp_path / ".zcode"
    assert zcode.discover("zcode", root) == []
    legacy = _legacy(root, "task-1")
    legacy.with_name("other.json").write_bytes(legacy.read_bytes())
    legacy.with_name("malformed.json").write_bytes(b"{")
    _legacy(root, "deleted").with_suffix(".deleted.json").write_bytes(b"{}")
    record, = zcode.discover("zcode", root)
    assert record.session_id == "task-1" and record.project_path == "/original"
    data = zcode.export_data(record, root)
    assert "旧回复" in zcode.restore_files("zcode", root, "task-1", data)["zcode-task-1.md"].decode()
    legacy.with_suffix(".deleted.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        zcode.export_data(record, root)


def test_explicit_cli_database_and_visible_semantics(home, tmp_path):
    file = tmp_path / "custom.sqlite3"
    file.write_bytes((home / "cli/db/db.sqlite").read_bytes())
    with closing(sqlite3.connect(file)) as conn:
        conn.executescript("""
            INSERT INTO message VALUES
                ('m2','root','{"role":"user","source":"selection_side_chat","semantics":{"origin":"real_user"}}',2000,1),
                ('m3','root','{"role":"user","semantics":{"providerVisibility":"visible"}}',2001,2),
                ('m4','root','{"role":"assistant","source":"task_status","semantics":{"kind":"assistant_response",
                  "uiVisibility":"visible","transcriptVisibility":"visible","providerVisibility":"visible"}}',2002,3);
            INSERT INTO part VALUES
                ('p2','root','m2','{"type":"text","text":"代码"}',2000,0),
                ('p3','root','m3','{"type":"text","text":"hidden"}',2001,0),
                ('p4','root','m4','{"type":"text","text":"return res","blockIndex":0}',2002,0),
                ('p5','root','m4','{"type":"text","text":"ult\\n","blockIndex":1}',2002,1);
        """)
    record, = zcode.discover("zcode", file)
    assert record.source_path == file
    thread, = json.loads(zcode.export_data(record, file))["threads"]
    assert [m["text"] for m in thread["messages"]] == ["问题", "代码", "return result\n"]
    with pytest.raises(ValueError):
        zcode.export_data(record, home)


def test_legacy_checkpoint_tail_without_thoughts_or_tool_output(home):
    path = _legacy(home, "snapshot")
    doc = json.loads(path.read_bytes())
    doc["messages"][-1].update(content="回答", timestamp=2000, parts=[
        {"type": "content", "content": "回答"},
        {"type": "thought", "content": "private"},
        {"type": "tool-call", "content": "private"},
        {"type": "content", "content": "的最后一段"},
    ])
    path.write_text(json.dumps(doc), encoding="utf-8")
    record = next(r for r in zcode.discover("zcode", home) if r.session_id == "snapshot")
    reply = json.loads(zcode.export_data(record, home))["threads"][0]["messages"][-1]
    assert reply["text"] == "回答的最后一段"
    assert reply["time"].startswith("1970-01-01T00:00:02")


def test_previous_schema(tmp_path):
    db = tmp_path / "cli/db/db.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE session(id PRIMARY KEY,title,directory,time_created,time_updated,parent_id);
            CREATE TABLE message(id PRIMARY KEY,session_id,data,time_created);
            INSERT INTO session VALUES('root','主题','/work',1000,2000,NULL),('sub','子任务','/work',1000,2000,'root');
            INSERT INTO message VALUES('m1','root','{"role":"user","content":"hello"}',1000),
                                      ('m2','sub','{"role":"assistant","content":"world"}',2000);
        """)
    root, = zcode.discover("zcode", tmp_path)
    threads = json.loads(zcode.export_data(root, tmp_path))["threads"]
    assert [t["messages"][0]["text"] for t in threads] == ["hello", "world"]


def test_invalid_or_oversized_archives(home, monkeypatch):
    record, = zcode.discover("zcode", home)
    data = zcode.export_data(record, home)
    for sid in ("../root", "root/other", "other", "root.cmd", ""):
        with pytest.raises(ValueError):
            zcode.restore_files("zcode", home, sid, data)
    with pytest.raises(ValueError):
        zcode.export_data(replace(record, source_path=home / "other.sqlite"), home)
    for bad in ({"id": "../bad"}, {"parent": "orphan"}, {"messages": []}, {"messages": [{"role": "system"}]}):
        doc = json.loads(data)
        doc["threads"][0].update(bad)
        with pytest.raises(ValueError):
            zcode.restore_files("zcode", home, "root", json.dumps(doc).encode())
    doc = json.loads(data)
    doc["threads"][0]["messages"][0]["text"] = "上下文\n![link](file:///tmp/test)"
    files = zcode.restore_files("zcode", home, "root", json.dumps(doc).encode())
    assert b"\n    ![link]" in files["zcode-root.md"]
    monkeypatch.setattr(zcode, "_MAX_BYTES", 20)
    with pytest.raises(ValueError):
        zcode.export_data(record, home)
    with pytest.raises(ValueError):
        zcode.restore_files("zcode", home, "root", data)
