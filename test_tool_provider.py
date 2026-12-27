"""Only synthetic API profiles. Never consult an installed client or keyring."""
import json

import pytest

from core import opencode_provider, tool_provider as bridge, zcode_provider
from models.profile import ClaudeProfile, CodexProfile


@pytest.fixture
def sources(tmp_path, monkeypatch):
    claude = ClaudeProfile("glm", "claude:a:auth_token", "https://gateway.example/api/anthropic",
                           model="glm-demo", provider="custom")
    codex = CodexProfile("other", "codex:b:api_key", model="o-demo", model_provider="custom",
                         custom_base_url="https://gateway.example/v1")
    monkeypatch.setattr(bridge.profile_manager, "list_switchable_claude_profiles", lambda: [claude])
    monkeypatch.setattr(bridge.profile_manager, "list_switchable_codex_profiles", lambda: [codex])
    monkeypatch.setattr(zcode_provider, "config_path", lambda: tmp_path / ".zcode/v2/provider_config.json")
    monkeypatch.setattr(opencode_provider, "config_path", lambda: tmp_path / "opencode/opencode.json")
    calls = []
    monkeypatch.setattr(bridge.security, "get_secret_strict", lambda ref: calls.append(ref) or "synthetic-local-key")
    return claude, codex, calls


@pytest.mark.parametrize("client", ["ZCode", "OpenCode"])
@pytest.mark.parametrize("kind,name", [("claude", "glm"), ("codex", "other")])
def test_explicit_share_only_after_confirmation(client, kind, name, sources):
    source = bridge.describe(kind, name)
    assert not sources[2] and "synthetic-local-key" not in repr(source)
    path = bridge.destination(client)
    assert not path.exists()
    assert bridge.install(source, client, path, model="test-model") == path
    assert sources[2] == [source.references[0]]
    config = json.loads(path.read_text(encoding="utf-8"))
    data = json.dumps(config)
    assert "synthetic-local-key" in data and "test-model" in data and source.base_url in data
    assert "model" not in config and not config.get("config", {}).get("defaultModelSelection")
    assert not bridge.destination("ZCode" if client == "OpenCode" else "OpenCode").exists()


def test_no_login_tokens_and_stale_confirmation(sources, tmp_path):
    claude, codex, calls = sources
    path = bridge.destination("ZCode")
    source = bridge.describe("codex", "other")
    with pytest.raises(ValueError):
        bridge.install(source, "ZCode", tmp_path / "wrong.json")
    codex.custom_base_url = "https://changed.example"
    with pytest.raises(ValueError):
        bridge.install(source, "ZCode", path)
    codex.custom_requires_openai_auth = True
    with pytest.raises(ValueError):
        bridge.describe("codex", "other")
    claude.model = "opus"
    with pytest.raises(ValueError, match="别名"):
        bridge.install(bridge.describe("claude", "glm"), "ZCode", path)
    claude.auth_token_ref = "codex:a:api_key"
    with pytest.raises(ValueError):
        bridge.describe("claude", "glm")
    assert not calls and not path.exists()


def test_sensitive_values_not_in_error(sources, monkeypatch):
    def unavailable(_ref):
        raise RuntimeError("never-show-this")
    monkeypatch.setattr(bridge.security, "get_secret_strict", unavailable)
    with pytest.raises(ValueError) as exc:
        bridge.install(bridge.describe("claude", "glm"), "ZCode", bridge.destination("ZCode"))
    assert "never-show-this" not in str(exc.value)


@pytest.mark.parametrize("client", ["ZCode", "OpenCode"])
def test_padding_cannot_hide_a_login_credential(sources, monkeypatch, client):
    monkeypatch.setattr(bridge.security, "get_secret_strict", lambda _ref: " sk-ant-oat01-example")
    path = bridge.destination(client)
    with pytest.raises(ValueError, match="独立 API"):
        bridge.install(bridge.describe("claude", "glm"), client, path)
    assert not path.exists()
