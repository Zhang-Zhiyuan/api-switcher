"""Native CustomTkinter checks. No real client data or API credentials."""
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import customtkinter as ctk
import pytest

from core import session_clients, tool_provider
from core.session_migration import SessionRecord
from ui.dialogs.session_clients_dialog import SessionClientsDialog
from ui.dialogs import tool_provider_dialog
from ui.tabs import session_migration_tab as sessions
from ui.widgets.profile_card import ProfileCard


def settle(root):
    for _ in range(6):
        root.update()
        time.sleep(.02)


@pytest.fixture
def top(tk_root, monkeypatch):
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda *exc: errors.append(exc))
    win = ctk.CTkToplevel(tk_root)
    win.geometry("780x695+30+30")
    try:
        yield win
    finally:
        win.destroy()
        tk_root.update()
        assert not errors


@pytest.fixture
def migration_page(top, monkeypatch):
    monkeypatch.setattr(sessions.SessionMigrationTab, "_schedule_initial_refresh", lambda _: None)
    monkeypatch.setattr(sessions.SessionMigrationTab, "refresh", lambda _: None)
    monkeypatch.setattr(sessions, "is_active_tab", lambda _: True)
    monkeypatch.setattr(sessions.profile_manager, "list_ssh_profiles", lambda: [])
    page = sessions.SessionMigrationTab(top)
    page.pack(fill="both", expand=True)
    settle(top)
    return page


def _wait_for_cards(top, page):
    deadline = time.monotonic() + 4
    while page._record_render_after_id or page._trim_after_id or page._deferred_render_after_id:
        assert time.monotonic() < deadline
        settle(top)


def test_reused_session_card_restores_selection_and_latest_metadata(top, migration_page):
    page = migration_page
    first = SessionRecord("codex:a", "codex", "a", "Alpha", "", Path("a"), "a")
    other = replace(first, key="codex:b", session_id="b", title="Beta")
    page._records = [first, other]
    page._render_records()
    _wait_for_cards(top, page)
    check = page._record_checks[first.key]
    check.toggle()
    page._search_entry.insert(0, "Beta")
    page._apply_search()
    _wait_for_cards(top, page)
    assert list(page._record_checks) == [other.key]
    assert not check.master.winfo_manager()
    check.toggle()  # A late event from a hidden widget cannot deselect the row.
    assert page._selection_snapshot() == {first.key}
    page._reset_search()
    _wait_for_cards(top, page)
    assert page._record_checks[first.key] is check and check.get()
    updated = replace(first, title="Renamed", summary="new preview", size_bytes=8192)
    page._finish_refresh(page._refresh_generation, {"records": [updated], "error": None})
    _wait_for_cards(top, page)
    assert page._record_checks[first.key] is check and check.get()
    assert check.master._session_row[2].cget("text") == "Renamed"
    assert "new preview" in check.master._session_row[4].cget("text")
    assert page._record_index().summary(page._selected_keys)["selected_size"] == 8192
    page._search_entry.insert(0, "Alpha")
    page._apply_search()
    assert not page._matching_records()


def test_damaged_hidden_card_is_rebuilt_without_losing_later_rows(top, migration_page):
    page = migration_page
    page._records = [SessionRecord("codex:" + k, "codex", k, k, "", Path(k), k) for k in "abc"]
    page._render_records()
    _wait_for_cards(top, page)
    first = page._record_checks["codex:a"]
    first.toggle()
    page._search_entry.insert(0, "absent")
    page._apply_search()
    first.destroy()
    page._reset_search()
    _wait_for_cards(top, page)
    assert list(page._record_checks) == [r.key for r in page._records]
    assert page._record_checks["codex:a"].get() and not first.master.winfo_exists()
    page._record_checks["codex:a"].toggle()
    assert not page._selected_keys


def test_session_card_pool_trims_and_survives_interrupted_render(top, migration_page):
    page = migration_page
    page.RETAINED_CARDS = 2
    page._records = [SessionRecord("codex:" + k, "codex", k, k, "", Path(k), k) for k in "abc"]
    page._render_records()
    page._suspend_background_work()
    page._resume_background_work()
    _wait_for_cards(top, page)
    assert len(page._record_checks) == 3
    previous = dict(page._record_checks)
    page._render_records()
    _wait_for_cards(top, page)
    assert page._record_checks == previous
    old = page._record_checks["codex:c"]
    page._search_entry.insert(0, "absent")
    page._apply_search()
    _wait_for_cards(top, page)
    assert not page._record_checks and len(page._parked_cards) == 2
    assert not old.winfo_exists()
    page._reset_search()
    _wait_for_cards(top, page)
    assert list(page._record_checks) == [r.key for r in page._records]
    assert not page._parked_cards


def test_long_session_title_and_details_fit_after_narrowing(top, migration_page):
    page = migration_page
    record = SessionRecord("codex:a", "codex", "a", "检查长标题与窗口缩放" * 8, "preview " * 24,
                           Path("a"), "folder/" * 24)
    page._records = [record]
    page._render_records()
    _wait_for_cards(top, page)
    row = page._record_checks[record.key].master._session_row
    for width in (610, 960):
        top.geometry(f"{width}x695+30+30")
        settle(top)
        for label in (row[2], row[4]):
            assert 1 < label.winfo_reqwidth() <= label.winfo_width() + 2
        page._schedule_responsive_layout(SimpleNamespace(width=page.winfo_width()))
        assert page._responsive_layout_after_id is None


def test_local_only_tool_scope_and_ssh_reset(top, monkeypatch, tmp_path, migration_page):
    page = migration_page
    assert len(page._filter_combo.cget("values")) == 1 + len(session_clients.CLIENTS)
    page._tools_button.invoke()
    settle(top)
    dialog = next(item for item in top.winfo_children() if isinstance(item, SessionClientsDialog))
    dialog._buttons["zcode"].invoke()
    monkeypatch.setattr("ui.dialogs.session_clients_dialog.filedialog.askdirectory", lambda **kw: str(tmp_path))
    dialog._browse.invoke()
    dialog._apply()
    settle(top)
    assert page._provider_filter == "zcode" and page._client_homes == {"zcode": tmp_path}
    assert not page._codex_auxiliary_checkbox.winfo_ismapped()
    assert not page._options_row.winfo_manager()
    assert "归档" in page._client_mode.cget("text") and "指定目录" in page._client_mode.cget("text")
    record = SessionRecord("zcode:test", "zcode", "one", "示例", "", Path("sample"), "test")
    page._records = [record]
    assert page._record_index().matches(("zcode",)) == {record.key}
    assert sessions._session_badge(record) == "ZCode"
    page._render_records()
    page._select_visible_button.invoke()
    assert page._export_button.cget("state") == "normal"
    assert page._transfer_button.cget("state") == "disabled"
    page._location_options["demo"] = "demo"
    page._source_location_combo.set("demo")
    page._on_source_location_change("demo")
    settle(top)
    assert page._provider_filter == "all" and not page._selected_keys
    assert set(page._filter_combo.cget("values")) == {"全部", "Claude Code", "Codex CLI"}
    assert page._codex_auxiliary_checkbox.winfo_ismapped() and page._options_row.winfo_ismapped()
    page._source_location_combo.set("本机")
    page._on_source_location_change("本机")
    settle(top)
    assert "ZCode" in page._filter_combo.cget("values")


def test_tool_folder_edits_apply_together_or_cancel(top, monkeypatch, tmp_path, migration_page):
    page = migration_page
    database = tmp_path / "opencode.db"
    monkeypatch.setattr("ui.dialogs.session_clients_dialog.filedialog.askdirectory", lambda **kw: str(tmp_path))
    monkeypatch.setattr("ui.dialogs.session_clients_dialog.filedialog.askopenfilename", lambda **kw: str(database))

    def open_tools():
        page._tools_button.invoke()
        settle(top)
        return next(item for item in top.winfo_children() if isinstance(item, SessionClientsDialog))

    dialog = open_tools()
    dialog._buttons["zcode"].invoke()
    dialog._browse.invoke()
    dialog._buttons["opencode"].invoke()
    dialog._database.invoke()
    assert not page._client_homes
    dialog._apply()
    settle(top)
    expected = {"zcode": tmp_path, "opencode": database}
    assert page._client_homes == expected and page._provider_filter == "opencode"

    dialog = open_tools()
    dialog._buttons["zcode"].invoke()
    dialog._reset.invoke()
    dialog.destroy()
    settle(top)
    assert page._client_homes == expected and page._provider_filter == "opencode"

    dialog = open_tools()
    dialog._buttons["zcode"].invoke()
    dialog._reset.invoke()
    dialog._buttons["codex"].invoke()
    dialog._apply()
    settle(top)
    assert page._client_homes == {"opencode": database} and page._provider_filter == "codex"


def test_tool_api_switch_resets_default_and_stale_button(top, monkeypatch, tmp_path):
    calls = []
    source = tool_provider.ApiSource("claude", "demo", "model-id", "https://example.org", "anthropic-messages", ())
    monkeypatch.setattr(tool_provider, "describe", lambda *_: source)
    monkeypatch.setattr(tool_provider, "destination", lambda name: tmp_path / name)
    monkeypatch.setattr(tool_provider, "install", lambda *args, **kw: calls.append((args, kw)))
    monkeypatch.setattr(tool_provider_dialog, "show_toast", lambda *_args, **_kw: None)
    card = ProfileCard(top, "demo", [], on_tool=lambda name: tool_provider_dialog.share_api(top, "claude", name))
    card.pack(fill="x")
    command = card._action_buttons["tool"].cget("command")
    command()
    settle(top)
    dialog = next(item for item in top.winfo_children() if isinstance(item, tool_provider_dialog.ToolProviderDialog))
    assert not calls and dialog._client.get() == "ZCode" and not dialog._default.get()
    dialog._default.set(True)
    dialog._client.set("OpenCode")
    dialog._select("OpenCode")
    assert not dialog._default.get()
    dialog._save.invoke()
    assert calls == [((source, "OpenCode", tmp_path / "OpenCode"), {"make_default": False, "model": "model-id"})]
    card.update_content("login", [], on_export=lambda _: pytest.fail("not an API"))
    command()
    assert "tool" not in card._action_buttons
    assert not any(isinstance(item, tool_provider_dialog.ToolProviderDialog) for item in top.winfo_children())


def test_archive_dialog_filters_and_copies_the_selected_version(top, tmp_path, monkeypatch):
    from ui.dialogs import session_archives_dialog as view

    monkeypatch.setattr(session_clients, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(view, "show_toast", lambda *_a, **_kw: None)
    first = tmp_path / "zcode/zcode-subject.md"
    latest = tmp_path / "zcode/versions/0123456789abcdef/zcode-subject.md"
    for path, text in ((first, "记录开头"), (latest, "最后补充")):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("## 主对话\n\n    " + text, encoding="utf-8")
    win = view.SessionArchivesDialog(top)
    copied = []
    monkeypatch.setattr(win, "clipboard_clear", lambda: None)
    monkeypatch.setattr(win, "clipboard_append", copied.append)
    for _ in range(30):
        settle(top)
        if not win._busy:
            break
    assert len(win._groups) == 1 and len(win._versions) == 2
    for label, row in win._versions.items():
        win._version.set(label)
        win._show_version(label)
        win._copy.invoke()
        assert copied[-1] == str(row.path)
    win._preview.invoke()
    settle(top)
    preview = next(item for item in win.winfo_children() if isinstance(item, view.RestoreGrabDialog))
    box = next(item for item in preview.winfo_children() if isinstance(item, ctk.CTkTextbox))
    expected = box.get("1.0", "end")
    box.insert("end", "cannot edit")
    assert "主对话" in expected and box.get("1.0", "end") == expected
    preview.destroy()
    win._search.insert(0, "missing")
    win._filter()
    assert not win._groups and win._copy.cget("state") == "disabled"
    win._search.delete(0, "end")
    win._search.insert(0, "最后补充")
    win._filter()
    assert len(win._groups) == 1
    win._scan()
    win.destroy()
    settle(top)


def test_archive_old_title_selects_newest_matching_version(top, tmp_path, monkeypatch):
    from core import session_archives
    from ui.dialogs import session_archives_dialog as view

    records = []
    for index, title in enumerate(("新标题", "旧标题二", "旧标题一")):
        path = tmp_path / f"version-{index}.md"
        path.write_text(title, encoding="utf-8")
        records.append(session_archives.Archive(
            "zcode", "topic", title, path, 1700000000000000000 - index * 10**9, str(index),
        ))
    monkeypatch.setattr(session_clients, "archive_root", lambda: tmp_path)
    monkeypatch.setattr(session_archives, "list_archives", lambda: records)
    monkeypatch.setattr(view, "show_toast", lambda *_a, **_kw: None)
    win = view.SessionArchivesDialog(top)
    copied = []
    monkeypatch.setattr(win, "clipboard_clear", lambda: None)
    monkeypatch.setattr(win, "clipboard_append", copied.append)
    for _ in range(20):
        settle(top)
        if not win._busy:
            break
    for query, index in (("zcode 旧标题", 1), ("旧标题一", 2), ("", 0)):
        win._search.delete(0, "end")
        # The paste binding can run before Tk inserts the clipboard text.
        win._queue_filter()
        win._search.insert(0, query)
        win._copy.invoke()
        assert win._filter_timer is None
        assert copied[-1] == str(records[index].path)
        settle(top)
        assert win._list.set("0", "title") == records[index].title
        assert list(win._versions.values()) == records
        assert next(iter(win._versions)).startswith("最近保存")
        assert win._version.get() == list(win._versions)[index]
        win._copy.invoke()
        assert copied[-1] == str(records[index].path)
    count = len(copied)
    win._search.insert(0, "没有这样的标题")
    win._queue_filter()
    win._copy.invoke()
    assert len(copied) == count and win._selected_path() is None
    assert win._copy.cget("state") == "disabled"
    win.destroy()


def test_archive_render_queue_cannot_repopulate_filtered_rows(top, tmp_path, monkeypatch):
    from ui.dialogs import session_archives_dialog as view
    from core import session_archives

    records = [
        session_archives.Archive("cursor", str(i), f"测试 {i}", tmp_path / "test.md", 1234567890000000000, "")
        for i in range(500)
    ]
    monkeypatch.setattr(session_archives, "list_archives", lambda: records)
    win = view.SessionArchivesDialog(top)
    for _ in range(20):
        settle(top)
        if not win._busy:
            break
    win._filter()
    assert len(win._list.get_children()) == 100
    win._search.insert(0, "499")
    win._queue_filter()
    for _ in range(3):
        settle(top)
    assert len(win._list.get_children()) == 1 and win._groups[0][0].session_id == "499"
    win._search.delete(0, "end")
    win._filter()
    win.destroy()
    settle(top)
