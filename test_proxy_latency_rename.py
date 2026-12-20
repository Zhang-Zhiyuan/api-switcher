"""Win11 latency retention through real cache commits, using only synthetic subscriptions."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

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


@pytest.mark.parametrize("change", ["url", "switch_back", "legacy", "file"])
def test_source_replacement_keeps_fallback_until_commit_then_clears_even_identical_keys(publish, change):
    row = node("unchanged")
    key, = publish(row, source="first.yaml" if change == "file" else None)
    profile_id = proxy.active_proxy_subscription_profile()["id"]
    save(key)
    proxy.merge_proxy_subscription_qualities(
        {key: proxy.ProxyNodeQualityResult(key, True, quality_score=88)}, profile_id=profile_id,
    )
    # Inspect the stored top-level mirror too: normalizing on read could hide a stale write.
    path = proxy._proxy_subscription_state_path()
    before = json.loads(path.read_text(encoding="utf-8"))
    fields = ("node_latencies", "node_qualities", "node_latencies_updated_at", "node_qualities_updated_at")
    for field in fields:
        assert before[field] and before[field] == before["profiles"][profile_id][field]
    if change == "file":
        assert publish(row, source="second.yaml", profile_id=profile_id) == (key,)
    else:
        if change == "legacy":
            for field in ("source_revision", "cache_revision", "cache_source_revision"):
                before["profiles"][profile_id].pop(field, None)
            path.write_text(json.dumps(before), encoding="utf-8")
            proxy.clear_proxy_subscription_state_cache()
        url = URL + "-replacement"
        proxy.save_proxy_subscription_profile("edited", url, profile_id=profile_id)
        if change == "switch_back":
            url = URL
            proxy.save_proxy_subscription_profile("back", url, profile_id=profile_id)

        def offline():
            raise OSError("synthetic offline")

        with pytest.raises(RuntimeError):
            publish(row, profile_id=profile_id, url=url, during_download=offline)
        assert proxy.load_cached_proxy_subscription().nodes[0].node_key == key
        fallback = json.loads(path.read_text(encoding="utf-8"))
        for field in fields:
            assert fallback[field] == fallback["profiles"][profile_id][field] == before[field]
        assert publish(row, profile_id=profile_id, url=url) == (key,)
    committed = json.loads(path.read_text(encoding="utf-8"))
    for table in (committed, committed["profiles"][profile_id]):
        assert all(not table.get(field) for field in fields)


def _measurement_writes(profile_id, origin):
    item = proxy.load_cached_proxy_subscription().nodes[0]
    key = item.node_key
    options = {"profile_id": profile_id, "expected_origin": origin}
    latency = {key: proxy.ProxyNodeLatencyResult(key, True, 17)}
    quality = {key: proxy.ProxyNodeQualityResult(key, True, quality_score=91)}
    return (
        lambda: proxy.save_proxy_subscription_latencies(latency, merge=True, **options),
        lambda: proxy.save_proxy_subscription_latencies(latency, **options),
        lambda: proxy.merge_proxy_subscription_qualities(quality, **options),
        lambda: proxy.set_proxy_subscription_selected_node(item.node, **options),
    )


def test_same_source_rename_and_cache_refresh_accept_pending_writes(publish):
    publish(node("same"))
    profile = proxy.active_proxy_subscription_profile()
    origin = proxy.proxy_subscription_measurement_origin(profile["id"], profile)
    proxy.rename_proxy_subscription_profile(profile["id"], "new label")
    key, = publish(node("renamed"))
    for write in _measurement_writes(profile["id"], origin):
        write()
    proxy.clear_proxy_subscription_state_cache()
    current = proxy.active_proxy_subscription_profile()
    assert current["name"] == "new label"
    assert current["node_latencies"][key]["latency_ms"] == 17
    assert current["node_qualities"][key]["quality_score"] == 91
    assert current["selected_node_key"] == key


@pytest.mark.parametrize("change", ["url", "switch_back", "fallback_replaced", "recreated"])
def test_pending_writes_rejected_after_source_change_even_when_node_key_matches(publish, monkeypatch, change):
    row = node("same")
    key, = publish(row)
    profile = proxy.active_proxy_subscription_profile()
    profile_id = profile["id"]
    origin = proxy.proxy_subscription_measurement_origin(profile_id, profile)
    if change == "recreated":
        monkeypatch.setattr(proxy, "proxy_routing", SimpleNamespace(
            ssh_bindings_for_profile=lambda _: (),
            local_proxy=SimpleNamespace(local_proxy_service_bindings_for_profile=lambda _: ()),
        ))
        proxy.delete_proxy_subscription_profile(profile_id)
        assert publish(row) == (key,)
    else:
        url = URL + "-replacement"
        edited = proxy.save_proxy_subscription_profile("edited", url, profile_id=profile_id)
        if change == "switch_back":
            proxy.save_proxy_subscription_profile("back", URL, profile_id=profile_id)
            assert publish(row, profile_id=profile_id) == (key,)
        elif change == "fallback_replaced":
            # This task started on the old cache after saving the new URL.
            origin = proxy.proxy_subscription_measurement_origin(profile_id, edited)
            assert publish(row, profile_id=profile_id, url=url) == (key,)
    assert proxy.active_proxy_subscription_profile()["id"] == profile_id
    path = proxy._proxy_subscription_state_path()
    before = path.read_bytes()
    for write in _measurement_writes(profile_id, origin):
        with pytest.raises(ValueError, match="来源已变化"):
            write()
        assert path.read_bytes() == before


@pytest.mark.parametrize("has_cache", [True, False])
def test_quality_batch_does_not_read_active_subscription_after_dns(publish, monkeypatch, has_cache):
    from core import network_diagnostic_settings as settings

    key, = publish(node("same"))
    current = proxy.load_cached_proxy_subscription().nodes
    snapshot = {key: {"quality_score": 93}} if has_cache else {}
    seen = []

    def assess(node, *args, **kwargs):
        seen.append(kwargs["cached_quality_results"])
        return proxy.ProxyNodeQualityResult(key, True, quality_score=93)

    monkeypatch.setattr(proxy, "load_proxy_subscription_qualities",
                        lambda: pytest.fail("batch read a different active subscription"))
    monkeypatch.setattr(proxy, "assess_proxy_node_quality", assess)
    proxy.assess_proxy_node_qualities(
        current, settings=settings.settings_from_values({settings.SERVICE_PROXYCHECK}, {}),
        resolver=lambda *_a, **_kw: [(None, None, None, "", ("8.8.4.101", 0))],
        cached_quality_results=snapshot,
    )
    assert seen == [snapshot]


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
