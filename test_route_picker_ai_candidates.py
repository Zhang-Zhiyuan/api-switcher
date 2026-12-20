"""Headless catalog, picker and offline validation checks with synthetic nodes."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import proxy_routing, remote_proxy
from core.route_presets import plan_route_preset
from core.subscription_routing_policy import suggest_tagged_routes
from test_local_proxy_service_routing import _node, _patch_profiles
from ui.dialogs import route_selection_dialogs as picker, service_route_bulk_dialog as bulk
from ui.dialogs.service_routes_dialog import ServiceRoutesDialog


HK = _node("香港", "hk.example.test")
JP = _node("日本", "jp.example.test")
CHAIN = {**_node("前置", "chain.example.test"), "dialer-proxy": "dependent"}


def catalog(monkeypatch, *nodes):
    profiles = _patch_profiles(monkeypatch, {"home": nodes})
    profiles["home"]["network_type"] = "residential"
    monkeypatch.setattr(remote_proxy, "list_proxy_subscription_profiles", lambda _: list(profiles.values()))
    return proxy_routing.load_route_catalog()


def test_active_validation_uses_deployment_gate_and_reads_cache_once(monkeypatch):
    entries = catalog(monkeypatch, CHAIN, HK, JP)
    profile, = entries
    assert not profile["auto_route_usable"] and profile["ai_auto_route_candidate_count"] == 1
    assert picker.node_picker_options(profile, ["claude"])["auto_route_usable"]
    assert not picker.node_picker_options(profile, ["claude", "youtube"])["auto_route_usable"]
    draft, _ = bulk.apply_route_batch({}, entries, ["openai", "claude"], bulk.SET_ROUTE, profile_id="home")
    assert suggest_tagged_routes({}, entries)[0]["service_profile_bindings"]["openai"] == "home"
    assert plan_route_preset({}, entries, ai_strategy="auto")["draft"]["service_profile_bindings"]["openai"] == "home"
    cached = Mock(wraps=remote_proxy.load_cached_proxy_subscription)
    monkeypatch.setattr(remote_proxy, "load_cached_proxy_subscription", cached)
    assert proxy_routing.validate_routes(draft) == draft
    assert cached.call_count == 1
    with pytest.raises(ValueError, match="独立运行"):
        bulk.apply_route_batch({}, entries, ["openai", "youtube"], bulk.SET_ROUTE, profile_id="home")


def test_disabled_choice_is_still_checked(monkeypatch):
    catalog(monkeypatch, JP)
    with pytest.raises(RuntimeError, match="固定节点已失效"):
        proxy_routing.validate_routes({
            "builtin_sites": {"youtube": False},
            "service_profile_bindings": {"youtube": "home"},
            "service_node_bindings": {"youtube": "expired"},
        })


@pytest.mark.parametrize("services", [["claude"], ["openai", "youtube"]])
def test_all_hk_blocks_automatic_ai_but_keeps_manual_and_website_modes(monkeypatch, services):
    entries = catalog(monkeypatch, HK)
    key = entries[0]["nodes"][0]["key"]
    with pytest.raises(ValueError, match="AI 自动筛选"):
        bulk.apply_route_batch({}, entries, services, bulk.SET_ROUTE, profile_id="home")
    for selected in ({"node_key": key}, {"node_keys": [key]}):
        draft, _ = bulk.apply_route_batch({}, entries, services, bulk.SET_ROUTE, profile_id="home", **selected)
        assert proxy_routing.validate_routes(draft) == draft
    sites, _ = bulk.apply_route_batch({}, entries, ["youtube"], bulk.SET_ROUTE, profile_id="home")
    assert proxy_routing.validate_routes(sites) == sites


def test_legacy_catalog_keeps_primary_restriction_and_filters_hong_kong():
    profile = {"id": "legacy", "auto_route_usable": False,
               "nodes": [{"key": "hk", "label": "香港"}, {"key": "jp", "label": "日本"}]}
    opts = picker.node_picker_options(profile, ["openai"])
    assert opts["auto_route_candidate_count"] == 1 and not opts["auto_route_usable"]


@pytest.mark.parametrize("count,hint,state", [
    (0, "AI 自动筛选", "disabled"), (1, "暂无备用", "normal"), (2, "2 个缓存候选", "normal"),
])
def test_auto_mode_distinguishes_screened_candidates_from_missing_cache(count, hint, state):
    dialog = SimpleNamespace(
        _mode=picker.AUTO_MODE, _mode_note=Mock(), _node_labels={}, _selected_key="", _original_limited=False,
        _nodes=[{"key": "hk"}, {"key": "jp"}], _candidate_count=count, _auto_route_usable=count > 0,
        _has_ai_targets=True, _selection=Mock(), _choose=Mock(),
    )
    picker.RouteNodeDialog._update_selection(dialog)
    assert hint in dialog._selection.configure.call_args.kwargs["text"]
    assert dialog._choose.configure.call_args.kwargs["state"] == state


@pytest.mark.parametrize("services,expected", [(["openai"], 1), (["youtube"], 2), (["google_ai", "youtube"], 1)])
def test_picker_entrypoints_pass_filtered_count_without_hiding_manual_nodes(monkeypatch, services, expected):
    eligible = Mock(wraps=remote_proxy.proxy_subscription_node_ai_auto_selectable)
    monkeypatch.setattr(remote_proxy, "proxy_subscription_node_ai_auto_selectable", eligible)
    entries = catalog(monkeypatch, HK, JP)
    assert eligible.call_count == 2
    rows = entries[0]["nodes"]
    dialog = Mock()
    monkeypatch.setattr(picker, "RouteNodeDialog", dialog)
    monkeypatch.setattr(bulk, "RouteNodeDialog", dialog)
    if len(services) == 1:
        service = services[0]
        editor = SimpleNamespace(
            _busy=False, _closed=False, _node_dialog=None, _catalog=entries, _scope="synthetic",
            _rows={service: {"label": service}},
            _drafts={"synthetic": proxy_routing.normalize_routes({"service_profile_bindings": {service: "home"}})},
            _node_values=lambda _: {row["label"]: row["key"] for row in rows},
        )
        ServiceRoutesDialog._open_node_picker(editor, service)
    else:
        editor = SimpleNamespace(
            _catalog=entries, _profile_id="home", _node_dialog=None, _node_key="", _node_keys=[],
            _vars={service: SimpleNamespace(get=lambda: True) for service in services},
        )
        bulk.RouteBulkDialog._open_nodes(editor)
    options = dialog.call_args.kwargs
    assert options["auto_route_candidate_count"] == expected and options["auto_route_usable"]
    assert len(options["nodes"]) == 2
