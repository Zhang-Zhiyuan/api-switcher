"""Keep the node list tied to the saved cache version it actually displayed."""
from __future__ import annotations

from dataclasses import dataclass

from ui.tabs.tab_visibility import is_active_tab


@dataclass(frozen=True)
class _QuickTest:
    missing_only: bool
    targets: tuple | None  # None for Win11, otherwise SSH selection generation and endpoints.


@dataclass(eq=False)
class _CacheRead:
    generation: int
    version: tuple
    pending: _QuickTest | None = None


def _version(profile_id, profile, result=None):
    # A selection, a rename, or a measurement also changes updated_at. None
    # of those should reload nodes. Legacy profiles lack cache_revision.
    revision = getattr(result, "committed_cache_revision", "") or profile.get("cache_revision")
    return (
        profile_id, profile.get("source_revision", ""),
        revision or (profile.get("saved_path", ""), profile.get("last_fetched_at", "")),
    )


def _snapshot(state):
    profile_id = str(state.get("active_profile_id") or "")
    return _version(profile_id, (state.get("profiles") or {}).get(profile_id) or state)


def measurement_origin(tab):
    version = tab.__dict__.get("_displayed_subscription_cache")
    if not version or not version[0]:
        return None
    return version[0], version[1], bool(tab.__dict__.get("_displayed_cache_from_other_source"))


def measurement_options(origin):
    return {"expected_origin": origin} if origin is not None else {}


def measurement_source_changed(tab, profile):
    from core.remote_proxy import proxy_subscription_measurement_origin

    origin = measurement_origin(tab)
    profile_id = profile.get("id")
    return bool(origin and profile_id and origin != proxy_subscription_measurement_origin(profile_id, profile))


def measurement_current(tab, profile_id, origin, remote_proxy=None):
    """Check in memory for progress; also check the committed source before applying a batch."""
    if origin is None:
        return True
    if origin[0] != profile_id or origin != measurement_origin(tab):
        return False
    if remote_proxy is None:
        return True
    from core.remote_proxy import proxy_subscription_measurement_origin

    try:
        profile = remote_proxy.load_proxy_subscription_state()["profiles"].get(profile_id)
        return bool(profile and origin == proxy_subscription_measurement_origin(profile_id, profile))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def mark_displayed_cache(tab, profiles, profile_id, result):
    cancel_wait(tab)
    profile = profiles.get(profile_id) or {}
    tab._displayed_subscription_cache = _version(profile_id, profile, result)
    tab._displayed_cache_from_other_source = (
        "cache_source_revision" in profile and profile["cache_source_revision"] != profile.get("source_revision")
    )
    # A timer or a manual fetch can publish while a previous disk read waits
    # in the UI queue. That read must no longer replace the newer list.
    tab._subscription_cache_read = None


def mark_snapshot(tab, state):
    profile_id = str(state.get("active_profile_id") or "")
    profiles = state.get("profiles") or {}
    mark_displayed_cache(tab, profiles if profiles.get(profile_id) else {profile_id: state}, profile_id, None)


def begin_read(tab, state, generation):
    cancel_wait(tab)
    tab._subscription_cache_read = _CacheRead(generation, _snapshot(state))
    return tab._subscription_cache_read


def finish_read(tab, read):
    if tab.__dict__.get("_subscription_cache_read") is not read:
        return False
    tab._subscription_cache_read = None
    if read.pending:
        _waiting_button(tab, read.pending, False)
    return True


def loading(tab, generation):
    read = tab.__dict__.get("_subscription_cache_read")
    return bool(read and read.generation == generation)


def cache_changed(tab, state, generation):
    version = _snapshot(state)
    if not version[0]:
        return False
    if loading(tab, generation):
        return tab._subscription_cache_read.version != version
    previous = tab.__dict__.get("_displayed_subscription_cache")
    return previous != version


def same_source(tab, state):
    previous = tab.__dict__.get("_displayed_subscription_cache")
    if previous is None or previous[:2] != _snapshot(state)[:2]:
        return False
    profile = (state.get("profiles") or {}).get(previous[0]) or state
    return not measurement_source_changed(tab, profile)


def _waiting_button(tab, request, waiting):
    field = "_quality_cancel_button" if request.targets is None else "_proxy_quality_cancel_button"
    button = getattr(tab, field, None)
    if button is not None and not getattr(tab, "_destroyed", False):
        button.configure(text="取消等待" if waiting else "取消检测", state="normal" if waiting else "disabled")


def cancel_wait(tab, *, announce=False):
    read = tab.__dict__.get("_subscription_cache_read")
    if not read or not read.pending:
        return False
    request, read.pending = read.pending, None
    _waiting_button(tab, request, False)
    if announce:
        status = tab._set_status if request.targets is None else tab._set_proxy_status
        status("已取消等待测速，订阅继续加载。")
    return True


def _targets(tab, names):
    return tab._proxy_latency_target_generation, tab._proxy_latency_source_signature(names)


def wait_for_cache(tab, *, all_nodes, missing_only, server_names=None):
    """One slot per disk read. A newer click replaces the previous intent."""
    read = tab._subscription_cache_read
    status = tab._set_status if server_names is None else tab._set_proxy_status
    previous = tab.__dict__.get("_displayed_subscription_cache")
    if not previous or previous[:2] != read.version[:2]:
        cancel_wait(tab)
        status("订阅来源已变化，请在加载完成后确认节点再测速。", "warning")
        return
    if not (all_nodes or missing_only):
        cancel_wait(tab)
        status("正在同步最新订阅，请在加载完成后确认勾选或筛选范围。", "warning")
        return
    targets = None
    if server_names is not None:
        tab._sync_proxy_latency_target_context(server_names, repaint=False)
        targets = _targets(tab, server_names)
    read.pending = _QuickTest(missing_only, targets)
    _waiting_button(tab, read.pending, True)
    action = "补测缺项" if missing_only else "快测全部节点"
    status(f"正在同步最新订阅，加载完成后将{action}，可取消等待。")


def resume_quick_test(tab, read, remote_proxy):
    """Consume once on the UI thread after a successful non-empty restore."""
    request, read.pending = read.pending, None
    if request is None or tab._destroyed or not is_active_tab(tab):
        return
    ssh = request.targets is not None
    if ssh:
        if tab._proxy_busy or tab._ssh_busy or getattr(tab, "_proxy_periodic_update_running", False):
            return
        status = tab._set_proxy_status
        run = tab._measure_proxy_subscription_latencies
        generation = tab._proxy_saved_subscription_load_generation
        current = tab._current_proxy_subscription_profile_id()
        dirty = tab._proxy_subscription_profile_blocks_automatic_refresh()
        if request.targets != _targets(tab, tab._selected_server_names):
            status("SSH 目标已变化，已取消等待中的测速。", "warning")
            return
    else:
        if tab._busy or getattr(tab, "_periodic_update_running", False):
            return
        status = tab._set_status
        run = tab._measure_subscription_latencies
        generation = tab._saved_subscription_load_generation
        current = tab._current_subscription_profile_id()
        dirty = tab._subscription_profile_blocks_automatic_refresh()
    if dirty or generation != read.generation or current != read.version[0]:
        status("订阅编辑状态已变化，已取消等待中的测速。", "warning")
        return
    try:
        version = _snapshot(remote_proxy.load_proxy_subscription_state())
    except Exception:
        status("无法核对最新的订阅版本，已取消等待中的测速。", "warning")
        return
    if version != read.version or tab._displayed_subscription_cache != version:
        status("订阅再次更新，已取消旧列表的测速。", "warning")
        return
    run(all_nodes=not request.missing_only, missing_only=request.missing_only, _restored=True)


def selection_for_restore(tab, state, picker):
    """On a same-source refresh keep this page's choice, even during a disk read."""
    if picker is not None and same_source(tab, state):
        selected = picker.selected_key()
        if selected:
            return selected
    return str(state.get("selected_node_key") or "")


def missing_nodes(nodes, results):
    """Use the entire saved list and probe each node key at most once."""
    from core import remote_proxy

    pending = {}
    for item in nodes:
        key = remote_proxy.proxy_subscription_node_key(item)
        if key not in pending and remote_proxy.proxy_node_latency_needs_test(results.get(key)):
            pending[key] = item
    return tuple(pending.values())
