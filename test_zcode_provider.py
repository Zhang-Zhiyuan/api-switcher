"""Isolated personal provider tests; all keys and files are synthetic."""
import json
import os
from pathlib import Path
import stat

import pytest

from core import zcode_provider as z


_KEY = "sk-synthetic-demo-key"


@pytest.fixture
def path(tmp_path):
    return tmp_path / ".zcode/v2/provider_config.json"


def _install(path, **overrides):
    opts = dict(name="团队 API", protocol="openai-responses", base_url="https://Example.org/v1/",
                api_key=_KEY, model="example-1", path=path)
    return z.install_provider(**{**opts, **overrides})


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_config_override_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("ZCODE_DATA_BASE_DIR", raising=False)
    monkeypatch.delenv("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", raising=False)
    assert z.config_path() == tmp_path / "home/.zcode/v2/provider_config.json"
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(tmp_path))
    assert z.config_path() == tmp_path / ".zcode/v2/provider_config.json"
    alt = tmp_path / "other/用户模型.json"
    monkeypatch.setenv("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", str(alt))
    assert _install(None) == alt and alt.is_file()
    assert list(alt.parent.iterdir()) == [alt]


@pytest.mark.parametrize(("protocol", "endpoint"), [
    ("openai-responses", "https://test.invalid/v1"),
    ("anthropic-messages", "https://test.invalid/api/anthropic"),
    ("openai-chat-completions", "http://127.0.0.1:9800/v1"),
])
def test_personal_rule_format_and_repeated_install(path, protocol, endpoint):
    opts = {"protocol": protocol, "base_url": endpoint + "/"}
    assert _install(path, **opts) == path
    doc = _read(path)
    assert doc["schemaVersion"] == 1
    config = doc["config"]
    assert "defaultModelSelection" not in config
    assert config["modelConfigRules"] == {"providerModelRules": [], "manualProviderModelRules": []}
    rule, = config["providerConfigRules"]["providerRules"]
    assert rule["enabled"] and rule["providerId"].startswith("asx-")
    assert rule["providerName"] == "团队 API"
    assert rule["config"] == {
        "group": "standard-personal",
        "api": {"type": protocol, "baseUrl": endpoint},
        "access": {"type": "api-key", "apiKey": _KEY},
        "personalModelIds": ["example-1"],
    }
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.stat()
    _install(path, **opts)
    assert os.path.samestat(path.stat(), before) and _read(path) == doc
    _install(path, **opts, make_default=True)
    assert _read(path)["config"]["defaultModelSelection"] == {
        "providerId": rule["providerId"], "modelId": "example-1",
    }


def test_keep_others_order_and_default_unless_selected(path):
    _install(path, name="旧", make_default=True)
    doc = _read(path)
    config = doc["config"]
    old, = config["providerConfigRules"]["providerRules"]
    old["config"]["access"]["apiKey"] = "existing-other-provider"
    config["providerOrder"] = [old["providerId"]]
    config["defaultModelSelection"]["options"] = {"reasoningLevel": "high"}
    config["modelConfigRules"]["providerModelRules"].append({
        "modelId": "example-1", "providerId": old["providerId"], "config": {"enabled": True},
    })
    _save(path, doc)
    _install(path)
    added = _read(path)["config"]
    kept, new = added["providerConfigRules"]["providerRules"]
    assert kept == old
    assert added["providerOrder"] == [old["providerId"], new["providerId"]]
    assert added["modelConfigRules"] == config["modelConfigRules"]
    assert added["defaultModelSelection"] == config["defaultModelSelection"]
    _install(path, make_default=True)
    changed = _read(path)["config"]
    assert changed.pop("defaultModelSelection") == {"providerId": new["providerId"], "modelId": "example-1"}
    del added["defaultModelSelection"]
    assert changed == added


@pytest.mark.parametrize("change", ["name", "id", "key", "model", "endpoint", "disabled"])
def test_refuse_name_or_id_conflicts_without_exposing_key(path, change):
    _install(path)
    doc = _read(path)
    rule, = doc["config"]["providerConfigRules"]["providerRules"]
    if change == "name":
        rule.update(providerName=" 团队 api ", providerId="unrelated-provider")
    elif change == "id":
        rule["providerName"] = "已改名"
    elif change == "key":
        rule["config"]["access"]["apiKey"] = "private-other"
    elif change == "model":
        rule["config"]["personalModelIds"] = ["model2"]
    elif change == "endpoint":
        rule["config"]["api"]["baseUrl"] = "https://other.invalid"
    else:
        rule["enabled"] = False
    _save(path, doc)
    original = path.read_bytes()
    with pytest.raises(ValueError, match="同名") as error:
        _install(path, make_default=True)
    assert _KEY not in str(error.value) and "private-other" not in str(error.value)
    assert path.read_bytes() == original and list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("opts", [
    {"name": " "}, {"model": ""}, {"model": "a\nb"}, {"protocol": "custom"},
    {"api_key": ""}, {"api_key": "sk-***"}, {"api_key": "$OPENAI_API_KEY"}, {"api_key": "ANTHROPIC_API_KEY"},
    {"api_key": "Bearer " + _KEY}, {"api_key": "sk-ant-oat01-placeholder"},
    {"base_url": "https://test.invalid/v1?key=" + _KEY}, {"base_url": "http://test.invalid/v1"},
    {"base_url": "https://user:" + _KEY + "@test.invalid"}, {"base_url": "https://test.invalid/" + _KEY},
    {"base_url": "https://test.invalid/#test"}, {"make_default": "false"},
])
def test_invalid_inputs_cannot_create_files(path, opts):
    with pytest.raises(ValueError) as exc:
        _install(path, **opts)
    assert _KEY not in str(exc.value)
    assert not path.parent.exists()


@pytest.mark.parametrize("invalid", [
    b"", b"[]", b"not json", b"{}",
    b'{"schemaVersion":1,"config":null}',
    b'{"schemaVersion":2,"config":{}}',
    b'{"schemaVersion":1,"config":{"providerConfigRules":{"providerRules":"wrong"},"modelConfigRules":{}}}',
    b'{"schemaVersion":1,"schemaVersion":1,"config":{"providerConfigRules":{"providerRules":[]},'
    b'"modelConfigRules":{"providerModelRules":[],"manualProviderModelRules":[]}}}',
])
def test_reject_malformed_or_incompatible_files(path, invalid):
    path.parent.mkdir(parents=True)
    path.write_bytes(invalid)
    with pytest.raises(ValueError):
        _install(path)
    assert path.read_bytes() == invalid and list(path.parent.iterdir()) == [path]


def test_busy_lock_preserved(path):
    lock = path.with_suffix(".json.lock")
    lock.mkdir(parents=True)
    active = lock / "owner-active.json"
    active.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        _install(path)
    assert active.exists() and not path.exists()


def test_first_install_must_not_suppress_legacy_model_migration(path):
    old = path.parents[1] / "cli/config.json"
    _save(old, {"model": {"main": {"provider": "old", "model": "old-model"}}})
    before = old.read_bytes()
    with pytest.raises(ValueError, match="旧版模型配置迁移"):
        _install(path)
    assert not path.exists() and old.read_bytes() == before
    _save(old, {"mcp": {}})
    assert _install(path) == path


def test_interrupted_replace_cleans_secret_temp_file(path, monkeypatch):
    _install(path)
    before = path.read_bytes()

    def fail(*_):
        raise PermissionError(_KEY)

    monkeypatch.setattr(z, "replace_with_retry", fail)
    with pytest.raises(ValueError) as exc:
        _install(path, name="另一个")
    assert _KEY not in str(exc.value)
    assert path.read_bytes() == before and list(path.parent.iterdir()) == [path]


def test_detect_external_edit_before_replace(path, monkeypatch):
    _install(path)
    publish = z._publish

    def other_writer(*args):
        path.write_bytes(b"another process")
        return publish(*args)

    monkeypatch.setattr(z, "_publish", other_writer)
    with pytest.raises(ValueError):
        _install(path, name="新")
    assert path.read_bytes() == b"another process"


def test_reject_link_target(path, tmp_path):
    path.parent.mkdir(parents=True)
    target = tmp_path / "untouched.json"
    target.write_bytes(b"{}")
    try:
        os.link(target, path)
    except OSError:
        pytest.skip("This filesystem cannot create a hard link")
    with pytest.raises(ValueError, match="链接"):
        _install(path)
    assert os.path.samefile(path, target) and target.read_bytes() == b"{}"
