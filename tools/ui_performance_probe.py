"""Synthetic native-mainloop benchmarks; never opens live login/proxy data.

Run from the checkout: python tools/ui_performance_probe.py --scenario profiles
Results/screenshots go under build/. The parent uses release_check's isolated
HOME, app data, proxy-free environment and null keyring for the child process.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from copy import deepcopy
import json
import os
from pathlib import Path
import queue
import sys
import time
import traceback
from types import SimpleNamespace


WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

def _write_probe_report(output, args, results, errors, *, completed, current_phase=None,
                        progress=None, validate=None):
    """Persist partial failures without requiring a completed native UI.

    Final-state checks only make sense after every phase (including check_all)
    ran. Preserve the shared errors list so main's exit status matches the report.
    """
    if not completed and not errors:
        errors.append("probe ended before all phases completed")
    if completed and not errors and validate is not None:
        try:
            validate()
        except Exception as exc:
            errors.append(f"final validation failed: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    report = {"scenario": args.scenario, "count": args.count,
              "width": args.width, "long_names": args.long_names,
              "latency_updates": getattr(args, "latency_updates", False),
              "scroll": getattr(args, "scroll", False), "scroll_history": getattr(args, "scroll_history", 0),
              "completed": bool(completed), "success": bool(completed and not errors),
              "current_phase": current_phase, "progress": progress or {},
              "phases": results, "errors": list(errors)}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    from tools.ui_visual_audit import audit_run_directory, audit_run_id

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("profiles", "nodes", "routes", "sessions"), default="profiles")
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--width", type=int, default=1040, help="Window width in logical pixels")
    parser.add_argument("--long-names", action="store_true", help="Exercise wrapping with long synthetic node names")
    parser.add_argument("--latency-updates", action="store_true",
                        help="Exercise node ranking and incremental results with a synthetic subscription")
    parser.add_argument("--label", choices=("before", "after", "check"), default="check")
    parser.add_argument("--run-id", type=audit_run_id, help="Keep this run in a separate output subdirectory")
    parser.add_argument("--screenshot", action="store_true")
    parser.add_argument("--scroll", action="store_true", help="Measure rapid native wheel input after the other phases")
    parser.add_argument("--scroll-history", type=int, default=0,
                        help="Simulate previously closed scrollable dialogs before measuring (0-100)")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.latency_updates and args.scenario != "nodes":
        parser.error("--latency-updates requires --scenario nodes")
    max_count = 10000 if args.scenario == "sessions" else 1000
    if not 1 <= args.count <= max_count:
        parser.error(f"count must be between 1 and {max_count}")
    if not 320 <= args.width <= 2000:
        parser.error("width must be between 320 and 2000")
    if not 0 <= args.scroll_history <= 100:
        parser.error("scroll-history must be between 0 and 100")
    if not args.child:
        import release_check

        os.chdir(WORKSPACE)
        release_check.PYTEST_BASETEMP = release_check.PYTEST_BASETEMP.parent / "native-perf" / "pytest"
        return 0 if release_check.run_command("pytest", [sys.executable, __file__, *sys.argv[1:], "--child"]) else 1
    if not os.environ.get("API_SWITCHER_RELEASE_TEST_ROOT"):
        parser.error("child requires release_check isolation")

    import tkinter
    import customtkinter as ctk
    from ui import theme

    ctk.set_appearance_mode("dark")
    root = ctk.CTk()
    root.title("API Switcher — 隔离性能实测（合成数据）")
    root.geometry(f"{args.width}x760")
    root.configure(fg_color=theme.COLORS["app_bg"])
    errors, results, messages = [], [], queue.Queue()
    root._ui_dispatch = lambda callback: messages.put(callback)
    monitor = {"active": False, "last": time.perf_counter(), "gaps": [], "calls": defaultdict(lambda: [0, 0.0, 0.0])}
    lifecycle = {"finished": False, "phase": None, "started_at": None}

    def callback_failed(error_type, error, tb):
        errors.append(f"{error_type.__name__}: {error}")
        traceback.print_exception(error_type, error, tb)
        # Leave the currently executing Tk callback before tearing its widgets
        # down. A timer also handles a busy redraw queue promptly.
        if not lifecycle["finished"]:
            root.after(0, lambda: finish(completed=False))

    root.report_callback_exception = callback_failed
    original_call = tkinter.CallWrapper.__call__

    def call(self, *values):
        started = time.perf_counter()
        try:
            return original_call(self, *values)
        finally:
            if monitor["active"]:
                callback = self.func
                # Tk wraps after callbacks; unwrap for useful attribution.
                cells = dict(zip(getattr(callback, "__code__", SimpleNamespace(co_freevars=())).co_freevars,
                                 getattr(callback, "__closure__", ()) or ()))
                if "func" in cells:
                    callback = cells["func"].cell_contents
                name = getattr(callback, "__qualname__", type(callback).__name__)
                entry = monitor["calls"][name]
                elapsed = (time.perf_counter() - started) * 1000
                entry[0] += 1
                entry[1] += elapsed
                entry[2] = max(entry[2], elapsed)

    tkinter.CallWrapper.__call__ = call

    def tick():
        now = time.perf_counter()
        if monitor["active"]:
            monitor["gaps"].append((now - monitor["last"]) * 1000)
        monitor["last"] = now
        for _ in range(4):
            try:
                messages.get_nowait()()
            except queue.Empty:
                break
        root.after(16, tick)

    target = {}
    phases = []
    if args.scenario == "profiles":
        from models.profile import CodexAccountProfile, CodexProfile
        from ui.tabs import codex_tab

        data = {
            "profiles": [CodexProfile(f"API {i:03}", custom_base_url="https://example.invalid/v1") for i in range(args.count)],
            "accounts": [CodexAccountProfile(f"Account {i:03}", "synthetic-ref") for i in range(args.count)],
        }
        codex_tab.profile_manager = SimpleNamespace(
            list_switchable_codex_profiles=lambda: deepcopy(data["profiles"]),
            list_codex_account_profiles=lambda: deepcopy(data["accounts"]),
            get_codex_runtime_summary=lambda: {}, get_codex_account_runtime_summary=lambda: {},
            describe_codex_profile_identity=lambda _: "synthetic", validate_codex_account_snapshot=lambda _: (True, "synthetic"),
        )

        def opening():
            tab = target["widget"] = codex_tab.CodexTab(root)
            tab.pack(fill="both", expand=True)
            tab.refresh()

        def ready():
            tab = target["widget"]
            return not tab._refresh_inflight and not tab._card_render_pending()

        def refresh():
            target["widget"].refresh()

        def change():
            data["profiles"][0].model = "synthetic-new-model"
            refresh()

        def burst():
            for _ in range(30):
                refresh()

        def switch_tabs():
            tab = target["widget"]
            tab._suspend_background_work()
            tab.pack_forget()
            tab.pack(fill="both", expand=True)
            tab._resume_background_work()

        phases = [("open", opening, ready), ("unchanged_refresh", refresh, ready),
                  ("single_edit", change, ready), ("refresh_burst", burst, ready),
                  ("tab_return", switch_tabs, ready)]
    elif args.scenario == "sessions":
        from core import session_migration as sm
        from ui.tabs import session_migration_tab as sessions

        records = [
            sm.SessionRecord(f"codex:{i}", "codex", f"item-{i}", f"审阅项目 {i}", f"分组 {i % 10}",
                             Path("synthetic"), f"sessions/rollout-{i}.jsonl", size_bytes=4096 + i,
                             project_path=f"C:/demo/work-{i % 10}")
            for i in range(args.count)
        ]
        sessions.profile_manager = SimpleNamespace(list_ssh_profiles=lambda: [])
        sm.list_sessions = lambda *a, **kw: list(records)
        sessions.is_active_tab = lambda _: True

        def opening():
            tab = target["widget"] = sessions.SessionMigrationTab(root)
            tab.pack(fill="both", expand=True)
            tab.refresh()

        def ready():
            tab = target["widget"]
            return bool(tab._records) and not tab._refresh_in_progress and tab._record_render_after_id is None

        def select():
            tab = target["widget"]
            key = records[0].key
            check = tab._record_checks[key]
            for _ in range(5):
                check.toggle()
                assert key in tab._selected_keys
                check.toggle()
                assert key not in tab._selected_keys

        def search(query):
            tab = target["widget"]
            tab._search_entry.delete(0, "end")
            tab._search_entry.insert(0, query)
            tab._apply_search()

        def show_more():
            tab = target["widget"]
            if len(records) > tab._visible_limit:
                tab._show_more_records(tab._cards_frame.pack_slaves()[-1], tab._record_render_generation)

        phases = [("open", opening, ready), ("ten_selections", select, ready),
                  ("search", lambda: search("work-0"), ready), ("clear", lambda: search(""), ready),
                  ("unchanged_refresh", lambda: target["widget"].refresh(), ready), ("show_more", show_more, ready)]
    elif args.scenario == "nodes":
        from core.remote_proxy import ProxySubscriptionNode
        from ui.widgets.proxy_node_picker import ProxyNodePicker

        nodes = [ProxySubscriptionNode(i, {"name": f"美国-{i:04}", "type": "http", "server": "example.invalid", "port": 1000 + i})
                 for i in range(args.count)]
        if args.long_names:
            for item in nodes:
                item.node["name"] += " · 合成测试长节点名称" * 5
                item.node["server"] = "long-synthetic-host.example.invalid"
        if args.latency_updates:
            from dataclasses import replace
            from core import remote_proxy

            # Real parsed subscriptions already have keys and regions.
            nodes = [replace(item, node_key=remote_proxy.proxy_node_key(item.node),
                             region=remote_proxy.proxy_node_region(item.node)) for item in nodes]

        def opening():
            picker = target["widget"] = ProxyNodePicker(root)
            picker.pack(fill="both", expand=True)
            picker.set_nodes(nodes)

        def ready():
            picker = target["widget"]
            return not (picker._render_after_id or picker._render_batch_after_id or picker._render_plan_pending
                        or picker.__dict__.get("_checkbox_sync_after_id"))

        def search(value):
            picker = target["widget"]
            picker._search_entry.delete(0, "end")
            picker._search_entry.insert(0, value)
            picker._render_nodes()

        def select(index):
            picker = target["widget"]
            picker._select(picker._node_key(nodes[index]))
            assert picker.selected_item() is nodes[index]

        phases = [("open", opening, ready), ("same_nodes", lambda: target["widget"].set_nodes(nodes), ready),
                  ("filter", lambda: search("000"), ready), ("clear_filter", lambda: search(""), ready),
                  ("select_first", lambda: select(0), ready),
                  ("select_last", lambda: select(-1), ready),
                  ("reselect_last", lambda: select(-1), ready),
                  ("check_all", lambda: target["widget"]._set_matching_checked(True), ready)]
        if len(nodes) > ProxyNodePicker.PAGE_SIZE:
            def page_ready(page):
                if not ready():
                    return False
                picker = target["widget"]
                start = page * picker.PAGE_SIZE
                expected = {picker._node_key(item) for item in nodes[start:start + picker.PAGE_SIZE]}
                assert picker._page_index == page and set(picker._visible_node_rows) == expected
                assert all(var.get() for _, var in picker._visible_checkboxes.values())
                assert picker.selected_item() is nodes[-1]
                return True

            phases.extend([
                ("next_page", lambda: target["widget"]._next_page_button.invoke(), lambda: page_ready(1)),
                ("previous_page", lambda: target["widget"]._previous_page_button.invoke(), lambda: page_ready(0)),
            ])
        if args.latency_updates:
            latency = {item.node_key: remote_proxy.ProxyNodeLatencyResult(
                item.node_key, True, latency_ms=100 + item.index,
            ) for item in nodes}
            quality = {item.node_key: {"ok": True, "quality_score": 77, "ip_type": "住宅",
                                       "sources": ["ipapi"], "confidence": "高"} for item in nodes}

            def refresh(step):
                for item in nodes[max(0, step - 1) * 50:step * 50]:
                    latency[item.node_key] = replace(latency[item.node_key], latency_ms=50 - item.index % 50)
                ranked = remote_proxy.sort_proxy_subscription_nodes(nodes, latency, quality)
                target["widget"].set_nodes(ranked, dict(latency), quality_results=quality)

            def ranked_and_ready():
                if not ready():
                    return False
                picker = target["widget"]
                assert picker.selected_item() is nodes[-1]
                assert picker._summary_counts["ok"] == len(nodes)
                for key in picker._visible_node_rows:
                    label = picker._row_cache[key]["labels"][2]
                    assert label.cget("text") == f"{latency[key].latency_ms}ms"
                return True

            phases.append(("load_latency", lambda: refresh(0), ranked_and_ready))
            for step in range(1, min(5, (len(nodes) + 49) // 50) + 1):
                phases.append((f"update_latency_{step}", lambda step=step: refresh(step), ranked_and_ready))
    else:
        from core import proxy_routing
        from ui.dialogs.service_routes_dialog import ServiceRoutesDialog

        catalog = [{"id": f"p{i}", "name": f"Synthetic subscription {i}",
                    "nodes": [{"key": f"n{j}", "label": f"Node {j}"} for j in range(args.count)]} for i in range(3)]

        def opening():
            target["widget"] = ServiceRoutesDialog(root, scopes=["隔离本机", "隔离 SSH"],
                load_preferences=lambda _: proxy_routing.route_snapshot({}), catalog_loader=lambda: catalog,
                apply_preferences=lambda *_: (_ for _ in ()).throw(AssertionError("benchmark must not apply settings")))

        def ready():
            return not target["widget"]._busy

        phases = [("open", opening, ready), ("switch_scope", lambda: target["widget"]._switch_scope("隔离 SSH"), ready),
                  ("return_scope", lambda: target["widget"]._switch_scope("隔离本机"), ready)]

    if args.scroll:
        scroll = {"done": False, "events": 0, "moved": False}

        def scroll_surface():
            widget = target["widget"]
            frame = widget._list_frame if args.scenario == "nodes" else widget._table if args.scenario == "routes" else widget
            return frame._parent_canvas

        def closed_views():
            for _ in range(args.scroll_history):
                dialog = ctk.CTkFrame(root)
                ctk.CTkScrollableFrame(dialog)
                dialog.destroy()

        def rapid_scroll():
            canvas = scroll_surface()
            canvas.yview_moveto(0)
            assert canvas.yview()[1] < 1, "synthetic content must overflow the viewport"
            scroll.update(done=False, events=0, moved=False)

            def send_batch(index=0):
                if lifecycle["finished"]:
                    return
                if index == 160:
                    assert scroll["moved"], "wheel input did not move the viewport"
                    scroll["done"] = True
                    return
                delta = -120 if (index // 20) % 2 == 0 else 120
                for _ in range(4):
                    canvas.event_generate("<MouseWheel>", delta=delta)
                    scroll["events"] += 1
                scroll["moved"] |= canvas.yview()[0] > 0
                root.after(8, lambda: send_batch(index + 1))

            root.after(20, send_batch)

        phases.append(("rapid_scroll", rapid_scroll, lambda: scroll["done"]))
        if args.scroll_history:
            phases.extend((("closed_views", closed_views, lambda: True),
                           ("rapid_scroll_after_dialogs", rapid_scroll, lambda: scroll["done"])))

    def finish(*, completed=False):
        if lifecycle["finished"]:
            return
        lifecycle["finished"] = True
        monitor["active"] = False
        widget = target.get("widget")

        def validate():
            if args.scenario == "profiles":
                assert len(widget._cards_frame.winfo_children()) == args.count, "profile card count mismatch"
                assert len(widget._account_cards_frame.winfo_children()) == args.count, "account card count mismatch"
            elif args.scenario == "nodes":
                assert len(widget.filtered_items()) == args.count, "filtered node count mismatch"
                assert len(widget.checked_items()) == args.count, "checked node count mismatch"
            elif args.scenario == "sessions":
                assert not widget._selected_keys and len(widget._records) == args.count
                assert list(widget._record_checks) == [r.key for r in records[:widget._visible_limit]]

        progress = {}
        if lifecycle["started_at"] is not None:
            progress["elapsed_ms"] = round((time.perf_counter() - lifecycle["started_at"]) * 1000, 1)
        if args.scenario == "nodes" and widget is not None:
            progress.update(rendered_rows=len(widget.__dict__.get("_row_cache", {})),
                            render_pending=bool(widget.__dict__.get("_render_plan_pending")),
                            checked_nodes=len(widget.__dict__.get("_checked_keys", ())))
        suffix = f"-{args.width}" if args.width != 1040 else ""
        output = audit_run_directory(WORKSPACE / "build", args.run_id) / f"ui-perf-{args.scenario}-{args.label}{suffix}"
        try:
            report = _write_probe_report(output, args, results, errors, completed=completed,
                                         current_phase=lifecycle["phase"], progress=progress, validate=validate)
            if args.screenshot and report["success"]:
                try:
                    from tools.ui_visual_audit import capture_window_image
                    window = widget if args.scenario == "routes" else root
                    capture_window_image(window).save(output.with_suffix(".png"))
                except Exception as exc:
                    errors.append(f"screenshot failed: {type(exc).__name__}: {exc}")
                    traceback.print_exc()
                    _write_probe_report(output, args, results, errors, completed=completed,
                                        current_phase=lifecycle["phase"], progress=progress)
        except Exception as exc:
            errors.append(f"report write failed: {type(exc).__name__}: {exc}")
            traceback.print_exc()
        finally:
            print("CALLBACK_ERRORS", errors, flush=True)
            try:
                root.destroy()
            except tkinter.TclError:
                pass

    def run_phase(index=0):
        if index >= len(phases):
            finish(completed=True)
            return
        label, action, ready = phases[index]
        monitor.update(active=True, last=time.perf_counter(), gaps=[], calls=defaultdict(lambda: [0, 0.0, 0.0]))
        start = time.perf_counter()
        lifecycle.update(phase=label, started_at=start)
        print("PHASE_START", label, flush=True)
        action()
        action_ms = (time.perf_counter() - start) * 1000

        def report(ready_ms):
            monitor["active"] = False
            gaps = sorted(monitor["gaps"])
            result = {"phase": label, "action_ms": round(action_ms, 1), "ready_ms": round(ready_ms, 1),
                      "max_gap_ms": round(max(gaps, default=0), 1),
                      "p95_gap_ms": round(gaps[min(len(gaps) - 1, int(len(gaps) * 0.95))], 1) if gaps else 0,
                      "slow_callbacks": sorted(((name, [values[0], round(values[1], 1), round(values[2], 1)])
                                                for name, values in monitor["calls"].items()), key=lambda item: item[1][1], reverse=True)[:8]}
            if label.startswith("rapid_scroll"):
                result["wheel_events"] = scroll["events"]
                result["global_wheel_bindings"] = sum(bool(line.strip()) for line in
                                                     scroll_surface().bind_all("<MouseWheel>").splitlines())
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            root.after(200, lambda: run_phase(index + 1))

        def poll():
            if ready():
                ready_ms = (time.perf_counter() - start) * 1000
                root.after(300, lambda: report(ready_ms))
            elif time.perf_counter() - start > 45:
                errors.append(f"{label} timed out")
                finish()
            else:
                root.after(20, poll)

        root.after(20, poll)

    def watchdog():
        errors.append("watchdog timeout")
        finish(completed=False)

    root.after(90000, watchdog)
    root.after(16, tick)
    root.after(600, run_phase)
    try:
        root.mainloop()
    finally:
        if not lifecycle["finished"]:
            finish(completed=False)
        tkinter.CallWrapper.__call__ = original_call
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
