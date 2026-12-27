"""Synthetic OpenCode tables only. No provider, account or CLI is required."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import sqlite3

import pytest

from core import session_opencode as oc
from core.session_migration import SessionSourceChangedError


def _seed(conn, version, *, group=False):
    table = "session_v2" if version == "v2" else "session"
    conn.execute(f"""CREATE TABLE {table} (
        id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT DEFAULT '/src', title TEXT DEFAULT 'Test',
        project_id TEXT DEFAULT 'global', time_created INTEGER DEFAULT 1234, time_updated INTEGER DEFAULT 1235,
        permission TEXT DEFAULT 'local-only', share_url TEXT DEFAULT 'private-url'
    )""")
    conn.execute(f"INSERT INTO {table} (id) VALUES ('ses_main')")
    if group:
        conn.execute(f"""INSERT INTO {table} (id,parent_id) VALUES
            ('ses_agent','ses_main'),('ses_sub','ses_agent'),('ses_else',NULL)""")
    if version == "v1":
        conn.executescript("""
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, data TEXT);
        """)
        user = {"role": "user", "time": {"created": 1234}, "agent": "build",
                "model": {"modelID": "test", "providerID": "openai"}}
        conn.execute("INSERT INTO message VALUES ('msg_user','ses_main',1234,?)", (json.dumps(user),))
        conn.execute("""INSERT INTO part VALUES ('prt_user','ses_main','msg_user','{"type":"text","text":"first"}')""")
    else:
        conn.executescript("""
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, type TEXT, data TEXT);
            CREATE TABLE session_part (session_id TEXT, message_id TEXT, ordinal INTEGER, type TEXT, data TEXT);
            INSERT INTO session_message VALUES ('msg_user','ses_main',1,'user','{"text":"hello","time":{"created":1234}}');
            INSERT INTO session_part VALUES ('ses_main','msg_reply',2,'text','{"text":"second"}'),
                ('ses_main','msg_reply',1,'text','{"text":"first"}');
        """)
        assistant = {"time": {"created": 1234, "completed": 1235}, "agent": "build",
                     "model": {"id": "test", "providerID": "openai", "variant": "default"},
                     "content": [{"type": "text", "text": "last"}]}
        conn.execute("INSERT INTO session_message VALUES ('msg_reply','ses_main',2,'assistant',?)",
                     (json.dumps(assistant),))
        if group:
            conn.execute("""INSERT INTO session_message VALUES
                ('msg_other','ses_else',1,'user','{"text":"unrelated","time":{"created":1234}}'),
                ('msg_sub','ses_sub',1,'user','{"text":"subtask","time":{"created":1234}}')""")
    conn.commit()


def _restore(tmp_path, version):
    with closing(sqlite3.connect(tmp_path / "opencode.db")) as conn:
        _seed(conn, version)
    record, = oc.discover("opencode", tmp_path)
    payload = oc.export_data(record, tmp_path)
    files = oc.restore_files("opencode", tmp_path, record.session_id, payload, "/dest")
    assert list(files) == [f"{version}/ses_main/0001-ses_main.json"]
    return json.loads(next(iter(files.values())))


def test_v1_exports_import_shape_and_joins_parts(tmp_path):
    result = _restore(tmp_path, "v1")
    assert result["info"]["directory"] == "/dest"
    item, = result["messages"]
    assert item["info"]["sessionID"] == "ses_main"
    assert item["parts"] == [{"id": "prt_user", "messageID": "msg_user", "sessionID": "ses_main",
                              "type": "text", "text": "first"}]


def test_v2_keeps_wal_updates_and_orders_child_files(tmp_path):
    db = tmp_path / "自定义 #1.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        _seed(conn, "v1")
        _seed(conn, "v2", group=True)
        conn.executescript("CREATE TABLE account (secret TEXT); INSERT INTO account VALUES ('private-key');")
        records = {r.session_id: r for r in oc.discover("opencode", db)}
        assert sorted(records) == ["ses_else", "ses_main"]
        root = records["ses_main"]
        assert root.message_count == 3 and root.key == "opencode:v2/ses_main.json"
        conn.execute("""INSERT INTO session_message VALUES
            ('msg_latest','ses_main',3,'user','{"text":"newest","time":{"created":1236}}')""")
        conn.commit()
        payload = oc.export_data(root, db)
        assert all(s not in payload for s in [b"private-key", b"private-url", b"local-only", b"unrelated"])
        files = oc.restore_files("opencode", tmp_path, "ses_main", payload, "/dest")
        assert list(files) == [f"v2/ses_main/000{i}-ses_{sid}.json"
                               for i, sid in enumerate(["main", "agent", "sub"], 1)]
        main, agent, sub = map(json.loads, files.values())
        assert agent["info"]["parentID"] == "ses_main" and sub["info"]["parentID"] == "ses_agent"
        assert sub["info"]["location"]["directory"] == "/dest"
        assert [m["id"] for m in main["messages"]] == ["msg_user", "msg_reply", "msg_latest"]
        assert [p["text"] for p in main["messages"][1]["content"]] == ["first", "second", "last"]
        assert conn.execute("SELECT directory FROM session_v2 WHERE id='ses_main'").fetchone()[0] == "/src"
        with pytest.raises(SessionSourceChangedError):
            oc.export_data(replace(root, relative_path="v1/ses_main.json"), db)


def test_commit_during_packaging_preserves_old_bundle_and_retry_restores_tail(tmp_path, monkeypatch):
    from core import session_clients, session_migration as sm

    home = tmp_path / "opencode"
    home.mkdir()
    inbox = tmp_path / "restored"
    monkeypatch.setattr(session_clients, "archive_root", lambda: inbox)
    opts = dict(client_homes={"opencode": home}, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    package = tmp_path / "export.asxsession"
    with closing(sqlite3.connect(home / "opencode.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        _seed(conn, "v2", group=True)
        root = next(r for r in sm.list_sessions("opencode", **opts) if r.session_id == "ses_main")
        sm.export_sessions(package, [root.key], **opts)
        previous = package.read_bytes()
        original = sm._ExportBundle.writestr

        def commit_before_publish(bundle, name, *args, **kwargs):
            if name == "manifest.json":
                conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?)", (
                    "msg_tail", "ses_main", 3, "user", json.dumps({"text": "最后一条", "time": {"created": 2000}}),
                ))
                conn.commit()
            return original(bundle, name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sm._ExportBundle, "writestr", commit_before_publish)
            with pytest.raises(SessionSourceChangedError):
                sm.export_sessions(package, [root.key], **opts)
        assert package.read_bytes() == previous
        sm.export_sessions(package, [root.key], **opts)
    assert sm.import_sessions(package, **opts).session_count == 1
    [main] = inbox.rglob("0001-ses_main.json")
    latest = json.loads(main.read_bytes())["messages"][-1]
    assert latest["id"] == "msg_tail" and latest["text"] == "最后一条"


@pytest.mark.parametrize("custom_db", [False, True])
def test_media_requires_owned_blob_and_valid_hash(tmp_path, monkeypatch, custom_db):
    digest = hashlib.sha256(b"abc").hexdigest()
    db = tmp_path / ("custom.db" if custom_db else "opencode.db")
    source = db if custom_db else tmp_path
    data = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("OPENCODE_DB", str(db if custom_db else tmp_path / "other.db"))
    with closing(sqlite3.connect(db)) as conn:
        _seed(conn, "v2")
        conn.executescript("""
            CREATE TABLE blob_v2 (id TEXT PRIMARY KEY, hash TEXT);
            CREATE TABLE blob_ref_v2 (session_id TEXT, message_id TEXT, blob_id TEXT);
            INSERT INTO blob_ref_v2 VALUES ('ses_other','msg_user','blob_1');
        """)
        conn.execute("INSERT INTO blob_v2 VALUES ('blob_1',?)", (digest,))
        media = {"mime": "image/png", "source": {"type": "inline"}}
        message = {"text": "hello", "time": {"created": 1234}, "files": [{**media, "uri": "media:" + digest}]}
        conn.execute("UPDATE session_message SET data=? WHERE id='msg_user'", (json.dumps(message),))
        conn.commit()
        # With OPENCODE_DB, the official 2.6.7 CLI still puts media in XDG data.
        path = (data / "opencode" if custom_db else tmp_path) / "blobs" / digest
        path.parent.mkdir(parents=True)
        path.write_bytes(b"abc")
        record, = oc.discover("opencode", source)
        with pytest.raises(ValueError, match="附件"):
            oc.export_data(record, source)
        conn.execute("UPDATE blob_ref_v2 SET session_id='ses_main'")
        conn.commit()
        payload = json.loads(oc.export_data(record, source))
        assert payload["sessions"][0]["messages"][0]["files"] == [{**media, "data": "YWJj"}]
        path.write_bytes(b"bad")
        with pytest.raises(ValueError, match="附件"):
            oc.export_data(record, source)
        if custom_db:
            path.write_bytes(b"abc")
            monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "other.db"))
        else:
            path.unlink()
        with pytest.raises(ValueError, match="附件"):
            oc.export_data(record, source)


def test_unfinished_and_orphan_parts_are_not_silently_lost(tmp_path):
    with closing(sqlite3.connect(tmp_path / "opencode.db")) as conn:
        _seed(conn, "v2")
        record, = oc.discover("opencode", tmp_path)
        conn.execute("""UPDATE session_message SET data='{"time":{"created":1234}}' WHERE type='assistant'""")
        conn.commit()
        with pytest.raises(ValueError, match="未完成"):
            oc.export_data(record, tmp_path)
        conn.execute("DELETE FROM session_message WHERE type='assistant'")
        conn.commit()
        with pytest.raises(ValueError, match="缺少"):
            oc.export_data(record, tmp_path)


@pytest.mark.parametrize("field,value", [
    ("id", "ses_../../outside"), ("id", "ses_mismatch"), ("parentID", "ses_other"), ("permission", ["all"]),
])
def test_forged_archive_rejected(tmp_path, field, value):
    result = _restore(tmp_path, "v1")
    result["info"][field] = value
    data = json.dumps({"version": "v1", "sessions": [result]}).encode()
    with pytest.raises(ValueError):
        oc.restore_files("opencode", tmp_path, "ses_main", data)


def test_unpacked_media_reference_is_not_a_portable_file(tmp_path):
    result = _restore(tmp_path, "v2")
    result["messages"][0]["files"] = [{"uri": "media:" + "0" * 64}]
    data = json.dumps({"version": "v2", "sessions": [result]}).encode()
    with pytest.raises(ValueError, match="附件"):
        oc.restore_files("opencode", tmp_path, "ses_main", data)


def test_empty_home_not_created_and_archive_limit(tmp_path, monkeypatch):
    assert oc.discover("opencode", tmp_path) == []
    assert not (tmp_path / "opencode.db").exists()
    result = _restore(tmp_path, "v2")
    data = json.dumps({"version": "v2", "sessions": [result]}).encode()
    monkeypatch.setattr(oc, "MAX_CLIENT_BYTES", len(data) - 1)
    with pytest.raises(ValueError):
        oc.restore_files("opencode", tmp_path, "ses_main", data)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_package_counts_one_root_and_restores_numbered_imports(tmp_path, monkeypatch, version):
    from core import session_clients, session_migration

    homes = {provider: tmp_path / provider for provider in session_clients.LOCAL}
    homes["opencode"].mkdir()
    with closing(sqlite3.connect(homes["opencode"] / "opencode.db")) as conn:
        _seed(conn, version, group=True)
    inbox = tmp_path / "inbox"
    monkeypatch.setattr(session_clients, "archive_root", lambda: inbox)
    package = tmp_path / "sample.asxsession"
    roots = session_migration.list_sessions("opencode", client_homes=homes)
    root = next(r for r in roots if r.session_id == "ses_main")
    args = {"client_homes": homes, "claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}
    session_migration.export_sessions(package, [root.key], **args)
    preview = session_migration.inspect_package(package, client_homes=homes)
    assert preview.providers == {"opencode": 1} and not inbox.exists()
    result = session_migration.import_sessions(package, **args)
    assert result.archive_count == 1 and result.session_count == 1
    assert sorted(file.name for file in inbox.rglob("*.json")) == [
        "0001-ses_main.json", "0002-ses_agent.json", "0003-ses_sub.json",
    ]
