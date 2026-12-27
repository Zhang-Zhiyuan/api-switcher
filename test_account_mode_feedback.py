"""Account and API pages must agree on what the local client is using."""
from types import SimpleNamespace

import pytest

from core import auth_parser, parser, profile_manager, toml_parser
from test_account_transfer import _credentials, account_env as account_env
from ui.tabs import claude_tab, codex_tab


@pytest.fixture(params=["claude", "codex"])
def view(request, account_env, monkeypatch):
    return _view(request.param, monkeypatch)


def _view(kind, monkeypatch):
    if kind == "codex":
        module, cls = codex_tab, codex_tab.CodexTab
        toml_parser.write_codex_config({"cli_auth_credentials_store": "file"})
        auth_parser.write_codex_auth(_credentials(kind))
    else:
        module, cls = claude_tab, claude_tab.ClaudeTab
        parser.write_claude_settings({"theme": "dark"})
        parser.write_claude_credentials(_credentials(kind))

    tab = object.__new__(cls)
    tab._refresh_generation = 1
    tab._is_alive = lambda: True
    tab._cancel_profile_render = lambda: None
    tab._render_profile_cards_batch = lambda *a, **kw: None
    tab._runtime_label = SimpleNamespace()
    tab._account_runtime_label = SimpleNamespace()
    monkeypatch.setattr(module, "is_active_tab", lambda _: True)
    monkeypatch.setattr(module, "configure_if_changed", lambda obj, **kw: vars(obj).update(kw))

    def render():
        runtime = getattr(profile_manager, f"get_{kind}_runtime_summary")()
        runtime["stored_active"] = "old-api"
        account = getattr(profile_manager, f"get_{kind}_account_runtime_summary")()
        tab._render_refresh_payload({
            "runtime": runtime, "account_runtime": account, "profiles": [], "accounts": [],
        }, 1)
        return tab._runtime_label, tab._account_runtime_label

    return kind, module, tab, render


def test_official_login_shows_current_mode_and_how_to_save_it(view, monkeypatch):
    kind, module, tab, render = view
    top, details = render()
    assert "官方账号" in top.text and "old-api" not in top.text
    assert "保存本机登录" in details.text
    assert top.text_color != module.COLORS["warning"]

    notices = []
    monkeypatch.setattr(module, "show_toast", lambda _, message, **kw: notices.append(message))
    tab.winfo_toplevel = lambda: None
    tab.refresh = tab._refresh_shell_state = lambda: None
    tab._import_current_account()
    name = getattr(profile_manager, f"get_current_{kind}_account_name")()
    top, details = render()
    assert name and name in top.text and name in details.text
    assert "已保存" in notices[0] and "保存本机登录" not in details.text
    assert "old-api" not in top.text and "synthetic-refresh" not in top.text


def test_api_override_keeps_both_override_and_unmatched_warnings(view):
    kind, module, _, render = view
    if kind == "codex":
        toml_parser.write_codex_config({"cli_auth_credentials_store": "file", "model_provider": "gateway"})
    else:
        parser.write_claude_settings({"env": {"ANTHROPIC_BASE_URL": "https://gateway.invalid"}})
    top, details = render()
    assert "未匹配" in top.text and "old-api" in top.text
    assert "API 配置覆盖" in details.text
    assert top.text_color == details.text_color == module.COLORS["warning"]


def test_local_save_explains_failure_without_claiming_success(view, monkeypatch):
    kind, module, tab, render = view
    if kind == "codex":
        toml_parser.write_codex_config({"cli_auth_credentials_store": "auto"})
        top, details = render()
        assert "codex login status" in top.text and "无法静态确认" in details.text
        assert "old-api" not in top.text
    else:
        def denied():
            raise OSError("synthetic-private-data")

        monkeypatch.setattr(profile_manager, "import_current_claude_account", denied)

    notices = []
    monkeypatch.setattr(module, "show_toast", lambda _, message, **kw: notices.append((message, kw)))
    tab.winfo_toplevel = lambda: None
    tab._import_current_account()
    [(message, options)] = notices
    assert options["is_error"] and "无法保存" in message
    assert "synthetic-private-data" not in message


def test_codex_top_status_keeps_login_risk_visible(account_env, monkeypatch):
    _, _, _, render = _view("codex", monkeypatch)
    credentials = _credentials("codex")
    credentials["tokens"].pop("refresh_token")
    auth_parser.write_codex_auth(credentials)
    for label in render():
        assert label.text_color == codex_tab.COLORS["warning"]
        assert "refresh_token" in label.text and "synthetic-access" not in label.text
