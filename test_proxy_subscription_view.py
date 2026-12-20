"""A shared subscription can change in place without changing its profile id."""
from types import SimpleNamespace

import pytest

from test_proxy_cache_restore_async import cache_restore as _cache_restore
from ui import subscription_view


cache_restore = _cache_restore


def snapshot(harness, revision):
    profile = dict(harness.state, id="a", cache_revision=revision, source_revision="source")
    return dict(profile, profiles={"a": profile}, active_profile_id="a")


def setup(harness, state):
    tab, prefix = harness.tab, harness.prefix
    setattr(tab, prefix + "_saved_subscription_loaded", True)
    setattr(tab, prefix + "_busy", False)
    tab._ssh_busy = False
    tab._require_selected_servers = lambda _: ["synthetic"]
    tab._selected_server_names = {"synthetic"}
    tab._server_profile_map = {}
    setattr(tab, "_current" + prefix + "_subscription_profile_id", lambda: "a")
    setattr(tab, "_refresh" + prefix + "_subscription_profile_options", lambda *_: None)
    setattr(tab, "_apply" + prefix + "_subscription_profile_inputs", lambda *_: None)
    setattr(tab, prefix + "_subscription_profile_blocks_automatic_refresh", lambda: False)
    harness.module.remote_proxy.load_proxy_subscription_state = lambda: state
    subscription_view.mark_snapshot(tab, snapshot(harness, "old"))
    return tab._sync_shared_subscription_profile if not prefix else tab._sync_shared_proxy_subscription_profile


def test_same_id_reload_once_and_never_test_while_old_rows_are_visible(cache_restore):
    h = cache_restore
    state = snapshot(h, "new")
    sync = setup(h, state)
    assert sync() is True
    assert getattr(h.tab, h.generation_attr) == 13 and len(h.threads) == 1
    assert not sync()
    assert not h.loaded
    measure = h.tab._measure_subscription_latencies if not h.prefix else h.tab._measure_proxy_subscription_latencies
    measure(all_nodes=True)
    assert "正在同步" in h.status[-1][0] and len(h.threads) == 1
    started = []
    setattr(h.tab, "_measure" + h.prefix + "_subscription_latencies", lambda **opts: started.append(opts))
    h.run_worker()
    assert not started
    h.drain_callbacks()
    assert len(started) == 1 and started[0]["all_nodes"]
    assert h.loaded == [(h.cached.nodes, "restored-node")]
    assert not sync() and not h.threads
    state["profiles"]["a"].update(selected_node_key="other", updated_at="new time", node_latencies={"k": {}})
    assert not sync() and not h.threads


def test_advanced_checks_wait_for_cache_before_using_a_filtered_group(cache_restore):
    h = cache_restore
    sync = setup(h, snapshot(h, "new"))
    assert sync()
    check_quality = getattr(h.tab, "_measure" + h.prefix + "_subscription_qualities")
    check_quality(nodes=h.cached.nodes)
    assert "正在加载" in h.status[-1][0]
    if not h.prefix:
        h.tab._verify_subscription_stability()
        assert "正在加载" in h.status[-1][0]
    assert len(h.threads) == 1
    h.run_worker()
    h.drain_callbacks()
    assert not h.threads


@pytest.mark.parametrize("reason", ["busy", "draft", "timer"])
def test_do_not_replace_a_busy_or_unsaved_editor(cache_restore, reason):
    h = cache_restore
    sync = setup(h, snapshot(h, "next"))
    if reason == "draft":
        setattr(h.tab, h.prefix + "_subscription_profile_blocks_automatic_refresh", lambda: True)
    else:
        setattr(h.tab, h.prefix + ("_busy" if reason == "busy" else "_periodic_update_running"), True)
    assert not sync() and not h.threads and not h.loaded
    assert h.tab.subscription_draft == "unsaved subscription name / URL"


def test_same_source_refresh_retains_choice_made_while_loading(cache_restore):
    h = cache_restore
    state = snapshot(h, "new")
    sync = setup(h, state)
    assert sync()
    h.cached = SimpleNamespace(nodes=("restored-node", "another"))
    h.run_worker()
    picker = SimpleNamespace(selected_key=lambda: "another")
    setattr(h.tab, h.prefix + "_subscription_picker", picker)
    h.drain_callbacks()
    assert h.loaded == [(h.cached.nodes, "another")]
    assert h.selected == [("another",)]
    state["profiles"]["a"]["source_revision"] = "replacement"
    assert subscription_view.selection_for_restore(h.tab, state, picker) == "restored-node"


def test_newer_cache_wins_over_queued_disk_load(cache_restore):
    h = cache_restore
    state = snapshot(h, "new")
    sync = setup(h, state)
    assert sync()
    h.run_worker()
    # A scheduled refresh published another version while the read was queued.
    state["profiles"]["a"]["cache_revision"] = "newest"
    result = SimpleNamespace(committed_cache_revision="newest")
    subscription_view.mark_displayed_cache(h.tab, state["profiles"], "a", result)
    h.drain_callbacks()
    assert not h.loaded and not sync() and not h.threads


def test_failed_shared_reload_preserves_view_and_can_be_retried(cache_restore):
    h = cache_restore
    sync = setup(h, snapshot(h, "new"))
    h.cached = None
    assert sync()
    h.run_worker()
    h.drain_callbacks()
    assert not h.loaded and h.tab.current_nodes == ("current-node",)
    assert sync() and len(h.threads) == 1


def test_cache_appearing_after_initial_empty_profile_and_legacy_timestamp_change(cache_restore):
    h = cache_restore
    state = snapshot(h, "new")
    sync = setup(h, state)
    del state["profiles"]["a"]["cache_revision"]
    del state["profiles"]["a"]["source_revision"]
    subscription_view.mark_snapshot(h.tab, {"active_profile_id": "a", "profiles": {"a": {"id": "a"}}})
    assert sync()
    h.run_worker()
    h.drain_callbacks()
    assert not sync()
    state["profiles"]["a"]["last_fetched_at"] = "2026-12-01T01:23:45+00:00"
    assert sync()
