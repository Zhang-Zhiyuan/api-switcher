"""Picker freshness transitions without GUI timers, user files or network."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace

import pytest

from core import remote_proxy
from ui.theme import COLORS
from ui.widgets import proxy_node_picker as module


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2030, 1, 1, tzinfo=timezone.utc), "reads": 0}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"] if tz is not None else state["now"].replace(tzinfo=None)

    def read():
        state["reads"] += 1
        return state["now"].timestamp()

    monkeypatch.setattr(remote_proxy, "datetime", Clock)
    monkeypatch.setattr(module, "time", SimpleNamespace(time=read, monotonic=time.monotonic))
    return state


def record(clock, *, ok=True, age=0, cancelled=False):
    return {"ok": ok and not cancelled, "latency_ms": 23 if ok and not cancelled else None,
            "measured_at": (clock["now"] - timedelta(seconds=age)).isoformat(),
            "attempts": 1, "detail": "synthetic", "cancelled": cancelled}


def picker(records):
    obj = object.__new__(module.ProxyNodePicker)
    obj._nodes = [remote_proxy.ProxySubscriptionNode(index, {
        "name": f"US-synthetic-{index}", "type": "http", "server": f"node-{index}.example.test", "port": 8080,
    }) for index in range(len(records))]
    obj._latency_results = {remote_proxy.proxy_subscription_node_key(item): value
                            for item, value in zip(obj._nodes, records) if value is not None}
    obj._quality_results = {}
    obj._node_meta = {}
    obj._metadata_version = 0
    obj._metadata_checked_at = None
    obj._metadata_next_expiry = None
    obj._filter_cache_key = None
    obj._filter_cache_nodes = ()
    obj._visible_checkboxes = {}
    obj._checked_keys = set()
    obj._visible_group_headers = []
    obj._scope_label = obj._on_scope_change = None
    obj._destroyed = False
    obj._render_after_id = None
    obj._render_deferred = False
    obj._summary_label = None
    obj._search_entry = obj._region_combo = obj._quality_combo = None
    mode = {"value": "全部"}
    obj._filter_combo = SimpleNamespace(get=lambda: mode["value"])
    obj.mode = mode
    obj._build_node_metadata()
    return obj


def matches(obj, name):
    obj.mode["value"] = name
    return obj._filtered_nodes()


def test_partial_ssh_coverage_keeps_latency_visible_and_pending(clock):
    result = remote_proxy.ProxyNodeLatencyResult(
        "synthetic", True, latency_ms=21, partial_coverage=True, measured_at=clock["now"].isoformat(),
    )
    obj = picker([result])
    assert matches(obj, "未完成") == matches(obj, "可连") == obj._nodes
    assert not matches(obj, "不可连")
    label, color = obj._row_presentation(obj._nodes[0])[3:5]
    assert "21ms" in label and "部分未测" in label and color == COLORS["warning"]
    assert matches(obj, "待补测") == obj._nodes
    clock["now"] += timedelta(minutes=31)
    assert matches(obj, "待补测") == matches(obj, "已过期") == obj._nodes
    assert not matches(obj, "未完成") and not matches(obj, "可连")
    assert obj._row_presentation(obj._nodes[0])[3:5] == ("已过期", COLORS["muted_soft"])


def test_completed_ssh_mixed_verdict_is_visible_searchable_and_not_pending(clock):
    stamp = clock["now"].isoformat()
    passed = remote_proxy.ProxyNodeLatencyResult("key", True, latency_ms=21, measured_at=stamp)
    failed = remote_proxy.ProxyNodeLatencyResult("key", False, measured_at=stamp)
    mixed = remote_proxy.SSHNodeLatencyResult(
        "key", True, latency_ms=21, measured_at=stamp, detail="1/2 可用；source-a 未连通",
        server_results=(("source-a", failed), ("source-b", passed)),
    )
    good = replace(mixed, detail="2/2 可用", server_results=(("source-a", passed), ("source-b", passed)))
    bad = replace(mixed, ok=False, latency_ms=None, detail="source-a、source-b 未连通",
                  server_results=(("source-a", failed), ("source-b", failed)))
    obj = picker([mixed, good, bad])
    assert matches(obj, "可连") == obj._nodes[:2]
    assert matches(obj, "不可连") == obj._nodes[2:]
    assert not matches(obj, "未完成") and not matches(obj, "待补测")
    detail, label, color = obj._row_presentation(obj._nodes[0])[2:5]
    assert "source-a" in detail and "21ms" in label and "部分可连" in label
    assert color == COLORS["warning"]
    assert obj._row_presentation(obj._nodes[1])[4] == COLORS["success"]
    assert obj._row_presentation(obj._nodes[2])[4] == COLORS["danger"]
    summary = {}
    obj._summary_label = SimpleNamespace(configure=summary.update)
    obj._render_plan_pending = False
    obj._update_summary_label(match_count=3)
    assert "测速完成 3/3" in summary["text"] and "全部可连 1  ·  部分可连 1" in summary["text"]
    obj._search_entry = SimpleNamespace(get=lambda: "部分可连")
    assert matches(obj, "全部") == obj._nodes[:1]
    clock["now"] += timedelta(minutes=31)
    assert not matches(obj, "全部")
    assert obj._summary_counts["mixed"] == 0
    assert obj._row_presentation(obj._nodes[0])[3:5] == ("已过期", COLORS["muted_soft"])


def test_pending_matches_actual_retry_scope_and_refreshes_on_expiry(clock):
    from ui.subscription_view import missing_nodes

    records = [
        record(clock, age=1799), record(clock, ok=False),
        None, record(clock, cancelled=True), dict(record(clock), incomplete=True, ok=False),
        record(clock, age=1820), dict(record(clock), latency_ms=-2),
        dict(record(clock), partial_coverage=True),
    ]
    obj = parsed_picker(records)
    assert obj._summary_counts["multi_server"]
    assert "部分未测" in obj._row_presentation(obj._nodes[-1])[3]
    for expected in (6, 7, 8):
        pending = matches(obj, "待补测")
        assert tuple(pending) == missing_nodes(obj._nodes, obj._latency_results)
        assert len(pending) == obj._summary_counts["pending"] == expected
        clock["now"] += timedelta(seconds=2 if expected == 6 else 1800)


@pytest.mark.parametrize("prefer_quality", [False, True])
def test_fresh_node_moves_onto_first_page_when_earlier_results_expire(clock, prefer_quality):
    obj = parsed_picker([record(clock, age=1799) for _ in range(40)] + [record(clock)])
    obj._prefer_quality_sort = prefer_quality
    selected = obj._nodes[-1]
    obj._selected_key = obj._node_key(selected)
    obj._checked_keys = {obj._selected_key}
    clock["now"] += timedelta(seconds=2)
    assert matches(obj, "全部")[0] is selected
    assert matches(obj, "可连") == [selected]
    assert len(matches(obj, "待补测")) == 40
    assert obj.selected_item() is selected and obj.checked_items() == [selected]


def test_one_freshness_read_per_row_for_label_filters_and_counts(clock, monkeypatch):
    checks = []
    original = remote_proxy.proxy_node_latency_fresh

    def count(result):
        checks.append(result)
        return original(result)

    monkeypatch.setattr(remote_proxy, "proxy_node_latency_fresh", count)
    obj = picker([record(clock), record(clock, ok=False), record(clock, age=1802)])
    assert matches(obj, "待补测") == obj._nodes[-1:]
    assert len(checks) == 3


def test_fresh_failed_expired_cancelled_and_missing_have_distinct_filters(clock):
    obj = picker([record(clock), record(clock, ok=False), record(clock, age=1801),
                  record(clock, ok=False, age=1801), record(clock, cancelled=True), None])
    assert matches(obj, "可连") == obj._nodes[:1]
    assert matches(obj, "不可连") == obj._nodes[1:2]
    assert matches(obj, "已过期") == obj._nodes[2:4]
    assert matches(obj, "已取消") == obj._nodes[4:5]
    assert matches(obj, "未测速") == obj._nodes[5:]
    assert obj._summary_counts["ok"] == 1 and obj._summary_counts["expired"] == 2
    for item in obj._nodes[2:4]:
        meta = obj._metadata_for(item)
        assert meta["latency_label"] == "已过期" and not meta["latency_unreachable"]
        assert obj._row_presentation(item)[4] == COLORS["muted_soft"]


def test_expiry_invalidates_cached_filter_text_search_and_summary_on_interaction(clock):
    obj = picker([record(clock, age=1799)])
    assert matches(obj, "可连") == obj._nodes
    version = obj._metadata_version
    clock["now"] += timedelta(seconds=2)
    assert matches(obj, "可连") == []
    assert obj._metadata_version == version + 1
    assert matches(obj, "不可连") == []
    assert matches(obj, "已过期") == obj._nodes
    assert obj._metadata_for(obj._nodes[0])["latency_label"] == "已过期"
    assert obj._summary_counts["ok"] == 0 and obj._summary_counts["expired"] == 1
    obj._search_entry = SimpleNamespace(get=lambda: "已过期")
    assert matches(obj, "全部") == obj._nodes
    assert obj._metadata_version == version + 1  # no repeated full rebuild


def test_only_earliest_expiry_rebuilds_then_tracks_next_boundary(clock):
    obj = picker([record(clock, age=1799), record(clock, age=1200)])
    version = obj._metadata_version
    clock["now"] += timedelta(seconds=2)
    assert len(matches(obj, "可连")) == 1
    assert obj._metadata_version == version + 1
    for _ in range(30):
        matches(obj, "可连")
    assert obj._metadata_version == version + 1
    clock["now"] += timedelta(seconds=600)
    assert matches(obj, "可连") == []
    assert obj._metadata_version == version + 2
    assert obj._metadata_next_expiry is None


def test_cached_per_row_access_does_not_poll_clock_or_create_timers(clock):
    obj = picker([record(clock) for _ in range(1000)])
    reads = clock["reads"]
    for item in obj._nodes:
        obj._metadata_for(item)
        obj._row_presentation(item)
    assert clock["reads"] == reads
    version = obj._metadata_version
    assert len(matches(obj, "可连")) == 1000
    assert len(matches(obj, "可连")) == 1000
    assert clock["reads"] == reads + 2
    assert obj._metadata_version == version


def test_tab_activation_revalidates_completed_view_without_changing_selection(clock):
    obj = picker([record(clock, age=1799)])
    obj._render_deferred = False
    obj._selected_key = remote_proxy.proxy_subscription_node_key(obj._nodes[0])
    obj._checked_keys = {obj._selected_key}
    renders = []
    obj._request_render_nodes = renders.append
    obj._resume_background_work()
    assert not renders
    clock["now"] += timedelta(seconds=2)
    # Inactivity itself performs no work; no timer was installed.
    assert obj._summary_counts["ok"] == 1
    obj._resume_background_work()
    assert renders == [20] and obj._summary_counts["ok"] == 0
    assert obj._selected_key and obj._checked_keys == {obj._selected_key}
    obj._resume_background_work()
    assert renders == [20]


def test_backward_clock_adjustment_revalidates_expired_cache(clock):
    obj = picker([record(clock, age=1801)])
    assert matches(obj, "已过期") == obj._nodes
    clock["now"] -= timedelta(seconds=10)
    assert matches(obj, "可连") == obj._nodes
    assert matches(obj, "已过期") == []


@pytest.mark.parametrize("action", ["check", "batch", "scope"])
def test_filter_action_after_expiry_requests_one_repaint(clock, monkeypatch, action):
    obj = picker([record(clock, age=1799), record(clock)])
    assert matches(obj, "可连") == obj._nodes
    renders = []
    obj._request_render_nodes = renders.append
    monkeypatch.setattr(module, "is_active_tab", lambda _: True)
    clock["now"] += timedelta(seconds=2)
    if action == "check":
        obj._set_matching_checked(True)
        assert obj.checked_items() == obj._nodes[1:]
    elif action == "batch":
        assert obj.batch_items() == obj._nodes[1:]
    else:
        assert obj.batch_scope_label() == "当前筛选 1 个节点"
    assert obj.filtered_items() == obj._nodes[1:]
    assert renders == [20]


def test_hidden_expiry_consumed_by_scope_is_painted_on_resume(clock, monkeypatch):
    obj = picker([record(clock, age=1799)])
    renders = []
    obj._request_render_nodes = renders.append
    monkeypatch.setattr(module, "is_active_tab", lambda _: False)
    clock["now"] += timedelta(seconds=2)
    obj.filtered_items()
    assert obj._render_deferred and not renders
    monkeypatch.setattr(module, "is_active_tab", lambda _: True)
    obj._resume_background_work()
    obj._resume_background_work()
    assert renders == [20]


@pytest.mark.parametrize("state", ["pending", "destroyed", "rendering"])
def test_expiry_does_not_schedule_redundant_or_late_render(clock, state):
    obj = picker([record(clock, age=1799)])
    obj._render_after_id = "pending" if state == "pending" else None
    obj._destroyed = state == "destroyed"
    obj._request_render_nodes = lambda *_: pytest.fail("unexpected render request")
    clock["now"] += timedelta(seconds=2)
    if state == "rendering":
        obj._filtered_nodes()  # The renderer itself consumes this snapshot.
    else:
        obj.filtered_items()
    assert obj._summary_counts["expired"] == 1


def test_future_timestamp_transitions_into_core_tolerance_on_interaction(clock):
    obj = picker([record(clock, age=-600)])
    assert matches(obj, "可连") == []
    clock["now"] += timedelta(seconds=301)
    assert matches(obj, "可连") == obj._nodes


@pytest.mark.parametrize("broken", [float("inf"), -1, True, "not-a-number"])
def test_invalid_latency_is_unmeasured_not_failed_or_expired(clock, broken):
    value = record(clock)
    value["latency_ms"] = broken
    obj = picker([value])
    assert matches(obj, "不可连") == matches(obj, "可连") == matches(obj, "已过期") == []
    assert matches(obj, "未测速") == obj._nodes
    assert obj._metadata_for(obj._nodes[0])["latency_label"] == "结果无效"
    assert obj._row_presentation(obj._nodes[0])[4] == COLORS["muted_soft"]


def test_bad_or_absent_timestamp_never_enters_unreachable(clock):
    values = [record(clock, ok=False), record(clock, ok=False)]
    values[0]["measured_at"] = "invalid-date"
    values[1].pop("measured_at")
    obj = picker(values)
    assert matches(obj, "不可连") == matches(obj, "可连") == []
    assert obj._metadata_next_expiry is None


def parsed_picker(records):
    obj = picker(records)
    obj._nodes = [replace(item, node_key=obj._node_key(item), region=obj._node_region(item))
                  for item in obj._nodes]
    obj._build_node_metadata()
    return obj


def test_reparsed_subscription_reuses_only_unchanged_unexpired_metadata(clock, monkeypatch):
    obj = parsed_picker([record(clock, age=1799)] + [record(clock) for _ in range(99)])
    previous = obj._nodes
    rebuilt = []
    build = obj._build_item_metadata

    def spy(item):
        rebuilt.append(item)
        return build(item)

    def reparse():
        obj._nodes = [replace(item, node=dict(item.node)) for item in obj._nodes]
        obj._build_node_metadata()

    monkeypatch.setattr(obj, "_build_item_metadata", spy)
    reparse()
    assert not rebuilt
    assert not set(map(id, previous)).intersection(obj._node_meta)
    assert list(map(id, matches(obj, "可连"))) == list(map(id, obj._nodes))
    assert obj.group_items(obj._nodes[0].region)[0] is obj._nodes[0]

    obj._latency_results[obj._nodes[-1].node_key]["ok"] = False
    reparse()
    assert rebuilt == obj._nodes[-1:] and matches(obj, "不可连") == obj._nodes[-1:]
    rebuilt.clear()
    clock["now"] += timedelta(seconds=2)
    reparse()
    assert rebuilt == obj._nodes[:1] and matches(obj, "已过期") == obj._nodes[:1]
    clock["now"] -= timedelta(seconds=10)
    reparse()
    assert matches(obj, "可连") == obj._nodes[:-1]


def test_reparsed_duplicate_keys_check_slot_name_and_mutable_result_identity(clock):
    obj = parsed_picker([record(clock)])
    first, = obj._nodes
    second = replace(first, index=1, node=dict(first.node, name="duplicate"))
    obj._nodes = [first, second]
    obj._build_node_metadata()
    first_meta, second_meta = map(obj._metadata_for, obj._nodes)
    obj._nodes = [replace(second), replace(first, node=dict(first.node, name="renamed"))]
    obj._build_node_metadata()
    assert obj._metadata_for(obj._nodes[0]) is second_meta
    assert obj._metadata_for(obj._nodes[1]) is not first_meta
    assert "duplicate" in obj._search_blob(obj._nodes[0])
    assert "renamed" in obj._search_blob(obj._nodes[1])
    assert obj._summary_counts["measured"] == 2

    retired = obj._latency_results[first.node_key]
    current = obj._latency_results[first.node_key] = dict(retired)
    obj._nodes = [replace(item) for item in obj._nodes]
    obj._build_node_metadata()
    retired["ok"] = False
    assert all(obj._latency_for(item) is current for item in obj._nodes)
    assert matches(obj, "可连") == obj._nodes


def test_ranked_progress_recomputes_only_changed_and_expiring_nodes(clock, monkeypatch):
    obj = parsed_picker([record(clock, age=1799), record(clock), None, record(clock)])
    expires, stays, new, removed = obj._nodes
    rebuilt = []
    build = obj._build_item_metadata

    def spy(item):
        rebuilt.append(item)
        return build(item)

    monkeypatch.setattr(obj, "_build_item_metadata", spy)
    obj._nodes = [new, stays, expires]
    obj._latency_results[new.node_key] = remote_proxy.ProxyNodeLatencyResult(
        new.node_key, True, latency_ms=13, measured_at=clock["now"].isoformat(),
    )
    obj._build_node_metadata()
    assert rebuilt == [new]
    assert id(removed) not in obj._node_meta
    assert matches(obj, "可连") == obj._nodes
    clock["now"] += timedelta(seconds=2)
    assert matches(obj, "已过期") == [expires]
    assert rebuilt == [new, expires]
    assert obj._summary_counts["ok"] == 2
    clock["now"] -= timedelta(seconds=10)
    assert matches(obj, "可连") == obj._nodes


def test_mutating_cached_results_updates_badge_search_and_filter(clock):
    obj = parsed_picker([record(clock)])
    item, = obj._nodes
    key = item.node_key
    obj._quality_results[key] = {"ok": True, "sources": ["ipapi"], "quality_label": "住宅"}
    obj._build_node_metadata()
    before = obj._metadata_for(item)
    obj._quality_results[key]["sources"].clear()
    obj._quality_results[key]["quality_label"] = "机房"
    # Equality between True and 1 must not revive malformed cached evidence.
    obj._latency_results[key]["ok"] = 1
    obj._build_node_metadata()
    assert obj._metadata_for(item) is not before
    assert obj._metadata_for(item)["quality_sources"] == ()
    assert "机房" in obj._search_blob(item) and "住宅" not in obj._search_blob(item)
    assert matches(obj, "可连") == [] and matches(obj, "未测速") == [item]
    item.node["name"] = "改名"
    obj._build_node_metadata()
    assert "改名" in obj._search_blob(item)
    retired = obj._latency_results[key]
    obj._latency_results[key] = dict(retired)
    obj._build_node_metadata()
    retired["ok"] = True
    assert obj._latency_for(item) is obj._latency_results[key]


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+12:00", "9999-12-31T23:59:59-12:00"])
def test_bad_timezone_boundary_cannot_break_all_latency_rows(clock, stamp):
    broken = dict(record(clock), measured_at=stamp)
    obj = parsed_picker([broken, record(clock)])
    assert matches(obj, "可连") == obj._nodes[1:]
    assert matches(obj, "已过期") == obj._nodes[:1]
    assert remote_proxy.sort_proxy_subscription_nodes(obj._nodes, obj._latency_results)[0] is obj._nodes[1]


def test_latency_ranking_does_not_repeat_quality_classification(clock, monkeypatch):
    obj = parsed_picker([record(clock), None])
    monkeypatch.setattr(remote_proxy, "proxy_node_quality_for_ai_proxy_ok",
                        lambda result: pytest.fail("quality only affects quality ranking"))
    assert list(remote_proxy.sort_proxy_subscription_nodes(obj._nodes, obj._latency_results)) == obj._nodes
