"""Native proof that quick-test ranking reorders retained controls, not subscriptions."""
import pytest

from core import remote_proxy
from test_proxy_picker_responsiveness import assert_layout, drain, node, view as _view_fixture


view = _view_fixture


def test_latency_sort_keeps_native_rows_and_previously_bound_commands(view, tk_root):
    picker = view.picker
    original = picker._row_cache.copy()
    generation = picker._node_scope_generation
    selected = []
    picker._on_select = selected.append
    chosen = view.nodes[2]
    key = picker._node_key(chosen)
    old_button = original[key]["button"]
    old_checkbox = original[key]["checkbox"]
    old_checkbox.toggle()
    results = {
        picker._node_key(item): remote_proxy.ProxyNodeLatencyResult(
            picker._node_key(item), True, latency_ms=len(view.nodes) - index,
        ) for index, item in enumerate(view.nodes)
    }
    ranked = remote_proxy.sort_proxy_subscription_nodes(view.nodes, results)
    assert list(ranked) != view.nodes
    picker.set_nodes(ranked, results)
    drain(tk_root, picker)
    assert picker._node_scope_generation == generation
    assert all(picker._row_cache[key] is value for key, value in original.items())
    assert_layout(picker)
    assert picker._checked_keys == {key}
    old_button.invoke()
    assert picker.selected_key() == key and selected == [chosen]
    old_checkbox.toggle()
    assert not picker._checked_keys


@pytest.mark.parametrize("count", [24, 40])
def test_interrupted_native_reorders_finish_with_latest_order_without_new_rows(view, tk_root, count):
    picker = view.picker
    view.nodes = [node(index) for index in range(count)]
    picker.set_nodes(view.nodes)
    drain(tk_root, picker)
    original = picker._row_cache.copy()
    generation = picker._node_scope_generation
    for nodes in (list(reversed(view.nodes)), view.nodes[4:] + view.nodes[:4], view.nodes[::2] + view.nodes[1::2]):
        picker.set_nodes(nodes)
    drain(tk_root, picker)
    assert picker._nodes == view.nodes[::2] + view.nodes[1::2]
    assert picker._node_scope_generation == generation
    assert all(picker._row_cache[key] is value for key, value in original.items())
    assert_layout(picker)


def test_interrupted_reorders_across_pages_preserve_selection_and_selection_scope(view, tk_root):
    picker = view.picker
    nodes = [node(index) for index in range(120)]
    picker.set_nodes(nodes)
    drain(tk_root, picker)
    key = picker._node_key(nodes[1])
    picker._row_cache[key]["checkbox"].toggle()
    picker._row_cache[key]["button"].invoke()
    generation = picker._node_scope_generation
    ranked = nodes[40:] + nodes[:40]
    picker.set_nodes(reversed(nodes))
    picker.set_nodes(ranked)
    drain(tk_root, picker)
    assert picker._node_scope_generation == generation
    assert set(picker._row_cache) == {picker._node_key(item) for item in ranked[:40]}
    assert picker.selected_key() == key and picker.batch_items() == [nodes[1]]
    assert picker.filtered_items() == ranked


def test_progress_during_first_paint_keeps_created_rows_and_latest_results(view, monkeypatch, tk_root):
    """A changing score must not restart a partially built page at row one."""
    from test_ui_render_performance import scheduler

    picker = view.picker
    nodes = [node(index) for index in range(36)]
    created = []
    original = picker._render_row

    def track(item, **options):
        original(item, **options)
        created.append(picker._row_cache[picker._node_key(item)]["row"])

    monkeypatch.setattr(picker, "_render_row", track)
    monkeypatch.setattr(picker, "RENDER_BATCH_SIZE", 2)
    monkeypatch.setattr(picker, "UI_BATCH_BUDGET_SECONDS", 1.0)
    # Step only the picker's batch timers. Tk can otherwise finish an entire
    # page in a single update on a busy Windows desktop.
    with monkeypatch.context() as timers:
        timers.setattr(picker, "after", picker.after)
        timers.setattr(picker, "after_cancel", picker.after_cancel)
        pending, finish = scheduler(picker)
        picker.set_nodes(nodes)
        while not created:
            pending.pop(next(iter(pending)))()
        assert len(created) == 1
        first_key = picker._node_key(nodes[0])
        picker._row_cache[first_key]["checkbox"].toggle()
        results = {}
        for offset in (1, 16, 8, 24):
            item = nodes[offset]
            key = picker._node_key(item)
            results[key] = remote_proxy.ProxyNodeLatencyResult(key, True, latency_ms=offset)
            ranked = nodes[offset:] + nodes[:offset]
            picker.set_nodes(ranked, results)
            if pending:
                pending.pop(next(iter(pending)))()
        finish()

    drain(tk_root, picker)
    assert len(created) == len(nodes)
    assert picker._row_cache[first_key]["row"] is created[0]
    assert picker.checked_items() == [nodes[0]]
    assert picker.filtered_items() == ranked
    assert_layout(picker)
    for key, result in results.items():
        assert picker._row_cache[key]["labels"][2].cget("text") == result.label()
    assert sum(header["ok"] for header in picker._visible_group_headers) == len(results)
