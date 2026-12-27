"""Quick UI tests use synthetic nodes and never start a proxy or contact a host."""
import threading
from types import SimpleNamespace

import pytest

from core import local_proxy, remote_proxy
from ui.tabs import local_proxy_tab as module
from ui.widgets.proxy_node_picker import ProxyNodePicker
from ui.theme import COLORS


class InlineThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


def node(number, transport="trojan"):
    return remote_proxy.ProxySubscriptionNode(
        index=number,
        node={"name": f"synthetic-{number}", "type": transport,
              "server": "127.0.0.1", "port": 18000 + number, "password": "synthetic"},
    )


def result(item, *, cancelled=False):
    return remote_proxy.ProxyNodeLatencyResult(
        remote_proxy.proxy_subscription_node_key(item), not cancelled,
        latency_ms=None if cancelled else 12, cancelled=cancelled,
    )


@pytest.fixture
def quick_tab(monkeypatch):
    tab = object.__new__(module.LocalProxyTab)
    tab._busy = False
    tab._destroyed = False
    tab._subscription_nodes = [node(1), node(2, "hysteria2"), node(3)]
    tab._latency_results = {"older-profile-result": {"ok": True, "latency_ms": 30}}
    tab._saved_subscription_load_generation = 1
    tab._subscription_batch_nodes = lambda: tab._subscription_nodes[:2]
    tab._subscription_batch_scope_label = lambda: "勾选 2 个节点"
    tab._current_subscription_profile_id = lambda: "synthetic-profile"
    tab._selected_subscription_node_key = lambda: "keep-selection"
    tab.winfo_exists = lambda: True
    tab.winfo_toplevel = lambda: object()
    calls = SimpleNamespace(status=[], busy=[], rendered=[], saved=[], queue=[], options=[], toasts=[])
    tab._set_status = lambda *args: calls.status.append(args)

    def busy(value):
        tab._busy = value
        calls.busy.append(value)

    tab._set_busy = busy
    tab._set_subscription_nodes = lambda nodes, **kw: calls.rendered.append((dict(tab._latency_results), kw))
    tab._run_on_ui_thread = calls.queue.append
    tab._quality_cancel_button = SimpleNamespace(configure=lambda **kw: None)

    def forbid(*args, **kwargs):
        pytest.fail("A quick test must not select/apply a node or start deep AI validation")

    tab._select_subscription_node_by_key = forbid
    tab._use_selected_subscription_node = forbid
    monkeypatch.setattr(local_proxy, "select_stable_local_proxy_node", forbid)
    monkeypatch.setattr(module, "show_toast", lambda *args, **kwargs: calls.toasts.append(kwargs))
    # Do not replace threading.Thread globally: the two transport groups use real
    # bounded pool workers, allowing overlap tests without any real network.
    monkeypatch.setattr(module, "threading", SimpleNamespace(
        Thread=InlineThread, Event=threading.Event, Lock=threading.Lock,
    ))
    monkeypatch.setattr(remote_proxy, "save_proxy_subscription_latencies",
                        lambda values, **kw: calls.saved.append((dict(values), kw)))

    def measure(items, **kwargs):
        calls.options.append(kwargs)
        values = {}
        for item in items:
            value = result(item)
            values[value.node_key] = value
            kwargs["progress_callback"](len(values), len(items), value)
        return values

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", measure)
    monkeypatch.setattr(local_proxy, "measure_proxy_node_data_plane_latencies", measure)
    return tab, calls


def flush(calls):
    while calls.queue:
        calls.queue.pop(0)()


@pytest.mark.parametrize("all_nodes", [False, True])
def test_quick_covers_scope_preserves_selection_and_never_enters_deep_gate(quick_tab, all_nodes):
    tab, calls = quick_tab
    tab._measure_subscription_latencies(all_nodes=all_nodes)
    assert tab._busy  # UI owns the terminal transition, not a background worker.
    flush(calls)
    scope = tab._subscription_nodes if all_nodes else tab._subscription_nodes[:2]
    expected = {remote_proxy.proxy_subscription_node_key(item) for item in scope}
    assert set(tab._latency_results) == expected | {"older-profile-result"}
    assert calls.saved == [({key: tab._latency_results[key] for key in expected},
                            {"profile_id": "synthetic-profile", "merge": True})]
    assert calls.busy == [True, False]
    assert tab._latency_cancel_event is None
    assert calls.rendered[-1][1] == {"preserve_key": "keep-selection"}
    assert len(calls.options) == 2
    assert all(kw["quick"] and kw["attempts"] == 1 for kw in calls.options)
    assert sorted(kw["max_workers"] for kw in calls.options) == [16, 32]
    assert f"结果 {len(scope)}/{len(scope)}" in calls.status[-1][0]
    assert calls.toasts[-1] == {"severity": "success", "title": "快测已结束"}


def test_fill_gaps_skips_completed_verdicts_even_when_unreachable(quick_tab):
    tab, calls = quick_tab
    a, b, c = tab._subscription_nodes
    ka, kb, kc = map(remote_proxy.proxy_subscription_node_key, (a, b, c))
    good = result(a)
    bad = remote_proxy.ProxyNodeLatencyResult(kb, False, detail="connection refused")
    tab._latency_results = {ka: good, kb: bad}
    tab._subscription_nodes.append(c)
    tab._measure_subscription_latencies(missing_only=True)
    flush(calls)
    assert list(calls.saved[0][0]) == [kc]  # Outside the current filter, exactly once.
    assert tab._latency_results[ka] is good and tab._latency_results[kb] is bad
    tab._measure_subscription_latencies(missing_only=True)
    assert len(calls.saved) == 1 and calls.busy == [True, False]
    assert "无需补测" in calls.status[-1][0]


@pytest.mark.parametrize("previous", [
    {"ok": False, "measured_at": "2000-01-01T00:00:00Z"},
    {"ok": True, "latency_ms": -2},
    {"ok": False, "cancelled": True},
    {"ok": False, "incomplete": True},
])
def test_fill_gaps_includes_interrupted_expired_invalid_and_both_transports(quick_tab, previous):
    tab, calls = quick_tab
    tab._latency_results = {remote_proxy.proxy_subscription_node_key(item): previous for item in tab._subscription_nodes}
    tab._measure_subscription_latencies(missing_only=True)
    flush(calls)
    assert len(calls.options) == 2 and len(calls.saved[0][0]) == 3
    assert all(value.ok for value in tab._latency_results.values())


def test_tcp_and_https_groups_overlap(quick_tab, monkeypatch):
    tab, calls = quick_tab
    barrier = threading.Barrier(2)

    def measure(items, **kwargs):
        barrier.wait(timeout=2)
        return {remote_proxy.proxy_subscription_node_key(item): result(item) for item in items}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", measure)
    monkeypatch.setattr(local_proxy, "measure_proxy_node_data_plane_latencies", measure)
    tab._measure_subscription_latencies()
    flush(calls)
    assert all(remote_proxy.proxy_node_latency_ok(tab._latency_results[remote_proxy.proxy_subscription_node_key(item)])
               for item in tab._subscription_nodes[:2])


def test_failed_first_group_submission_does_not_skip_the_other_transport(quick_tab, monkeypatch):
    tab, calls = quick_tab

    class RejectFirstGroup(module.ThreadPoolExecutor):
        rejected = False

        def submit(self, *args, **kwargs):
            if not self.rejected:
                self.rejected = True
                raise RuntimeError("synthetic submit failure")
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(module, "ThreadPoolExecutor", RejectFirstGroup)
    tab._measure_subscription_latencies()
    flush(calls)
    tcp, https, unchecked = map(remote_proxy.proxy_subscription_node_key, tab._subscription_nodes)
    saved = calls.saved[0][0]
    assert saved[tcp].incomplete and "synthetic submit failure" in saved[tcp].detail
    assert saved[https].ok and unchecked not in saved
    assert "可连 1，失败 0，取消 0，未完成 1" in calls.status[-1][0]
    assert calls.status[-1][1] == "warning" and not tab._busy


def test_cancel_before_worker_start_does_not_call_either_detector(quick_tab, monkeypatch):
    tab, calls = quick_tab
    pending = []

    class DeferredThread(InlineThread):
        def start(self):
            pending.append(self.target)

    monkeypatch.setattr(module.threading, "Thread", DeferredThread)
    tab._measure_subscription_latencies(all_nodes=True)
    tab._cancel_subscription_test()
    pending.pop()()
    flush(calls)
    assert not calls.options and not tab._busy
    saved = calls.saved[0][0]
    assert len(saved) == 3 and all(value.cancelled for value in saved.values())
    assert calls.toasts[-1]["title"] == "快测已取消"


@pytest.mark.parametrize("ok", [True, False])
def test_cancel_retry_keeps_fresh_verdict_during_progress_and_only_refills_gap(quick_tab, monkeypatch, ok):
    tab, calls = quick_tab
    tab._subscription_nodes = tab._subscription_nodes[::2]  # One transport, deterministic first progress.
    first, last = map(remote_proxy.proxy_subscription_node_key, tab._subscription_nodes)
    previous = remote_proxy.ProxyNodeLatencyResult(first, ok, latency_ms=42 if ok else None)
    tab._latency_results = {first: previous}

    def cancel(items, **kwargs):
        kwargs["cancel_event"].set()
        kwargs["progress_callback"](1, len(items), result(items[0], cancelled=True))
        return {}  # The UI also fills a cancellation for the missing last node.

    with monkeypatch.context() as patch:
        patch.setattr(remote_proxy, "measure_proxy_node_latencies", cancel)
        patch.setattr(tab, "_run_on_ui_thread", lambda callback: callback())
        tab._measure_subscription_latencies(all_nodes=True)

    assert len(calls.rendered) >= 2
    assert all(snapshot[first] is previous for snapshot, _ in calls.rendered)
    assert tab._latency_results[last].cancelled
    assert "可连 0，失败 0，取消 2" in calls.status[-1][0]
    tab._measure_subscription_latencies(missing_only=True)
    flush(calls)
    assert set(calls.saved[-1][0]) == {last}
    assert tab._latency_results[first] is previous and tab._latency_results[last].ok


def test_progress_survives_group_exception_and_missing_nodes_have_terminal_results(quick_tab, monkeypatch):
    tab, calls = quick_tab

    def partial(items, **kwargs):
        kwargs["progress_callback"](1, len(items), result(items[0]))
        raise TimeoutError()

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", partial)
    tab._measure_subscription_latencies(all_nodes=True)
    flush(calls)
    assert remote_proxy.proxy_node_latency_ok(tab._latency_results[remote_proxy.proxy_subscription_node_key(tab._subscription_nodes[0])])
    last = tab._latency_results[remote_proxy.proxy_subscription_node_key(tab._subscription_nodes[2])]
    assert not last.ok and "TimeoutError" in last.detail
    assert remote_proxy.proxy_node_latency_incomplete(last)
    assert not remote_proxy.proxy_node_latency_explicitly_unreachable(last)
    assert "可连 2，失败 0，取消 0，未完成 1" in calls.status[-1][0]


def test_cancel_preserves_completed_results_and_does_not_cache_remaining_as_unreachable(quick_tab, monkeypatch):
    tab, calls = quick_tab
    https_finished = threading.Event()
    measure_https = local_proxy.measure_proxy_node_data_plane_latencies

    def complete_https(items, **kwargs):
        values = measure_https(items, **kwargs)
        https_finished.set()
        return values

    def partial(items, **kwargs):
        first = result(items[0])
        kwargs["progress_callback"](1, len(items), first)
        # Cancel only after both transports have a published success, regardless
        # of which worker the scheduler started first.
        assert https_finished.wait(3)
        kwargs["cancel_event"].set()
        return {first.node_key: first}  # UI defensively fills missing cancellation.

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", partial)
    monkeypatch.setattr(local_proxy, "measure_proxy_node_data_plane_latencies", complete_https)
    tab._measure_subscription_latencies(all_nodes=True)
    flush(calls)
    first = tab._latency_results[remote_proxy.proxy_subscription_node_key(tab._subscription_nodes[0])]
    missing = tab._latency_results[remote_proxy.proxy_subscription_node_key(tab._subscription_nodes[2])]
    assert first.ok and missing.cancelled
    assert remote_proxy.proxy_node_latency_label(missing) == "已取消"
    assert not remote_proxy.proxy_node_latency_explicitly_unreachable(missing)
    assert "可连 2，失败 0，取消 1" in calls.status[-1][0]
    assert not tab._busy


def test_late_cancel_during_queued_finish_does_not_relabel_success(quick_tab):
    tab, calls = quick_tab
    tab._measure_subscription_latencies()
    assert calls.saved and tab._busy
    tab._cancel_subscription_test()
    flush(calls)
    assert calls.toasts[-1] == {"severity": "success", "title": "快测已结束"}
    assert "快测完成" in calls.status[-1][0] and "取消 0" in calls.status[-1][0]


@pytest.mark.parametrize("action", ["quick", "stability", "quality"])
def test_source_changed_after_save_before_ui_finish_rejects_old_results(quick_tab, monkeypatch, action):
    tab, calls = quick_tab
    profile_id = tab._current_subscription_profile_id()
    profile = {"id": profile_id, "source_revision": "revA", "cache_revision": "cacheA"}
    state = {"active_profile_id": profile_id, "profiles": {profile_id: profile}}
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    module.subscription_view.mark_snapshot(tab, state)
    tab._sync_shared_subscription_profile = lambda: False
    tab._quality_results = {}
    tab._subscription_nodes = tab._subscription_nodes[:1]
    item = tab._subscription_nodes[0]
    key = remote_proxy.proxy_subscription_node_key(item)
    tab._subscription_picker = SimpleNamespace(selected_item=lambda: item)

    if action == "quick":
        tab._measure_subscription_latencies(all_nodes=True)
        tab._cancel_subscription_test()  # Late click after the worker already saved.
    elif action == "stability":
        rounds = local_proxy.LOCAL_PROXY_DEEP_PROBE_ROUNDS
        stable = SimpleNamespace(stable=True, deep_transport_ok=True, codex_compact_ok=True,
                                 deep_transport_attempts=rounds, deep_transport_successes=rounds)
        monkeypatch.setattr(local_proxy, "select_stable_local_proxy_node",
                            lambda *args, **kwargs: (item, {key: stable}))
        monkeypatch.setattr(remote_proxy, "proxy_subscription_node_auto_selectable", lambda *_: True)
        tab._verify_subscription_stability(all_nodes=True)
    else:
        settings = SimpleNamespace(enabled_services=lambda: ["netcoffee"])
        monkeypatch.setattr(module, "network_diagnostic_settings", SimpleNamespace(load_settings=lambda: settings))
        monkeypatch.setattr(remote_proxy, "proxy_quality_effective_services", lambda *_: ["netcoffee"])
        monkeypatch.setattr(remote_proxy, "quality_source_label_from_settings", lambda *_: "synthetic")
        quality = remote_proxy.ProxyNodeQualityResult(key, True, quality_score=95)
        def assess(*args, **kwargs):
            assert kwargs["cached_quality_results"] == {}
            return {key: quality}

        monkeypatch.setattr(remote_proxy, "assess_proxy_node_qualities", assess)
        monkeypatch.setattr(remote_proxy, "best_proxy_subscription_node_for_ai_proxy", lambda *_: item)
        monkeypatch.setattr(remote_proxy, "merge_proxy_subscription_qualities",
                            lambda values, **kw: calls.saved.append((dict(values), kw)))
        tab._measure_subscription_qualities()

    assert tab._busy and calls.queue and len(calls.saved) == 1
    assert key in calls.saved[0][0]
    assert calls.saved[0][1]["expected_origin"] == (profile_id, "revA", False)
    # Another tab replaces the source. The visible profile ID and this tab's
    # generation are unchanged until the event loop processes the queued work.
    state["profiles"][profile_id] = {**profile, "source_revision": "revB"}
    flush(calls)
    assert not tab._busy and not calls.rendered
    assert key not in tab._latency_results and key not in tab._quality_results
    assert "来源已变化" in calls.status[-1][0]
    assert getattr(tab, "_latency_cancel_event", None) is None
    assert getattr(tab, "_quality_cancel_event", None) is None


def test_stability_measures_checked_alias_but_keeps_it_out_of_ai_candidates(quick_tab, monkeypatch):
    from test_ai_route_alias_policy import fixture_nodes

    tab, calls = quick_tab
    rejected, alias, allowed, tab._quality_results = fixture_nodes("label")
    tab._subscription_nodes = [alias, allowed, rejected]
    probes = []

    def verify(items, *args, **kwargs):
        probes.extend(items)
        return None, {}

    monkeypatch.setattr(local_proxy, "select_stable_local_proxy_node", verify)
    tab._verify_subscription_stability()
    flush(calls)
    assert set(calls.saved[0][0]) == {remote_proxy.proxy_subscription_node_key(item) for item in (alias, allowed)}
    assert probes == [allowed]


def test_stability_selection_race_leaves_pending_node_untouched(quick_tab, monkeypatch):
    tab, calls = quick_tab
    profile_id = tab._current_subscription_profile_id()
    profile = {"id": profile_id, "source_revision": "revA"}
    state = {"active_profile_id": profile_id, "profiles": {profile_id: profile}}
    module.subscription_view.mark_snapshot(tab, state)
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    tab._sync_shared_subscription_profile = lambda: False
    item = tab._subscription_nodes[0]
    key = remote_proxy.proxy_subscription_node_key(item)
    tab._quality_results = {}
    tab._subscription_picker = SimpleNamespace(selected_item=lambda: item)
    tab._node_text = SimpleNamespace(get=lambda *_: "", delete=lambda *_: pytest.fail("changed draft"))
    tab._use_selected_subscription_node = module.LocalProxyTab._use_selected_subscription_node.__get__(tab)
    selections = []
    tab._select_subscription_node_by_key = lambda selected: selections.append(selected) or True
    rounds = local_proxy.LOCAL_PROXY_DEEP_PROBE_ROUNDS
    stable = SimpleNamespace(stable=True, deep_transport_ok=True, codex_compact_ok=True,
                             deep_transport_attempts=rounds, deep_transport_successes=rounds)
    monkeypatch.setattr(local_proxy, "select_stable_local_proxy_node", lambda *a, **kw: (item, {key: stable}))
    monkeypatch.setattr(remote_proxy, "proxy_subscription_node_auto_selectable", lambda *_: True)

    def changed(node, **kwargs):
        assert kwargs["expected_origin"] == (profile_id, "revA", False)
        raise remote_proxy.SubscriptionSourceChangedError("订阅来源已变化")

    monkeypatch.setattr(remote_proxy, "set_proxy_subscription_selected_node", changed)
    tab._verify_subscription_stability(all_nodes=True)
    flush(calls)
    assert selections == [key, "keep-selection"]
    assert not tab._busy and "来源已变化" in calls.status[-1][0]
    assert "_generated_node_draft" not in tab.__dict__


def test_stability_skips_ai_probes_when_source_is_replaced_before_save(quick_tab, monkeypatch):
    tab, calls = quick_tab
    profile_id = tab._current_subscription_profile_id()
    profile = {"id": profile_id, "source_revision": "new", "cache_source_revision": "old"}
    module.subscription_view.mark_snapshot(tab, {"active_profile_id": profile_id, "profiles": {profile_id: profile}})
    tab._sync_shared_subscription_profile = lambda: False
    tab._quality_results = {}

    def replaced(results, **kwargs):
        assert results and kwargs["expected_origin"] == (profile_id, "new", True)
        raise remote_proxy.SubscriptionSourceChangedError("订阅来源已变化")

    monkeypatch.setattr(remote_proxy, "save_proxy_subscription_latencies", replaced)
    # The fixture forbids select_stable_local_proxy_node, including on the worker.
    tab._verify_subscription_stability(all_nodes=True)
    flush(calls)
    assert not tab._busy and not calls.rendered
    assert "来源已变化" in calls.status[-1][0]


def test_cancelled_return_map_cannot_erase_completed_streamed_result(quick_tab, monkeypatch):
    tab, calls = quick_tab
    tab._subscription_batch_nodes = lambda: tab._subscription_nodes[::2]

    def measure(items, **kwargs):
        kwargs["progress_callback"](1, len(items), result(items[0]))
        kwargs["cancel_event"].set()
        return {value.node_key: value for value in (result(item, cancelled=True) for item in items)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", measure)
    tab._measure_subscription_latencies()
    flush(calls)
    first, other, last = map(remote_proxy.proxy_subscription_node_key, tab._subscription_nodes)
    saved = calls.saved[0][0]
    assert saved[first].ok and saved[last].cancelled and other not in saved
    assert tab._latency_results[first].ok and tab._latency_results[last].cancelled
    assert calls.toasts[-1] == {"severity": "warning", "title": "快测已取消"}


@pytest.mark.parametrize("malformed", ["missing", "invalid", "wrong_key"])
def test_bad_checked_result_never_drops_valid_sibling_or_overwrites_unchecked_node(
    quick_tab, monkeypatch, malformed,
):
    tab, calls = quick_tab
    tab._subscription_batch_nodes = lambda: tab._subscription_nodes[::2]
    first, other, last = map(remote_proxy.proxy_subscription_node_key, tab._subscription_nodes)
    old = tab._latency_results[other] = result(tab._subscription_nodes[1])

    def measure(items, **kwargs):
        bad = {
            "missing": None,
            "invalid": remote_proxy.ProxyNodeLatencyResult(first, True, latency_ms=0),
            "wrong_key": remote_proxy.ProxyNodeLatencyResult(last, True, latency_ms=3),
        }[malformed]
        return {first: bad, last: result(items[-1]), other: result(tab._subscription_nodes[1], cancelled=True)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies", measure)
    tab._measure_subscription_latencies()
    flush(calls)
    saved = calls.saved[0][0]
    assert set(saved) == {first, last}
    assert saved[first].incomplete and saved[last].latency_ms == 12
    assert tab._latency_results[other] is old
    assert "可连 1，失败 0，取消 0，未完成 1" in calls.status[-1][0]


def test_no_filtered_matches_does_not_start_or_suggest_refetch(quick_tab):
    tab, calls = quick_tab
    tab._subscription_batch_nodes = lambda: []
    tab._measure_subscription_latencies()
    assert not calls.options and not calls.saved and not tab._busy
    assert "筛选" in calls.status[-1][0] and "拉取订阅" not in calls.status[-1][0]


@pytest.mark.parametrize("change", ["profile", "generation", "destroyed", "replaced"])
def test_stale_completion_does_not_overwrite_new_context(quick_tab, change):
    tab, calls = quick_tab
    tab._measure_subscription_latencies()
    tab._latency_results = {"new-context": {"ok": True}}
    if change == "profile":
        tab._current_subscription_profile_id = lambda: "new-profile"
    elif change == "generation":
        tab._saved_subscription_load_generation += 1
    elif change == "destroyed":
        tab._destroyed = True
    else:
        tab._latency_cancel_event = threading.Event()
    flush(calls)
    assert tab._latency_results == {"new-context": {"ok": True}}
    assert calls.saved[0][1] == {"profile_id": "synthetic-profile", "merge": True}
    assert not calls.rendered


def test_cache_failure_keeps_results_and_unlocks(quick_tab, monkeypatch):
    tab, calls = quick_tab

    def fail(*args, **kwargs):
        raise OSError("synthetic save failure")

    monkeypatch.setattr(remote_proxy, "save_proxy_subscription_latencies", fail)
    tab._measure_subscription_latencies()
    flush(calls)
    assert len(tab._latency_results) == 3 and not tab._busy
    assert "synthetic save failure" in calls.status[-1][0]
    assert calls.status[-1][1] == "warning"


def test_test_completion_preserves_cache_results_loaded_during_measurement(quick_tab):
    tab, calls = quick_tab
    tab._measure_subscription_latencies()
    tab._latency_results["late-cache-result"] = {"ok": True, "latency_ms": 42}
    flush(calls)
    assert tab._latency_results["late-cache-result"]["latency_ms"] == 42
    assert "late-cache-result" not in calls.saved[0][0]


def test_start_failure_clears_cancel_state_and_busy(quick_tab, monkeypatch):
    tab, calls = quick_tab

    class BrokenThread(InlineThread):
        def start(self):
            raise RuntimeError("synthetic start failure")

    monkeypatch.setattr(module.threading, "Thread", BrokenThread)
    tab._measure_subscription_latencies()
    assert not tab._busy and tab._latency_cancel_event is None
    assert not calls.saved
    assert "synthetic start failure" in calls.status[-1][0]


def test_cancel_button_only_signals_task_without_early_unlock(quick_tab):
    tab, calls = quick_tab
    tab._latency_cancel_event = threading.Event()
    tab._busy = True
    tab._cancel_subscription_test()
    tab._cancel_subscription_test()
    assert tab._latency_cancel_event.is_set() and tab._busy
    assert len(calls.status) == 1


@pytest.mark.parametrize("blocked", ["busy", "empty"])
def test_no_task_when_busy_or_empty(quick_tab, blocked):
    tab, calls = quick_tab
    if blocked == "busy":
        tab._busy = True
    else:
        tab._subscription_nodes = []
    tab._measure_subscription_latencies()
    assert not calls.saved and not calls.options


def test_picker_cancellation_has_own_filter_and_is_not_a_failed_node():
    nodes = [node(1), node(2), node(3), node(4)]
    picker = object.__new__(ProxyNodePicker)
    picker._nodes = nodes
    picker._latency_results = {
        remote_proxy.proxy_subscription_node_key(nodes[0]): result(nodes[0], cancelled=True),
        remote_proxy.proxy_subscription_node_key(nodes[1]): result(nodes[1]),
        remote_proxy.proxy_subscription_node_key(nodes[2]): remote_proxy.ProxyNodeLatencyResult(
            remote_proxy.proxy_subscription_node_key(nodes[2]), False, detail="synthetic failure",
        ),
    }
    picker._quality_results = {}
    picker._node_meta = {}
    picker._metadata_version = 0
    picker._search_text = lambda: ""
    picker._region_combo = None
    picker._quality_combo = None
    picker._build_node_metadata()
    for mode, expected in [("全部", nodes), ("已取消", nodes[:1]), ("可连", nodes[1:2]),
                           ("不可连", nodes[2:3]), ("未测速", nodes[3:])]:
        picker._filter_combo = SimpleNamespace(get=lambda: mode)
        assert picker._filtered_nodes() == expected
    cancelled = picker._latency_results[remote_proxy.proxy_subscription_node_key(nodes[0])]
    assert picker._latency_color(cancelled) == COLORS["muted_soft"]
    assert picker._summary_counts["cancelled"] == 1


def test_resource_cleanup_error_is_visible_even_after_all_results_returned(quick_tab, monkeypatch):
    tab, calls = quick_tab

    def completed_then_cleanup_failure(items, **kwargs):
        for item in items:
            kwargs["progress_callback"](1, len(items), result(item))
        raise RuntimeError("synthetic temporary resource cleanup failure")

    monkeypatch.setattr(local_proxy, "measure_proxy_node_data_plane_latencies", completed_then_cleanup_failure)
    tab._measure_subscription_latencies()
    flush(calls)
    assert "synthetic temporary resource cleanup failure" in calls.status[-1][0]
    assert calls.status[-1][1] == "warning"
    assert "可连 2，失败 0，取消 0" in calls.status[-1][0]


def test_stability_saves_completed_probes_but_stops_after_core_cleanup_failure(quick_tab, monkeypatch):
    tab, calls = quick_tab
    tab._quality_results = {}

    def failed_cleanup(items, **kwargs):
        kwargs["progress_callback"](1, 1, result(items[0]))
        raise local_proxy.IsolatedMihomoCleanupError("临时内核清理失败")

    monkeypatch.setattr(local_proxy, "measure_proxy_node_data_plane_latencies", failed_cleanup)
    tab._verify_subscription_stability()
    flush(calls)
    assert not tab._busy and len(calls.saved[0][0]) == 2
    assert all(value.ok for value in calls.saved[0][0].values())
    assert calls.status[-1][1] == "warning" and "临时内核清理失败" in calls.status[-1][0]


@pytest.mark.parametrize("stages,feedback", [
    ((), "没有符合条件的候选节点"),
    (("short", "short"), "AI 短测 0/2，长传输未执行，压缩预检未执行"),
    (("short", "transfer"), "AI 短测 1/2，长传输 0/1，压缩预检未执行"),
    (("transfer", "compact"), "AI 短测 2/2，长传输 1/2，压缩预检 0/1"),
    (("skipped", "transfer"), "AI 短测 2/2，长传输 0/1，压缩预检未执行"),
])
def test_stability_failure_summary_counts_only_nodes_that_reached_each_stage(
    quick_tab, monkeypatch, stages, feedback,
):
    tab, calls = quick_tab
    tab._quality_results = {}
    verdicts = {}
    for item, stage in zip(tab._subscription_nodes, stages):
        key = remote_proxy.proxy_subscription_node_key(item)
        verdicts[key] = local_proxy.LocalProxyNodeStabilityResult(
            key, False, short_stable=stage != "short",
            deep_transport_attempts=2 if stage in {"transfer", "compact"} else 0,
            deep_transport_successes=2 if stage == "compact" else 0,
            deep_transport_ok=stage == "compact",
            codex_compact_attempts=int(stage == "compact"),
            detail="synthetic private diagnostic",
        )
    monkeypatch.setattr(local_proxy, "select_stable_local_proxy_node", lambda *_a, **_kw: (None, verdicts))
    tab._verify_subscription_stability()
    flush(calls)
    message, severity = calls.status[-1]
    assert feedback in message
    assert severity == "warning" and "已保留原选择" in message
    assert "synthetic private diagnostic" not in message


@pytest.mark.parametrize("count,interval", [(12, 0.25), (255, 0.25), (256, 1.0), (1000, 1.0)])
def test_large_batches_throttle_repaints_without_truncating_final_coverage(quick_tab, monkeypatch, count, interval):
    tab, calls = quick_tab
    tab._subscription_nodes = [node(index) for index in range(count)]
    intervals = []
    updates = []
    original = module.CoalescedProgress

    class Progress(original):
        def __init__(self, *args, **kwargs):
            intervals.append(kwargs["interval"])
            super().__init__(*args, **kwargs)

        def update(self, key, value):
            updates.append(key)
            super().update(key, value)

    monkeypatch.setattr(module, "CoalescedProgress", Progress)
    tab._measure_subscription_latencies(all_nodes=True)
    flush(calls)
    assert intervals == [interval]
    assert len(updates) == len(set(updates)) == count
    assert len(tab._latency_results) == count + 1
    assert f"结果 {count}/{count}" in calls.status[-1][0]
    assert not tab._busy
