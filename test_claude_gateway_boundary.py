"""Claude gateway settings shared by local and SSH profile switches."""

from copy import deepcopy
import json

import pytest

from core import parser, profile_manager, switcher
from core.api_config_parser import parse_api_config_text
from models.profile import ClaudeProfile


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("opus", "large"),
        ("opus[1M]", "large[1M]"),
        ("sonnet[1m]", "medium[1M]"),
        ("haiku", "small"),
        ("fable", "custom-fable"),
        ("", ""),
    ],
)
def test_clipboard_and_settings_agree_on_primary_model(model, expected):
    settings = {
        "env": {
            "ANTHROPIC_BASE_URL": "https://gateway.invalid",
            "ANTHROPIC_API_KEY": "example-only",
            "CLAUDE_CODE_SUBAGENT_MODEL": "agent",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "small",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "large",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "medium[1M]",
            "ANTHROPIC_DEFAULT_FABLE_MODEL": "custom-fable",
        },
    }
    if model:
        settings["model"] = model
    assert parser.claude_model_from_settings(settings) == expected
    parsed = parse_api_config_text(json.dumps(settings), "claude")
    assert parsed.model == expected
    assert parsed.auth_scheme == "api_key"


def test_explicit_env_model_precedes_settings_alias():
    settings = {
        "model": "opus",
        "env": {
            "ANTHROPIC_BASE_URL": "https://gateway.invalid",
            "ANTHROPIC_AUTH_TOKEN": "example-only",
            "ANTHROPIC_MODEL": "active-model",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "fallback",
        },
    }
    assert parser.claude_model_from_settings(settings) == "active-model"
    assert parse_api_config_text(json.dumps(settings), "claude").model == "active-model"


@pytest.mark.parametrize(
    ("model", "fallback", "expected"),
    [("opus", "sonnet", "large"), ("", "sonnet", "medium"), ("default", "sonnet", "medium"), ("", "haiku", "")],
)
def test_default_model_is_only_a_fallback(model, fallback, expected):
    settings = {
        "model": model,
        "env": {
            "ANTHROPIC_BASE_URL": "https://gateway.invalid",
            "ANTHROPIC_AUTH_TOKEN": "example-only",
            "ANTHROPIC_DEFAULT_MODEL": fallback,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "large",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "medium",
        },
    }
    assert parser.claude_model_from_settings(settings) == expected
    assert parse_api_config_text(json.dumps(settings), "claude").model == expected


def _profile(url):
    return ClaudeProfile(name="test", base_url=url, provider="custom", model="example", auth_token_ref="")


@pytest.mark.parametrize("content, error", [('{"apiKeyHelper":"example"}', ValueError), ('{', json.JSONDecodeError)])
def test_settings_preflight_protects_bom_and_malformed_files(tmp_path, monkeypatch, content, error):
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8-sig")
    original = path.read_bytes()
    monkeypatch.setattr(parser, "CLAUDE_SETTINGS", path)
    monkeypatch.setattr(profile_manager, "list_claude_account_profiles", lambda: [_profile("https://example.invalid")])
    monkeypatch.setattr(profile_manager, "preserve_current_claude_account_snapshot", lambda: pytest.fail("too late"))
    with pytest.raises(error) as exc:
        switcher.switch_claude_account("test")
    if error is ValueError:
        assert "apiKeyHelper" in str(exc.value)
    assert path.read_bytes() == original


@pytest.mark.parametrize("account", [True, False])
def test_blocked_switch_stops_before_backups_and_writes(monkeypatch, account):
    profile = _profile("https://new.invalid")
    profile.auth_token_ref = "synthetic"
    monkeypatch.setattr(profile_manager, "list_claude_account_profiles", lambda: [profile])
    monkeypatch.setattr(profile_manager, "list_switchable_claude_profiles", lambda: [profile])
    monkeypatch.setattr(profile_manager, "is_third_party_claude_profile", lambda _: True)
    monkeypatch.setattr(switcher.security, "get_secret", lambda _: "example")
    monkeypatch.setattr(parser, "read_claude_settings", lambda: {"apiKeyHelper": "example"})

    def unexpected(*a, **kw):
        pytest.fail("switch started before checking for conflicting manual authentication")

    monkeypatch.setattr(profile_manager, "preserve_current_claude_account_snapshot", unexpected)
    monkeypatch.setattr(switcher.backup_manager, "create_backup", unexpected)
    monkeypatch.setattr(switcher, "_local_switch_transaction", unexpected)
    switch = switcher.switch_claude_account if account else switcher.switch_claude_profile
    with pytest.raises(ValueError, match="apiKeyHelper"):
        switch(profile.name)


@pytest.mark.parametrize("target", [None, "https://other.invalid", "https://gateway.invalid:8443"])
@pytest.mark.parametrize("header", [
    "X-Api-Key", "aUtHoRiZaTiOn", "X-Auth-Token", "Cookie", "X-ApiSecret", "X-Signature", None,
])
def test_manual_auth_is_never_forwarded_or_erased(target, header, monkeypatch):
    settings = {"env": {"ANTHROPIC_BASE_URL": "https://gateway.invalid/v1"}}
    if header:
        field = "ANTHROPIC_CUSTOM_HEADERS"
        settings["env"][field] = f"X-Trace: on\r\n{header}: synthetic-private-value"
    else:
        field = "apiKeyHelper"
        settings[field] = "synthetic-private-value"
    before = deepcopy(settings)
    monkeypatch.setattr(parser, "_get_claude_profile_token", lambda _: pytest.fail("secret read"))
    with pytest.raises(ValueError, match=field) as exc:
        if target is None:
            parser.clear_claude_api_overrides(settings)
        else:
            parser.apply_claude_profile(settings, _profile(target))
    assert "synthetic-private-value" not in str(exc.value)
    assert settings == before


def test_preserve_same_origin_manual_auth_and_unrelated_headers(monkeypatch):
    monkeypatch.setattr(parser, "_get_claude_profile_token", lambda _: "synthetic")
    env = {
        "ANTHROPIC_BASE_URL": "https://gateway.invalid/v1",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Trace: abc\nAuthorization: synthetic",
    }
    applied = parser.apply_claude_profile(
        {"env": env, "apiKeyHelper": "example"}, _profile("https://Gateway.invalid:443/custom")
    )
    assert applied["apiKeyHelper"] == "example"
    assert applied["env"]["ANTHROPIC_CUSTOM_HEADERS"] == env["ANTHROPIC_CUSTOM_HEADERS"]
    env["ANTHROPIC_CUSTOM_HEADERS"] = "X-Trace: token\nX-Monkey: demo"
    applied = parser.apply_claude_profile({"env": env}, _profile("https://other.invalid"))
    assert applied["env"]["ANTHROPIC_CUSTOM_HEADERS"] == env["ANTHROPIC_CUSTOM_HEADERS"]
    assert parser.clear_claude_api_overrides(applied)["env"]["ANTHROPIC_CUSTOM_HEADERS"] == env["ANTHROPIC_CUSTOM_HEADERS"]


@pytest.mark.parametrize("model, fallback, expected", [
    ("", "gateway-only", parser.CLAUDE_OFFICIAL_DEFAULT_MODEL),
    ("default", "gateway-only", parser.CLAUDE_OFFICIAL_DEFAULT_MODEL),
    ("sonnet", "gateway-only", "sonnet"),
    ("", "opus", ""),
])
def test_official_login_protects_custom_default_without_deleting_it(model, fallback, expected):
    settings = {"env": {"ANTHROPIC_DEFAULT_MODEL": fallback}, "model": model}
    result = parser.clear_claude_api_overrides(settings)
    assert result["model"] == expected
    assert result["env"]["ANTHROPIC_DEFAULT_MODEL"] == fallback
