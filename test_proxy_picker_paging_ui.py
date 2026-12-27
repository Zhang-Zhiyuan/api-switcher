"""Native paging tests use only synthetic subscriptions and never probe hosts."""
import time
from types import SimpleNamespace

import customtkinter as ctk
import pytest

from core.remote_proxy import ProxySubscriptionNode
from core import remote_proxy
from ui.widgets import proxy_node_picker as module


def nodes(count=1000, offset=0):
    return [ProxySubscriptionNode(index + offset, {
        "name": f"美国-合成长节点名称-{index:04}-" + "线路详情" * 12,
        "type": "http", "server": "synthetic.example.invalid", "port": 1000 + offset + index,
    }) for index in range(count)]


def drain(view):
    picker = view.picker
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        view.root.update()
        if not (picker._render_after_id or picker._render_batch_after_id
                or picker._render_plan_pending or picker._checkbox_sync_after_id):
            return
        time.sleep(0.003)
    pytest.fail("bounded native page did not finish within 25 seconds")


def settle(root):
    until = time.monotonic() + 0.2
    while time.monotonic() < until:
        root.update()
        time.sleep(0.005)


def size_for_scale(view, width, height, scale):
    # CTkToplevel temporarily locks its dimensions during a scaling change.
    # Resize before changing the scale and verify the actual client area,
    # otherwise screenshots can silently use the previous case's geometry.
    expected = view.window._apply_window_scaling(width)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        view.window.geometry(f"{width}x{height}+30+30")
        view.root.update()
        if abs(view.window.winfo_width() - expected) <= 1:
            break
        time.sleep(0.025)
    ctk.set_widget_scaling(scale)
    settle(view.root)
    assert abs(view.window.winfo_width() - expected) <= 1


@pytest.fixture
def view(tk_root, monkeypatch):
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda *args: errors.append(args))
    monkeypatch.setattr(module, "is_active_tab", lambda _widget: True)
    monkeypatch.setattr(module, "scroll_idle_remaining_ms", lambda *_args, **_kwargs: 0)
    window = ctk.CTkToplevel(tk_root)
    window.geometry("740x760+30+30")
    picker = module.ProxyNodePicker(window)
    picker.pack(fill="both", expand=True, padx=12, pady=12)
    view = SimpleNamespace(root=tk_root, window=window, picker=picker, nodes=nodes())
    picker.set_nodes(view.nodes)
    drain(view)
    try:
        yield view
    finally:
        window.destroy()
        tk_root.update()
        assert not errors


def test_large_subscription_has_bounded_native_rows_but_complete_test_scope(view):
    picker = view.picker
    assert len(picker._row_cache) == len(picker._visible_node_rows) == 40
    assert picker.filtered_items() == picker.batch_items() == view.nodes
    picker._visible_group_headers[0]["toggle"].invoke()
    assert picker.checked_items() == picker.batch_items() == view.nodes
    drain(view)
    assert all(variable.get() for _checkbox, variable in picker._visible_checkboxes.values())
    picker._visible_group_headers[0]["toggle"].invoke()
    picker._set_matching_checked(True)
    assert picker.checked_items() == view.nodes
    emitted = []
    picker._on_group_quality = lambda region, items: emitted.append((region, list(items)))
    picker._emit_group_quality("美国")
    assert emitted == [("美国", view.nodes)]


def test_finished_latency_results_replace_untested_labels_across_pages(view):
    picker = view.picker
    results = {}
    for index, item in enumerate(view.nodes):
        key = picker._node_key(item)
        results[key] = remote_proxy.ProxyNodeLatencyResult(
            key, index % 3 != 0, latency_ms=20 + index if index % 3 else None,
            detail="synthetic measured failure" if index % 3 == 0 else "",
        )
    picker.set_nodes(view.nodes, results)
    drain(view)
    for page in (0, 12, 24):
        picker._page_index = page
        picker._render_nodes()
        drain(view)
        for key in picker._visible_node_rows:
            label = picker._row_cache[key]["labels"][2]
            assert label.cget("text") == remote_proxy.proxy_node_latency_label(results[key])
            assert "未测" not in label.cget("text")
    picker._filter_combo.set("未测速")
    picker._render_nodes()
    drain(view)
    assert not picker.filtered_items()
    assert "测速完成 1000/1000" in picker._summary_label.cget("text")
    picker._filter_combo.set("待补测")
    picker._render_nodes()
    drain(view)
    assert not picker.filtered_items()
    assert "暂无待补测节点" in picker._empty_message(1000, 0)


def test_config_rejection_is_visible_filterable_and_replaced_by_a_retest(view, tmp_path):
    from tools.ui_visual_audit import capture_window_image

    picker = view.picker
    items = nodes(3)
    for item, name in zip(items, ("美国 · 西部", "美国 · 东部", "美国 · 中部")):
        item.node["name"] = name
    rejected, good, failed = map(picker._node_key, items)
    results = {
        rejected: {"ok": False, "incomplete": True, "config_rejected": True,
                   "detail": "临时内核拒绝该节点配置，请检查协议和参数"},
        good: remote_proxy.ProxyNodeLatencyResult(good, True, 24),
        failed: remote_proxy.ProxyNodeLatencyResult(failed, False, attempts=1),
    }
    picker.set_nodes(items, results)
    drain(view)
    settle(view.root)
    assert picker._row_cache[rejected]["labels"][2].cget("text") == "配置异常"
    summary = picker._summary_label.cget("text")
    assert "测速完成 2/3" in summary and "不可连 1" in summary
    assert "待补测 1（配置异常 1）" in summary
    capture_window_image(view.window).save(tmp_path / "picker-config.png")
    for mode in ("未完成", "待补测"):
        picker._filter_combo.set(mode)
        picker._render_nodes()
        drain(view)
        assert picker.filtered_items() == [items[0]]
    picker.set_nodes(items, {**results, rejected: remote_proxy.ProxyNodeLatencyResult(rejected, True, 32)})
    drain(view)
    assert not picker.filtered_items()
    picker._reset_filters()
    drain(view)
    assert picker._row_cache[rejected]["labels"][2].cget("text") == "32ms"
    assert "测速完成 3/3" in picker._summary_label.cget("text")


def test_ssh_partial_success_is_distinct_from_missing_measurements(view, tmp_path):
    from tools.ui_visual_audit import capture_window_image
    from ui.tabs.ssh_tab import SSHTab

    picker = view.picker
    items = nodes(4)
    for item, name in zip(items, ("美国 · 西部", "美国 · 东部", "美国 · 中部", "美国 · 南部")):
        item.node["name"] = name
    good, mixed, missing, failed = map(picker._node_key, items)
    first = {key: remote_proxy.ProxyNodeLatencyResult(key, True, 24) for key in (good, mixed, missing)}
    first[failed] = remote_proxy.ProxyNodeLatencyResult(failed, False)
    other = {good: first[good], mixed: remote_proxy.ProxyNodeLatencyResult(mixed, False), failed: first[failed]}
    results = SSHTab._aggregate_proxy_latency_results(None, {"主机 A": first, "主机 B": other}, 2, items)
    picker.set_nodes(items, results)
    drain(view)
    settle(view.root)
    summary = picker._summary_label.cget("text")
    assert "测速完成 3/4  ·  全部可连 1  ·  部分可连 1  ·  不可连 1  ·  待补测 1" in summary
    assert "至少一台可连 3" in picker._visible_group_headers[0]["label"].cget("text")
    assert "部分可连" in picker._row_cache[mixed]["labels"][2].cget("text")
    assert "部分未测" in picker._row_cache[missing]["labels"][2].cget("text")
    capture_window_image(view.window).save(tmp_path / "picker-ssh-mixed.png")
    previous = ctk.ScalingTracker.widget_scaling
    try:
        for scale in (1.0, 1.5, 2.5):
            size_for_scale(view, int(520 * scale), 720, scale)
            header = picker._visible_group_headers[0]
            for label in (picker._summary_label, header["label"], picker._row_cache[mixed]["labels"][2]):
                assert label._label.winfo_reqheight() <= label.winfo_height()
            assert header["label"].winfo_rootx() + header["label"].winfo_width() <= header["toggle"].winfo_rootx()
            capture_window_image(view.window).save(tmp_path / f"ssh-mixed-{int(scale * 100)}.png")
    finally:
        ctk.set_widget_scaling(previous)
        settle(view.root)
    picker._filter_combo.set("待补测")
    picker._render_nodes()
    drain(view)
    assert picker.filtered_items() == [items[2]]


def test_summary_separates_missing_results_from_cancelled_and_incomplete(view, tmp_path):
    from tools.ui_visual_audit import capture_window_image

    picker = view.picker
    first, second = view.nodes[:2]
    cancelled_key, incomplete_key = picker._node_key(first), picker._node_key(second)
    assert "待补测" in picker._filter_combo.cget("values")
    picker._filter_combo.set("待补测")
    picker.set_nodes(view.nodes[:5], {
        cancelled_key: remote_proxy.ProxyNodeLatencyResult(cancelled_key, False, cancelled=True),
        incomplete_key: remote_proxy.ProxyNodeLatencyResult(incomplete_key, False, incomplete=True),
        picker._node_key(view.nodes[3]): remote_proxy.ProxyNodeLatencyResult(picker._node_key(view.nodes[3]), False),
        picker._node_key(view.nodes[4]): remote_proxy.ProxyNodeLatencyResult(picker._node_key(view.nodes[4]), True, 27),
    })
    drain(view)
    summary = picker._summary_label.cget("text")
    assert "未测 1" in summary
    assert "已取消 1" in summary and "未完成 1" in summary
    assert "测速完成 2/5" in summary and "待补测 3" in summary
    assert picker.filtered_items() == picker.batch_items() == view.nodes[:3]
    assert set(picker._visible_node_rows) == {picker._node_key(item) for item in view.nodes[:3]}
    settle(view.root)
    capture_window_image(view.window).save(tmp_path / "picker-pending.png")


def test_last_page_search_and_return_preserve_hidden_selection_and_checks(view):
    picker = view.picker
    selected = picker._node_key(view.nodes[950])
    assert picker.select_by_key(selected)
    picker._set_matching_checked(True)
    # Invoke real navigation commands without waiting for intermediate native
    # paints; only the latest render generation may create the final page.
    for _ in range(24):
        picker._next_page_button.invoke()
    drain(view)
    assert picker._page_index == 24
    assert len(picker._row_cache) == len(picker._visible_node_rows) == 40
    assert set(picker._visible_node_rows) == {picker._node_key(item) for item in view.nodes[960:]}
    assert picker.selected_key() == selected
    assert picker.checked_items() == picker.batch_items() == view.nodes
    assert picker._next_page_button.cget("state") == "disabled"
    assert picker._page_picker.get() == "第 25/25 页"
    picker._search_entry.insert(0, "-0999-")
    picker._render_nodes()
    drain(view)
    assert picker._page_index == 0
    assert not picker._page_bar.winfo_ismapped()
    assert picker.filtered_items() == [view.nodes[999]]
    assert picker.batch_items() == view.nodes  # Hidden checked nodes still take priority.
    picker._reset_filters()
    drain(view)
    assert picker._page_index == 0 and len(picker._visible_node_rows) == 40


def test_direct_jump_and_partial_teardown_round_trip(view, monkeypatch):
    picker = view.picker
    picker._page_picker.cget("command")("第 13/25 页")
    drain(view)
    assert list(picker._visible_node_rows) == [picker._node_key(item) for item in view.nodes[480:520]]
    monkeypatch.setattr(picker, "TEARDOWN_BATCH_SIZE", 1)
    # Tk.update() may drain multiple timer batches under load. Intercept the
    # timer instead to interrupt exactly after the first real widget teardown.
    batches = []
    with monkeypatch.context() as timers:
        timers.setattr(picker, "_schedule_teardown_batch", lambda *args: batches.append(args))
        # Page turns now repaint in place. Change subscriptions to trigger a
        # real teardown, then restore the first subscription during that work.
        picker.set_nodes(nodes(80, offset=2000))
        assert picker._page_index == 0
        picker._teardown_roots_batch(*batches.pop(), 0)
        assert len(picker._list_frame.winfo_children()) == 40
    picker.set_nodes(view.nodes)
    picker._page_picker.cget("command")("第 13/25 页")
    picker._teardown_roots_batch(*batches.pop())  # Stale next-page timer.
    drain(view)
    assert picker._page_picker.get() == "第 13/25 页"
    assert list(picker._visible_node_rows) == [picker._node_key(item) for item in view.nodes[480:520]]
    assert all(row.winfo_exists() for row, _button in picker._visible_node_rows.values())


def test_recycled_page_keeps_new_region_commands_and_ignores_old_clicks(view):
    picker = view.picker
    items = view.nodes[:40] + [
        ProxySubscriptionNode(index, {
            "name": f"日本-测试-{index}", "server": "jp.example.invalid", "type": "http", "port": 4000 + index,
        }) for index in range(11)
    ]
    quality = []
    picker._on_group_quality = lambda region, nodes: quality.append(region)
    picker.set_nodes(items)
    drain(view)
    selected = []
    picker._on_select = selected.append
    rows = {entry["row"] for entry in picker._row_cache.values()}
    first = picker._row_cache[picker._node_key(items[0])]
    stale_select = first["button"].cget("command")
    stale_toggle = first["checkbox"]._command  # CTkCheckBox has no cget("command").
    old_header, = picker._visible_group_headers
    hidden_select = picker._row_cache[picker._node_key(items[39])]["button"].cget("command")
    picker._next_page_button.invoke()
    drain(view)
    assert set(picker._visible_node_rows) == {picker._node_key(item) for item in items[40:]}
    assert {entry["row"] for entry in picker._row_cache.values()} == rows
    header, = picker._visible_group_headers
    assert header["region"] == "日本" and picker._list_frame.pack_slaves()[0] is header["frame"]
    assert first["labels"][0].cget("text") == items[40].node["name"]
    first["checkbox"].toggle()
    stale_select()
    hidden_select()
    stale_toggle()
    old_header["toggle"].invoke()
    old_header["quality"].invoke()
    assert not quality and not selected and picker.checked_items() == items[40:41]
    header["quality"].invoke()
    assert quality == ["日本"]
    first["button"].invoke()
    assert selected == items[40:41]
    header["toggle"].invoke()
    drain(view)
    assert picker.batch_items() == items[40:]
    picker._previous_page_button.invoke()
    drain(view)
    stale_select()
    assert selected == items[40:41]
    assert not any(var.get() for _, var in picker._visible_checkboxes.values())
    assert picker.checked_items() == items[40:]


def test_busy_and_stale_subscription_navigation_cannot_act_on_new_scope(view):
    picker = view.picker
    stale = picker._next_page_button.cget("command")
    picker.set_enabled(False)
    assert picker._previous_page_button.cget("state") == "disabled"
    assert picker._next_page_button.cget("state") == "disabled"
    stale()
    assert picker._page_index == 0
    picker.set_enabled(True)
    assert picker._next_page_button.cget("state") == "normal"
    picker.set_nodes(nodes(250, offset=2000))
    picker.set_nodes(view.nodes)
    stale()
    drain(view)
    assert picker._page_index == 0
    assert picker.batch_items() == view.nodes
    assert len(picker._visible_node_rows) == 40


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.5])
def test_paging_controls_fit_above_list_at_supported_dpi_and_capture(view, scale, tmp_path):
    from tools.ui_visual_audit import capture_window_image
    previous = ctk.ScalingTracker.widget_scaling
    try:
        width = min(view.window.winfo_screenwidth() - 80, int(740 * scale))
        height = min(view.window.winfo_screenheight() - 120, int(760 * scale))
        size_for_scale(view, width, height, scale)
        picker = view.picker
        bar = picker._page_bar
        left, right = bar.winfo_rootx(), bar.winfo_rootx() + bar.winfo_width()
        last_right = left
        for widget in (picker._previous_page_button, picker._page_picker, picker._next_page_button):
            assert widget.winfo_viewable() and widget.winfo_width() > 1
            assert widget.winfo_rootx() >= last_right
            last_right = widget.winfo_rootx() + widget.winfo_width()
            assert last_right <= right
        assert bar.winfo_rooty() + bar.winfo_height() <= picker._list_frame._parent_canvas.winfo_rooty()
        assert picker._page_label.winfo_rooty() >= picker._page_picker.winfo_rooty() + picker._page_picker.winfo_height()
        assert picker._page_label._label.winfo_reqheight() <= picker._page_label.winfo_height()
        # Capture only this HWND; automated regression must not steal focus
        # from the user or depend on Windows accepting foreground activation.
        # Temporary output also avoids rewriting an older release's evidence.
        capture_window_image(view.window).save(tmp_path / f"picker-pages-{int(scale * 100)}.png")
    finally:
        ctk.set_widget_scaling(previous)
        settle(view.root)
