"""One-shot quick tests waiting for a synthetic, asynchronous subscription restore."""
from types import SimpleNamespace

import pytest

from core import remote_proxy
from test_proxy_subscription_view import cache_restore as _cache_restore, setup, snapshot


cache_restore = _cache_restore


@pytest.fixture
def waiting(cache_restore, monkeypatch):
    h = cache_restore
    tab, prefix = h.tab, h.prefix
    h.latest = snapshot(h, "new")
    setup(h, h.latest)
    for proxy in (remote_proxy, h.module.remote_proxy):
        monkeypatch.setattr(proxy, "load_proxy_subscription_state", lambda: h.latest)
    tab._selected_server_names = {"synthetic"}
    tab._server_profile_map = {}
    tab._proxy_latency_target_generation = 0
    tab.after_idle = h.callbacks.append
    tab.after = lambda _delay, callback: h.callbacks.append(callback)
    h.button = {"text": "取消检测", "state": "disabled"}
    setattr(tab, prefix + "_quality_cancel_button", SimpleNamespace(configure=h.button.update, cget=h.button.get))
    for name in ("quality_cancel_event", "latency_cancel_event"):
        setattr(tab, prefix + "_" + name, None)
    setattr(tab, prefix + "_periodic_update_running", False)
    setattr(tab, prefix + "_subscription_nodes", tab.current_nodes)
    h.method = "_measure" + prefix + "_subscription_latencies"
    h.measure = getattr(tab, h.method)
    h.cancel = tab._cancel_proxy_subscription_quality if prefix else tab._cancel_subscription_test
    h.resumed = []

    def capture(**kwargs):
        assert not h.worker and tab.current_nodes == h.cached.nodes
        h.resumed.append(kwargs)

    def read():
        assert len(h.threads) == 1 and not h.loaded
        monkeypatch.setattr(tab, h.method, capture)
        h.run_worker()
        assert not h.resumed

    h.read = read
    return h


@pytest.mark.parametrize("replace", [False, True])
def test_latest_click_runs_once_after_render(waiting, replace):
    h = waiting
    h.measure(all_nodes=True)
    if replace:
        h.measure(missing_only=True)
    assert h.button["text"] == "取消等待" and h.button["state"] == "normal"
    h.read()
    h.callbacks.append(h.callbacks[0])  # Replay delivery must not run a second batch.
    h.drain_callbacks()
    assert h.resumed == [dict(all_nodes=not replace, missing_only=replace, _restored=True)]
    assert not h.threads and h.button["state"] == "disabled"


def test_cancel_wait_does_not_cancel_the_cache_load(waiting):
    h = waiting
    h.measure(missing_only=True)
    h.read()
    h.cancel()
    h.drain_callbacks()
    assert h.loaded and not h.resumed
    assert h.button["state"] == "disabled" and h.button["text"] != "取消等待"


@pytest.mark.parametrize("reason", ["background", "busy", "read_error", "new_commit", "timer"])
def test_late_finish_cannot_revive_a_superseded_test(waiting, reason, monkeypatch):
    from ui import subscription_view

    h = waiting
    h.measure(missing_only=True)
    h.read()
    if reason == "background":
        monkeypatch.setattr(subscription_view, "is_active_tab", lambda _tab: False)
    elif reason == "busy":
        setattr(h.tab, h.prefix + "_busy", True)
    elif reason == "read_error":
        def failed():
            raise OSError("synthetic unavailable cache")
        monkeypatch.setattr(h.module.remote_proxy, "load_proxy_subscription_state", failed)
    elif reason == "new_commit":
        subscription_view.mark_displayed_cache(h.tab, h.latest["profiles"], "a", h.cached)
    else:
        setattr(h.tab, h.prefix + "_periodic_update_running", True)
    h.drain_callbacks()
    assert not h.resumed and h.button["state"] == "disabled"


def test_filter_scope_cannot_follow_a_different_node_list(waiting):
    h = waiting
    h.measure()
    h.read()
    h.drain_callbacks()
    assert not h.resumed and h.button["state"] == "disabled"


@pytest.mark.parametrize("change", ["empty", "error", "draft", "profile", "version", "generation"])
def test_invalidated_request_never_starts_a_probe(waiting, change):
    h = waiting
    h.measure(all_nodes=True)
    if change == "empty":
        h.cached = None
    elif change == "error":
        def fail(_state):
            raise OSError("synthetic cache failure")
        h.module.remote_proxy.load_cached_proxy_subscription = fail
    h.read()
    if change == "draft":
        setattr(h.tab, h.prefix + "_subscription_profile_blocks_automatic_refresh", lambda: True)
    elif change == "profile":
        setattr(h.tab, "_current" + h.prefix + "_subscription_profile_id", lambda: "other")
    elif change == "version":
        h.latest = snapshot(h, "even-newer")
    elif change == "generation":
        setattr(h.tab, h.generation_attr, getattr(h.tab, h.generation_attr) + 1)
    h.drain_callbacks()
    assert not h.resumed and not h.threads
    assert h.button["state"] == "disabled"


@pytest.mark.parametrize("cache_restore", ["ssh"], indirect=True)
@pytest.mark.parametrize("change", ["roundtrip", "address"])
def test_ssh_wait_is_bound_to_the_original_endpoints(waiting, change):
    h = waiting
    h.measure(missing_only=True)
    h.read()
    if change == "roundtrip":
        for name in ("another", "synthetic"):
            h.tab._selected_server_names = {name}
            h.tab._sync_proxy_latency_target_context({name}, repaint=False)
    else:
        h.tab._server_profile_map["synthetic"] = SimpleNamespace(host="changed.example.invalid")
    h.drain_callbacks()
    assert not h.resumed and h.button["state"] == "disabled"
