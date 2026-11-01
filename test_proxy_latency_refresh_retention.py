"""Refreshes must not turn completed measurements back into untested rows."""

from types import SimpleNamespace

import pytest

from core import remote_proxy
from test_proxy_cache_restore_async import cache_restore as _cache_restore
from test_subscription_fetch_async import fetch_task as _fetch_task, _install_thread


cache_restore = _cache_restore
fetch_task = _fetch_task


def node(number):
    return remote_proxy.ProxySubscriptionNode(
        index=number,
        node={"name": f"synthetic-{number}", "type": "http", "server": "127.0.0.1", "port": 18000 + number},
    )


def measurement(item):
    key = remote_proxy.proxy_subscription_node_key(item)
    return key, remote_proxy.ProxyNodeLatencyResult(key, True, latency_ms=12)


def set_source(tab):
    tab._selected_server_names = {"synthetic-server"}
    tab._server_profile_map = {}
    # Older cache tests used this name for data, shadowing the actual method.
    tab.__dict__.pop("_proxy_latency_source_signature", None)
    tab._proxy_latency_target_signature = tab._proxy_latency_source_signature(tab._selected_server_names)
    tab._proxy_latency_server_count = 1


def test_late_cache_restore_keeps_results_completed_while_loading(cache_restore, monkeypatch):
    h = cache_restore
    items = (node(1), node(2))
    key, result = measurement(items[0])
    h.cached = SimpleNamespace(nodes=items)
    h.new_latencies = {}
    setattr(h.tab, f"{h.prefix}_latency_results", {})
    if h.backend == "ssh":
        set_source(h.tab)
    monkeypatch.setattr(h.module.remote_proxy, "proxy_subscription_node_key",
                        remote_proxy.proxy_subscription_node_key, raising=False)
    h.restore(h.state, 12)
    h.run_worker()
    setattr(h.tab, f"{h.prefix}_latency_results", {key: result})
    h.drain_callbacks()
    assert getattr(h.tab, f"{h.prefix}_latency_results")[key] is result


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("change_source", [False, True])
def test_ssh_fetch_retains_only_unchanged_nodes_from_same_server(fetch_task, monkeypatch, failure, change_source):
    h = fetch_task
    if h.prefix != "_proxy":
        pytest.skip("SSH source isolation; Win11 results have their own persistent cache")
    items = (node(1), node(2))
    kept_key, kept = measurement(items[0])
    removed_key, removed = measurement(node(3))
    set_source(h.tab)
    h.tab._proxy_latency_results = {kept_key: kept, removed_key: removed}
    h.tab._proxy_subscription_nodes = (items[0], node(3))
    cached = SimpleNamespace(nodes=items, proxy_warning="")
    monkeypatch.setattr(h.module.remote_proxy, "proxy_subscription_node_key",
                        remote_proxy.proxy_subscription_node_key, raising=False)
    monkeypatch.setattr(h.module.remote_proxy, "load_cached_proxy_subscription", lambda _state: cached, raising=False)
    monkeypatch.setattr(h.module.remote_proxy, "load_proxy_subscription_state", lambda: {
        "active_profile_id": "profile", "selected_node_key": kept_key,
        "profiles": {"profile": {"id": "profile", "selected_node_key": kept_key}},
    })

    def fetch(*_args, **_kwargs):
        if failure:
            raise OSError("synthetic subscription temporarily unavailable")
        return cached

    monkeypatch.setattr(h.module.remote_proxy, "fetch_proxy_subscription", fetch)
    _install_thread(monkeypatch, h)
    h.operation(show_message=False)
    h.run_task()
    if change_source:
        h.tab._selected_server_names = {"another-server"}
    h.drain()
    assert h.current_nodes == items
    assert h.tab._proxy_latency_results == ({} if change_source else {kept_key: kept})
    assert h.tab._proxy_latency_server_count == (0 if change_source else 1)


def test_latency_batch_save_merges_into_captured_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(remote_proxy, "STORAGE_DIR", tmp_path)
    remote_proxy.clear_proxy_subscription_state_cache()
    first = remote_proxy.save_proxy_subscription_profile("synthetic-a", "https://a.example.test/sub")
    second = remote_proxy.save_proxy_subscription_profile("synthetic-b", "https://b.example.test/sub")
    try:
        key_a, value_a = measurement(node(1))
        key_b, value_b = measurement(node(2))
        remote_proxy.save_proxy_subscription_latencies({key_a: value_a}, profile_id=first["id"])
        remote_proxy.save_proxy_subscription_latencies({key_b: value_b}, profile_id=first["id"], merge=True)
        state = remote_proxy.load_proxy_subscription_state()
        assert set(state["profiles"][first["id"]]["node_latencies"]) == {key_a, key_b}
        assert state["active_profile_id"] == second["id"]
        assert not state["profiles"][second["id"]]["node_latencies"]
    finally:
        remote_proxy.clear_proxy_subscription_state_cache()
