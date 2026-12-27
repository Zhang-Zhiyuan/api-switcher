"""Isolated draft-only contracts for batch routing and candidate-pool editing."""

import copy
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from core import proxy_routing
from ui.dialogs import service_route_bulk_dialog as bulk_ui
from ui.dialogs.service_routes_dialog import DEFAULT_CUSTOM_PROFILE, DEFAULT_PROFILE, ServiceRoutesDialog
from ui.widgets.service_route_overview import route_changes, route_description


def _catalog():
    return [
        {"id": "home", "name": "合成家宽", "network_type": "unknown", "nodes": [
            {"key": "one", "label": "家宽一"}, {"key": "two", "label": "家宽二"},
            {"key": "shared", "label": "共享标识"},
        ]},
        {"id": "dc", "name": "合成非家宽", "network_type": "unknown", "nodes": [
            {"key": "three", "label": "机房一"}, {"key": "four", "label": "机房二"},
            {"key": "shared", "label": "共享标识"},
        ]},
    ]


def _preferences():
    return proxy_routing.normalize_routes({
        "builtin_sites": {"youtube": False, "google": True},
        "service_profile_bindings": {"claude": "home", "openai": "home", "youtube": "dc"},
        "service_node_bindings": {"claude": "one"},
        "service_node_pools": {"youtube": ["four", "three"], "openai": ["two", "one"]},
        "service_route_modes": {"google": "default"},
        "custom_targets": [{"id": "demo", "kind": "domain", "value": "example.test", "enabled": False}],
    })


def test_batch_pool_changes_and_enables_only_chosen_routes():
    original = _preferences()
    before = copy.deepcopy(original)
    chosen = ["claude", "youtube", "custom:demo"]
    result, notices = bulk_ui.apply_route_batch(original, _catalog(), chosen, bulk_ui.SET_ROUTE,
                                                 profile_id="dc", node_keys=["four", "three"])
    assert original == before and result is not original
    assert result["builtin_sites"] == {**original["builtin_sites"], "youtube": True}
    assert result["custom_targets"] == [{**original["custom_targets"][0], "enabled": True}]
    for service in chosen:
        assert result["service_profile_bindings"][service] == "dc"
        assert result["service_node_pools"][service] == ["four", "three"]
        assert service not in result["service_node_bindings"]
    assert result["service_node_pools"]["openai"] == before["service_node_pools"]["openai"]
    assert result["service_node_pools"]["claude"] is not result["service_node_pools"]["youtube"]
    assert result["service_route_modes"] == {"google": "default"}
    assert not notices


def test_batch_follow_default_clears_fixed_pool_and_preserves_other_targets():
    original = _preferences()
    result, _ = bulk_ui.apply_route_batch(original, _catalog(), ["claude", "youtube"], bulk_ui.FOLLOW)
    for service in ("claude", "youtube"):
        for field in ("service_profile_bindings", "service_node_bindings", "service_node_pools"):
            assert service not in result[field]
        assert result["service_route_modes"][service] == "default"
    assert result["service_route_modes"]["google"] == "default"
    assert result["service_node_pools"]["openai"] == original["service_node_pools"]["openai"]
    assert result["builtin_sites"] == {**original["builtin_sites"], "youtube": True}


@pytest.mark.parametrize("choices", [{}, {"node_key": "three"}, {"node_keys": ["four", "three"]}])
def test_batch_set_route_clears_explicit_default_and_obsolete_strategy(choices):
    original = _preferences()
    result, _ = bulk_ui.apply_route_batch(original, _catalog(), ["google", "youtube"], bulk_ui.SET_ROUTE,
                                          profile_id="dc", **choices)
    for service in ("google", "youtube"):
        assert service not in result["service_route_modes"]
        assert result["service_profile_bindings"][service] == "dc"
        assert result["service_node_bindings"].get(service, "") == choices.get("node_key", "")
        assert result["service_node_pools"].get(service, []) == choices.get("node_keys", [])
    assert result["builtin_sites"] == {**original["builtin_sites"], "youtube": True}


@pytest.mark.parametrize("choices", [
    {"profile_id": "missing"}, {"profile_id": "dc", "node_key": "missing"},
    {"profile_id": "dc", "node_key": "three", "node_keys": ["four"]},
    {"profile_id": "dc", "node_keys": ["three", "missing"]},
    {"profile_id": "dc", "node_keys": ["three", "three"]},
    {"profile_id": "dc", "node_keys": [f"n-{index}" for index in range(17)]},
])
def test_invalid_batch_is_atomic(choices):
    original = _preferences()
    before = copy.deepcopy(original)
    with pytest.raises(ValueError):
        bulk_ui.apply_route_batch(original, _catalog(), ["claude", "youtube"], bulk_ui.SET_ROUTE, **choices)
    assert original == before


@pytest.mark.parametrize("services,operation", [([], bulk_ui.FOLLOW), (["claude", "invalid"], bulk_ui.FOLLOW),
                                               (["claude"], "invalid")])
def test_invalid_targets_or_operation_reject_entire_batch(services, operation):
    original = _preferences()
    before = copy.deepcopy(original)
    with pytest.raises(ValueError):
        bulk_ui.apply_route_batch(original, _catalog(), services, operation)
    assert original == before


def test_auto_batch_requires_usable_primary_but_explicit_pool_can_choose_safe_nodes():
    catalog = _catalog()
    catalog[1]["auto_route_usable"] = False
    original = _preferences()
    with pytest.raises(ValueError, match="独立运行"):
        bulk_ui.apply_route_batch(original, catalog, ["youtube"], bulk_ui.SET_ROUTE, profile_id="dc")
    result, _ = bulk_ui.apply_route_batch(original, catalog, ["youtube"], bulk_ui.SET_ROUTE,
                                          profile_id="dc", node_keys=["four"])
    assert result["service_node_pools"]["youtube"] == ["four"]


def test_tagged_batch_reassigns_and_enables_only_chosen():
    catalog = _catalog()
    catalog[0]["network_type"], catalog[1]["network_type"] = "residential", "datacenter"
    original = _preferences()
    result, _ = bulk_ui.apply_route_batch(original, catalog, ["youtube", "google"], bulk_ui.TAGGED)
    assert result["service_profile_bindings"]["youtube"] == "dc"
    assert result["service_profile_bindings"]["google"] == "dc"
    assert "youtube" not in result["service_node_pools"]
    assert "google" not in result["service_route_modes"]
    assert result["builtin_sites"] == {**original["builtin_sites"], "youtube": True}
    assert result["service_node_bindings"]["claude"] == "one"
    assert result["service_node_pools"]["openai"] == ["two", "one"]
    assert "google_ai" not in result["service_profile_bindings"]


@pytest.mark.parametrize("unavailable", ["no-label", "no-cache", "ambiguous"])
def test_failed_tagged_recommendation_keeps_existing_pinned_pool(unavailable):
    catalog = _catalog()
    if unavailable != "no-label":
        catalog[1]["network_type"] = "datacenter"
    if unavailable == "no-cache":
        catalog[1]["nodes"] = []
    if unavailable == "ambiguous":
        catalog.append({**copy.deepcopy(catalog[1]), "id": "extra"})
    original = _preferences()
    result, notices = bulk_ui.apply_route_batch(original, catalog, ["youtube"], bulk_ui.TAGGED)
    assert result == original
    assert notices


def test_enable_disable_only_changes_selected_switches():
    original = _preferences()
    result, notices = bulk_ui.apply_route_batch(original, _catalog(), ["claude", "youtube", "custom:demo"], bulk_ui.ENABLE)
    assert result["builtin_sites"]["youtube"] is True
    assert result["custom_targets"][0]["enabled"] is True
    for field in ("service_profile_bindings", "service_node_bindings", "service_node_pools", "service_route_modes"):
        assert result[field] == original[field]
    assert notices
    result, notices = bulk_ui.apply_route_batch(result, _catalog(), ["claude", "google"], bulk_ui.DISABLE)
    assert result["builtin_sites"]["google"] is False
    assert result["builtin_sites"]["youtube"] is True
    assert next(row for row in proxy_routing.route_rows(result) if row["id"] == "claude")["enabled"] is True
    assert notices


def test_pool_order_and_missing_candidates_are_visible_in_overview_and_preview():
    original = _preferences()
    catalog = _catalog()
    row = next(row for row in proxy_routing.route_rows(original) if row["id"] == "openai")
    old = route_description(row, original, catalog)
    assert "家宽二 → 家宽一" in old["node"]
    changed = copy.deepcopy(original)
    changed["service_node_pools"]["openai"].reverse()
    changes = route_changes({"Win": original}, {"Win": changed}, catalog)
    assert [change["service"] for change in changes] == ["openai"]
    catalog[0]["nodes"] = [item for item in catalog[0]["nodes"] if item["key"] != "two"]
    partial = route_description(row, original, catalog)
    assert partial["warning"] and "缺失 1 / 2" in partial["hint"]
    catalog[0]["nodes"] = [{"key": "shared", "label": "无关候选"}]
    missing = route_description(row, original, catalog)
    assert missing["warning"] and "全部失效" in missing["hint"]
    assert "不会扩大" in missing["hint"]


def test_custom_explicit_default_does_not_inherit_shared_candidate_pool_or_its_changes():
    original = _preferences()
    original["custom_targets"][0]["enabled"] = True
    original["service_profile_bindings"]["custom"] = "home"
    original["service_node_pools"]["custom"] = ["two", "one"]
    draft, _ = bulk_ui.apply_route_batch(original, _catalog(), ["custom:demo"], bulk_ui.FOLLOW)
    row = next(row for row in proxy_routing.route_rows(draft) if row["id"] == "custom:demo")
    desc = route_description(row, draft, _catalog())
    assert not desc["inherited"]
    assert desc["profile"] == "默认线路（手动指定）"
    assert desc["node"] == "沿用默认节点策略"
    assert "继承" not in desc["hint"]
    changes = route_changes({"Win": original}, {"Win": draft}, _catalog())
    assert [change["service"] for change in changes] == ["custom:demo"]
    assert "自选 2" in changes[0]["before"] and "自选" not in changes[0]["after"]
    changed_default = copy.deepcopy(draft)
    changed_default["service_node_pools"]["custom"].reverse()
    changes = route_changes({"Win": draft}, {"Win": changed_default}, _catalog())
    assert [change["service"] for change in changes] == ["custom"]


def _wait(root, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    root.update()
    assert predicate(), "synthetic route editor did not load"


@pytest.fixture
def editor(tk_root):
    applied = []
    dialog = ServiceRoutesDialog(
        tk_root, scopes=["Win 合成本机", "SSH 合成远端"],
        load_preferences=lambda _scope: _preferences(), catalog_loader=_catalog,
        apply_preferences=lambda *args: applied.append(args) or "仅合成回调",
    )
    _wait(tk_root, lambda: not dialog._busy)
    try:
        yield SimpleNamespace(dialog=dialog, root=tk_root, applied=applied)
    finally:
        if dialog.winfo_exists():
            dialog.destroy()
        tk_root.update()


def test_editor_bulk_is_current_scope_draft_only_and_preview_lists_selected_targets(editor):
    dialog = editor.dialog
    before = copy.deepcopy(dialog._drafts)
    first, second = dialog._scopes
    dialog._accept_bulk_edit(first, ["claude", "youtube"], bulk_ui.SET_ROUTE,
                              profile_id="dc", node_keys=["four", "three"])
    assert dialog._drafts[second] == before[second]
    assert dialog._originals == before and not editor.applied
    assert dialog._drafts[first]["builtin_sites"] == {**before[first]["builtin_sites"], "youtube": True}
    assert {change["service"] for change in dialog._changes} == {"claude", "youtube"}
    assert {change["scope"] for change in dialog._changes} == {first}
    assert "自选 2" in dialog._rows["claude"]["node"].get()


def test_custom_target_can_switch_between_inherited_and_explicit_device_default(editor):
    dialog = editor.dialog
    scope = dialog._scope
    dialog._accept_bulk_edit(scope, ["custom"], bulk_ui.SET_ROUTE,
                              profile_id="home", node_keys=["two", "one"])
    dialog._accept_bulk_edit(scope, ["custom:demo"], bulk_ui.FOLLOW)
    row = dialog._rows["custom:demo"]
    assert row["profile"].get() == DEFAULT_PROFILE
    assert row["node"].get() == DEFAULT_PROFILE
    assert not row["description"]["inherited"]
    assert DEFAULT_CUSTOM_PROFILE in row["profile"].cget("values")
    dialog._select_profile("custom:demo", DEFAULT_CUSTOM_PROFILE)
    assert "custom:demo" not in dialog._drafts[scope]["service_route_modes"]
    assert row["profile"].get() == DEFAULT_CUSTOM_PROFILE
    assert row["description"]["inherited"]
    assert "自选 2" in row["description"]["node"]
    dialog._select_profile("custom:demo", DEFAULT_PROFILE)
    assert dialog._drafts[scope]["service_route_modes"]["custom:demo"] == "default"
    assert not row["description"]["inherited"]
    assert not editor.applied


def test_editor_bulk_stale_scope_and_invalid_pool_do_not_modify_either_scope(editor):
    dialog = editor.dialog
    first, second = dialog._scopes
    dialog._switch_scope(second)
    before = copy.deepcopy(dialog._drafts)
    with pytest.raises(ValueError, match="位置"):
        dialog._accept_bulk_edit(first, ["claude"], bulk_ui.FOLLOW)
    with pytest.raises(ValueError):
        dialog._accept_bulk_edit(second, ["claude", "youtube"], bulk_ui.SET_ROUTE,
                                  profile_id="dc", node_keys=["missing"])
    assert dialog._drafts == before and not editor.applied


def test_scope_copy_callback_cannot_copy_from_a_different_source_than_displayed(editor):
    dialog = editor.dialog
    first, second = dialog._scopes
    dialog._accept_bulk_edit(first, ["claude"], bulk_ui.FOLLOW)
    dialog._open_copy_dialog()
    picker = dialog._scope_copy_dialog
    dialog._switch_scope(second)
    before = copy.deepcopy(dialog._drafts)
    picker._on_copy([first])
    assert dialog._drafts == before and not editor.applied
    assert "来源位置已变化" in dialog._status.cget("text")


def test_editor_pool_callback_only_updates_intended_binding_and_keeps_order(editor):
    dialog = editor.dialog
    first, second = dialog._scopes
    before = copy.deepcopy(dialog._drafts)
    keys = ["two", "one"]
    dialog._accept_node_pool(first, "claude", "home", keys)
    keys.append("shared")
    assert dialog._drafts[first]["service_node_pools"]["claude"] == ["two", "one"]
    assert "claude" not in dialog._drafts[first]["service_node_bindings"]
    assert dialog._drafts[second] == before[second]
    assert "claude" in dialog._manually_edited[first]
    assert not editor.applied


def test_editor_nested_picker_loads_and_commits_ordered_pool_without_applying(editor):
    dialog = editor.dialog
    dialog._open_node_picker("openai")
    picker = dialog._node_dialog
    assert picker._selected_keys == ["two", "one"]
    picker._pool_list.selection_set(1)
    picker._move_pool(-1)
    assert dialog._drafts[dialog._scope]["service_node_pools"]["openai"] == ["two", "one"]
    picker._commit()
    assert dialog._drafts[dialog._scope]["service_node_pools"]["openai"] == ["one", "two"]
    assert editor.root.grab_current() is dialog
    assert not editor.applied


@pytest.mark.parametrize("stale", ["scope", "profile", "nodes", "busy"])
def test_editor_pool_callback_rejects_stale_context(editor, stale):
    dialog = editor.dialog
    first, second = dialog._scopes
    if stale == "scope":
        dialog._switch_scope(second)
    elif stale == "profile":
        dialog._select_profile("claude", "合成非家宽")
    elif stale == "nodes":
        dialog._catalog[0]["nodes"] = [{"key": "one", "label": "家宽一"}]
    elif stale == "busy":
        dialog._busy = True
    before = copy.deepcopy(dialog._drafts)
    dialog._accept_node_pool(first, "claude", "home", ["two", "one"])
    assert dialog._drafts == before and not editor.applied
    dialog._busy = False


@pytest.fixture
def bulk(tk_root):
    applied = []
    dialog = bulk_ui.RouteBulkDialog(
        tk_root, rows=proxy_routing.route_rows(_preferences()), catalog=_catalog(),
        on_apply=lambda *args, **kwargs: applied.append((args, kwargs)),
    )
    tk_root.update()
    try:
        yield SimpleNamespace(dialog=dialog, root=tk_root, applied=applied)
    finally:
        if dialog.winfo_exists():
            dialog.destroy()
        tk_root.update()


def _select_bulk_profile(dialog, profile_id):
    label = next(label for label, key in dialog._profiles.items() if key == profile_id)
    dialog._profile.set(label)
    dialog._select_profile(label)


def test_bulk_ui_starts_without_targets_and_groups_select_only_expected_targets(bulk):
    dialog = bulk.dialog
    assert not any(var.get() for var in dialog._vars.values())
    assert dialog._apply_button.cget("state") == "disabled"
    dialog._select_group("ai")
    assert {key for key, var in dialog._vars.items() if var.get()} == {"openai", "claude", "google_ai"}
    dialog._select_group("sites")
    assert not dialog._vars["custom:demo"].get()
    assert not dialog._vars["custom"].get()
    assert dialog._vars["youtube"].get()
    dialog._select_group("none")
    dialog._commit()
    assert not bulk.applied and dialog.winfo_exists()


def test_alias_pool_shows_no_backup_in_bulk_editor_and_overview(bulk):
    dialog = bulk.dialog
    dialog._catalog[0]["nodes"][1]["alias_of"] = "one"
    _select_bulk_profile(dialog, "home")
    dialog._choose_pool(["two", "one"], profile_id="home")
    prefs = _preferences()
    row = next(row for row in proxy_routing.route_rows(prefs) if row["id"] == "openai")
    description = route_description(row, prefs, dialog._catalog)
    assert description["warning"] and "暂无备用" in description["hint"]
    assert "暂无备用" in description["short_node"]
    assert description["short_node"] in dialog._node_button.cget("text")
    assert "家宽二 → 家宽一" in description["node"]
    assert not bulk.applied


def test_bulk_ui_pool_selection_is_draft_and_subscription_change_clears_strategy(bulk):
    dialog = bulk.dialog
    _select_bulk_profile(dialog, "home")
    dialog._open_nodes()
    picker = dialog._node_dialog
    picker._on_select_pool(["two", "one"])
    assert dialog._node_keys == ["two", "one"]
    assert not bulk.applied
    picker.destroy()
    _select_bulk_profile(dialog, "dc")
    assert dialog._node_keys == [] and dialog._node_key == ""
    dialog._vars["youtube"].set(True)
    dialog._changed()
    dialog._commit()
    assert bulk.applied == [((["youtube"], bulk_ui.SET_ROUTE), {"profile_id": "dc", "node_key": "", "node_keys": []})]


def test_bulk_pool_picker_callback_cannot_overwrite_new_subscription_even_shared_key(bulk):
    dialog = bulk.dialog
    _select_bulk_profile(dialog, "home")
    dialog._open_nodes()
    old_picker = dialog._node_dialog
    _select_bulk_profile(dialog, "dc")
    old_picker._on_select_pool(["shared"])
    assert dialog._node_keys == [] and dialog._node_key == ""
    assert not bulk.applied


def test_bulk_node_picker_callback_rejects_deleted_candidates(bulk):
    dialog = bulk.dialog
    _select_bulk_profile(dialog, "home")
    dialog._open_nodes()
    picker = dialog._node_dialog
    dialog._catalog[0]["nodes"] = [{"key": "shared", "label": "唯一剩余节点"}]
    picker._on_select_pool(["one", "two"])
    assert dialog._node_keys == []
    picker._on_select("one")
    assert dialog._node_key == ""
    assert "已变化" in dialog._status.cget("text")


def test_bulk_validation_failure_keeps_window_and_selected_targets_for_correction(bulk):
    dialog = bulk.dialog
    original = _preferences()

    def validate(services, operation, **choices):
        return bulk_ui.apply_route_batch(original, _catalog(), services, operation, **choices)

    dialog._on_apply = validate
    dialog._vars["youtube"].set(True)
    dialog._changed()
    dialog._commit()
    assert dialog.winfo_exists() and dialog._vars["youtube"].get()
    assert "可用缓存" in dialog._status.cget("text")
    assert original == _preferences()


def test_bulk_cancel_does_not_apply_selection(bulk):
    dialog = bulk.dialog
    dialog._select_group("all")
    _select_bulk_profile(dialog, "home")
    dialog.destroy()
    assert not bulk.applied


def test_bulk_small_high_dpi_keeps_target_selection_reachable(bulk):
    import customtkinter as ctk
    from tools.ui_visual_audit import capture_window_image

    dialog, root = bulk.dialog, bulk.root
    previous = ctk.ScalingTracker.widget_scaling
    try:
        _wait(root, lambda: dialog.winfo_viewable())
        ctk.set_widget_scaling(1.5)
        deadline = time.monotonic() + 1.1
        while time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        dialog.geometry("560x520")
        root.update()
        pending, checkboxes = [dialog], []
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            if isinstance(widget, ctk.CTkCheckBox):
                checkboxes.append(widget)
        assert len(checkboxes) == len(dialog._vars)
        viewport = dialog._body._parent_canvas
        output = Path(__file__).resolve().parent / "build" / "ui-tests" / Path(__file__).stem
        output.mkdir(parents=True, exist_ok=True)
        capture_window_image(dialog).save(output / "bulk-small-high-dpi.png")
        assert viewport.winfo_height() >= 100 * dialog._get_widget_scaling()
        assert dialog._apply_button.winfo_rooty() + dialog._apply_button.winfo_height() <= dialog.winfo_rooty() + dialog.winfo_height()
        last = max(checkboxes, key=lambda widget: widget.winfo_y())
        viewport.yview_moveto(1)
        root.update()
        assert last.winfo_viewable()
        assert last.winfo_rooty() >= viewport.winfo_rooty()
        assert last.winfo_rooty() + last.winfo_height() <= viewport.winfo_rooty() + viewport.winfo_height()
        last._canvas.event_generate("<Button-1>", x=8, y=8)
        root.update()
        assert sum(var.get() for var in dialog._vars.values()) == 1
        capture_window_image(dialog).save(output / "bulk-small-high-dpi-targets.png")
        dialog._select_group("ai")
        assert {key for key, var in dialog._vars.items() if var.get()} == {"openai", "claude", "google_ai"}
        assert not bulk.applied
    finally:
        ctk.set_widget_scaling(previous)
        root.update()


def capture_preview(directory):
    """Capture synthetic batch choices without opening the app or persisting."""
    import customtkinter as ctk
    from tools.ui_visual_audit import capture_window_image

    destination = Path(directory)
    destination.mkdir(parents=True, exist_ok=True)
    ctk.set_appearance_mode("dark")
    root = ctk.CTk()
    root.title("隔离批量设置预览（合成数据）")
    root.geometry("320x180+30+30")
    root.update()
    catalog = _catalog()
    catalog[0]["network_type"], catalog[1]["network_type"] = "residential", "datacenter"
    dialog = bulk_ui.RouteBulkDialog(
        root, rows=proxy_routing.route_rows(_preferences()), catalog=catalog,
        on_apply=lambda *_args, **_kwargs: None,
    )
    try:
        dialog._select_group("ai")
        _select_bulk_profile(dialog, "home")
        dialog._choose_pool(["two", "one"], profile_id="home")
        for name, geometry in (("wide", "760x700"), ("narrow", "560x560")):
            dialog.geometry(geometry)
            dialog.lift()
            for _ in range(15):
                root.update()
                time.sleep(0.03)
            capture_window_image(dialog).save(destination / f"bulk-{name}.png")
    finally:
        dialog.destroy()
        root.destroy()


if __name__ == "__main__":
    import sys
    capture_preview(sys.argv[1])
