"""Provider, endpoint and credential edits without clipboard, keyring or network access."""

from types import SimpleNamespace

import pytest

from core import security
from core.api_config_parser import parse_api_config_text
from core.providers import ProviderRegistry
from test_profile_editor_autofill import _Field, _MaskedField, _Switch, _base_dialog


@pytest.fixture(params=["claude", "codex"])
def editor(request, monkeypatch):
    kind = request.param
    d = _base_dialog(kind)
    if kind == "claude":
        d.endpoint, d.secret, d.picker = "base_url", "auth_token", "provider"
    else:
        d.endpoint, d.secret, d.picker = "custom_base_url", "api_key", "codex_provider"
    d._profile = SimpleNamespace(**{
        d.endpoint: "https://relay.invalid/v1",
        d.secret + "_ref": "saved-ref",
    })
    d._fields = {
        d.endpoint: (_Field("https://relay.invalid/v1"), "entry"),
        d.secret: (_MaskedField(), "masked"),
        d.picker: (_Field("Custom"), "combo"),
        "model": (_Field("example-model"), "combo"),
        "name": (_Field("example"), "entry"),
        "auth_scheme": (_Field("auth_token"), "combo"),
        "custom_env_key": (_Field("RELAY_API_KEY"), "entry"),
        "custom_requires_openai_auth": (_Switch(False), "switch"),
    }
    d.errors, d.saved, d.reads = [], [], []
    d._show_error = d.errors.append
    d._on_save = lambda data, _: d.saved.append(data)
    d.destroy = lambda: None
    d._refresh_busy = d._test_busy = False
    d._set_test_busy = d._set_refresh_busy = lambda *_: pytest.fail("unexpected network request")
    monkeypatch.setattr(security, "get_secret", lambda key: d.reads.append(key) or "stored")
    return d


@pytest.mark.parametrize("action", ["_save", "_refresh_models", "_test_connection"])
@pytest.mark.parametrize("url", ["https://other.invalid", "https://relay.invalid:8443/v1"])
def test_saved_key_is_not_loaded_for_different_endpoint(editor, action, url):
    editor._set_entry_value(editor.endpoint, url)
    getattr(editor, action)()
    assert editor.errors and not editor.reads and not editor.saved
    assert "未复用旧密钥" in editor.errors[0]


def test_normalized_origin_keeps_saved_key_and_reference(editor):
    editor._set_entry_value(editor.endpoint, "https://RELAY.invalid:443/v2/")
    editor._save()
    assert not editor.errors and editor.reads == ["saved-ref"]
    assert editor.saved[0][editor.secret] == ""


def test_legacy_preset_without_explicit_url_uses_its_own_default(editor):
    provider = ProviderRegistry.get_provider("deepseek")
    field = "provider" if editor._profile_type == "claude" else "model_provider"
    setattr(editor._profile, field, provider.name)
    setattr(editor._profile, editor.endpoint, None)
    editor._fields[editor.picker][0].set(provider.display_name)
    getattr(editor, f"_on_{editor._profile_type}_provider_change")(provider.display_name)
    editor._save()
    assert not editor.errors and editor.reads == ["saved-ref"]
    assert editor.saved[0][editor.secret] == ""


def test_provider_change_drops_typed_key_and_restores_codex_env_name(editor):
    editor._set_entry_value(editor.secret, "old-entry")
    if editor._profile_type == "codex":
        editor._fields["custom_requires_openai_auth"][0].select()
        editor._on_codex_auth_mode_change()
        assert editor._fields["custom_env_key"][0].state == "disabled"
    provider = ProviderRegistry.get_provider("deepseek")
    editor._fields[editor.picker][0].set(provider.display_name)
    getattr(editor, f"_on_{editor._profile_type}_provider_change")(provider.display_name)
    assert editor._get_value(editor.secret) == ""
    if editor._profile_type == "codex":
        assert editor._get_value("custom_env_key") == provider.codex_env_key
    editor._save()
    assert editor.errors and not editor.saved and not editor.reads


def test_pasted_key_bound_to_new_endpoint_and_replaced_on_next_paste(editor):
    for host in ("first", "second"):
        parsed = parse_api_config_text(
            f"API_KEY=synthetic-{host}\nBASE_URL=https://{host}.invalid/v1\nMODEL=model",
            editor._profile_type,
        )
        editor._apply_parsed_api_config(parsed)
        if host == "first":
            editor._set_entry_value(editor.endpoint, "https://other.invalid/v1")
            editor._save()
            assert editor.errors and not editor.saved
            editor.errors.clear()
    editor._save()
    assert not editor.errors and not editor.reads
    assert editor.saved[0][editor.secret] == "synthetic-second"
