"""Exercise the SSH tab + diagnostic dialog without Tk, SSH or a profile store."""
from types import SimpleNamespace

import pytest

from test_route_diagnostics_background import _View
from test_route_runtime_overview import RuntimeView, synthetic_snapshot
from ui.dialogs import route_diagnostics_dialog as dialog
from ui.tabs.ssh_tab import SSHTab


@pytest.fixture
def session(monkeypatch):
    tab = object.__new__(SSHTab)
    tab._destroyed = tab._proxy_busy = tab._ssh_busy = False
    tab._server_profile_map = {
        key: SimpleNamespace(host=f"{key}.example.test", port=22, username="test") for key in "ab"
    }
    tab._selected_server_names = {"a"}
    tab._proxy_latency_target_generation = 1
    tab._proxy_runtime_overview = RuntimeView()
    tab._selected_sync_server_names = lambda: sorted(tab._selected_server_names)
    tab._require_selected_servers = lambda _status: tab._selected_sync_server_names()
    tab._set_proxy_status = lambda *_args: None
    tab.winfo_toplevel = lambda: object()
    opened, pending, loads, publications, raised = [], [], [], [], []

    class Deferred:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            pending.append(self.target)

    class Dialog(dialog.RouteDiagnosticsDialog):
        def __new__(cls, _master, *, scopes, on_read_started, on_loaded, read_guard=None):
            view = _View(lambda scope: loads.append(scope) or synthetic_snapshot(scope))
            view._scopes, view._scope = scopes, next(iter(scopes))
            view._read_guard = read_guard
            view._on_read_started = on_read_started

            def publish(*args):
                publications.append(args)
                on_loaded(*args)

            view._on_loaded = publish
            view.destroy = view.close
            view.winfo_exists = lambda: not view._closed
            view.lift = lambda: raised.append(view)
            view.focus = lambda: None
            view._start_id = view.after(0, view.refresh)
            opened.append(view)
            return view

    monkeypatch.setattr(dialog.threading, "Thread", Deferred)
    monkeypatch.setattr(dialog, "RouteDiagnosticsDialog", Dialog)
    tab._open_route_diagnostics()
    return SimpleNamespace(tab=tab, view=opened[0], opened=opened, pending=pending,
                           loads=loads, publications=publications, raised=raised)


def change(session, case):
    if case == "endpoint":
        session.tab._server_profile_map["a"].port += 1
    elif case == "round_trip":
        session.tab._proxy_latency_target_generation += 2
    elif case in ("_proxy_busy", "_ssh_busy"):
        setattr(session.tab, case, True)
    else:
        session.tab._selected_server_names = {"b"} if case == "switch" else set()


@pytest.mark.parametrize("case", ["switch", "clear", "endpoint", "round_trip", "_ssh_busy", "_proxy_busy"])
@pytest.mark.parametrize("when", ["before_start", "queued", "before_publish"])
def test_invalid_target_blocks_reads_and_discards_late_results(session, case, when):
    view = session.view
    if when != "before_start":
        view.refresh()
    if when == "before_publish":
        session.pending.pop()()
    change(session, case)
    if when == "before_start":
        view.refresh()
        assert not session.pending
    else:
        if when == "queued":
            session.pending.pop()()
        view.poll()
    assert session.loads == (["a"] if when == "before_publish" else [])
    assert all(summary is None for _, summary, _ in session.publications)
    assert view._snapshot is None and not view._busy
    assert "SSH" in view._status.options["text"]
    assert view._copy.options["state"] == "disabled"
    assert session.tab._proxy_runtime_overview._runtime_snapshot is None
    assert "正在读取" not in (session.tab._proxy_runtime_overview._runtime_status.cget("text") or "")


@pytest.mark.parametrize("case", ["switch", "clear", "endpoint", "round_trip"])
def test_reopening_replaces_only_changed_targets_and_cancels_old_queue(session, case):
    view, tab = session.view, session.tab
    view.refresh()
    tab._open_route_diagnostics()
    assert session.raised == [view] and len(session.opened) == len(session.pending) == 1
    change(session, case)
    tab._open_route_diagnostics()
    assert view._closed
    session.pending.pop()()
    assert not session.loads
    if case == "clear":
        assert len(session.opened) == 1
        return
    new = session.opened[1]
    new.refresh()
    session.pending.pop()()
    new.poll()
    assert session.loads == tab._selected_sync_server_names()
    assert tab._proxy_runtime_overview._runtime_snapshot.scope == new._scope


def test_busy_refresh_can_retry_after_operation_and_clears_obsolete_report(session):
    view = session.view
    session.tab._ssh_busy = True
    session.tab._open_route_diagnostics()
    view.refresh()
    assert not session.pending and not session.raised
    session.tab._ssh_busy = False
    view.refresh()
    session.pending.pop()()
    view.poll()
    assert view._snapshot and session.loads == ["a"]
    change(session, "clear")
    view.poll()
    assert view._snapshot is None and view._copy.options["state"] == "disabled"
    assert session.loads == ["a"]


def test_dialog_switches_only_between_currently_selected_servers(session):
    session.tab._selected_server_names.add("b")
    session.tab._open_route_diagnostics()
    view = session.opened[-1]
    view._switch_scope("b")
    session.pending.pop()()
    view.poll()
    assert session.loads == ["b"] and view._snapshot.scope == "b"
    session.tab._selected_server_names.remove("a")
    view._switch_scope("a")
    assert not session.pending and view._snapshot is None


def test_late_cancel_does_not_clear_newer_overview(session):
    session.view.refresh()
    session.pending.pop()()
    overview = session.tab._proxy_runtime_overview
    token = overview.begin_runtime_read()
    newer = dialog.diagnostics.snapshot_overview(synthetic_snapshot("b"))
    overview.set_runtime_summary(newer, token)
    change(session, "switch")
    session.view.poll()
    assert overview._runtime_snapshot is newer
