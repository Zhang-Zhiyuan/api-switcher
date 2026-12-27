"""A same-source refresh must consider the measurements saved during download."""

import pytest

from core import remote_proxy as proxy
from test_proxy_latency_rename import node, publish as publish, restored, save


@pytest.mark.parametrize("existing", [False, True])
def test_first_verdict_during_download_survives_unambiguous_rename(publish, existing):
    old, other = publish(node("old"), node("other", 8443))
    if existing:
        save(other, latency=19)
    saved = []
    new, _ = publish(node("renamed"), node("other", 8443),
                     during_download=lambda: saved.append(save(old, latency=36)))
    values = restored()
    assert new in values and old not in values
    assert values[new]["measured_at"] == saved[0] and values[new]["latency_ms"] == 36
    assert not proxy.proxy_node_latency_needs_test(values[new])
    if existing:
        assert values[other]["latency_ms"] == 19


@pytest.mark.parametrize("source", [None, "nodes.yaml"])
def test_second_verdict_saved_during_rename_comparison_survives(publish, monkeypatch, source):
    first, second = publish(node("first"), node("second", 8443), source=source)
    save(first, latency=12)
    compare = proxy._renamed_latency_keys

    def finish_batch(*args, **kwargs):
        mapping = compare(*args, **kwargs)
        save(second, latency=29)
        return mapping

    monkeypatch.setattr(proxy, "_renamed_latency_keys", finish_batch)
    a, b = publish(node("a"), node("b", 8443), source=source)
    values = restored()
    assert set(values) == {a, b}
    assert [values[key]["latency_ms"] for key in (a, b)] == [12, 29]


@pytest.mark.parametrize("changed", ["connection", "alias"])
def test_new_measurement_must_not_match_changed_or_ambiguous_connection(publish, changed):
    old, = publish(node("old"))
    replacement = [node("new", 8443)] if changed == "connection" else [node("new"), node("alias")]
    keys = publish(*replacement, during_download=lambda: save(old))
    assert set(keys).isdisjoint(restored())
