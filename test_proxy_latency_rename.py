"""Win11 latency retention through real cache commits, using only synthetic subscriptions."""

from datetime import datetime, timedelta, timezone

import pytest

from core import remote_proxy as proxy


URL = "https://subscription.example.test/a"


def node(name, port=443, password="synthetic"):
    return f"  - {{name: {name}, type: trojan, server: proxy.example.test, port: {port}, password: {password}}}\n"


@pytest.fixture
def publish(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "STORAGE_DIR", tmp_path)
    monkeypatch.setattr(proxy, "_subscription_proxy_environment_diagnostic",
                        lambda _url: proxy.ProxyEnvironmentDiagnostic())
    monkeypatch.setattr(proxy, "_reconcile_subscription_proxy_environment",
                        lambda _url, diagnostic, **_kwargs: diagnostic)
    proxy.clear_proxy_subscription_state_cache()

    def refresh(*rows, source=None, profile_id="", url=URL, during_download=None):
        payload = ("proxies:\n" + "".join(rows)).encode()
        if source:
            path = tmp_path / source
            path.write_bytes(payload)
            result = proxy.import_proxy_subscription_file(path, profile_id=profile_id)
        else:
            def download(**_kwargs):
                if during_download:
                    during_download()
                return payload, "application/yaml", "utf-8"

            monkeypatch.setattr(proxy, "_download_proxy_subscription", download)
            result = proxy.fetch_proxy_subscription(url, profile_id=profile_id)
        return tuple(map(proxy.proxy_subscription_node_key, result.nodes))

    yield refresh
    proxy.clear_proxy_subscription_state_cache()


def save(key, *, ok=True, latency=23, age=3, **flags):
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=age)).isoformat()
    value = proxy.ProxyNodeLatencyResult(key, ok, latency if ok else None, measured_at=stamp, **flags)
    profile_id = proxy.active_proxy_subscription_profile()["id"]
    proxy.save_proxy_subscription_latencies({key: value}, profile_id=profile_id, merge=True)
    return stamp


def restored():
    proxy.clear_proxy_subscription_state_cache()
    return proxy.load_proxy_subscription_latencies()


@pytest.mark.parametrize("source", [None, "same.yaml"])
def test_rename_and_reorder_retain_original_verdicts_and_times(publish, source):
    a, b = publish(node("old-a"), node("old-b", 8443), source=source)
    good = save(a)
    failed = save(b, ok=False, detail="refused", attempts=1)
    new_b, new_a = publish(node("new-b", 8443), node("new-a"), source=source)
    assert {a, b}.isdisjoint({new_a, new_b})
    values = restored()
    assert set(values) == {new_a, new_b}
    assert proxy.proxy_node_latency_ok(values[new_a]) and values[new_a]["latency_ms"] == 23
    assert proxy.proxy_node_latency_explicitly_unreachable(values[new_b])
    assert (values[new_a]["measured_at"], values[new_b]["measured_at"]) == (good, failed)


@pytest.mark.parametrize("before,after", [
    ((node("old"),), (node("new", 8443),)),
    ((node("old"),), (node("new", password="different"),)),
    ((node("old"), node("alias")), (node("new"),)),
    ((node("old"),), (node("new"), node("alias"))),
])
def test_changed_or_ambiguous_connection_never_inherits_latency(publish, before, after):
    save(publish(*before)[0])  # Even an untested alias makes the mapping ambiguous.
    keys = publish(*after)
    assert set(keys).isdisjoint(restored())


@pytest.mark.parametrize("options", [
    {"age": 90}, {"ok": False, "cancelled": True}, {"ok": False, "incomplete": True},
])
def test_rename_does_not_transfer_expired_or_interrupted_checks(publish, options):
    save(publish(node("old"))[0], **options)
    new, = publish(node("new"))
    assert new not in restored()


@pytest.mark.parametrize("switch_back", [False, True])
def test_replacing_url_cannot_reuse_old_cache_for_rename(publish, switch_back):
    save(publish(node("old"))[0])
    profile_id = proxy.active_proxy_subscription_profile()["id"]
    url = URL + "-other"
    proxy.save_proxy_subscription_profile("edited", url, profile_id=profile_id)
    if switch_back:
        url = URL
        proxy.save_proxy_subscription_profile("edited back", url, profile_id=profile_id)
    new, = publish(node("new"), profile_id=profile_id, url=url)
    assert new not in restored()


def test_import_different_file_into_same_profile_cannot_transfer_latency(publish):
    save(publish(node("old"), source="first.yaml")[0])
    profile_id = proxy.active_proxy_subscription_profile()["id"]
    new, = publish(node("new"), source="second.yaml", profile_id=profile_id)
    assert new not in restored()


def test_rename_uses_measurement_saved_during_download(publish):
    old, = publish(node("old"))
    save(old, latency=45)
    new, = publish(node("new"), during_download=lambda: save(old, latency=7, age=1))
    assert restored()[new]["latency_ms"] == 7


def test_rename_does_not_replace_a_newer_direct_measurement(publish):
    old, = publish(node("old"))
    save(old)
    new = proxy.parse_proxy_subscription_content("proxies:\n" + node("new"))[0].node_key
    direct = save(new, latency=5, age=1)
    publish(node("new"))
    assert restored()[new]["measured_at"] == direct


def test_unreadable_previous_cache_does_not_prevent_refresh(publish, monkeypatch):
    save(publish(node("old"))[0])

    def fail(*_args):
        raise OSError("unavailable")

    monkeypatch.setattr(proxy, "_load_cached_proxy_subscription_nodes", fail)
    new, = publish(node("new"))
    assert new not in restored()


def test_reorder_does_not_reparse_cache_or_fingerprint_connections(publish, monkeypatch):
    a, b = node("alpha"), node("beta", 8443)
    old, _ = publish(a, b)
    save(old)

    def unexpected(*_args):
        pytest.fail("unchanged keys do not need an alias search")

    monkeypatch.setattr(proxy, "_load_cached_proxy_subscription_nodes", unexpected)
    monkeypatch.setattr(proxy, "_proxy_node_connection_key", unexpected)
    assert publish(b, a)[1] == old
    assert restored()[old]["latency_ms"] == 23
