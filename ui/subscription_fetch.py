"""Shared guards for manual subscription downloads on the Win11 and SSH pages."""

import threading


def reserve_download():
    """Reserve before saving the form, just like a scheduled or manual hot update."""
    from core import remote_proxy

    if remote_proxy.try_acquire_proxy_subscription_hot_update():
        return remote_proxy.release_proxy_subscription_hot_update
    return None


def save_reserved_profile(tab, *, scope):
    """Only the nested form save may bypass reacquiring the shared lock."""
    local = scope == "local"
    flag = "_subscription_hot_update_lock_owned" if local else "_proxy_subscription_hot_update_lock_owned"
    save = tab._save_subscription_profile if local else tab._save_proxy_subscription_profile
    setattr(tab, flag, True)
    try:
        profile = save(show_message=False)
        return dict(profile) if profile else None
    finally:
        setattr(tab, flag, False)


def start_thread(target, *, name):
    """A launcher can enqueue work and still raise. Only one side owns cleanup."""
    guard = threading.Lock()
    claimed = False

    def run():
        nonlocal claimed
        with guard:
            if claimed:
                return
            claimed = True
        target()

    try:
        threading.Thread(target=run, name=name, daemon=True).start()
    except Exception:
        with guard:
            if claimed:
                return
            claimed = True  # Cancel any queued late start before releasing the lock.
        raise


def once_on_ui(callback):
    """An old, replayed completion must not unlock the next operation."""
    delivered = False

    def finish():
        nonlocal delivered
        if not delivered:
            delivered = True
            callback()

    return finish


def download_options(profile):
    from core import remote_proxy

    # Legacy partial snapshots do not provide a reliable download identity.
    if any(field in profile for field in ("source_revision", "cache_revision", "last_fetched_at")):
        return {"_expected_identity": remote_proxy._subscription_download_identity(profile)}
    return {}


def check_current(state, profile, result, *, cached=None):
    """Check again before runtime apply and after the UI queue, even for the same ID."""
    from core import remote_proxy

    current = (state.get("profiles") or {}).get(profile.get("id")) or {}
    revision = getattr(result, "committed_cache_revision", "")
    identity = remote_proxy._subscription_download_identity
    if (
        (revision and revision != current.get("cache_revision"))
        or (cached and identity(cached) != identity(current))
        or ((revision or "source_revision" in profile) and any(
            current.get(k, "") != profile.get(k, "") for k in ("url", "source_path", "source_revision")
        ))
    ):
        raise RuntimeError("订阅来源或缓存已更新，已忽略旧的拉取结果")
