"""One connection may have several names. Test with offline synthetic subscriptions."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import local_proxy, proxy_routing, remote_proxy
from core.route_presets import plan_route_preset
from test_ai_route_primary_policy import generated_config, key, node, rejected_quality, route_group_members


def fixture_nodes(reason):
    rejected = node(1, "香港" if reason == "label" else "A")
    alias = node(1, "B", port="8080")
    allowed = node(2, "JP")
    qualities = {}
    if reason == "quality":
        qualities[key(rejected)] = rejected_quality(rejected)
    elif reason == "location":
        qualities[key(rejected)] = rejected_quality(rejected, region="HK", coverage_complete=False)
    return rejected, alias, allowed, qualities


def patch_subscription(monkeypatch, nodes, selected, qualities):
    profile = {"id": "synthetic", "selected_node_key": key(selected), "network_type": "datacenter"}
    state = {"active_profile_id": "synthetic", "profiles": {"synthetic": profile}}
    cached = remote_proxy.ProxySubscriptionResult(tuple(nodes), "never-read")
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    monkeypatch.setattr(remote_proxy, "load_cached_proxy_subscription", lambda _: cached)
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_qualities", lambda _: qualities)
    return profile, cached


@pytest.mark.parametrize("scope", ["win", "ssh"])
@pytest.mark.parametrize("reason", ["label", "location", "quality"])
@pytest.mark.parametrize("alias_first", [True, False])
def test_catalog_and_installed_ai_routes_reject_conflicting_aliases(monkeypatch, scope, reason, alias_first):
    rejected, alias, allowed, qualities = fixture_nodes(reason)
    nodes = [alias, rejected, allowed] if alias_first else [rejected, alias, allowed]
    patch_subscription(monkeypatch, nodes, alias, qualities)
    catalog = proxy_routing.load_route_catalog()
    entry, = catalog
    assert entry["auto_route_candidate_count"] == 2
    assert entry["ai_auto_route_candidate_count"] == 1
    assert [row["ai_auto_selectable"] for row in entry["nodes"]] == [False, False, True]
    assert remote_proxy._proxy_node_connection_key(alias.node) not in str(catalog)
    fixed = plan_route_preset({}, catalog, "datacenter", ai_strategy="fixed")
    assert fixed["draft"]["service_node_bindings"]["openai"] == key(allowed)
    automatic = plan_route_preset({}, catalog, "datacenter", ai_strategy="auto")
    config = generated_config(scope, automatic["draft"])
    assert route_group_members(config, "openai.com")[1] == [allowed.node["server"]]
    assert route_group_members(config, "youtube.com")[1][0] == alias.node["server"]


@pytest.mark.parametrize("builder", [local_proxy._local_proxy_fallback_nodes, remote_proxy._remote_proxy_fallback_nodes])
@pytest.mark.parametrize("reason", ["label", "location", "quality"])
def test_standby_excludes_identical_alias_but_keeps_other_credentials(builder, reason):
    rejected, alias, allowed, qualities = fixture_nodes(reason)
    separate = node(1, "other connection", username="synthetic", password="dummy")
    assert builder(allowed.node, iter([alias, separate, rejected]), qualities) == (separate.node,)


def test_alias_only_stops_automatic_route_but_respects_explicit_pins_and_pools(monkeypatch):
    rejected, alias, _, qualities = fixture_nodes("label")
    profile, cached = patch_subscription(monkeypatch, [rejected, alias], alias, qualities)
    with pytest.raises(RuntimeError, match="没有符合 AI"):
        local_proxy._selected_subscription_route_pool(profile, ai_sensitive=True, cached=cached)
    for options in ({"node_key": key(alias)}, {"node_keys": [key(alias)]}):
        primary, backups = local_proxy._selected_subscription_route_pool(
            profile, ai_sensitive=True, cached=cached, **options,
        )
        assert primary["name"] == alias.node["name"] and not backups


def test_expired_quality_rejection_does_not_disable_aliases_forever():
    rejected, alias, _, qualities = fixture_nodes("quality")
    expired = datetime.now(timezone.utc) - timedelta(seconds=remote_proxy.PROXY_QUALITY_CACHE_TTL_SECONDS + 60)
    qualities[key(rejected)] = replace(qualities[key(rejected)], checked_at=expired.isoformat())
    assert remote_proxy.automatic_ai_subscription_nodes([alias, rejected], qualities) == (alias, rejected)


@pytest.mark.parametrize("reason", ["label", "quality", "location"])
def test_ai_recommendations_check_aliases_outside_measured_subset(reason):
    rejected, alias, allowed, qualities = fixture_nodes(reason)
    nodes = [alias, rejected, allowed]
    latencies = {}
    for item, score, latency in ((alias, 95, 5), (allowed, 89, 50)):
        qualities[key(item)] = rejected_quality(item, ip_type="家宽", risk_score=1, quality_score=score)
        latencies[key(item)] = remote_proxy.ProxyNodeLatencyResult(key(item), True, latency_ms=latency)
    choose = remote_proxy.best_proxy_subscription_node_for_ai_proxy
    assert choose(nodes, qualities, latencies) is allowed
    assert choose(nodes, qualities, latencies, {key(alias)}) is None
    assert choose(nodes, qualities, latencies, {key(alias), key(allowed)}) is allowed
    assert remote_proxy.best_proxy_subscription_node_for_hot_update(iter(nodes), qualities, latencies) == (
        allowed, "quality",
    )
    del latencies[key(allowed)]
    assert remote_proxy.best_proxy_subscription_node_for_hot_update(nodes, qualities, latencies)[0] is None


@pytest.mark.parametrize("reason", ["label", "quality", "location"])
def test_ai_picker_defaults_to_safe_connection_and_preserves_manual_selection(reason):
    from test_proxy_batch_scope import _picker_with_nodes

    rejected, alias, allowed, qualities = fixture_nodes(reason)
    picker = _picker_with_nodes([])
    picker._checked_keys = set()
    picker._visible_node_rows = {}
    picker._update_region_options = lambda: None
    picker._render_nodes = lambda: None
    nodes = [alias, rejected, allowed]
    picker.set_nodes(nodes, quality_results=qualities)
    assert picker.selected_key() == key(allowed)
    picker.set_nodes(nodes, selected_key=key(alias), quality_results=qualities)
    assert picker.selected_key() == key(alias)


@pytest.mark.parametrize("scope", ["win", "ssh"])
@pytest.mark.parametrize("reason", ["label", "quality", "location"])
def test_hot_refresh_retains_running_node_when_only_a_rejected_alias_matches(monkeypatch, scope, reason):
    rejected, alias, _, qualities = fixture_nodes(reason)
    nodes = [alias, rejected]
    current = node(99, alias.node["name"]).node  # Same label as the alias, different connection.

    def forbidden(*_args, **_kwargs):
        pytest.fail("blocked aliases must not reach the live network or reload")

    if scope == "win":
        monkeypatch.setattr(local_proxy, "_load_state", lambda: {"mixed_port": 17897})
        monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _: True)
        monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _: True)
        monkeypatch.setattr(local_proxy, "_read_local_managed_proxy_node", lambda: current)
        monkeypatch.setattr(local_proxy, "_select_stable_automatic_local_candidate", forbidden)
        monkeypatch.setattr(local_proxy, "reload_local_ai_proxy_verified", forbidden)
        message = local_proxy.refresh_running_local_ai_proxy_from_subscription(nodes, quality_results=qualities)
    else:
        monkeypatch.setattr(remote_proxy, "inspect_ai_proxy", lambda *_: SimpleNamespace(running=True))
        monkeypatch.setattr(proxy_routing, "load_ssh_routes", lambda _: {"service_profile_bindings": {}})
        monkeypatch.setattr(remote_proxy, "_read_remote_managed_proxy_node", lambda *_: current)
        monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", forbidden)
        monkeypatch.setattr(remote_proxy, "reload_ai_proxy_verified", forbidden)
        message = remote_proxy.refresh_running_ai_proxy_from_subscription("synthetic", nodes, quality_results=qualities)
    assert message.outcome == "retained"
    assert "已保留当前运行节点" in message
    assert remote_proxy._find_matching_subscription_node(nodes, alias.node, qualities) is alias
