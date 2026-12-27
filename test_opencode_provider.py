"""Use a temporary config directory and a synthetic API credential throughout."""
import json
import os
import threading

import pytest

from core import opencode_provider as oc


_SAMPLE = {
    "name": "本地模型", "model": "provider/test-v1", "protocol": "openai-responses",
    "base_url": "https://example.invalid/v1", "api_key": "dummy-key",
}


def _install(path, **kwargs):
    return oc.install_provider(**{**_SAMPLE, "path": path, **kwargs})


@pytest.mark.parametrize("protocol,v1,v2", [
    ("openai-responses", "openai", "openai-compatible/responses"),
    ("openai-chat-completions", "openai-compatible", "openai-compatible"),
    ("anthropic-messages", "anthropic", "anthropic-compatible"),
])
@pytest.mark.parametrize("native", [False, True])
def test_both_config_versions_preserve_others_and_update_default_on_request(tmp_path, protocol, v1, v2, native):
    path = tmp_path / "opencode.json"
    group, package, settings = ("providers", "package", "settings") if native else ("provider", "npm", "options")
    original = {group: {"another": {"name": "已有配置"}}, "model": "another/model", "mcp": {"custom": {}}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert _install(path, protocol=protocol) == path
    data = json.loads(path.read_bytes())
    assert data["model"] == original["model"] and data["mcp"] == original["mcp"]
    assert data[group].pop("another") == original[group]["another"]
    (key, entry), = data[group].items()
    assert key.startswith("api-switcher-")
    assert entry["name"] == _SAMPLE["name"]
    assert entry["models"] == {"provider/test-v1": {"name": "provider/test-v1"}}
    assert entry[package] == ("@opencode/ai/providers/" + v2 if native else "@ai-sdk/" + v1)
    assert entry[settings] == {"apiKey": _SAMPLE["api_key"], "baseURL": _SAMPLE["base_url"]}
    _install(path, protocol=protocol, make_default=True)
    assert json.loads(path.read_bytes())["model"] == f"{key}/provider/test-v1"
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    assert list(tmp_path.iterdir()) == [path]


def test_new_file_global_override_and_anthropic_suffix(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "opencode" / "opencode.json"
    assert oc.config_path() == path
    assert _install(None, protocol="anthropic-messages", base_url="http://127.0.0.1:1234/api/anthropic/") == path
    data = json.loads(path.read_bytes())
    assert "model" not in data and data["$schema"] == "https://opencode.ai/config.json"
    entry, = data["provider"].values()
    assert entry["options"]["baseURL"] == "http://127.0.0.1:1234/api/anthropic/v1"


@pytest.mark.parametrize("opts", [
    {"base_url": "https://user:password@example.invalid"},
    {"base_url": "http://example.invalid"},
    {"base_url": "https://example.invalid?key=value"},
    {"base_url": "https://example.invalid#part"},
    {"base_url": "example.invalid"},
    {"base_url": "https://{env:KEY}/v1"},
    {"name": "{file:secret}"},
    {"api_key": "demo\nwrong"},
    {"model": "x#variant"},
    {"model": "__proto__"},
    {"protocol": "unknown"},
])
def test_invalid_input_never_written_or_echoed(tmp_path, opts):
    path = tmp_path / "opencode.json"
    with pytest.raises(ValueError) as exc:
        _install(path, **opts)
    assert all(str(secret) not in str(exc.value) for secret in (*opts.values(), _SAMPLE["api_key"]))
    assert not path.exists()


@pytest.mark.parametrize("raw", [
    b'{"provider":{},"provider":{}}', b'{"providers":[]}', b'[]', b'{//dummy-key\n}',
    b'{"provider":{"test":{"name":"Other"}}}', b'{"providers":{"other":{}}}',
])
def test_duplicate_names_malformed_configs_and_jsonc_untouched(tmp_path, raw):
    path = tmp_path / "opencode.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError) as exc:
        _install(path, name="other")
    assert path.read_bytes() == raw and _SAMPLE["api_key"] not in str(exc.value)


def test_jsonc_never_shadowed(tmp_path):
    sibling = tmp_path / "opencode.jsonc"
    sibling.write_bytes(b'{}')
    with pytest.raises(ValueError, match="JSONC"):
        _install(tmp_path / "opencode.json")
    assert list(tmp_path.iterdir()) == [sibling]


def test_collision_never_overwrites_manual_changes(tmp_path):
    path = _install(tmp_path / "opencode.json")
    data = json.loads(path.read_bytes())
    entry, = data["provider"].values()
    entry["manual"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="同名"):
        _install(path)
    assert json.loads(path.read_bytes()) == data


def test_no_partial_write_or_residual_secret_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "opencode.json"
    path.write_bytes(b'{}')

    def locked(*_):
        raise PermissionError("locked")

    monkeypatch.setattr(oc, "replace_with_retry", locked)
    with pytest.raises(PermissionError):
        _install(path)
    assert path.read_bytes() == b'{}'
    assert list(tmp_path.iterdir()) == [path]


def test_external_changes_while_writing_are_preserved(tmp_path, monkeypatch):
    path = tmp_path / "opencode.json"
    original = b'{"model":"manual/update"}'
    monkeypatch.setattr(oc.os, "fsync", lambda _: path.write_bytes(original))
    with pytest.raises(ValueError, match="已被其他程序更新"):
        _install(path)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_concurrent_install_preserves_all(tmp_path):
    path = tmp_path / "opencode.json"
    workers = [threading.Thread(target=_install, args=(path,), kwargs={"name": str(i)}) for i in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert {p["name"] for p in json.loads(path.read_bytes())["provider"].values()} == {"0", "1", "2"}
