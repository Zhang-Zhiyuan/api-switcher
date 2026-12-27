"""Synthetic pastes only, with no real accounts or network requests."""
import json

import pytest

from core.api_config_parser import parse_api_config_text


@pytest.mark.parametrize("client,prefix", [("codex", "OPENAI"), ("claude", "ANTHROPIC")])
@pytest.mark.parametrize("format_name", ["shell", "json", "mixed"])
@pytest.mark.parametrize("field", ["BASE_URL", "API_KEY"])
def test_repeated_variable_cannot_redirect_another_snippets_key(client, prefix, format_name, field):
    pair = {f"{prefix}_API_KEY": "synthetic-first", f"{prefix}_BASE_URL": "https://first.example.test"}
    extra = {f"{prefix}_{field}": "synthetic-second" if field == "API_KEY" else "https://second.example.test"}

    def encode(data, as_json):
        if as_json:
            return json.dumps({"env": data})
        return "\r\n".join(f"export {k}={v}" for k, v in data.items())

    first = encode(pair, format_name == "json")
    second = encode(extra, format_name != "shell")
    for snippets in ((first, second), (second, first)):
        with pytest.raises(ValueError) as error:
            parse_api_config_text("\r\n".join(snippets), client)
        assert "synthetic-" not in str(error.value)
    # A provider's setup guide often repeats the same values for several shells.
    assert parse_api_config_text(first + "\n" + encode(pair, True), client).token == "synthetic-first"


@pytest.mark.parametrize("client,own,other", [
    ("codex", "CODEX", "OPENAI"), ("codex", "OPENAI", "CODEX"),
    ("claude", "CLAUDE", "ANTHROPIC"), ("claude", "ANTHROPIC", "CLAUDE"),
])
@pytest.mark.parametrize("extra", ["API_KEY", "BASE_URL"])
@pytest.mark.parametrize("as_json", [True, False])
def test_incomplete_alias_cannot_override_a_complete_pair(client, own, other, extra, as_json):
    variables = {
        f"{other}_{extra}": "synthetic-unrelated" if extra == "API_KEY" else "https://foreign.example.test",
        f"{own}_API_KEY": "synthetic-owned",
        f"{own}_BASE_URL": "https://own.example.test",
    }
    text = json.dumps({"env": variables}) if as_json else "\n".join(f"export {k}={v}" for k, v in variables.items())
    parsed = parse_api_config_text(text, client)
    assert parsed.token == "synthetic-owned"
    assert parsed.base_url == "https://own.example.test"


@pytest.mark.parametrize("client,prefixes", [("claude", ["CLAUDE", "ANTHROPIC"]), ("codex", ["CODEX", "OPENAI"])])
def test_distinct_complete_alias_pairs_are_ambiguous(client, prefixes):
    text = "\n".join(
        f"{p}_BASE_URL=https://{p.lower()}.example.test\n{p}_API_KEY=synthetic-{p}" for p in prefixes
    )
    with pytest.raises(ValueError, match="配对") as error:
        parse_api_config_text(text, client)
    assert "synthetic" not in str(error.value)


@pytest.mark.parametrize("client,url", [
    ("codex", "https://developers.openai.com/codex/config-reference"),
    ("claude", "https://code.claude.com/docs/en/settings"),
    ("claude", "https://docs.claude.com/en/docs/claude-code/settings"),
])
def test_docs_and_unknown_schema_are_never_sniffed_as_api_endpoints(client, url):
    data = {"$schema": "https://api.schema.example.test/v1/config.json", "apiKey": "synthetic-key"}
    snippet = json.dumps(data) + "\n" + url
    with pytest.raises(ValueError, match="端点"):
        parse_api_config_text(snippet, client)
    parsed = parse_api_config_text(snippet + "\nrelay.example.test", client)
    assert parsed.base_url == "https://relay.example.test" + ("/v1" if client == "codex" else "")


@pytest.mark.parametrize("key", ["models", "variants", "examples", "metadata"])
@pytest.mark.parametrize("missing", ["apiKey", "baseURL"])
def test_provider_does_not_borrow_credential_or_endpoint_from_model_overrides(key, missing):
    options = {"baseURL": "https://relay.example.test", "apiKey": "synthetic-other"}
    provider = {"options": {k: v for k, v in options.items() if k != missing}, key: {"other": options}}
    with pytest.raises(ValueError):
        parse_api_config_text(json.dumps({"provider": {"openai": provider}}), "codex")


@pytest.mark.parametrize("provider,client", [("openai", "codex"), ("anthropic", "claude")])
def test_opencode_env_reference_only_uses_pasted_explicit_env(provider, client, monkeypatch):
    monkeypatch.setenv("RELAY_API_KEY", "synthetic-process")
    options = {"baseURL": "https://relay.example.test", "apiKey": "{env:RELAY_API_KEY}"}
    text = json.dumps({"provider": {provider: {"options": options}}})
    with pytest.raises(ValueError, match="没有值"):
        parse_api_config_text(text)
    parsed = parse_api_config_text(text + "\nexport RELAY_API_KEY=synthetic-paste")
    assert parsed.profile_type == client
    assert parsed.token == "synthetic-paste"
    assert parsed.env_key == ("RELAY_API_KEY" if client == "codex" else "")
    if client == "claude":
        assert parsed.auth_scheme == "api_key"


def test_unrelated_environment_fields_cannot_redirect_provider_url():
    options = {"baseURL": "https://relay.example.test", "env_key": "BASEURL"}
    data = {"provider": {"openai": {"options": options}}, "env": {"BASEURL": "synthetic-value"}}
    with pytest.raises(ValueError):
        parse_api_config_text(json.dumps(data), "codex")


@pytest.mark.parametrize("reference", ["{env:BAD NAME}", "{file:secret}", "{env:OTHER_API_KEY}"])
def test_malformed_or_conflicting_provider_reference_does_not_become_the_key(reference):
    options = {"baseURL": "https://relay.example.test", "apiKey": reference, "envKey": "TEST_API_KEY"}
    data = {"provider": {"openai": {"options": options}}, "env": {"TEST_API_KEY": "synthetic-key"}}
    with pytest.raises(ValueError):
        parse_api_config_text(json.dumps(data), "codex")


@pytest.mark.parametrize("client, prefix", [("claude", "ANTHROPIC"), ("codex", "OPENAI")])
def test_single_gateway_cannot_silently_select_between_different_keys(client, prefix):
    text = (f"{prefix}_BASE_URL=https://gateway.invalid\n"
            f"{prefix}_API_KEY=synthetic-one\n{prefix}_AUTH_TOKEN=synthetic-two")
    with pytest.raises(ValueError, match="密钥") as error:
        parse_api_config_text(text, client)
    assert "synthetic-" not in str(error.value)
    assert parse_api_config_text(text.replace("-two", "-one"), client).token == "synthetic-one"


def test_invalid_complete_alias_cannot_fall_back_to_the_partial_endpoint():
    with pytest.raises(ValueError):
        parse_api_config_text(
            "CODEX_API_KEY=synthetic-key\nCODEX_BASE_URL=https://mine.example.test:invalid\n"
            "OPENAI_BASE_URL=https://other.example.test", "codex",
        )
