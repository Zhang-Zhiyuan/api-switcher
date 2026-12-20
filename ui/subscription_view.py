"""Keep the node list tied to the saved cache version it actually displayed."""
from __future__ import annotations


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


def mark_displayed_cache(tab, profiles, profile_id, result):
    tab._displayed_subscription_cache = _version(profile_id, profiles.get(profile_id) or {}, result)
    # A timer or a manual fetch can publish while a previous disk read waits
    # in the UI queue. That read must no longer replace the newer list.
    tab._subscription_cache_read = None


def mark_snapshot(tab, state):
    tab._displayed_subscription_cache = _snapshot(state)
    tab._subscription_cache_read = None


def begin_read(tab, state, generation):
    tab._subscription_cache_read = (generation, _snapshot(state))
    return tab._subscription_cache_read


def finish_read(tab, read):
    if tab.__dict__.get("_subscription_cache_read") is not read:
        return False
    tab._subscription_cache_read = None
    return True


def loading(tab, generation):
    read = tab.__dict__.get("_subscription_cache_read")
    return bool(read and read[0] == generation)


def cache_changed(tab, state, generation):
    version = _snapshot(state)
    if not version[0]:
        return False
    if loading(tab, generation):
        return tab._subscription_cache_read[1] != version
    previous = tab.__dict__.get("_displayed_subscription_cache")
    return previous != version


def same_source(tab, state):
    previous = tab.__dict__.get("_displayed_subscription_cache")
    return previous is not None and previous[:2] == _snapshot(state)[:2]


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
