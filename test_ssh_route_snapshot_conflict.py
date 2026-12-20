"""Cross-computer route changes, with in-memory SSH transport only."""
from types import SimpleNamespace

import pytest

from core import proxy_routing as routes, remote_proxy
from test_ssh_route_recovery import NODE, config
from test_ssh_service_routing import routed_ssh as _routed_ssh

routed_ssh = _routed_ssh


@pytest.mark.parametrize("remote_routes", [
    {"builtin_sites": {"youtube": True}, "service_route_modes": {"youtube": "direct"}},
    {"builtin_sites": {"youtube": False}, "service_route_modes": {"youtube": "default"}},
])
def test_existing_empty_local_record_cannot_erase_remote_choice(routed_ssh, remote_routes):
    configs, calls, *_ = routed_ssh
    routes._save_ssh_routes("ssh-a", {})
    before = configs["ssh-a"] = config(remote_routes)

    with pytest.raises(routes.SSHRouteConflictError, match="目标分流") as error:
        remote_proxy.reload_ai_proxy("ssh-a", remote_proxy.format_proxy_node(NODE))
    assert "synthetic-password" not in str(error.value)
    assert configs["ssh-a"] == before and calls == []
    assert routes.load_ssh_routes("ssh-a") == routes.normalize_routes({})


def test_bound_refresh_cannot_widen_a_remote_candidate_pool(routed_ssh):
    configs, calls, first, _ = routed_ssh
    local = {"service_profile_bindings": {"openai": "home"}}
    routes._save_ssh_routes("ssh-a", local)
    before = configs["ssh-a"] = config({
        **local, "service_node_pools": {"openai": [remote_proxy.proxy_node_key(first)]},
    })
    result = remote_proxy.refresh_running_ai_proxy_from_subscription(
        "ssh-a", [remote_proxy.ProxySubscriptionNode(1, first)],
        profile_id="home", require_service_binding=True,
    )
    assert result.outcome == "skipped" and result.warning and not result.retryable
    assert configs["ssh-a"] == before and calls == []
    assert routes.load_ssh_routes("ssh-a") == routes.normalize_routes(local)


def test_default_refresh_skips_candidate_probe_when_routes_differ(monkeypatch, routed_ssh):
    configs, calls, *_ = routed_ssh
    routes._save_ssh_routes("ssh-a", {"service_route_modes": {"openai": "default"}})
    before = configs["ssh-a"] = config({"service_route_modes": {"openai": "direct"}})
    monkeypatch.setattr(remote_proxy, "_remote_automatic_target_identity", lambda _: "synthetic")
    monkeypatch.setattr(remote_proxy, "probe_ai_proxy_candidate_isolated",
                        lambda *a, **k: pytest.fail("conflicting routes must skip isolated probes"))
    result = remote_proxy.reload_ai_proxy_verified(
        "ssh-a", remote_proxy.format_proxy_node(NODE), automatic_update=True,
    )
    assert result.outcome == "skipped" and result.warning and not result.retryable
    assert configs["ssh-a"] == before and calls == []


def test_inconsistent_snapshot_is_not_replaced_on_ordinary_reload(routed_ssh):
    configs, calls, *_ = routed_ssh
    local = {"service_route_modes": {"openai": "direct"}}
    routes._save_ssh_routes("ssh-a", local)
    before = configs["ssh-a"] = config(local).replace("openai.com,DIRECT", "openai.com,AI-PROXY")
    with pytest.raises(routes.SSHRouteConflictError, match="无法核对"):
        remote_proxy.reload_ai_proxy("ssh-a", remote_proxy.format_proxy_node(NODE))
    assert configs["ssh-a"] == before and calls == []


def test_explicit_edit_can_reconcile_existing_local_record(routed_ssh):
    configs, _calls, *_ = routed_ssh
    routes._save_ssh_routes("ssh-a", {})
    configs["ssh-a"] = config({"service_route_modes": {"openai": "default"}})
    updated = {"service_route_modes": {"claude": "direct"}}
    routes.apply_ssh_routes("ssh-a", updated, expected={})
    assert routes.recover_routes_from_config(configs["ssh-a"]) == routes.normalize_routes(updated)


def test_existing_record_can_upgrade_legacy_config_without_snapshot(routed_ssh):
    configs, _calls, *_ = routed_ssh
    local = {"service_route_modes": {"openai": "direct"}}
    routes._save_ssh_routes("ssh-a", local)
    configs["ssh-a"] = config(local, metadata=False)
    result = remote_proxy.reload_ai_proxy("ssh-a", remote_proxy.format_proxy_node(NODE))
    assert result.applied
    assert routes.recover_routes_from_config(configs["ssh-a"]) == routes.normalize_routes(local)


def test_partial_override_with_same_normalized_intent_is_accepted():
    local = {"service_route_modes": {"openai": "direct"}}
    options = routes.ssh_config_options("synthetic-only", config(local), override=local)
    assert options["service_route_preferences"] == routes.normalize_routes(local)


def test_install_discovering_a_running_proxy_still_rechecks_routes(monkeypatch, routed_ssh):
    configs, calls, *_ = routed_ssh
    routes._save_ssh_routes("ssh-a", {})
    before = configs["ssh-a"] = config({"service_route_modes": {"claude": "direct"}})
    monkeypatch.setattr(remote_proxy, "_reconcile_dead_ai_proxy_runtime", lambda *_: {"working": "yes"})
    with pytest.raises(routes.SSHRouteConflictError):
        remote_proxy.install_ai_proxy("ssh-a", remote_proxy.format_proxy_node(NODE))
    assert configs["ssh-a"] == before and calls == []


def test_offline_edit_applies_on_next_cold_install(monkeypatch, routed_ssh):
    configs, _calls, *_ = routed_ssh
    configs["ssh-a"] = config({"service_route_modes": {"openai": "default"}})
    monkeypatch.setattr(remote_proxy, "inspect_ai_proxy", lambda *_: SimpleNamespace(running=False))
    updated = {"service_route_modes": {"claude": "direct"}}
    routes.apply_ssh_routes("ssh-a", updated)
    writes = {}
    monkeypatch.setattr(remote_proxy, "_reconcile_dead_ai_proxy_runtime", lambda *_: {"working": "no"})
    monkeypatch.setattr(remote_proxy, "_write_shell_profile_block", lambda *_: None)
    monkeypatch.setattr(remote_proxy, "_write_vscode_proxy_entrypoints", lambda *_: 0)
    monkeypatch.setattr(remote_proxy.ssh_manager, "write_remote_file",
                        lambda _client, path, text, **_: writes.update({path: text}))
    remote_proxy.install_ai_proxy("ssh-a", remote_proxy.format_proxy_node(NODE))
    installed = writes["/home/test/.config/mihomo/config.yaml"]
    assert routes.recover_routes_from_config(installed) == routes.normalize_routes(updated)
