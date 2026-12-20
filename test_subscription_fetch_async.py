"""Subscription workers must not leave either proxy page locked on startup failure."""

from types import SimpleNamespace

import pytest

from ui.tabs.local_proxy_tab import LocalProxyTab
from ui.tabs.ssh_tab import SSHTab


@pytest.fixture(params=["local", "ssh"])
def fetch_task(request, monkeypatch):
    if request.param == "local":
        from ui.tabs import local_proxy_tab as module

        tab = object.__new__(LocalProxyTab)
        prefix = ""
        operation = tab._fetch_subscription
    else:
        from ui.tabs import ssh_tab as module

        tab = object.__new__(SSHTab)
        prefix = "_proxy"
        operation = tab._fetch_proxy_subscription
    harness = SimpleNamespace(
        tab=tab, module=module, prefix=prefix, operation=operation, worker=False,
        tasks=[], callbacks=[], statuses=[], cache=[], toasts=[], calls=[], updates=[],
        current_nodes=("old-node",), latencies={"old-node": "latency"}, qualities={"old-node": "quality"},
    )
    setattr(tab, f"{prefix}_busy", False)
    setattr(tab, f"{prefix}_periodic_update_running", False)
    setattr(tab, f"{prefix}_saved_subscription_load_generation", 0)
    setattr(tab, f"{prefix}_subscription_profile_blocks_automatic_refresh", lambda: False)
    setattr(tab, f"{prefix}_subscription_url_input", lambda: "https://subscription.example.test/config")
    setattr(tab, f"_save{prefix}_subscription_profile", lambda **_kwargs: {"id": "profile"})
    setattr(tab, f"{prefix}_subscription_options", {"old": "old-node"})
    setattr(tab, f"{prefix}_latency_results", harness.latencies)
    setattr(tab, f"{prefix}_quality_results", harness.qualities)
    setattr(tab, f"{prefix}_subscription_picker", SimpleNamespace(selected_item=lambda: "old-node"))
    setattr(tab, f"_select{prefix}_subscription_node_by_key", lambda _key: True)
    setattr(tab, f"_use_selected{prefix}_subscription_node", lambda **_kwargs: None)
    tab.winfo_exists = lambda: True
    tab.winfo_toplevel = lambda: object()
    tab._run_on_ui_thread = harness.callbacks.append
    tab._request_route_catalog_refresh = lambda: None

    def record(target, *args):
        assert not harness.worker, "subscription worker touched a UI field directly"
        target.append(args)

    def busy(value):
        record(harness.updates, value)
        setattr(tab, f"{prefix}_busy", value)

    def nodes(value, **_kwargs):
        assert not harness.worker
        harness.current_nodes = value

    setattr(tab, f"_set{prefix}_busy", busy)
    setattr(tab, f"_set{prefix}_status", lambda *args: record(harness.statuses, *args))
    setattr(tab, f"_set{prefix}_cache_status", lambda *args: record(harness.cache, *args))
    setattr(tab, f"_set{prefix}_subscription_nodes", nodes)
    monkeypatch.setattr(module, "show_toast", lambda _root, message, **_kwargs: record(harness.toasts, message))

    def fetch(url, **kwargs):
        harness.calls.append((url, kwargs))
        return SimpleNamespace(nodes=("new-node",), proxy_warning="")

    monkeypatch.setattr(module, "remote_proxy", SimpleNamespace(
        load_proxy_subscription_state=lambda: {"active_profile_id": "profile", "selected_node_key": "old-node"},
        fetch_proxy_subscription=fetch,
        load_proxy_subscription_latencies=lambda _state: {},
        load_proxy_subscription_qualities=lambda _state: {},
    ))
    monkeypatch.setattr(module, "local_proxy", SimpleNamespace(
        local_proxy_subscription_direct_fallback_allowed=lambda: True,
        local_proxy_subscription_recovery_session=object(),
        local_proxy_service_bindings_for_profile=lambda _profile_id: (),
    ))

    def run_task(target=None):
        harness.worker = True
        try:
            (target or harness.tasks.pop(0))()
        finally:
            harness.worker = False

    def drain():
        while harness.callbacks:
            harness.callbacks.pop(0)()

    harness.run_task = run_task
    harness.drain = drain
    return harness


def _install_thread(monkeypatch, harness, failure=""):
    error = "synthetic thread failure https://user:password@subscription.example.test/config?token=synthetic-secret"

    class Thread:
        def __init__(self, *, target, **_kwargs):
            if failure == "construct":
                raise OSError(error)
            self.target = target

        def start(self):
            if failure == "started":
                harness.run_task(self.target)
            elif failure != "start":
                harness.tasks.append(self.target)
            if failure:
                raise RuntimeError(error)

    monkeypatch.setattr(harness.module.threading, "Thread", Thread)


@pytest.mark.parametrize("failure", ["construct", "start", "queued"])
@pytest.mark.parametrize("auto", [False, True])
def test_subscription_thread_failure_unlocks_page_and_preserves_nodes(fetch_task, monkeypatch, failure, auto):
    harness = fetch_task
    _install_thread(monkeypatch, harness, failure)
    harness.operation(auto=auto, show_message=not auto)
    assert getattr(harness.tab, f"{harness.prefix}_busy") is False
    assert harness.updates == [(True,), (False,)]
    assert "未启动" in harness.cache[-1][0]
    assert harness.statuses[-1][-1] == ("warning" if auto else "error")
    assert bool(harness.toasts) is not auto
    for message in (*harness.statuses[-1][0:1], *(item[0] for item in harness.toasts)):
        assert "synthetic-secret" not in message
        assert "user:password" not in message
    while harness.tasks:
        harness.run_task()
    harness.drain()
    assert not harness.calls
    assert harness.current_nodes == ("old-node",)
    assert getattr(harness.tab, f"{harness.prefix}_latency_results") is harness.latencies
    assert getattr(harness.tab, f"{harness.prefix}_quality_results") is harness.qualities


@pytest.mark.parametrize("failure", ["", "started"])
def test_subscription_worker_owns_normal_or_already_started_completion(fetch_task, monkeypatch, failure):
    harness = fetch_task
    _install_thread(monkeypatch, harness, failure)
    harness.operation(show_message=False)
    assert getattr(harness.tab, f"{harness.prefix}_busy") is True
    if not failure:
        assert not harness.calls
        harness.run_task()
    assert len(harness.calls) == 1
    assert len(harness.callbacks) == 1
    assert harness.updates == [(True,)]
    harness.drain()
    assert getattr(harness.tab, f"{harness.prefix}_busy") is False
    assert harness.updates == [(True,), (False,)]
    assert harness.current_nodes == ("new-node",)
    assert harness.statuses[-1][-1] == "success"


@pytest.fixture
def guarded_fetch(fetch_task, monkeypatch):
    """Use the same in-process lock as the timer, with only synthetic I/O."""
    import threading
    from core import remote_proxy

    h = fetch_task
    h.lock = threading.Lock()
    monkeypatch.setattr(remote_proxy, "_PROXY_SUBSCRIPTION_HOT_UPDATE_LOCK", h.lock)
    api = h.module.remote_proxy
    api.try_acquire_proxy_subscription_hot_update = remote_proxy.try_acquire_proxy_subscription_hot_update
    api.release_proxy_subscription_hot_update = remote_proxy.release_proxy_subscription_hot_update
    h.profile = dict(id="profile", url="https://subscription.example.test/config",
                     source_revision="source-1", cache_revision="cache-1", selected_node_key="old-node")
    api.load_proxy_subscription_state = lambda: {
        "active_profile_id": "profile", "profiles": {"profile": dict(h.profile)},
    }
    h.saves, h.applies, h.schedules = [], [], []

    def save(**_kwargs):
        assert h.lock.locked()
        assert getattr(h.tab, f"{h.prefix}_subscription_hot_update_lock_owned")
        h.saves.append(True)
        return dict(h.profile)

    def fetch(url, **kwargs):
        assert h.lock.locked()
        h.calls.append((url, kwargs))
        h.profile["cache_revision"] = "cache-2"
        return SimpleNamespace(nodes=("new-node",), committed_cache_revision="cache-2")

    api.fetch_proxy_subscription = fetch
    setattr(h.tab, f"_save{h.prefix}_subscription_profile", save)
    setattr(h.tab, f"_cancel{h.prefix}_periodic_update", lambda: None)
    setattr(h.tab, f"_schedule{h.prefix}_periodic_update", lambda: h.schedules.append(True))
    h.tab._ssh_busy = False
    h.tab._selected_sync_server_names = lambda: ["example"]
    h.tab._proxy_strict_privacy_setting = lambda: None
    h.tab._format_server_target = lambda _names: "example"
    h.tab._run_server_batch = lambda *_args: h.applies.append(True) or {}
    h.module.local_proxy.local_proxy_service_bindings_for_profile = lambda _id: ("example",)
    h.module.local_proxy.refresh_running_local_service_routes_from_subscription = (
        lambda *_args, **_kwargs: h.applies.append(True) or "ok"
    )
    h.hot_update = getattr(h.tab, f"_start{h.prefix}_subscription_hot_update")
    _install_thread(monkeypatch, h)
    return h


def test_subscription_fetch_reserves_before_save_until_download_finishes(guarded_fetch):
    h = guarded_fetch
    with h.lock:
        h.operation()
    assert not h.saves and not h.tasks
    assert h.statuses[-1][-1] == "warning"
    h.operation()
    assert len(h.saves) == 1 and h.lock.locked()
    assert not getattr(h.tab, f"{h.prefix}_subscription_hot_update_lock_owned")
    h.run_task()
    assert not h.lock.locked()
    h.profile.update(name="renamed", node_latencies={"new-node": 100})
    h.drain()
    assert h.current_nodes == ("new-node",)


@pytest.mark.parametrize("saved_path", ["", "other.yaml"])
def test_cross_tab_switch_after_download_clears_previous_measurements_before_restore(guarded_fetch, saved_path):
    h = guarded_fetch
    setattr(h.tab, f"{h.prefix}_prefer_quality_sort", True)
    if h.prefix:
        h.tab._proxy_latency_server_count = 2
    h.operation()
    h.run_task()
    # The other tab switches after the worker releases the shared lock, while
    # the callback is queued. Both subscriptions may contain identical nodes.
    state = {"active_profile_id": "other", "saved_path": saved_path}
    h.module.remote_proxy.load_proxy_subscription_state = lambda: state
    setattr(h.tab, f"_refresh{h.prefix}_subscription_profile_options", lambda _state: None)
    setattr(h.tab, f"_apply{h.prefix}_subscription_profile_inputs", lambda _state: None)
    restored = []

    def restore(current, generation):
        assert not getattr(h.tab, f"{h.prefix}_latency_results")
        restored.append(current)

    setattr(h.tab, f"_load{h.prefix}_subscription_cache_for_state", restore)
    h.drain()
    assert restored == ([state] if saved_path else [])
    assert not h.current_nodes
    assert not getattr(h.tab, f"{h.prefix}_latency_results")
    assert not getattr(h.tab, f"{h.prefix}_quality_results")
    assert not getattr(h.tab, f"{h.prefix}_prefer_quality_sort")
    if h.prefix:
        assert h.tab._proxy_latency_server_count == 0


@pytest.mark.parametrize("hot", [False, True])
def test_subscription_cancelled_save_releases_timer_lock(guarded_fetch, hot):
    h = guarded_fetch
    setattr(h.tab, f"_save{h.prefix}_subscription_profile", lambda **_kwargs: None)
    if hot:
        h.hot_update(manual=True)
    else:
        h.operation()
    assert not h.lock.locked() and not h.tasks
    assert not getattr(h.tab, f"{h.prefix}_subscription_hot_update_lock_owned")
    assert len(h.schedules) == int(hot)


@pytest.mark.parametrize("hot", [False, True])
@pytest.mark.parametrize("when", ["before_apply", "before_ui", "source_changed", "read_failed"])
def test_subscription_ignores_stale_results_even_for_same_profile(guarded_fetch, hot, when):
    h = guarded_fetch
    api = h.module.remote_proxy
    if when == "before_apply":
        fetch = api.fetch_proxy_subscription

        def replaced(*args, **kwargs):
            result = fetch(*args, **kwargs)
            h.profile["cache_revision"] = "cache-3"
            return result

        api.fetch_proxy_subscription = replaced
    if hot:
        h.hot_update(manual=True)
    else:
        h.operation()
    h.run_task()
    assert h.calls[0][1]["_expected_identity"][2:4] == ("source-1", "cache-1")
    assert not h.lock.locked()
    if when == "before_apply":
        assert not h.applies
    elif when == "before_ui":
        h.profile["cache_revision"] = "cache-3"
    elif when == "source_changed":
        h.profile["source_revision"] = "source-2"
    elif when == "read_failed":
        def unreadable():
            raise OSError("state unavailable")

        api.load_proxy_subscription_state = unreadable
    h.drain()
    assert h.current_nodes == ("old-node",)
    assert getattr(h.tab, f"{h.prefix}_latency_results") is h.latencies
    assert getattr(h.tab, f"{h.prefix}_quality_results") is h.qualities
    assert h.statuses[-1][-1] == "warning"
    assert h.cache[-1][-1] == "warning"
    assert h.updates == [(True,), (False,)]
    assert len(h.schedules) == int(hot)


def test_failed_subscription_fetch_does_not_restore_superseded_cache(guarded_fetch):
    h = guarded_fetch

    def offline(*args, **kwargs):
        raise OSError("synthetic offline")

    h.module.remote_proxy.fetch_proxy_subscription = offline
    h.module.remote_proxy.load_cached_proxy_subscription = lambda _state: SimpleNamespace(nodes=("stale",))
    h.operation()
    h.run_task()
    h.profile["cache_revision"] = "cache-3"
    h.drain()
    assert h.current_nodes == ("old-node",)
    assert "忽略" in h.statuses[-1][0]


@pytest.mark.parametrize("failure", ["queued", "started", ""])
def test_subscription_hot_update_launch_and_completion_have_single_owner(guarded_fetch, monkeypatch, failure):
    h = guarded_fetch
    _install_thread(monkeypatch, h, failure)
    h.hot_update(manual=True)
    if failure != "started":
        task = h.tasks.pop()
        h.run_task(task)
        h.run_task(task)
    assert not h.lock.locked()
    if failure == "queued":
        assert not h.calls and not h.callbacks and not h.applies
        assert "synthetic-secret" not in h.statuses[-1][0]
    else:
        assert len(h.calls) == len(h.callbacks) == len(h.applies) == 1
        callback = h.callbacks.pop()
        callback()
        callback()
        assert h.current_nodes == ("new-node",)
    assert h.updates == [(True,), (False,)]
    assert len(h.schedules) == 1
