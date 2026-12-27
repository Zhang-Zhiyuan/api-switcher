"""Native selection and action checks with local synthetic data only."""

from types import SimpleNamespace

import customtkinter as ctk
import pytest

from core.session_migration import SessionRecord
from test_proxy_picker_paging_ui import drain, nodes
from ui.tabs import session_migration_tab as sessions
from ui.widgets import proxy_node_picker as picker_ui


@pytest.fixture
def window(tk_root, monkeypatch):
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda *args: errors.append(args))
    top = ctk.CTkToplevel(tk_root)
    top.geometry("780x640+20+20")
    try:
        yield top
    finally:
        top.destroy()
        tk_root.update()
        assert not errors


def test_scope_button_follows_hidden_checks_filter_and_pending_reset(window, monkeypatch):
    monkeypatch.setattr(picker_ui, "is_active_tab", lambda _: True)
    monkeypatch.setattr(picker_ui, "scroll_idle_remaining_ms", lambda *a, **kw: 0)
    calls = []
    picker = picker_ui.ProxyNodePicker(window, on_test_scope=lambda: calls.append(picker.batch_items()))
    picker.pack(fill="both", expand=True)
    data = nodes(6)
    picker.set_nodes(data)
    view = SimpleNamespace(picker=picker, root=window)
    drain(view)
    test = picker._scope_test_button
    select, clear = picker._batch_buttons
    assert not test.winfo_manager()
    picker._set_group_checked([picker._node_key(data[0]), picker._node_key(data[2])], True)
    picker._search_entry.insert(0, "-0002-")
    picker._render_nodes()
    drain(view)
    assert "筛选外 1" in picker._scope_label.cget("text")
    assert test.cget("text") == "快测勾选" and test.winfo_viewable()
    test.invoke()
    assert calls == [[data[0], data[2]]]
    select.invoke()
    assert picker.checked_items() == [data[0]]
    clear.invoke()
    assert not picker.checked_items() and test.cget("text") == "快测筛选"
    test.invoke()
    assert calls[-1] == [data[2]]
    picker.set_enabled(False)
    test.invoke()
    assert len(calls) == 2
    picker.set_enabled(True)
    picker._search_entry.delete(0, "end")
    picker._request_render_nodes(200)
    test.invoke()
    drain(view)
    assert len(calls) == 2 and not test.winfo_manager()
    picker._search_entry.insert(0, "no-matches")
    picker._render_nodes()
    assert test.cget("state") == select.cget("state") == "disabled"
    test.invoke()
    assert len(calls) == 2


@pytest.mark.parametrize("local", [True, False])
def test_picker_only_replaces_folded_manual_input_on_explicit_action(window, monkeypatch, local):
    from core import remote_proxy
    from ui.tabs import local_proxy_tab, ssh_tab

    module = local_proxy_tab if local else ssh_tab
    cls = module.LocalProxyTab if local else module.SSHTab
    prefix = "" if local else "proxy_"
    writes = []
    monkeypatch.setattr(module, "is_active_tab", lambda _: True)
    monkeypatch.setattr(module, "recent_user_scroll", lambda *a, **kw: False)
    monkeypatch.setattr(picker_ui, "is_active_tab", lambda _: True)
    monkeypatch.setattr(cls, "refresh", lambda _: None)
    monkeypatch.setattr(cls, f"_refresh_{prefix}subscription_action_hint", lambda _: None)
    monkeypatch.setattr(cls, f"_current_{prefix}subscription_profile_id", lambda _: "demo")
    monkeypatch.setattr(module, "show_toast", lambda *a, **kw: None)
    monkeypatch.setattr(module, "remote_proxy", remote_proxy)
    monkeypatch.setattr(remote_proxy, "set_proxy_subscription_selected_node",
                        lambda node, **kw: writes.append((node["name"], kw["profile_id"])))
    if not local:
        monkeypatch.setattr(cls, "_build_remote_auto_section", lambda _: None)
        monkeypatch.setattr(cls, "_load_saved_proxy_subscription_ui", lambda _: None)
    tab = cls(window)
    tab.pack(fill="both", expand=True)
    if not local:
        tab._build_deployment_sections()
    getattr(tab, f"_build_{prefix}subscription_picker")()
    items = [remote_proxy.ProxySubscriptionNode(i, {
        "name": name, "type": "http", "server": "demo.invalid", "port": 3400 + i,
    }) for i, name in enumerate(("日本 01", "日本 02"))]
    getattr(tab, f"_set_{prefix}subscription_nodes")(items)
    picker = getattr(tab, f"_{prefix}subscription_picker")
    prepare = getattr(tab, f"_{prefix}use_node_button")
    summary = getattr(tab, f"_{prefix}selected_label")
    toggle = getattr(tab, f"_{prefix}node_editor_toggle")
    get_input = getattr(tab, f"_{prefix}node_input")
    old_label = prepare.cget("text")
    picker._select(picker._node_key(items[0]))
    toggle.invoke()
    editor = getattr(tab, f"_{prefix}node_text")
    window.update()
    assert "日本 01" in editor.get("1.0", "end") and writes == [("日本 01", "demo")]
    editor.delete("1.0", "end")
    editor.insert("1.0", "manual draft")
    toggle.invoke()
    # Select before even the first queued <<Modified>> event is handled.
    picker._select(picker._node_key(items[1]))
    window.update()
    assert get_input() == "manual draft" and writes == [("日本 01", "demo")]
    assert "手工配置优先" in summary.cget("text") and prepare.cget("text") == "替换手工配置"
    prepare.invoke()
    window.update()
    assert "日本 02" in get_input() and writes == [("日本 01", "demo"), ("日本 02", "demo")]
    assert prepare.cget("text") == old_label and "日本 02" in summary.cget("text")
    editor.insert("end", "more")
    window.update()
    assert prepare.cget("text") == "替换手工配置"
    editor.delete("1.0", "end")
    window.update()
    assert prepare.cget("text") == old_label and "日本 02" in summary.cget("text")
    assert "日本 02" in get_input() and len(writes) == 2
    getattr(tab, f"_enter_new_{prefix}subscription_profile")(announce=False)
    window.update()
    assert "未选择" in summary.cget("text") and not get_input()


def test_session_actions_only_allow_valid_targets_and_remember_selection(window, tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "is_active_tab", lambda _: True)
    monkeypatch.setattr(sessions.SessionMigrationTab, "_schedule_initial_refresh", lambda _: None)
    monkeypatch.setattr(sessions.SessionMigrationTab, "_refresh_location_options", lambda _: None)
    tab = sessions.SessionMigrationTab(window)
    tab.pack(fill="both", expand=True)
    tab._records = [
        SessionRecord(f"codex:{i}", "codex", str(i), f"项目 {i % 2}", "", tmp_path, "dummy")
        for i in range(8)
    ]
    tab._render_records()
    window.update()
    assert tab._export_button.cget("state") == tab._transfer_button.cget("state") == "disabled"
    assert all(b.cget("state") == "normal" for b in tab._header_action_buttons)
    tab._search_entry.insert(0, "项目 1")
    tab._select_visible_button.invoke()
    assert len(tab._selected_keys) == 4 and tab._export_button.cget("state") == "normal"
    assert tab._transfer_button.cget("state") == "disabled"
    tab._location_options["SSH: demo"] = "demo"
    tab._target_location_combo.set("SSH: demo")
    tab._target_location_combo.cget("command")("SSH: demo")
    assert tab._transfer_button.cget("state") == "normal"
    tab._set_session_operation_busy(True)
    assert tab._export_button.cget("state") == tab._transfer_button.cget("state") == "disabled"
    tab._set_session_operation_busy(False)
    assert tab._export_button.cget("state") == tab._transfer_button.cget("state") == "normal"
    tab._review_button.invoke()
    assert tab._select_visible_button.cget("state") == "disabled"
    tab._clear_selection_button.invoke()
    assert not tab._selected_keys and tab._search_entry.get() == "项目 1"
    assert tab._review_button.cget("state") == tab._transfer_button.cget("state") == "disabled"
    tab._search_entry.insert("end", " 不存在")
    tab._apply_search()
    assert tab._select_visible_button.cget("state") == "disabled"
    tab._clear_search_button.invoke()
    assert tab._select_visible_button.cget("state") == "normal"
    assert "256 KB" not in tab._option_note.cget("text")
    tab._compact_export_checkbox.toggle()
    tab._extend_codex_checkbox.toggle()
    assert "256 KB" in tab._option_note.cget("text") and "停止" in tab._option_note.cget("text")
