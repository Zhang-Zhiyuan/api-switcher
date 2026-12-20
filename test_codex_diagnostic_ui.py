"""Offline Codex diagnostics through the real tab task runners, without Tk or SSH."""
from types import SimpleNamespace

import pytest

import core
from ui.dialogs import feedback_detail_dialog
from ui.tabs import local_proxy_tab, ssh_tab


@pytest.fixture
def setup_tab(monkeypatch):
    def setup(kind):
        local = kind == "local"
        module = local_proxy_tab if local else ssh_tab
        tab = object.__new__(module.LocalProxyTab if local else module.SSHTab)
        calls = SimpleNamespace(workers=[], ui=[], reads=[], reports=[], dialogs=[], statuses=[], toasts=[],
                                start_error=False)

        class Deferred:
            def __init__(self, *, target, daemon):
                self.target = target

            def start(self):
                if calls.start_error:
                    raise RuntimeError("sensitive exception text")
                calls.workers.append(self.target)

        def read(name):
            calls.reads.append(name)
            return f"result-{name}"

        def format_reports(rows):
            calls.reports.append(rows)
            severity = "warning" if any(value == "unavailable" for _, value in rows) else "success"
            return "简短摘要", "简短摘要\n诊断详情", severity

        fake = SimpleNamespace(diagnose_local=lambda: read("local"), diagnose_remote=read,
                               unavailable=lambda: "unavailable", format_reports=format_reports)
        monkeypatch.setattr(core, "codex_diagnostics", fake, raising=False)
        monkeypatch.setattr(module, "threading", SimpleNamespace(Thread=Deferred))
        monkeypatch.setattr(module, "show_toast", lambda *args, **kwargs: calls.toasts.append((args, kwargs)))
        monkeypatch.setattr(feedback_detail_dialog, "FeedbackDetailDialog",
                            lambda _, details, severity: calls.dialogs.append((details, severity)))
        tab._destroyed = False
        tab.winfo_exists = lambda: not tab._destroyed
        tab.winfo_toplevel = lambda: None
        tab._run_on_ui_thread = calls.ui.append
        if local:
            tab._busy = False
            tab._set_busy = lambda value: setattr(tab, "_busy", value)
            tab._set_status = lambda *args: calls.statuses.append(args)
        else:
            tab._proxy_busy = tab._ssh_busy = False
            tab._set_proxy_busy = lambda value: setattr(tab, "_proxy_busy", value)
            tab._remote_inspect_button = tab._remote_pull_button = None
            tab._set_proxy_status = tab._set_sync_status = lambda *args: calls.statuses.append(args)
            tab._server_profiles_loaded = True
            tab._server_profiles = [SimpleNamespace(name=name, host=f"{name}.example.test", port=22,
                                                    username="user") for name in ("beta", "alpha")]
            tab._server_profile_map = {profile.name: profile for profile in tab._server_profiles}
            tab._selected_server_names = set(tab._server_profile_map)
            tab._proxy_latency_target_generation = 1
        return tab, calls, fake

    return setup


@pytest.mark.parametrize("kind", ["local", "ssh"])
def test_diagnostics_present_one_scrollable_report_after_ui_dispatch(setup_tab, kind):
    tab, calls, _ = setup_tab(kind)
    tab._diagnose_codex()
    assert not calls.reads and not calls.dialogs
    calls.workers.pop()()
    assert not calls.reports and not calls.dialogs
    calls.ui.pop()()
    expected = [("Win11 本机", "result-local")] if kind == "local" else [
        ("beta", "result-beta"), ("alpha", "result-alpha"),
    ]
    assert calls.reports == [expected]
    assert calls.dialogs == [("简短摘要\n诊断详情", "success")]
    assert calls.statuses[-1] == ("简短摘要", "success")
    assert "诊断详情" not in repr(calls.statuses)
    assert not calls.toasts
    assert not (tab._busy if kind == "local" else tab._proxy_busy or tab._ssh_busy)


@pytest.mark.parametrize("kind", ["local", "ssh"])
@pytest.mark.parametrize("failure", ["startup", "read", "display"])
def test_unavailable_diagnostics_do_not_leak_raw_errors(setup_tab, kind, failure):
    tab, calls, fake = setup_tab(kind)

    def fail(*args):
        if args == ("beta",):
            return "beta-ok"
        raise RuntimeError("sensitive exception text")

    calls.start_error = failure == "startup"
    if failure == "read":
        fake.diagnose_local = fake.diagnose_remote = fail
    elif failure == "display":
        fake.format_reports = fail
    tab._diagnose_codex()
    if not calls.start_error:
        calls.workers.pop()()
        calls.ui.pop()()
    if failure == "display":
        assert not calls.dialogs and calls.statuses[-1][1] == "error"
    else:
        expected = [("Win11 本机", "unavailable")] if kind == "local" else [
            ("beta", "beta-ok" if failure == "read" else "unavailable"), ("alpha", "unavailable"),
        ]
        assert calls.reports == [expected]
        assert calls.dialogs == [("简短摘要\n诊断详情", "warning")]
    assert not calls.toasts
    assert "sensitive exception text" not in repr((calls.statuses, calls.dialogs, calls.reports))
    assert not (tab._busy if kind == "local" else tab._proxy_busy or tab._ssh_busy)


@pytest.mark.parametrize("when", ["queued", "before_publish"])
@pytest.mark.parametrize("change", ["clear", "switch", "endpoint", "roundtrip", "destroy"])
def test_stale_ssh_target_blocks_new_reads_and_late_reports(setup_tab, change, when):
    tab, calls, _ = setup_tab("ssh")
    tab._diagnose_codex()
    if when == "before_publish":
        calls.workers.pop()()
    if change == "clear":
        tab._selected_server_names.clear()
    elif change == "switch":
        tab._selected_server_names.remove("beta")
    elif change == "endpoint":
        tab._server_profile_map["alpha"].port = 2222
    elif change == "roundtrip":
        tab._proxy_latency_target_generation += 2
    else:
        tab._destroyed = True
    if when == "queued":
        calls.workers.pop()()
    calls.ui.pop()()
    assert sorted(calls.reads) == (["alpha", "beta"] if when == "before_publish" else [])
    assert not calls.reports and not calls.dialogs and not calls.toasts
    if not tab._destroyed:
        assert "目标已变化" in calls.statuses[-1][0]
        assert not tab._proxy_busy and not tab._ssh_busy


def test_ssh_diagnostics_require_an_explicit_target(setup_tab):
    tab, calls, _ = setup_tab("ssh")
    tab._selected_server_names.clear()
    tab._diagnose_codex()
    assert not calls.workers and not calls.reads and not calls.dialogs
    assert "勾选" in calls.statuses[-1][0]
