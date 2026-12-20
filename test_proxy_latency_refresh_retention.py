"""Refreshes must not turn completed measurements back into untested rows."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import remote_proxy, subscription_auto_refresh as worker
from test_proxy_cache_restore_async import cache_restore as _cache_restore
from test_subscription_auto_refresh import timer as _timer
from test_subscription_fetch_async import fetch_task as _fetch_task, _install_thread


cache_restore = _cache_restore
fetch_task = _fetch_task
timer = _timer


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


def test_timer_rename_respects_displayed_profile_and_keeps_ssh_isolated(timer, monkeypatch):
    from ui import subscription_view

    tab = timer.tab
    old = node(1)
    renamed = replace(old, node=dict(old.node, name="renamed"))
    old_key, live = measurement(old)
    key, _ = measurement(renamed)
    local = {"ok": True, "latency_ms": 90, "measured_at": live.measured_at}
    profile = {"id": "a", "url": "https://example.test/a", "source_revision": "one",
               "cache_revision": "new", "node_latencies": {key: local}}
    state = {"profiles": {"a": profile, "b": {"id": "b"}}, "active_profile_id": "b"}
    subscription_view.mark_displayed_cache(tab, {"a": dict(profile, cache_revision="old")}, "a", None)
    setattr(tab, timer.prefix + "latency_results", {old_key: live})
    if timer.kind == "ssh":
        set_source(tab)
        tab._proxy_subscription_nodes = (old,)
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_a, **_kw: {
        "results": {"a": SimpleNamespace(nodes=(renamed,))},
        "result_sources": {"a": worker.subscription_source_identity("a", profile)},
    })
    timer.start()
    values = getattr(tab, timer.prefix + "latency_results")
    assert set(values) == {key}
    assert remote_proxy.proxy_node_latency_measured_at(values[key]) == live.measured_at
    assert remote_proxy.proxy_node_latency_ms(values[key]) == (12 if timer.kind == "ssh" else 90)
    assert tab._displayed_subscription_cache == ("a", "one", "new")


@pytest.mark.parametrize("change", ["profile", "source", "fallback", "empty", "same_source"])
def test_timer_same_node_key_only_retains_live_measurements_from_same_source(timer, monkeypatch, change):
    from ui import subscription_view

    tab = timer.tab
    item = node(1)
    key, live = measurement(item)
    other_key, _ = measurement(node(2))
    previous_id = "b" if change == "profile" else "a"
    previous = {
        "id": previous_id, "source_revision": "old" if change == "source" else "current",
        "cache_revision": "old-cache",
    }
    if change in ("fallback", "empty"):
        # A failed download already displayed the new URL's revision while
        # the actual nodes and their measurements still came from the old URL.
        previous["cache_source_revision"] = "old"
    subscription_view.mark_displayed_cache(tab, {previous_id: previous}, previous_id, None)
    setattr(tab, timer.prefix + "latency_results", {key: live})
    setattr(tab, timer.prefix + "quality_results", {key: {"ok": True, "quality_score": 95}})
    setattr(tab, timer.prefix + "prefer_quality_sort", True)
    if timer.kind == "ssh":
        set_source(tab)
        tab._proxy_subscription_nodes = (item,)

    profile = {
        "id": "a", "url": "https://example.test/current", "source_revision": "current",
        "cache_source_revision": "current", "cache_revision": "new-cache",
    }
    if change != "empty":
        profile["node_latencies"] = {key: {"ok": True, "latency_ms": 90, "measured_at": live.measured_at}}
        profile["node_qualities"] = {key: {"ok": True, "quality_score": 70}, other_key: {"ok": True}}
    state = {"profiles": {"a": profile, "b": {"id": "b"}}, "active_profile_id": "b"}
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_a, **_kw: {
        "results": {"a": SimpleNamespace(nodes=(item,))},
        "result_sources": {"a": worker.subscription_source_identity("a", profile)},
    })
    timer.start()
    assert tab._displayed_subscription_cache == ("a", "current", "new-cache")
    latencies = getattr(tab, timer.prefix + "latency_results")
    qualities = getattr(tab, timer.prefix + "quality_results")
    assert getattr(tab, timer.prefix + "prefer_quality_sort") is (change != "empty")
    if change == "same_source":
        assert latencies[key] is live and qualities[key]["quality_score"] == 95
        return
    if change == "empty":
        assert not qualities
    else:
        assert set(qualities) == {key} and qualities[key]["quality_score"] == 70
    if timer.kind == "ssh":
        assert not latencies and tab._proxy_latency_server_count == 0
    elif change == "empty":
        assert not latencies
    else:
        assert set(latencies) == {key} and latencies[key]["latency_ms"] == 90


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


def test_cancelled_retry_keeps_fresh_cached_verdicts_without_renewing_timestamps(monkeypatch, tmp_path):
    monkeypatch.setattr(remote_proxy, "STORAGE_DIR", tmp_path)
    remote_proxy.clear_proxy_subscription_state_cache()
    try:
        profile = remote_proxy.save_proxy_subscription_profile("synthetic", "https://a.example.test/sub")
        previous = {
            "good": remote_proxy.ProxyNodeLatencyResult("good", True, latency_ms=42),
            "bad": remote_proxy.ProxyNodeLatencyResult("bad", False, detail="refused"),
            "stale": remote_proxy.ProxyNodeLatencyResult("stale", True, 21, measured_at="2000-01-01T00:00:00Z"),
        }
        remote_proxy.save_proxy_subscription_latencies(previous, profile_id=profile["id"])
        retry = {k: remote_proxy.ProxyNodeLatencyResult(k, False, cancelled=True) for k in (*previous, "new")}
        remote_proxy.save_proxy_subscription_latencies(retry, profile_id=profile["id"], merge=True)
        remote_proxy.clear_proxy_subscription_state_cache()
        restored = remote_proxy.load_proxy_subscription_latencies()
        assert restored["good"]["latency_ms"] == 42
        assert remote_proxy.proxy_node_latency_explicitly_unreachable(restored["bad"])
        for key in ("good", "bad"):
            assert restored[key]["measured_at"] == previous[key].measured_at
        assert restored["stale"]["cancelled"] and restored["new"]["cancelled"]
    finally:
        remote_proxy.clear_proxy_subscription_state_cache()


@pytest.mark.parametrize("case", ["unchanged", "ssh_endpoint_changed", "dirty", "superseded"])
def test_saved_refresh_limits_measurements_to_verified_nodes_and_source(timer, monkeypatch, case):
    from ui import subscription_view

    tab = timer.tab
    items = (node(1), node(2), node(3), node(4))
    kept, live = measurement(items[0])
    restored, _ = measurement(items[1])
    invalid, _ = measurement(items[2])
    another, _ = measurement(items[3])
    removed, old = measurement(node(5))
    existing = {kept: live, removed: old}
    latency_attr = timer.prefix + "latency_results"
    setattr(tab, latency_attr, existing)
    if timer.kind == "ssh":
        set_source(tab)
        if case == "ssh_endpoint_changed":
            tab._server_profile_map["synthetic-server"] = SimpleNamespace(host="changed.example.test")
    timer.calls.dirty = case == "dirty"
    saved = {
        "a": {"id": "a", "url": "https://example.test/a", "cache_revision": "first", "node_latencies": {
            kept: {"ok": True, "latency_ms": 90},
            restored: {"ok": True, "latency_ms": 21},
            invalid: {"ok": True, "latency_ms": -1},
        }},
        "b": {"id": "b", "node_latencies": {another: {"ok": True, "latency_ms": 30}}},
    }
    identity = worker.subscription_source_identity("a", saved["a"])
    if case == "superseded":
        saved["a"]["cache_revision"] = "newer"
    state = {"profiles": saved, "active_profile_id": "b", "node_latencies": saved["b"]["node_latencies"]}
    result = SimpleNamespace(nodes=items)
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_a, **_kw: {
        "results": {"a": result}, "result_sources": {"a": identity},
    })
    marks = []
    monkeypatch.setattr(subscription_view, "mark_displayed_cache", lambda *args: marks.append(args))
    timer.start()
    displayed = getattr(tab, latency_attr)
    assert timer.calls.delays[-1] == (60000 if case == "superseded" else 30 * 60000)
    assert timer.calls.busy[-1] is False
    if case in ("dirty", "superseded"):
        assert not timer.calls.nodes and not marks
        assert displayed is existing and removed in displayed
        return
    assert timer.calls.nodes == [((items,), {"preserve_key": "selected"})]
    assert marks == [(tab, saved, "a", result)]
    if timer.kind == "local":
        assert set(displayed) == {kept, restored}
        assert displayed[kept] is live and displayed[restored]["latency_ms"] == 21
    elif case == "ssh_endpoint_changed":
        assert not displayed and tab._proxy_latency_server_count == 0
    else:
        assert displayed == {kept: live} and tab._proxy_latency_server_count == 1
    assert saved["a"]["node_latencies"][kept]["latency_ms"] == 90
