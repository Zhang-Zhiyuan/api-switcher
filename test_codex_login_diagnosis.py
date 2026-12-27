"""Static login checks use synthetic credentials and isolated profile files only."""
import base64
import json
from types import SimpleNamespace

import pytest

from core import auth_parser, profile_manager, security, switch_preview, toml_parser
from models.profile import CodexAccountProfile, CodexProfile
from test_account_transfer import _credentials
from test_switch_preview import isolated_preview as isolated_preview
from ui.dialogs.profile_editor import ProfileEditorDialog
from ui.tabs import codex_tab


def _save_account(auth):
    profile = CodexAccountProfile("alice", "codex-account:alice:auth_json", "demo")
    security.set_secret_json(profile.auth_json_ref, auth)
    profile_manager.save_codex_account_profile(profile)
    return profile


def _render(runtime, account, monkeypatch):
    tab = object.__new__(codex_tab.CodexTab)
    tab._refresh_generation = 1
    tab._is_alive = lambda: True
    tab._cancel_profile_render = lambda: None
    tab._render_profile_cards_batch = lambda *a, **kw: None
    tab._runtime_label = None
    tab._account_runtime_label = SimpleNamespace()
    monkeypatch.setattr(codex_tab, "is_active_tab", lambda _: True)
    monkeypatch.setattr(codex_tab, "configure_if_changed", lambda obj, **kw: vars(obj).update(kw))
    tab._render_refresh_payload({"runtime": runtime, "account_runtime": account, "profiles": [], "accounts": []}, 1)
    return tab._account_runtime_label


@pytest.mark.parametrize("store", ["auto", "keyring", None])
def test_non_file_account_views_never_read_stale_auth(isolated_preview, monkeypatch, store):
    profile = _save_account(_credentials("codex"))
    toml_parser.write_codex_config({"cli_auth_credentials_store": store} if store else {})
    monkeypatch.setattr(auth_parser, "read_codex_auth", lambda: pytest.fail("stale auth.json read"))
    runtime = profile_manager.get_codex_runtime_summary()
    account = profile_manager.get_codex_account_runtime_summary()
    assert not runtime["has_auth"] and not account["has_official_auth"]
    view = _render(runtime, account, monkeypatch)
    assert (store or "auto") in view.text and "codex login status" in view.text
    assert "未发现" not in view.text
    preview = switch_preview.build_codex_account_preview(profile.name)
    assert "无法静态确认" in preview.changes[0].before
    assert not any(c.item == "API 覆盖清理" for c in preview.checks)


@pytest.mark.parametrize("auth", [
    {"tokens": {"account_id": "private-id"}},
    {"tokens": {"access_token": "  "}},
    {"tokens": {"access_token": ["private-data"]}},
    {"tokens": {"id_token": "private-id"}},
    {"OPENAI_API_KEY": {"bad": "private-data"}},
    {"auth_mode": "apikey", "tokens": {"access_token": "private-token"}},
    {"auth_mode": "chatgpt", "OPENAI_API_KEY": "private-key"},
])
def test_metadata_or_inactive_tokens_cannot_pass_provider_checks(isolated_preview, auth):
    profile = CodexProfile(name="requires-login", model="sample", model_provider="custom",
                           custom_base_url="https://gateway.invalid/v1", custom_requires_openai_auth=True)
    toml_parser.write_codex_config({"cli_auth_credentials_store": "file"})
    auth_parser.write_codex_auth(auth)
    checks = switch_preview._validate_codex_api_target(profile)
    check = next(c for c in checks if c.item == "OpenAI 认证")
    assert check.status == "error" and "private" not in check.message
    result = ProfileEditorDialog._codex_openai_auth_precheck(profile.custom_base_url, profile.model)
    assert not result.success and "private" not in result.message


@pytest.mark.parametrize("condition, fragment", [
    ("partial", "refresh_token"), ("expired", "过期"), ("external", "临时登录"),
])
def test_incomplete_or_expired_login_warns_without_exposing_tokens(isolated_preview, monkeypatch, condition, fragment):
    auth = _credentials("codex")
    if condition == "partial":
        del auth["tokens"]["refresh_token"]
    elif condition == "external":
        auth["auth_mode"] = "chatgptAuthTokens"
    else:
        payload = base64.urlsafe_b64encode(json.dumps({"exp": 1234}).encode()).decode().rstrip("=")
        auth["tokens"]["access_token"] = "private-access." + payload + ".private-signature"
    profile = _save_account(auth)
    toml_parser.write_codex_config({"cli_auth_credentials_store": "file"})
    auth_parser.write_codex_auth(auth)
    preview = switch_preview.build_codex_account_preview(profile.name)
    check = next(c for c in preview.checks if c.item == "官方账号快照")
    assert check.status == "warning" and fragment in check.message and check.suggestion
    assert preview.can_proceed and "private-" not in repr(preview)
    account = profile_manager.get_codex_account_runtime_summary()
    view = _render({}, account, monkeypatch)
    assert fragment in view.text and view.text_color == codex_tab.COLORS["warning"]
    saved, hint = profile_manager.validate_codex_account_snapshot(profile)
    assert saved and fragment in hint
    assert any(fragment in c.message for c in switch_preview.collect_static_health_checks("codex"))


def test_complete_login_with_opaque_access_token_is_not_marked_expired(isolated_preview):
    profile = _save_account(_credentials("codex"))
    preview = switch_preview.build_codex_account_preview(profile.name)
    check = next(c for c in preview.checks if c.item == "官方账号快照")
    assert check.status == "ok" and "未验证" in check.message


def test_account_metadata_alone_does_not_look_logged_in(isolated_preview):
    toml_parser.write_codex_config({"cli_auth_credentials_store": "file"})
    auth_parser.write_codex_auth({"tokens": {"account_id": "private-id"}})
    assert profile_manager.get_codex_runtime_summary()["auth_identity"] != "official-login"
    assert not profile_manager.get_codex_account_runtime_summary()["has_official_auth"]


@pytest.mark.parametrize("auth", [
    {"auth_mode": "apikey", "OPENAI_API_KEY": "synthetic"},
    {"OPENAI_API_KEY": "synthetic"},
    {"auth_mode": "chatgpt", "tokens": {"access_token": "synthetic"}},
    {"tokens": {"accessToken": "synthetic"}},
])
def test_login_precheck_recognizes_expected_auth_fields(auth):
    assert auth_parser.has_openai_auth_material(auth)
