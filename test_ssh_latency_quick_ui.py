"""SSH quick-test UI contracts using in-memory nodes and no Tk/network."""
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import MethodType, SimpleNamespace

import pytest

from core import remote_proxy
from ui.tabs import ssh_tab as module


@pytest.fixture(autouse=True)
def offline_checks(monkeypatch):
    import socket

    def forbidden(*_args, **_kwargs):
        pytest.fail("SSH quick-test UI must use synthetic data only")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(remote_proxy, "_connect_ssh", forbidden)


def node(index):
    return remote_proxy.ProxySubscriptionNode(index, {
        "name": f"synthetic-{index}", "type": "http",
        "server": f"node-{index}.example.test", "port": 8080,
    })


def result(item, *, ok=True, cancelled=False):
    return remote_proxy.ProxyNodeLatencyResult(
        remote_proxy.proxy_subscription_node_key(item), ok and not cancelled,
        latency_ms=12 if ok and not cancelled else None,
        detail="已取消" if cancelled else "synthetic",
        cancelled=cancelled,
    )


class Button:
    def __init__(self):
        self.options = {}

    def configure(self, **kwargs):
        self.options.update(kwargs)


def view(monkeypatch, servers=("a",)):
    items = [node(1), node(2)]
    obj = SimpleNamespace(
        _proxy_busy=False, _ssh_busy=False, _destroyed=False,
        _proxy_subscription_nodes=items, _proxy_latency_results={}, _proxy_quality_results={},
        _proxy_latency_target_signature=None, _proxy_latency_server_count=0,
        _proxy_saved_subscription_load_generation=1, _selected_server_names=set(servers),
        _proxy_subscription_picker=object(), _proxy_quality_cancel_button=Button(),
        _proxy_quality_cancel_event=None, _proxy_latency_cancel_event=None,
        _proxy_latency_progress=None, _proxy_prefer_quality_sort=False,
    )
    for name in ("_measure_proxy_subscription_latencies", "_proxy_latency_source_signature",
                 "_sync_proxy_latency_target_context", "_measure_proxy_nodes_for_servers",
                 "_retain_proxy_subscription_latencies",
                 "_aggregate_proxy_latency_results", "_cancel_proxy_subscription_quality"):
        setattr(obj, name, MethodType(getattr(module.SSHTab, name), obj))
    obj.messages, obj.renders, obj.callbacks, obj.tasks, obj.toasts = [], [], [], [], []
    obj.severities = []
    obj.owner = threading.get_ident()
    obj._current_proxy_subscription_profile_id = lambda: "profile-a"
    obj._selected_proxy_subscription_node_key = lambda: "original-key"
    obj._require_selected_servers = lambda _: sorted(obj._selected_server_names)
    obj._format_server_target = lambda names: ",".join(names)
    obj._proxy_subscription_batch_nodes = lambda: items
    obj._proxy_subscription_batch_scope_label = lambda: "全部 2 个节点"
    obj._set_proxy_busy = lambda busy: setattr(obj, "_proxy_busy", busy)

    def status(message, *args):
        assert threading.get_ident() == obj.owner
        obj.messages.append(message)
        obj.severities.append(args[0] if args else "info")

    def render(*args, **kwargs):
        assert threading.get_ident() == obj.owner
        obj.renders.append((dict(obj._proxy_latency_results), kwargs))

    obj._set_proxy_status, obj._set_proxy_subscription_nodes = status, render
    obj._run_on_ui_thread = obj.callbacks.append
    obj.winfo_toplevel = lambda: object()

    def task(message, worker, on_done):
        obj._set_proxy_busy(True)
        obj.tasks.append((worker, on_done))
        return True

    obj._run_proxy_ssh_task = task
    monkeypatch.setattr(module, "show_toast", lambda *args, **kwargs: obj.toasts.append(kwargs))
    for name in ("_select_proxy_subscription_node_by_key", "_use_selected_proxy_subscription_node"):
        setattr(obj, name, lambda *args, **kwargs: pytest.fail("quick tests must not change selection"))
    monkeypatch.setattr(remote_proxy, "save_proxy_subscription_latencies",
                        lambda *args, **kwargs: pytest.fail("remote results must not overwrite Win11 cache"))
    return obj


def complete(obj):
    worker, done = obj.tasks.pop(0)
    payload = worker()
    obj._set_proxy_busy(False)
    done({"ok": True, "result": payload})
    for callback in obj.callbacks:
        callback()
    obj.callbacks.clear()


def _display_subscription(obj, monkeypatch, *, fallback=False):
    profile = {"id": "profile-a", "source_revision": "v1", "cache_revision": "cache",
               "cache_source_revision": "v0" if fallback else "v1"}
    state = {"active_profile_id": "profile-a", "profiles": {"profile-a": profile}}
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: state)
    module.subscription_view.mark_snapshot(obj, state)
    obj._sync_shared_proxy_subscription_profile = lambda: False
    return state


def test_ssh_quality_result_cannot_select_a_node_after_fallback_is_replaced(monkeypatch):
    tab = view(monkeypatch)
    state = _display_subscription(tab, monkeypatch, fallback=True)
    item = tab._proxy_subscription_nodes[0]
    key = remote_proxy.proxy_subscription_node_key(item)
    tab.winfo_exists = lambda: True
    tab._proxy_subscription_quality_scope = lambda *_: ([item], "synthetic")
    settings = SimpleNamespace(enabled_services=lambda: ["netcoffee"])
    monkeypatch.setattr(module, "network_diagnostic_settings", SimpleNamespace(load_settings=lambda: settings))
    monkeypatch.setattr(module, "threading", SimpleNamespace(
        Thread=lambda target, **kw: SimpleNamespace(start=target), Event=threading.Event,
    ))
    monkeypatch.setattr(remote_proxy, "proxy_quality_effective_services", lambda *_: ["netcoffee"])
    monkeypatch.setattr(remote_proxy, "quality_source_label_from_settings", lambda *_: "synthetic")
    quality = remote_proxy.ProxyNodeQualityResult(key, True, quality_score=95)

    def assess(*args, **kwargs):
        assert kwargs["cached_quality_results"] == {}
        return {key: quality}

    monkeypatch.setattr(remote_proxy, "assess_proxy_node_qualities", assess)
    monkeypatch.setattr(remote_proxy, "best_proxy_subscription_node_for_ai_proxy", lambda *_: item)
    saved = []
    monkeypatch.setattr(remote_proxy, "merge_proxy_subscription_qualities",
                        lambda values, **kw: saved.append((dict(values), kw)))
    module.SSHTab._measure_proxy_subscription_qualities(tab)
    assert tab._proxy_busy and key in saved[0][0]
    assert saved[0][1]["expected_origin"] == ("profile-a", "v1", True)
    state["profiles"]["profile-a"]["cache_source_revision"] = "v1"
    for callback in tab.callbacks:
        callback()
    assert not tab._proxy_busy and tab._proxy_quality_cancel_event is None
    assert not tab._proxy_quality_results and not tab.renders
    assert "来源已变化" in tab.messages[-1]


def _partial_before_rename(monkeypatch):
    obj = view(monkeypatch, ("a", "b"))
    obj._server_profile_map = {"a": SimpleNamespace(host="a.example.test", port=22, username="synthetic")}
    _display_subscription(obj, monkeypatch)
    old = obj._proxy_subscription_nodes[0]
    obj._proxy_subscription_nodes = [old]
    earlier = replace(result(old), measured_at=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat())
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda name, items, **kwargs: {earlier.node_key: earlier} if name == "a" else {})
    obj._measure_proxy_subscription_latencies(all_nodes=True)
    complete(obj)
    assert obj._proxy_latency_results[earlier.node_key].partial_coverage
    renamed = replace(old, node=dict(old.node, name="synthetic-renamed"))
    return obj, earlier, renamed, {"id": "profile-a", "source_revision": "v1"}


def test_rename_preserves_ssh_verdict_timestamp_and_retries_only_missing_host(monkeypatch):
    obj, earlier, renamed, profile = _partial_before_rename(monkeypatch)
    key = remote_proxy.proxy_subscription_node_key(renamed)
    assert key != earlier.node_key
    obj._retain_proxy_subscription_latencies([renamed], profile=profile)
    obj._proxy_subscription_nodes = [renamed]
    assert set(obj._proxy_latency_results) == {key}
    retained = obj._proxy_latency_results[key]
    assert retained.node_key == key and retained.partial_coverage
    assert retained.measured_at == earlier.measured_at
    assert dict(retained.server_results) == {"a": replace(earlier, node_key=key)}
    calls = []
    later = replace(result(renamed), latency_ms=36)

    def retry(name, items, **kwargs):
        calls.append((name, tuple(items)))
        return {key: later}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert calls == [("b", (renamed,))]
    final = obj._proxy_latency_results[key]
    assert final.latency_ms == 24 and not final.partial_coverage
    assert final.measured_at == earlier.measured_at
    assert dict(final.server_results) == {"a": replace(earlier, node_key=key), "b": later}


@pytest.mark.parametrize("change", [
    "unknown", "no_snapshot", "subscription", "source", "servers", "endpoint", "port",
    "fallback_before", "fallback_now",
])
def test_rename_cannot_transfer_ssh_results_across_unknown_or_changed_context(monkeypatch, change):
    obj, _, renamed, profile = _partial_before_rename(monkeypatch)
    if change == "unknown":
        obj._displayed_subscription_cache = ("profile-a", "", "cache")
        profile.pop("source_revision")
    elif change == "no_snapshot":
        del obj._displayed_subscription_cache
    elif change == "fallback_before":
        module.subscription_view.mark_snapshot(obj, {
            "active_profile_id": "profile-a",
            "profiles": {"profile-a": dict(profile, cache_source_revision="unrelated")},
        })
    elif change == "fallback_now":
        profile["cache_source_revision"] = "unrelated"
    elif change == "subscription":
        profile["id"] = "profile-b"
    elif change == "source":
        profile["source_revision"] = "v2"
    elif change == "servers":
        obj._selected_server_names = {"a", "c"}
    elif change == "endpoint":
        obj._server_profile_map["a"].host = "replacement.example.test"
    elif change == "port":
        renamed = replace(renamed, node=dict(renamed.node, port=8443))
    obj._retain_proxy_subscription_latencies([renamed], profile=profile)
    assert obj._proxy_latency_results == {} and obj._proxy_latency_server_count == 0


def test_fill_gaps_rechecks_partial_node_only_and_accounts_for_changed_hosts(monkeypatch):
    obj = view(monkeypatch, ("a", "b"))
    obj._sync_proxy_latency_target_context(["a", "b"])
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "a": {k1: result(one), k2: result(two)},
        "b": {k1: result(one, ok=False), k2: result(two, cancelled=True)},
    }, 2)
    assert not obj._proxy_latency_results[k1].partial_coverage
    assert obj._proxy_latency_results[k2].ok and obj._proxy_latency_results[k2].partial_coverage
    probes = []

    def measure(name, items, **kwargs):
        probes.append((name, tuple(item.index for item in items)))
        return {value.node_key: value for value in map(result, items)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert probes == [("b", (2,))]
    assert "1 项，沿用 1 项" in obj.messages[-1]
    assert "可连 1，失败 0，取消 0，未完成 0" in obj.messages[-1]
    assert "含沿用结果共 2 项，可连 2，失败 0" in obj.messages[-1]
    assert obj.severities[-1] == obj.toasts[-1]["severity"] == "success"
    obj._measure_proxy_subscription_latencies(missing_only=True)
    assert not obj.tasks and "无需补测" in obj.messages[-1]
    obj._selected_server_names = {"new"}
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert probes[-1] == ("new", (1, 2))


def test_fill_gaps_plans_each_host_and_filters_foreign_stream_and_return_values(monkeypatch):
    obj = view(monkeypatch, ("a", "b", "c"))
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    calls = []

    def initial(name, items, **kwargs):
        if name == "a":
            return {k1: result(one, ok=False)}
        if name == "b":
            return {k2: result(two)}
        return {k1: result(one), k2: result(two)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", initial)
    obj._measure_proxy_subscription_latencies(all_nodes=True)
    complete(obj)
    first = obj._proxy_latency_results.copy()

    def retry(name, items, **kwargs):
        calls.append((name, tuple(item.index for item in items)))
        # A buggy adapter can echo the entire subscription on a partial retry.
        values = {k1: replace(result(one), latency_ms=36), k2: replace(result(two), latency_ms=36)}
        for value in values.values():
            kwargs["progress_callback"](1, 1, value)
        return values

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert sorted(calls) == [("a", (2,)), ("b", (1,))]
    assert "2 项，沿用 4 项" in obj.messages[-1] and "可连 2，失败 0" in obj.messages[-1]
    assert "3 台 ×" not in obj.messages[-1]
    assert "含沿用结果共 6 项，可连 5，失败 1" in obj.messages[-1]
    assert "a 未连通" in obj.messages[-1]
    assert obj.severities[-1] == obj.toasts[-1]["severity"] == "warning"
    assert "a 未连通" in obj._proxy_latency_results[k1].detail
    assert "未连通" not in obj._proxy_latency_results[k2].detail
    for key, ms, usable in ((k1, 24, "2/3"), (k2, 20, "3/3")):
        current = obj._proxy_latency_results[key]
        assert current.latency_ms == ms and usable in current.detail
        assert current.measured_at == first[key].measured_at
        assert not remote_proxy.proxy_node_latency_needs_test(current)


def test_successful_gap_fill_keeps_failed_host_visible_without_retrying_it(monkeypatch):
    obj = view(monkeypatch, ("source-a", "source-b"))
    obj._sync_proxy_latency_target_context(["source-a", "source-b"])
    first, second = obj._proxy_subscription_nodes
    key, other = map(remote_proxy.proxy_subscription_node_key, (first, second))
    failed = result(first, ok=False)
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "source-a": {key: failed, other: result(second)},
        "source-b": {other: result(second)},
    }, 2)
    checks = []

    def measure(name, items, **kwargs):
        checks.append((name, tuple(item.index for item in items)))
        return {key: result(first)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert checks == [("source-b", (1,))]
    assert "本次可连 1，失败 0" in obj.messages[-1]
    assert "含沿用结果共 2 项，可连 1，失败 1" in obj.messages[-1]
    assert "source-a 未连通" in obj.messages[-1]
    assert obj.severities[-1] == obj.toasts[-1]["severity"] == "warning"
    mixed = obj._proxy_latency_results[key]
    assert "1/2 可用" in mixed.detail and "source-a 未连通" in mixed.detail
    assert dict(mixed.server_results)["source-a"] is failed
    assert not remote_proxy.proxy_node_latency_needs_test(mixed)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    assert not obj.tasks and "无需补测" in obj.messages[-1]


@pytest.mark.parametrize("ok", [True, False])
def test_full_cancel_preserves_fresh_verdict_and_retry_only_fills_missing_server(monkeypatch, ok):
    obj = view(monkeypatch, ("a", "b"))
    obj._sync_proxy_latency_target_context(["a", "b"])
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    old = replace(result(one, ok=ok), measured_at=(datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat())
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "a": {k1: old, k2: result(two)}, "b": {k2: result(two)},
    }, 2)
    obj._measure_proxy_subscription_latencies(all_nodes=True)
    obj._proxy_latency_cancel_event.set()
    complete(obj)
    assert "取消 4" in obj.messages[-1]
    assert not remote_proxy.proxy_node_latency_needs_test(obj._proxy_latency_results[k2])
    assert dict(obj._proxy_latency_results[k1].server_results)["a"] is old
    calls = []

    def retry(name, items, **kwargs):
        calls.append((name, tuple(item.index for item in items)))
        return {k1: result(one, ok=ok)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert calls == [("b", (1,))]
    assert obj._proxy_latency_results[k1].measured_at == old.measured_at
    assert obj._proxy_latency_results[k1].ok is ok
    obj._measure_proxy_subscription_latencies(missing_only=True)
    assert not obj.tasks


@pytest.mark.parametrize("stamp", ["", "broken", "2001-01-01T00:00:00Z", "9999-12-31T23:59:59-08:00"])
def test_expired_or_invalid_source_cannot_borrow_another_sources_timestamp(monkeypatch, stamp):
    obj = view(monkeypatch, ("a", "b"))
    obj._sync_proxy_latency_target_context(["a", "b"])
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "a": {k1: replace(result(one), measured_at=stamp), k2: result(two, ok=False)},
        "b": {k1: result(one), k2: replace(result(two, ok=False), measured_at=stamp)},
    }, 2)
    calls = []

    def retry(name, items, **kwargs):
        calls.append((name, tuple(item.index for item in items)))
        return {value.node_key: value for value in map(result, items)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert sorted(calls) == [("a", (1,)), ("b", (2,))]
    assert all(not remote_proxy.proxy_node_latency_needs_test(value) for value in obj._proxy_latency_results.values())


def test_retry_progress_counts_only_requested_pairs_and_can_resume_a_second_cancel(monkeypatch):
    obj = view(monkeypatch, ("a", "b"))
    obj._sync_proxy_latency_target_context(["a", "b"])
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "a": {k1: result(one), k2: result(two)}, "b": {},
    }, 2)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    progress = obj._proxy_latency_progress
    updated = replace(result(one), latency_ms=24)
    progress.update(("b", k1), updated)
    obj.callbacks.pop(0)()
    assert "已返回 1/2 项" in obj.messages[-1] and "可连 1，失败 0" in obj.messages[-1]
    assert obj._proxy_latency_results[k1].latency_ms == 18
    assert obj._proxy_latency_results[k2].partial_coverage
    _, done = obj.tasks.pop()
    obj._set_proxy_busy(False)
    done({"ok": True, "result": {"results": {"b": {k1: updated, k2: result(two, cancelled=True)}}}})
    assert "可连 1，失败 0，取消 1" in obj.messages[-1]
    probes = []

    def retry(name, items, **kwargs):
        probes.append((name, tuple(item.index for item in items)))
        return {k2: result(two)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    assert probes == [("b", (2,))]
    assert all(not value.partial_coverage for value in obj._proxy_latency_results.values())


@pytest.mark.parametrize("case", ["legacy", "endpoint_changed"])
def test_missing_source_records_or_changed_ssh_endpoint_require_all_hosts(monkeypatch, case):
    obj = view(monkeypatch, ("a", "b"))
    obj._server_profile_map = {"a": SimpleNamespace(host="original.example.test")}
    obj._sync_proxy_latency_target_context(["a", "b"])
    one, two = obj._proxy_subscription_nodes
    k1, k2 = map(remote_proxy.proxy_subscription_node_key, (one, two))
    obj._proxy_latency_results = obj._aggregate_proxy_latency_results({
        "a": {k1: result(one), k2: result(two)}, "b": {k2: result(two)},
    }, 2)
    if case == "legacy":
        obj._proxy_latency_results[k1] = replace(result(one), partial_coverage=True)
    else:
        obj._server_profile_map["a"].host = "changed.example.test"
    probes = []

    def retry(name, items, **kwargs):
        probes.append((name, tuple(item.index for item in items)))
        return {value.node_key: value for value in map(result, items)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", retry)
    obj._measure_proxy_subscription_latencies(missing_only=True)
    complete(obj)
    expected = (1,) if case == "legacy" else (1, 2)
    assert sorted(probes) == [("a", expected), ("b", expected)]


def test_ui_requests_single_quick_attempt_and_keeps_selection(monkeypatch):
    obj = view(monkeypatch)
    calls = []

    def measure(name, items, **kwargs):
        calls.append((name, kwargs))
        return {value.node_key: value for value in map(result, items)}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert calls[0][1]["quick"] is True
    assert calls[0][1]["attempts"] == 1
    assert calls[0][1]["max_workers"] == 32
    assert len(obj._proxy_latency_results) == 2
    assert obj.renders[-1][1] == {"preserve_key": "original-key"}
    assert "未自动更换或保存" in obj.messages[-1]
    assert obj._proxy_latency_cancel_event is None and obj._proxy_latency_progress is None
    assert obj.toasts[-1] == {"severity": "success", "title": "快测已结束"}


def test_finished_batch_with_unreachable_nodes_has_clear_completion_feedback(monkeypatch):
    obj = view(monkeypatch)
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", lambda _name, items, **kwargs: {
        value.node_key: value for value in (result(items[0]), result(items[1], ok=False))
    })
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert len(obj._proxy_latency_results) == 2
    assert obj.toasts[-1] == {"severity": "warning", "title": "快测已结束"}


@pytest.mark.parametrize("second_source,expected", [
    ("failed", "可连 2，失败 2，取消 0，未完成 0"),
    ("missing", "可连 2，失败 0，取消 0，未完成 2"),
    ("cancelled", "可连 2，失败 0，取消 2，未完成 0"),
    ("success", "可连 4，失败 0，取消 0，未完成 0"),
])
def test_multi_server_completion_counts_each_source_even_when_all_nodes_have_a_success(
    monkeypatch, second_source, expected,
):
    obj = view(monkeypatch, servers=("a", "b"))

    def measure(name, items, **kwargs):
        if name == "b" and second_source == "missing":
            return {}
        values = [result(item, ok=name == "a" or second_source == "success",
                         cancelled=name == "b" and second_source == "cancelled") for item in items]
        return {value.node_key: value for value in values}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert len(obj._proxy_latency_results) == 2
    assert all(value.ok for value in obj._proxy_latency_results.values())
    assert expected in obj.messages[-1]
    assert "2 台 × 2 个节点" in obj.messages[-1]
    severity = "success" if second_source == "success" else "warning"
    assert obj.severities[-1] == obj.toasts[-1]["severity"] == severity


def test_invalid_latency_is_incomplete_in_both_rows_and_summary(monkeypatch):
    obj = view(monkeypatch)

    def measure(name, items, **kwargs):
        keys = [remote_proxy.proxy_subscription_node_key(item) for item in items]
        return {key: remote_proxy.ProxyNodeLatencyResult(key, True, latency_ms=0) for key in keys}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert "可连 0，失败 0，取消 0，未完成 2" in obj.messages[-1]
    assert all(value.incomplete for value in obj._proxy_latency_results.values())
    assert obj.severities[-1] == "warning"


def test_streamed_results_and_fallbacks_report_each_source_node_only_once(monkeypatch):
    obj = view(monkeypatch)
    progress = []
    nodes = [node(i) for i in range(256)]

    def measure(name, items, **kwargs):
        values = [result(item) for item in items]
        for completed, value in enumerate(values[:-1], 1):
            kwargs["progress_callback"](completed, len(items), value)
        if name == "b":
            raise TimeoutError("synthetic timeout")
        return {value.node_key: value for value in values}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    measured = obj._measure_proxy_nodes_for_servers(
        ["a", "b"], nodes, quick=True, progress_callback=lambda *args: progress.append(args),
    )
    for source in ("a", "b"):
        reports = [(done, total, value) for name, done, total, value in progress if name == source]
        expected = measured["results"][source]
        assert len(expected) == len(nodes)
        assert reports == [(i, len(nodes), value) for i, value in enumerate(expected.values(), 1)]
    last = remote_proxy.proxy_subscription_node_key(nodes[-1])
    assert measured["results"]["a"][last].ok and measured["results"]["b"][last].incomplete


def test_default_server_helper_keeps_legacy_probe_settings(monkeypatch):
    obj = view(monkeypatch)
    calls = []
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda *args, **kwargs: calls.append(kwargs) or {})
    obj._measure_proxy_nodes_for_servers(["a"])
    assert calls == [{"timeout": 3.0, "attempts": 2, "max_workers": 32}]


def test_cancel_before_remote_work_marks_every_node_and_never_connects(monkeypatch):
    obj = view(monkeypatch)
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda *args, **kwargs: pytest.fail("cancelled task must not connect"))
    obj._measure_proxy_subscription_latencies()
    obj._cancel_proxy_subscription_quality()
    assert "等待当前 SSH 建连或远端小批" in obj.messages[-1]
    assert obj._proxy_quality_cancel_button.options["state"] == "disabled"
    complete(obj)
    assert len(obj._proxy_latency_results) == 2
    assert all(remote_proxy.proxy_node_latency_cancelled(value) for value in obj._proxy_latency_results.values())
    assert all(not remote_proxy.proxy_node_latency_explicitly_unreachable(value)
               for value in obj._proxy_latency_results.values())
    assert "失败 0，取消 2" in obj.messages[-1]


def test_cancel_after_partial_batch_keeps_completed_terminal_result(monkeypatch):
    obj = view(monkeypatch)

    def measure(_name, items, **kwargs):
        first = result(items[0])
        kwargs["progress_callback"](1, len(items), first)
        kwargs["cancel_event"].set()
        return {first.node_key: first}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    values = list(obj._proxy_latency_results.values())
    assert sum(remote_proxy.proxy_node_latency_ok(value) for value in values) == 1
    assert sum(remote_proxy.proxy_node_latency_cancelled(value) for value in values) == 1
    assert "可连 1，失败 0，取消 1" in obj.messages[-1]


def test_late_cancel_after_all_servers_finished_is_not_a_cancelled_result(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda _name, items, **kwargs: {value.node_key: value for value in map(result, items)})
    obj._measure_proxy_subscription_latencies()
    worker, done = obj.tasks.pop()
    payload = worker()
    obj._cancel_proxy_subscription_quality()
    done({"ok": True, "result": payload})
    assert "可连 4，失败 0，取消 0" in obj.messages[-1]
    assert obj.toasts[-1] == {"severity": "success", "title": "快测已结束"}


def test_returned_map_cannot_reassign_keys_or_drop_streamed_measurements(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    first, second = map(result, obj._proxy_subscription_nodes)

    def measure(name, items, **kwargs):
        if name == "a":
            kwargs["progress_callback"](1, 2, first)
            return {first.node_key: result(items[0], cancelled=True), second.node_key: first}
        return {first.node_key: None, second.node_key: second}

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert "可连 2，失败 0，取消 0，未完成 2" in obj.messages[-1]
    assert all(value.ok and "1/2 可用" in value.detail for value in obj._proxy_latency_results.values())


def test_remote_failure_preserves_streamed_success_and_fills_missing(monkeypatch):
    obj = view(monkeypatch)

    def measure(_name, items, **kwargs):
        kwargs["progress_callback"](1, len(items), result(items[0]))
        raise TimeoutError()

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    values = obj._proxy_latency_results
    assert remote_proxy.proxy_node_latency_ok(values[result(obj._proxy_subscription_nodes[0]).node_key])
    other = values[result(obj._proxy_subscription_nodes[1]).node_key]
    assert not other.ok and "TimeoutError" in other.detail
    assert not remote_proxy.proxy_node_latency_cancelled(other)


def test_real_quick_entry_keeps_other_server_success_and_warns_for_ssh_failure(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    calls = []
    monkeypatch.setattr(remote_proxy, "_connect_ssh", lambda name, **kwargs: (None, name))
    monkeypatch.setattr(remote_proxy, "_build_remote_latency_command", lambda *args, **kwargs: "synthetic command")

    def execute(client, _command, **kwargs):
        calls.append(client)
        assert kwargs["log_command"] is False
        if client == "b":
            raise OSError("synthetic SSH command failure")
        nodes = json.loads(kwargs["input_data"])
        return 0, "".join(f"latency\t{item['key']}\t1\t23\t\t1\n" for item in nodes), ""

    monkeypatch.setattr(remote_proxy.ssh_manager, "execute_command_with_status", execute)
    # Exercise the real quick core entry, not a stand-in that merely raises.
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert sorted(calls) == ["a", "b"]
    assert len(obj._proxy_latency_results) == 2
    assert all(value.ok and "1/2 可用" in value.detail for value in obj._proxy_latency_results.values())
    assert obj.severities[-1] == "warning"
    assert "部分服务器失败" in obj.messages[-1]
    assert "b: synthetic SSH command failure" in obj.messages[-1]
    assert obj._proxy_latency_cancel_event is None and not obj._proxy_busy


def test_executor_failure_keeps_streamed_results_and_marks_remaining_nodes(monkeypatch):
    obj = view(monkeypatch)

    def measure(_name, items, **kwargs):
        first = result(items[0])
        kwargs["progress_callback"](1, len(items), first)
        return {first.node_key: first}

    def failed_executor(names, action):
        action(names[0])
        raise RuntimeError("synthetic executor failure")

    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    monkeypatch.setattr(module, "_run_parallel_server_actions", failed_executor)
    obj._measure_proxy_subscription_latencies()
    complete(obj)
    assert len(obj._proxy_latency_results) == 2
    assert sum(value.ok for value in obj._proxy_latency_results.values()) == 1
    assert "失败 0，取消 0，未完成 1" in obj.messages[-1] and "synthetic executor failure" in obj.messages[-1]
    assert sum(remote_proxy.proxy_node_latency_incomplete(value) for value in obj._proxy_latency_results.values()) == 1


def test_partial_submit_failure_only_marks_rejected_server_incomplete(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b", "c"))
    calls = []

    class RejectOne(module.ThreadPoolExecutor):
        def submit(self, action, name):
            if name == "b":
                raise RuntimeError("synthetic submit failure")
            return super().submit(action, name)

    def measure(name, items, **_kwargs):
        calls.append(name)
        return {value.node_key: value for value in map(result, items)}

    monkeypatch.setattr(module, "ThreadPoolExecutor", RejectOne)
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server", measure)
    payload = obj._measure_proxy_nodes_for_servers(["a", "b", "c"], quick=True)
    assert sorted(calls) == ["a", "c"]
    assert payload["failures"] == ["b: synthetic submit failure"]
    assert set(payload["results"]) == {"a", "b", "c"}
    for name, values in payload["results"].items():
        assert len(values) == 2
        assert all(item.ok == (name != "b") and item.incomplete == (name == "b")
                   for item in values.values())


@pytest.mark.parametrize("phase", ["iteration", "short_iteration", "shutdown"])
def test_scheduler_error_preserves_completed_server_results_in_order(monkeypatch, phase):
    calls = []

    def action(name):
        calls.append(name)
        if name == "b":
            raise OSError("synthetic offline")
        return f"result-{name}"

    def partial(futures):
        yield list(futures)[-1]
        if phase == "iteration":
            raise RuntimeError("synthetic iteration failure")

    class BrokenShutdown(module.ThreadPoolExecutor):
        def __exit__(self, *args):
            super().__exit__(*args)
            raise RuntimeError("synthetic shutdown failure")

    if phase == "shutdown":
        monkeypatch.setattr(module, "ThreadPoolExecutor", BrokenShutdown)
    else:
        monkeypatch.setattr(module, "as_completed", partial)
    batch = module.SSHTab._run_server_batch_parallel(None, ["a", "b", "c"], action)
    assert sorted(calls) == ["a", "b", "c"]
    assert batch["results"] == ["a: result-a", "c: result-c"]
    assert batch["failures"] == ["b: synthetic offline"]


def test_server_executor_creation_failure_marks_every_server(monkeypatch):
    def fail(**_kwargs):
        raise RuntimeError("synthetic pool failure")

    monkeypatch.setattr(module, "ThreadPoolExecutor", fail)
    batch = module.SSHTab._run_server_batch_parallel(None, ["b", "a"], lambda _: pytest.fail("must not run"))
    assert batch["results"] == []
    assert batch["failures"] == ["b: synthetic pool failure", "a: synthetic pool failure"]


def test_busy_cancel_button_switches_between_latency_and_quality_events(monkeypatch):
    obj = object.__new__(module.SSHTab)
    # Only cancellation controls exist; unrelated proxy buttons are absent.
    for name in ("_proxy_fetch_button", "_proxy_latency_button", "_proxy_quality_button",
                 "_proxy_use_node_button", "_proxy_hot_update_button", "_proxy_quality_settings_button",
                 "_proxy_ping0_button", "_proxy_load_file_button", "_proxy_deploy_button", "_proxy_inspect_button",
                 "_proxy_remote_test_button", "_proxy_remote_cleanup_button",
                 "_proxy_subscription_profile_save_button", "_proxy_subscription_profile_delete_button",
                 "_proxy_auto_refresh_check", "_proxy_periodic_update_check", "_proxy_subscription_picker",
                 "_proxy_subscription_profile_combo", "_proxy_subscription_name_entry", "_proxy_subscription_entry"):
        setattr(obj, name, None)
    obj._proxy_subscription_options = {}
    obj._proxy_quality_cancel_button = Button()
    obj._proxy_quality_cancel_event = None
    obj._proxy_latency_cancel_event = threading.Event()
    obj._update_proxy_subscription_profile_form_controls = lambda: None
    obj._set_proxy_busy(True)
    assert obj._proxy_quality_cancel_button.options == {"state": "normal", "text": "取消测速"}
    obj._proxy_latency_cancel_event.set()
    obj._set_proxy_busy(True)
    assert obj._proxy_quality_cancel_button.options["state"] == "disabled"
    obj._proxy_latency_cancel_event = None
    obj._proxy_quality_cancel_event = threading.Event()
    obj._set_proxy_busy(True)
    assert obj._proxy_quality_cancel_button.options == {"state": "normal", "text": "取消检测"}
    obj._set_proxy_busy(False)
    assert obj._proxy_quality_cancel_button.options["state"] == "disabled"


def test_progress_waits_for_every_server_before_painting_failure(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    aggregate = obj._aggregate_proxy_latency_results
    recomputed = []

    def track(values, count, items):
        recomputed.extend(items)
        return aggregate(values, count, items)

    obj._aggregate_proxy_latency_results = track
    obj._measure_proxy_subscription_latencies()
    progress = obj._proxy_latency_progress
    key = result(obj._proxy_subscription_nodes[0]).node_key
    progress.update(("a", key), result(obj._proxy_subscription_nodes[0], ok=False))
    obj.callbacks.pop(0)()
    assert obj.renders == [] and "1/4" in obj.messages[-1]
    progress.update(("b", key), result(obj._proxy_subscription_nodes[0]))
    progress._flush(force=True)
    assert obj._proxy_latency_results[key].ok
    assert len(obj._proxy_latency_results) == 1
    # A partial report for another node must not repaint or re-date the first.
    first = obj._proxy_latency_results[key]
    other = result(obj._proxy_subscription_nodes[1])
    progress.update(("b", other.node_key), other)
    progress._flush(force=True)
    assert len(obj.renders) == 1 and obj._proxy_latency_results[key] is first
    assert recomputed == obj._proxy_subscription_nodes[:1]
    assert "3/4" in obj.messages[-1]
    progress.close()


@pytest.mark.parametrize("change", ["source", "fallback_replaced", "same_source_refresh"])
def test_ssh_completion_checks_saved_origin_even_if_displayed_id_is_unchanged(monkeypatch, change):
    obj = view(monkeypatch)
    state = _display_subscription(obj, monkeypatch, fallback=change == "fallback_replaced")
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda _name, items, **kw: {value.node_key: value for value in map(result, items)})
    obj._measure_proxy_subscription_latencies(all_nodes=True)
    worker, done = obj.tasks.pop()
    payload = worker()
    assert len(payload["results"]["a"]) == 2
    # A second tab commits after the worker finishes, before the UI callback.
    revision = "v2" if change == "source" else "v1"
    state["profiles"]["profile-a"] = {
        "id": "profile-a", "source_revision": revision, "cache_source_revision": revision,
        "cache_revision": "next",
    }
    obj._set_proxy_busy(False)
    done({"ok": True, "result": payload})
    for callback in obj.callbacks:
        callback()
    assert obj._proxy_latency_cancel_event is None and obj._proxy_latency_progress is None
    if change == "same_source_refresh":
        assert len(obj._proxy_latency_results) == 2 and obj._proxy_latency_server_count == 1
    else:
        assert not obj._proxy_latency_results and not obj.renders
        assert obj._proxy_latency_server_count == 0 and "来源已变化" in obj.messages[-1]


@pytest.mark.parametrize("changed", ["profile", "target", "destroyed"])
def test_queued_progress_and_completion_cannot_restore_old_context(monkeypatch, changed):
    obj = view(monkeypatch)
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda _name, items, **kwargs: {value.node_key: value for value in map(result, items)})
    obj._measure_proxy_subscription_latencies()
    progress = obj._proxy_latency_progress
    value = result(obj._proxy_subscription_nodes[0])
    progress.update(("a", value.node_key), value)
    if changed == "profile":
        obj._proxy_saved_subscription_load_generation += 1
    elif changed == "target":
        obj._selected_server_names = {"b"}
        obj._sync_proxy_latency_target_context(["b"])
    else:
        obj._destroyed = True
    obj.callbacks.pop(0)()
    assert not obj._proxy_latency_results
    if changed != "destroyed":
        complete(obj)
        assert not obj._proxy_latency_results
    else:
        progress.close()


def test_server_round_trip_discards_inflight_progress_and_final_snapshot(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    monkeypatch.setattr(remote_proxy, "measure_proxy_node_latencies_on_server",
                        lambda _name, items, **kwargs: {value.node_key: value for value in map(result, items)})
    obj._measure_proxy_subscription_latencies()
    value = result(obj._proxy_subscription_nodes[0])
    for name in ("a", "b"):
        obj._proxy_latency_progress.update((name, value.node_key), value)
    for names in (["b"], ["a", "b"]):
        obj._selected_server_names = set(names)
        obj._sync_proxy_latency_target_context(names)
    obj.callbacks.pop(0)()
    assert not obj.renders and not obj._proxy_latency_results
    complete(obj)
    assert not obj.renders and not obj._proxy_latency_results
    assert "目标服务器已变化" in obj.messages[-1]
    assert obj._proxy_latency_cancel_event is None and obj._proxy_latency_progress is None


def test_superseded_completion_does_not_touch_replacement_task(monkeypatch):
    obj = view(monkeypatch)
    obj._measure_proxy_subscription_latencies()
    _, done = obj.tasks.pop()
    obj._proxy_latency_cancel_event = threading.Event()
    obj._proxy_latency_progress = object()
    obj._proxy_quality_cancel_button.configure(state="normal")
    done({"ok": True, "result": {"results": {}}})
    assert not obj.renders and not obj.messages and not obj._proxy_latency_results
    assert obj._proxy_quality_cancel_button.options["state"] == "normal"


def test_unrequested_server_cannot_supply_missing_verdict(monkeypatch):
    obj = view(monkeypatch, servers=("a", "b"))
    obj._measure_proxy_subscription_latencies()
    _, done = obj.tasks.pop()
    foreign = {value.node_key: value for value in map(result, obj._proxy_subscription_nodes)}
    done({"ok": True, "result": {"results": {"a": {}, "other": foreign}}})
    assert len(obj._proxy_latency_results) == 2
    assert all(value.incomplete for value in obj._proxy_latency_results.values())
    assert "可连 0，失败 0，取消 0，未完成 4" in obj.messages[-1]


def test_aggregate_partial_cancel_does_not_become_global_failure(monkeypatch):
    obj = view(monkeypatch)
    item = obj._proxy_subscription_nodes[0]
    good, cancelled = result(item), result(item, cancelled=True)
    key = good.node_key
    values = obj._aggregate_proxy_latency_results({"a": {key: good}, "b": {key: cancelled}}, 2, [item])
    assert values[key].ok and not values[key].cancelled
    assert "1/2 可用" in values[key].detail and "1 台取消" in values[key].detail
    failed = result(item, ok=False)
    values = obj._aggregate_proxy_latency_results({"a": {key: failed}, "b": {key: cancelled}}, 2, [item])
    assert values[key].cancelled and not remote_proxy.proxy_node_latency_explicitly_unreachable(values[key])


def test_thread_start_failure_restores_both_busy_states_and_cancel_control(monkeypatch):
    obj = view(monkeypatch)
    obj._remote_inspect_button = obj._remote_pull_button = None
    obj._remote_pull_options = {}
    obj._set_sync_status = lambda *args: None
    obj._run_proxy_ssh_task = MethodType(module.SSHTab._run_proxy_ssh_task, obj)
    obj._run_ssh_task = MethodType(module.SSHTab._run_ssh_task, obj)

    class FailedThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("synthetic resource limit")

    monkeypatch.setattr(module.threading, "Thread", FailedThread)
    obj._measure_proxy_subscription_latencies()
    assert not obj._proxy_busy and not obj._ssh_busy
    assert obj._proxy_latency_cancel_event is None and obj._proxy_latency_progress is None
    assert obj._proxy_quality_cancel_button.options["state"] == "disabled"
    assert "工作线程启动失败" in obj.messages[-1]


def test_destroy_signals_cancel_and_closes_progress_without_shared_connection_work(monkeypatch):
    obj = object.__new__(module.SSHTab)
    obj._proxy_latency_cancel_event = threading.Event()
    obj._proxy_quality_cancel_event = None
    obj._server_refresh_generation = 1
    obj._responsive_after_id = None
    closed = []
    obj._proxy_latency_progress = SimpleNamespace(close=lambda: closed.append(True))
    for name in ("_cancel_initial_after_callbacks", "_cancel_server_render", "_cancel_server_resume_render",
                 "_cancel_server_refresh_finish", "_cancel_proxy_startup_refresh", "_cancel_proxy_periodic_update"):
        setattr(obj, name, lambda: None)
    monkeypatch.setattr(module.ctk.CTkScrollableFrame, "destroy", lambda self: None)
    obj.destroy()
    assert obj._destroyed and obj._proxy_latency_cancel_event.is_set() and closed == [True]
