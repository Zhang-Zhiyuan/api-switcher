"""Native progressive-disclosure checks using synthetic drafts and no I/O."""
import os
from pathlib import Path
import socket
import time

import customtkinter as ctk
import pytest

from ui.tabs import local_proxy_tab, ssh_tab


def settle(root):
    until = time.monotonic() + 0.2
    while time.monotonic() < until:
        root.update()
        time.sleep(0.01)


@pytest.mark.parametrize("kind", ["win", "ssh"])
@pytest.mark.parametrize("scale", [1, 2.5])
def test_advanced_controls_stay_folded_and_preserve_draft_across_layout(tk_root, monkeypatch, kind, scale):
    def forbidden(*_args, **_kwargs):
        pytest.fail("disclosure checks must never open a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    module = local_proxy_tab if kind == "win" else ssh_tab
    cls = module.LocalProxyTab if kind == "win" else module.SSHTab
    monkeypatch.setattr(module, "is_active_tab", lambda _tab: True)
    monkeypatch.setattr(module, "recent_user_scroll", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(cls, "refresh", lambda _self: None)
    deferred = ("_build_subscription_picker",) if kind == "win" else (
        "_build_proxy_subscription_picker", "_build_remote_auto_section", "_load_saved_proxy_subscription_ui",
    )
    for name in deferred:
        monkeypatch.setattr(cls, name, lambda _self: None)
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda *error: errors.append(error))
    window = ctk.CTkToplevel(tk_root)
    window.title("合成代理页面检查")
    window.geometry("1040x760")
    tab = cls(window)
    tab.pack(fill="both", expand=True)
    if kind == "win":
        assert tab._node_text is None
        tab._node_editor_toggle.invoke()
        assert tab._node_text is not None
        tab._node_editor_toggle.invoke()
        editor = tab._node_text
        editor_toggle, maintenance_toggle = tab._node_editor_toggle, tab._maintenance_toggle
        maintenance = tab._maintenance_tools
        import_button = tab._load_file_button
        actions = (tab._start_button, tab._inspect_button, tab._codex_diagnostic_button, tab._stop_button)
    else:
        tab._build_deployment_sections()
        editor = tab._proxy_node_text
        editor_toggle, maintenance_toggle = tab._proxy_node_editor_toggle, tab._proxy_maintenance_toggle
        maintenance = tab._proxy_maintenance_tools
        import_button = tab._proxy_load_file_button
        actions = (tab._proxy_deploy_button, tab._proxy_inspect_button, tab._codex_diagnostic_button,
                   tab._proxy_remote_cleanup_button)
    try:
        settle(tk_root)
        assert tab._codex_diagnostic_button.cget("text") == "诊断 Codex"
        set_busy = tab._set_busy if kind == "win" else tab._set_proxy_busy
        set_busy(True)
        assert tab._codex_diagnostic_button.cget("state") == "disabled"
        set_busy(False)
        assert tab._codex_diagnostic_button.cget("state") == "normal"
        disclosure = tab._subscription_disclosure
        prefix = "" if kind == "win" else "proxy_"
        setattr(tab, f"_{prefix}subscription_profile_edit_id", "synthetic")
        name_entry = getattr(tab, f"_{prefix}subscription_name_entry")
        url_entry = getattr(tab, f"_{prefix}subscription_entry")
        auto_var = getattr(tab, f"_{prefix}auto_refresh_var")
        periodic_var = getattr(tab, f"_{prefix}periodic_update_var")
        interval = getattr(tab, f"_{prefix}periodic_update_entry")
        advanced = getattr(tab, "_node_tools_toggle" if kind == "win" else "_proxy_node_tools_toggle")
        all_test = getattr(tab, f"_{prefix}latency_all_button")
        scoped_test = getattr(tab, f"_{prefix}latency_button")
        cancel = getattr(tab, f"_{prefix}quality_cancel_button")
        name_entry.insert(0, "尚未保存的订阅名称")
        url_entry.insert(0, "https://subscription.example.invalid/synthetic")
        auto_var.set(True)
        periodic_var.set(True)
        interval.delete(0, "end")
        interval.insert(0, "45")
        disclosure.set_context("synthetic", dirty=True)
        assert not name_entry.winfo_manager()
        assert "未保存" in disclosure.toggle.cget("text")
        calls = []
        all_test.configure(state="normal", command=lambda: calls.append("all"))
        cancel.configure(state="normal", command=lambda: calls.append("cancel"))
        editor.insert("1.0", "name: synthetic-draft\nserver: example.test")
        before = editor.get("1.0", "end")
        for width in (1040, 620):
            window.geometry(f"{width}x760")
            ctk.set_widget_scaling(scale)
            settle(tk_root)
            assert not name_entry.winfo_viewable() and not url_entry.winfo_viewable()
            assert all_test.winfo_viewable()
            assert not scoped_test.winfo_viewable()
            assert cancel.winfo_viewable()
            cancel.invoke()
            advanced.invoke()
            settle(tk_root)
            assert all_test.winfo_viewable()
            assert scoped_test.winfo_viewable()
            all_test.invoke()
            advanced.invoke()
            disclosure.toggle.invoke()
            settle(tk_root)
            assert name_entry.winfo_viewable() and url_entry.winfo_viewable()
            assert name_entry.get() == "尚未保存的订阅名称"
            assert url_entry.get() == "https://subscription.example.invalid/synthetic"
            assert auto_var.get() and periodic_var.get() and interval.get() == "45"
            disclosure.toggle.invoke()
            assert not editor.winfo_viewable()
            assert not maintenance.winfo_viewable()
            assert not import_button.winfo_viewable()
            assert all(button.winfo_viewable() for button in actions)
            editor_toggle.invoke()
            maintenance_toggle.invoke()
            settle(tk_root)
            assert editor.winfo_viewable() and maintenance.winfo_viewable() and import_button.winfo_viewable()
            assert editor.get("1.0", "end") == before
            for widget in (editor_toggle, maintenance_toggle, *actions):
                assert widget.winfo_rootx() >= tab.winfo_rootx() - 2
                assert widget.winfo_rootx() + widget.winfo_width() <= tab.winfo_rootx() + tab.winfo_width() + 2
            editor_toggle.invoke()
            maintenance_toggle.invoke()
            settle(tk_root)
        assert editor.get("1.0", "end") == before
        assert calls == ["cancel", "all", "cancel", "all"]
        disclosure.set_context("")
        settle(tk_root)
        assert name_entry.winfo_viewable()  # New subscriptions reveal their editor.
        assert url_entry.get() == "https://subscription.example.invalid/synthetic"
        assert not errors
        destination = os.environ.get("API_SWITCHER_PROXY_PAGE_CAPTURE_DIR")
        if destination:
            from tools.ui_visual_audit import capture_window_image
            folder = Path(destination).resolve()
            assert (Path(__file__).resolve().parent / "dist") in folder.parents
            folder.mkdir(parents=True, exist_ok=True)
            tab._parent_canvas.yview_moveto(1)
            settle(tk_root)
            capture_window_image(window).save(folder / f"proxy-{kind}-scale-{scale}.png")
    finally:
        window.destroy()
        ctk.set_widget_scaling(1)


@pytest.mark.parametrize("scale", [1, 2.5])
def test_codex_diagnostics_keep_summary_and_copy_reachable(tk_root, scale):
    from core import codex_diagnostics as diag
    from ui.dialogs.feedback_detail_dialog import FeedbackDetailDialog

    report = diag.Report((
        diag._listener_check("match", 7890),
        diag.Check("OpenAI API", "通过", "收到预期的匿名认证响应 · 210 ms"),
        diag.Check("ChatGPT 出口", "通过", "出口响应符合预期 · 170 ms"),
        diag.Check("Codex compact 路径", "通过", "128 KiB 合成请求收到完整响应 · 450 ms"),
        diag._proxy_check("VS Code 扩展宿主", "match"),
        diag._proxy_check("Codex 进程", "other"),
        diag._login_check("present"),
    ))
    summary, details, severity = diag.format_reports([("合成 SSH 目标", report)])
    parent = ctk.CTkToplevel(tk_root)
    try:
        parent.geometry("900x650")
        ctk.set_widget_scaling(scale)
        settle(tk_root)
        dialog = FeedbackDetailDialog(parent, details, severity)
        settle(tk_root)
        assert severity == "warning" and "Codex 进程" in summary
        assert dialog._text.get("1.0", "end").startswith(summary)
        assert dialog._text.winfo_height() > 120 * dialog._text._get_widget_scaling()
        assert dialog._copy_button.winfo_viewable() and dialog._close_button.winfo_viewable()
        assert dialog._copy_button.winfo_rootx() + dialog._copy_button.winfo_width() < dialog._close_button.winfo_rootx()
        assert (dialog._copy_button.winfo_rooty() + dialog._copy_button.winfo_height()
                <= dialog.winfo_rooty() + dialog.winfo_height())
        destination = os.environ.get("API_SWITCHER_PROXY_PAGE_CAPTURE_DIR")
        if destination:
            from tools.ui_visual_audit import capture_window_image
            folder = Path(destination).resolve()
            assert (Path(__file__).resolve().parent / "dist") in folder.parents
            folder.mkdir(parents=True, exist_ok=True)
            capture_window_image(dialog).save(folder / f"codex-report-{scale}.png")
        dialog.destroy()
    finally:
        parent.destroy()
        ctk.set_widget_scaling(1)
        tk_root.update()
