"""Live quality feedback must describe this batch only, even after a cache hit."""

from types import SimpleNamespace

import pytest

from core import network_diagnostic_settings, remote_proxy as proxy
from test_proxy_quality_startup_recovery import InlineThread
from ui.tabs import local_proxy_tab, ssh_tab


def _nodes():
    return proxy.parse_proxy_subscription_content(
        "proxies:\n" + "\n".join(
            f"  - {{ name: US-{i}, type: vless, server: example-{i}.invalid, port: 443 }}"
            for i in range(5)
        )
    )


def test_batch_reuse_is_ephemeral_even_with_legacy_cache_and_in_memory_results():
    node = _nodes()[0].node
    primary = proxy.ProxyNodeQualityResult(
        "original", True, ip="192.0.2.1", quality_signature="signature", detail="原始详情",
        sources=("netcoffee",), attempted_sources=("netcoffee",), coverage_complete=True,
        classification_basis="信誉源网络/风险字段",
    )
    reused = proxy._proxy_node_quality_result_for_node(primary, node)
    assert reused.batch_reused
    key = reused.node_key
    saved = proxy._proxy_subscription_quality_payload({key: reused})[key]
    assert "batch_reused" not in saved and saved["detail"] == primary.detail
    legacy = dict(saved, detail=reused.detail, batch_reused=True)
    for cached in (legacy, reused):
        hit = proxy._cached_proxy_node_quality_result(
            key, reused.host, "US", primary.ip, primary.quality_signature, {key: cached}, 300,
        )
        assert hit.cached and not hit.batch_reused
        assert "同一 IP 批次复用" not in hit.detail
    counts = proxy.ProxyQualityCounts().reconciled({key: legacy})
    assert counts.complete == 1 and counts.reused == 0


def test_cancelled_group_is_not_reuse_or_failure():
    nodes = _nodes()
    first = proxy._proxy_quality_cancelled_result(nodes[0].node)
    second = proxy._proxy_node_quality_result_for_node(first, nodes[1].node)
    assert not second.batch_reused
    counts = proxy.ProxyQualityCounts().reconciled({r.node_key: r for r in (first, second)})
    assert counts.total == counts.cancelled == 2
    assert counts.failed == counts.reused == counts.cached == counts.tested == 0


@pytest.mark.parametrize("module,cls,prefix", [
    (local_proxy_tab, local_proxy_tab.LocalProxyTab, "_"),
    (ssh_tab, ssh_tab.SSHTab, "_proxy_"),
])
def test_quality_recommendation_excludes_aliases_and_out_of_batch_cache(monkeypatch, module, cls, prefix):
    from test_ai_route_alias_policy import fixture_nodes
    from test_ai_route_primary_policy import key, node, rejected_quality

    rejected, alias, allowed, qualities = fixture_nodes("quality")
    cached, incomplete = node(3, "cache"), node(4, "cancelled")

    def good(item, score):
        return rejected_quality(item, ip_type="家宽", risk_score=1, quality_score=score)

    qualities.update({key(cached): good(cached, 99), key(incomplete): good(incomplete, 98)})
    measured = {key(alias): good(alias, 96), key(allowed): good(allowed, 89)}
    tab = object.__new__(cls)
    recommendations = []
    setattr(tab, prefix + "busy", False)
    setattr(tab, prefix + "quality_results", qualities)
    setattr(tab, prefix + "latency_results", {})
    setattr(tab, prefix + "subscription_nodes", [alias, rejected, allowed, cached, incomplete])
    setattr(tab, prefix + "subscription_picker", SimpleNamespace(selected_item=lambda: allowed))
    setattr(tab, prefix + "subscription_quality_scope", lambda *_: ([alias, allowed, incomplete], "合成范围"))
    setattr(tab, "_current" + prefix + "subscription_profile_id", lambda: "synthetic")
    setattr(tab, "_set" + prefix + "busy", lambda *_: None)
    setattr(tab, "_set" + prefix + "subscription_nodes", lambda *_, **kw: recommendations.append(kw["preserve_key"]))
    setattr(tab, "_set" + prefix + "status", lambda *_: None)
    tab.winfo_exists = lambda: True
    tab.winfo_toplevel = lambda: None
    tab._run_on_ui_thread = lambda callback: callback()
    monkeypatch.setattr(module.threading, "Thread", InlineThread)
    monkeypatch.setattr(module, "show_toast", lambda *_, **kw: None)
    settings = network_diagnostic_settings.settings_from_values({"netcoffee"}, {})
    monkeypatch.setattr(network_diagnostic_settings, "load_settings", lambda: settings)
    monkeypatch.setattr(proxy, "assess_proxy_node_qualities", lambda *_a, **_kw: measured)
    monkeypatch.setattr(proxy, "merge_proxy_subscription_qualities", lambda *_a, **_kw: None)

    getattr(tab, "_measure" + prefix + "subscription_qualities")()
    assert recommendations == [key(allowed)]


@pytest.mark.parametrize("module,cls,prefix", [
    (local_proxy_tab, local_proxy_tab.LocalProxyTab, "_"),
    (ssh_tab, ssh_tab.SSHTab, "_proxy_"),
])
@pytest.mark.parametrize("cancelled", [True, False])
def test_quality_progress_matches_completion(monkeypatch, module, cls, prefix, cancelled):
    nodes = _nodes()
    keys = [proxy.proxy_subscription_node_key(item) for item in nodes]
    primary = proxy.ProxyNodeQualityResult(
        keys[0], True, coverage_complete=True, cached=True, detail="长" * 220,
    )
    reused = proxy._proxy_node_quality_result_for_node(primary, nodes[1].node)
    assert reused.detail == primary.detail and reused.batch_reused
    rows = [
        primary, reused, proxy.ProxyNodeQualityResult(keys[2], True),
        proxy.ProxyNodeQualityResult(keys[3], False),
        proxy.ProxyNodeQualityResult(keys[4], False, quality_label="已取消" if cancelled else "失败"),
    ]

    def assess(_nodes, *, progress_callback, cancel_event, **_kwargs):
        for index, row in enumerate(rows, 1):
            progress_callback(index, len(rows), row)
        cancel_event.set()  # A late click cannot change already completed outcomes.
        return {row.node_key: row for row in rows}

    tab = object.__new__(cls)
    statuses, toasts, saved = [], [], {}
    selected = None if cancelled else nodes[0]
    setattr(tab, prefix + "busy", False)
    setattr(tab, prefix + "quality_results", {})
    setattr(tab, prefix + "latency_results", {})
    setattr(tab, prefix + "subscription_nodes", nodes)
    setattr(tab, prefix + "subscription_picker", SimpleNamespace(selected_item=lambda: selected))
    setattr(tab, prefix + "subscription_quality_scope", lambda *_: (nodes, "合成范围"))
    setattr(tab, "_current" + prefix + "subscription_profile_id", lambda: "synthetic")
    setattr(tab, "_set" + prefix + "busy", lambda *_: None)
    setattr(tab, "_set" + prefix + "subscription_nodes", lambda *_, **kw: None)
    setattr(tab, "_set" + prefix + "status", lambda text, *_: statuses.append(text))
    tab.winfo_exists = lambda: True
    tab.winfo_toplevel = lambda: None
    tab._run_on_ui_thread = lambda callback: callback()
    monkeypatch.setattr(module.threading, "Thread", InlineThread)
    monkeypatch.setattr(module, "show_toast", lambda *_, **kw: toasts.append(kw))
    settings = network_diagnostic_settings.settings_from_values({"netcoffee"}, {})
    monkeypatch.setattr(network_diagnostic_settings, "load_settings", lambda: settings)
    monkeypatch.setattr(proxy, "assess_proxy_node_qualities", assess)
    monkeypatch.setattr(proxy, "best_proxy_subscription_node_for_ai_proxy", lambda *_: selected)
    monkeypatch.setattr(proxy, "merge_proxy_subscription_qualities", lambda values, **kw: saved.update(values))

    getattr(tab, "_measure" + prefix + "subscription_qualities")()
    expected = f"完整 2，部分 1，失败 {2 - int(cancelled)}，取消 {int(cancelled)}；缓存命中 2，同 IP 复用 1"
    assert "5/5" in statuses[-2] and expected in statuses[-2]
    assert expected in statuses[-1]
    assert ("家宽检测已停止" if cancelled else "家宽检测完成") in statuses[-1]
    assert set(saved) == set(keys[:3])
    if cancelled:
        assert toasts[-1]["severity"] == "warning"
