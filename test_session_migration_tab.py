import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from ui.tabs.session_migration_tab import (
    SESSION_MIGRATION_THREE_ACTION_COLUMNS_MIN_WIDTH,
    SESSION_MIGRATION_WIDE_MIN_WIDTH,
    SessionMigrationTab,
    _export_skipped_hint,
    _selectable_records,
    _session_badge,
    _session_migration_layout,
    _session_record_summary,
)


class _ConfigRecorder:
    def __init__(self):
        self.configurations = []

    def configure(self, **kwargs):
        self.configurations.append(kwargs)


class _ControlledThread:
    instances = []

    def __init__(self, *, target, name=None, daemon=None):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.started = False
        self.__class__.instances.append(self)

    def start(self):
        self.started = True


class _CriticalTop:
    def __init__(self, allow=True):
        self.allow = allow
        self.begun = []
        self.ended = []
        self.abandoned = []

    def _begin_critical_operation(self, key, label):
        self.begun.append((key, label))
        return self.allow

    def _end_critical_operation(self, key):
        self.ended.append(key)

    def _abandon_critical_operation(self, key):
        self.abandoned.append(key)


def _codex_record(name, *, size=0, thread=None, child=False, copy=False, related=(), source=""):
    from core.session_migration import SessionRecord

    path = f"sessions/{name}.jsonl"
    return SessionRecord(
        key=(f"ssh:{source}:" if source else "") + f"codex:{path}",
        provider="codex", session_id=thread or name, title=name, summary="",
        relative_path=path, source_path=Path(path), size_bytes=size,
        origin="ssh" if source else "local", ssh_name=source,
        codex_is_child=child, codex_is_copy=copy, codex_auxiliary=tuple(related),
        codex_main_id="main" if child or copy else "",
    )


def test_repaired_index_notice_does_not_claim_a_new_file(monkeypatch):
    messages = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **kwargs: messages.append((message, kwargs)),
    )
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab.refresh = lambda: None
    tab._show_import_result(SimpleNamespace(
        session_count=0, file_count=0, skipped_existing=1, skipped_invalid=0, repaired_indexes=1,
    ))
    assert messages == [("已保留目标上的对话文件，已补回 1 条 Codex 会话索引", {})]


def test_session_record_summary_counts_visible_selection_and_size():
    records = [
        SimpleNamespace(key="a", size_bytes=100),
        SimpleNamespace(key="b", size_bytes=200),
    ]

    summary = _session_record_summary(records, {"a", "missing"})

    assert summary["visible_keys"] == {"a", "b"}
    assert summary["selected_count"] == 1
    assert summary["selected_size"] == 100
    assert summary["total_size"] == 300


def test_session_record_summary_tolerates_empty_and_negative_sizes():
    records = [
        SimpleNamespace(key="a", size_bytes=None),
        SimpleNamespace(key="b", size_bytes=-10),
        SimpleNamespace(key="c", size_bytes="bad"),
    ]

    summary = _session_record_summary(records, {"a", "b"})

    assert summary["selected_count"] == 2
    assert summary["selected_size"] == 0
    assert summary["total_size"] == 0


def test_codex_summary_counts_children_with_the_root_and_copies_only_when_selected(monkeypatch):
    child = _codex_record("worker", child=True, size=23)
    copy = _codex_record("backup", thread="main", copy=True, size=45)
    main = _codex_record("main", size=12, related=(child, copy))
    claude = SimpleNamespace(provider="claude", key="claude")
    assert [_session_badge(row) for row in (main, child, copy, claude)] == [
        "Codex", "Codex · 子任务", "Codex · 副本", "Claude",
    ]
    tab = object.__new__(SessionMigrationTab)
    tab._provider_filter = "all"
    tab._stats_label = _ConfigRecorder()
    tab._selected_keys = {main.key, child.key}
    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.MAX_PACKAGE_TOTAL_BYTES", 30)
    tab._update_stats_label([main, claude])
    text = tab._stats_label.configurations[-1]["text"]
    assert "会话 2" in text and "已选 1" in text
    assert "含 1 个子任务" in text and "已隐藏 1 个副本" in text and "已超过" in text
    assert _session_record_summary([main], {main.key})["selected_size"] == 35
    visible = _selectable_records([child, main, copy, claude])
    assert visible == [main, copy, claude]
    assert _session_record_summary(visible, {copy.key})["selected_size"] == 45
    tab._selected_keys.add(copy.key)
    summary = _session_record_summary(visible, tab._selected_keys)
    assert summary["selected_size"] == summary["total_size"] == 80
    tab._codex_auxiliary_var = SimpleNamespace(get=lambda: True)
    tab._update_stats_label(visible)
    text = tab._stats_label.configurations[-1]["text"]
    assert "会话 2" in text and "已选 1" in text and "另列 1 个副本" in text


def test_selected_copies_group_by_thread_unless_the_owner_is_selected():
    copies = [
        _codex_record("older", thread="main", copy=True),
        _codex_record("newer", thread="main", copy=True),
        _codex_record("worker-copy", thread="worker", child=True, copy=True),
        _codex_record("other-copy", thread="other", child=True, copy=True),
    ]
    main = _codex_record("main", related=copies)
    visible = _selectable_records([*copies, main])
    assert len(visible) == 5
    keys = {copy.key for copy in copies}
    assert _session_record_summary(visible, {copy.key for copy in copies[2:]})["selected_count"] == 2
    assert _session_record_summary(visible, keys)["selected_count"] == 1
    assert _session_record_summary(visible, keys | {main.key})["selected_count"] == 1


@pytest.mark.parametrize("source", ["", "gpu"])
def test_codex_auxiliary_scan_replays_latest_filter_and_prunes_hidden_selection(monkeypatch, source):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _widget: True)
    monkeypatch.setattr("ui.tabs.session_migration_tab.recent_user_scroll", lambda *_args, **_kwargs: False)
    monkeypatch.setattr("ui.tabs.session_migration_tab.font", lambda *_args: None)
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.ctk.CTkLabel",
        lambda *_args, **_kwargs: SimpleNamespace(pack=lambda **_kw: None),
    )
    orphan = _codex_record("orphan", source=source, child=True)
    child = _codex_record("worker", source=source, child=True)
    copy = _codex_record("backup", source=source, thread="main", copy=True)
    extras = [child, copy]
    main = _codex_record("main", source=source, related=extras)
    calls = []

    def scan(provider, ssh_name, **options):
        calls.append((provider, ssh_name, options))
        return [main, orphan] + (extras if options.get("include_codex_auxiliary") else [])

    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.list_sessions", scan)
    expanded = True
    tab = object.__new__(SessionMigrationTab)
    tab._cards_frame = SimpleNamespace(winfo_children=lambda: [])
    tab._stats_label = None
    tab._refresh_generation = 0
    tab._provider_filter = "all"
    tab._codex_auxiliary_var = SimpleNamespace(get=lambda: expanded)
    tab._selected_keys = set()
    tab._cancel_inactive_clear = tab._refresh_location_options = lambda: None
    tab._cancel_record_render = tab._cancel_deferred_render = lambda: None
    tab._current_source_ssh_name = lambda: source
    tab._run_on_ui_thread = lambda callback: callback() or True
    tab.winfo_exists = lambda: True
    tab._render_records = lambda: None  # Selection must be safe before any delayed card rendering.
    tab._on_codex_auxiliary_change()
    _ControlledThread.instances[0].target()
    tab._select_visible()
    assert tab._selection_snapshot() == {main.key, orphan.key, copy.key}

    tab.refresh()
    expanded = False
    tab._on_codex_auxiliary_change()
    _ControlledThread.instances[1].target()
    tab._select_visible()
    assert tab._selection_snapshot() == set()
    _ControlledThread.instances[2].target()
    assert tab._selected_keys == {main.key, orphan.key}
    assert tab._selection_snapshot() == {main.key, orphan.key}
    assert calls == [
        ("all", source, {"include_codex_auxiliary": True}),
        ("all", source, {"include_codex_auxiliary": True}),
        ("all", source, {}),
    ]
    expanded = True
    tab._on_filter_change("Claude Code")
    _ControlledThread.instances[3].target()
    assert calls[-1] == ("claude", source, {})
    assert not tab._selected_keys


def test_session_export_helper_preserves_explicit_empty_selection(monkeypatch):
    captured = []
    tab = object.__new__(SessionMigrationTab)
    tab._selected_keys = {"current-selection"}
    tab._provider_filter = "all"

    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.session_migration.export_sessions",
        lambda output_path, keys, content_mode: captured.append((output_path, set(keys), content_mode)) or "result",
    )

    result = SessionMigrationTab._export_current_selection_to_package(
        tab,
        "out.asxsession",
        "",
        selected_keys=set(),
        content_mode="compact",
    )

    assert result == "result"
    assert captured == [("out.asxsession", set(), "compact")]


def test_session_export_skips_distinguish_support_files_from_missing_sessions():
    result = SimpleNamespace(skipped_keys=[], skipped_support_files=2)
    assert _export_skipped_hint(result) == "；2 个辅助文件未导出"
    result.skipped_keys = ["missing"]
    hint = _export_skipped_hint(result)
    assert "1 个会话未导出" in hint and "2 个辅助文件未导出" in hint


def test_session_export_worker_uses_snapshotted_provider_filter(monkeypatch):
    captured = []
    size_lookups = []
    pending_threads = []

    class ControlledThread:
        def __init__(self, *, target, name, daemon):
            assert name == "session-package-export"
            assert daemon is True
            self.target = target
            pending_threads.append(self)

        def start(self):
            pass

    tab = object.__new__(SessionMigrationTab)
    tab._selected_keys = {"claude:selected"}
    tab._provider_filter = "claude"
    tab._compact_export_var = SimpleNamespace(get=lambda: False)
    tab._stats_label = None
    tab._header_action_buttons = []
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab.winfo_toplevel = lambda: object()
    tab._current_source_ssh_name = lambda: "gpu"
    tab._run_on_ui_thread = lambda callback: True
    tab._export_current_selection_to_package = (
        lambda output_path, source, **kwargs: captured.append(
            (output_path, source, kwargs["provider_filter"])
        ) or SimpleNamespace(
            path=SimpleNamespace(stat=lambda: size_lookups.append(output_path) or SimpleNamespace(st_size=1)),
            total_bytes=1,
            content_mode="full",
            session_count=1,
            file_count=1,
            omitted_output_count=0,
            skipped_keys=[],
        )
    )

    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.filedialog.asksaveasfilename",
        lambda **_kwargs: "out.asxsession",
    )
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", ControlledThread)

    SessionMigrationTab._export_selected(tab)
    tab._provider_filter = "codex"
    assert not size_lookups
    pending_threads[0].target()

    assert captured == [("out.asxsession", "gpu", "claude")]
    # The UI dispatcher above does not execute the completion callback.
    assert size_lookups == ["out.asxsession"]


@pytest.mark.parametrize("transfer", [False, True])
@pytest.mark.parametrize("source", ["", "gpu"])
def test_session_workers_receive_the_displayed_codex_group_snapshot(monkeypatch, tmp_path, source, transfer):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    monkeypatch.setattr("ui.tabs.session_migration_tab.filedialog.asksaveasfilename", lambda **_kw: "out.asxsession")
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.tempfile.NamedTemporaryFile",
        lambda **_kw: nullcontext(SimpleNamespace(name=str(tmp_path / "transfer.asxsession"))),
    )
    child = _codex_record("worker", source=source, child=True)
    copy = _codex_record("copy", source=source, thread="main", copy=True)
    main = _codex_record("main", source=source, related=(child, copy))
    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab._provider_filter = "codex"
    tab._records = [main, copy]
    tab._selected_keys = {main.key, copy.key}
    tab._stats_label = _ConfigRecorder()
    tab._compact_export_var = SimpleNamespace(get=lambda: False)
    tab._current_source_ssh_name = lambda: source
    tab._current_target_ssh_name = lambda: "" if source else "gpu"
    tab.winfo_toplevel = lambda: top
    tab._run_on_ui_thread = lambda _callback: True
    tab._import_package_to_endpoint = lambda *_args: SimpleNamespace(session_count=1, file_count=3)
    captured = []

    def export(*args, **kwargs):
        captured.append((args, kwargs))
        return SimpleNamespace(
            session_count=1, file_count=3, path=SimpleNamespace(stat=lambda: SimpleNamespace(st_size=10))
        )

    def confirm(_top, **kwargs):
        assert "已选 1 个会话" in kwargs["message"]
        kwargs["on_confirm"]()

    monkeypatch.setattr("ui.tabs.session_migration_tab.ConfirmDialog", confirm)
    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.export_sessions", export)
    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.export_remote_sessions", export)
    if transfer:
        tab._transfer_selected_to_target()
    else:
        tab._export_selected()
    assert "1 个会话" in tab._stats_label.configurations[-1]["text"]
    tab._records.clear()
    tab._selected_keys.clear()
    _ControlledThread.instances[0].target()
    [(args, options)] = captured
    assert args[-1] == {main.key, copy.key}
    assert options["codex_groups"] == {main.key: (child.key,)}
    if source:
        assert args[0] == source and options["provider"] == "codex"
    else:
        assert len(args) == 2


@pytest.mark.parametrize("transfer", [False, True])
@pytest.mark.parametrize("export_count", [0, 1])
def test_session_export_reports_skips_and_never_imports_empty_packages(monkeypatch, tmp_path, transfer, export_count):
    _ControlledThread.instances.clear()
    toasts, imported, selections = [], [], []
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **kwargs: toasts.append((message, kwargs)),
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.tempfile.NamedTemporaryFile",
        lambda **_kwargs: nullcontext(SimpleNamespace(name=str(tmp_path / "transfer.asxsession"))),
    )
    monkeypatch.setattr("ui.tabs.session_migration_tab.filedialog.asksaveasfilename", lambda **_kw: "out.asxsession")
    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab._provider_filter = "codex"
    tab._compact_export_var = SimpleNamespace(get=lambda: False)
    tab._stats_label = None
    tab._records = [_codex_record("first"), _codex_record("second")]
    keys = [item.key for item in tab._records]
    tab._selected_keys = {*keys, "stale"}
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    tab._current_source_ssh_name = lambda: ""
    tab._run_on_ui_thread = lambda callback: callback() or True
    tab.refresh = lambda: None

    def export(*_args, **options):
        selections.append((options["selected_keys"], options["codex_groups"]))
        return SimpleNamespace(
            session_count=export_count, file_count=export_count, skipped_keys=keys[export_count:],
            path=SimpleNamespace(stat=lambda: SimpleNamespace(st_size=1)), content_mode="full", omitted_output_count=0,
        )

    tab._export_current_selection_to_package = export
    tab._import_package_to_endpoint = lambda _path, target: imported.append(target) or SimpleNamespace(
        session_count=1, file_count=1, skipped_existing=0, skipped_invalid=0,
    )
    if transfer:
        tab._run_transfer_task("", "gpu")
    else:
        tab._export_selected()
    _ControlledThread.instances[0].target()
    assert selections == [(set(keys), {})]
    assert imported == (["gpu"] if transfer and export_count else [])
    assert len(toasts) == 1
    message, style = toasts[0]
    assert "超过限制" in message and "未找到" not in message
    if export_count:
        assert "1 个会话未导出" in message
        assert style == {"severity": "warning"}
    else:
        assert "未导出任何会话" in message and "已导出" not in message and "已迁移" not in message
        assert style == ({"is_error": True} if transfer else {"severity": "warning"})
    assert not tab._session_operation_in_progress


@pytest.mark.parametrize("direct", [False, True])
def test_session_import_reports_supplemental_files_without_claiming_a_new_session(monkeypatch, direct):
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **kwargs: toasts.append((message, kwargs)),
    )
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab.refresh = lambda: None
    result = SimpleNamespace(session_count=0, file_count=1, skipped_existing=2, skipped_invalid=1)
    tab._show_import_result(result, exported=SimpleNamespace(skipped_keys=[]) if direct else None)
    message, style = toasts[0]
    assert "已向已有会话补充 1 个文件" in message and "已有文件 2" in message and "无效条目 1" in message
    assert style == {"severity": "warning"}


@pytest.mark.parametrize("transfer", [False, True])
@pytest.mark.parametrize("refresh", [False, True])
def test_session_confirmation_rejects_changed_selection_or_group_scan(monkeypatch, transfer, refresh):
    tab = object.__new__(SessionMigrationTab)
    tab._provider_filter = "codex"
    tab._selected_keys = {"main", "child"}
    tab._records = [SimpleNamespace(key="main"), SimpleNamespace(key="child")]
    tab._current_source_ssh_name = lambda: ""
    tab._current_target_ssh_name = lambda: "gpu"
    tab.winfo_toplevel = lambda: "top"
    tab._run_transfer_task = lambda *_args: pytest.fail("hidden selection must not be transferred")
    tab._begin_session_operation = lambda: pytest.fail("hidden selection must not be exported")
    messages = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **_kwargs: messages.append(message),
    )

    def collapse(*_args, **kwargs):
        if refresh:
            tab._refresh_generation = 1  # Same keys, but a new scan could attach different children.
        else:
            tab._records = tab._records[:1]
        if transfer:
            kwargs["on_confirm"]()
        return "out.asxsession"

    if transfer:
        monkeypatch.setattr("ui.tabs.session_migration_tab.ConfirmDialog", collapse)
        tab._transfer_selected_to_target()
    else:
        monkeypatch.setattr("ui.tabs.session_migration_tab.filedialog.asksaveasfilename", collapse)
        tab._export_selected()
    assert len(messages) == 1 and "重新确认" in messages[0]


def test_session_filter_change_clears_stale_selection_before_async_refresh():
    tab = object.__new__(SessionMigrationTab)
    tab._selected_keys = {"claude:old"}
    tab._provider_filter = "claude"
    tab._visible_limit = 99
    refreshed = []
    tab.refresh = lambda: refreshed.append(True)

    SessionMigrationTab._on_filter_change(tab, "Codex CLI")

    assert tab._provider_filter == "codex"
    assert tab._selected_keys == set()
    assert tab._visible_limit == tab.MAX_VISIBLE_RECORDS
    assert refreshed == [True]


def test_session_bulk_selection_updates_rendered_checks_without_rebuilding_cards():
    tab = object.__new__(SessionMigrationTab)
    tab._records = [SimpleNamespace(key="shown"), SimpleNamespace(key="pending")]
    tab._selected_keys = set()
    tab._stats_label = _ConfigRecorder()
    toggles = []
    tab._record_checks = {
        "shown": SimpleNamespace(select=lambda: toggles.append(True), deselect=lambda: toggles.append(False))
    }
    tab._render_records = lambda: pytest.fail("bulk selection must preserve the current batch and scroll position")
    tab._select_visible()
    assert tab._selected_keys == {"shown", "pending"}
    assert "已选 2" in tab._stats_label.configurations[-1]["text"]
    tab._clear_selection()
    assert not tab._selected_keys
    assert "已选 0" in tab._stats_label.configurations[-1]["text"]
    assert toggles == [True, False]


def _searchable_sessions():
    """Model a drawn tab without opening a window, a real session or SSH."""
    from dataclasses import replace

    tab = object.__new__(SessionMigrationTab)
    child = _codex_record("worker", thread="worker-id", child=True, source="gpu")
    main = replace(_codex_record("Paper Notes", source="gpu", related=(child,)),
                   project_path=r"C:\Work\TPAMI", summary="记忆迁移")
    other = _codex_record("other", source="gpu")
    tab._records = _selectable_records([other, child, main])
    tab._provider_filter = "codex"
    tab._refresh_in_progress = False
    tab._record_render_generation = 0
    tab._record_render_after_id = None
    tab._record_checks = {}
    tab._selected_keys = set()
    tab._stats_label = _ConfigRecorder()
    tab._search_terms = ()
    tab._review_selection = False
    tab._review_button = _ConfigRecorder()
    tab._visible_limit = tab.MAX_VISIBLE_RECORDS
    tab.refresh = lambda: pytest.fail("search must not rescan the SSH source")
    tab._render_records = tab._update_stats_label
    tab._schedule_deferred_render = tab._update_stats_label
    entry = SimpleNamespace(text="")
    entry.get = lambda: entry.text
    entry.delete = lambda *_args: setattr(entry, "text", "")
    entry.insert = lambda _index, value: setattr(entry, "text", value)
    tab._search_entry = entry
    return tab, main, other


def test_selection_and_search_reuse_the_scan_index(monkeypatch):
    from ui.tabs import session_migration_tab as sessions

    tab, main, other = _searchable_sessions()
    tab._update_stats_label()
    index = tab._record_index()

    def no_rescan(_record):
        pytest.fail("selection or search rebuilt the scan index")

    monkeypatch.setattr(sessions, "_session_size", no_rescan)
    monkeypatch.setattr(sessions, "_search_text", no_rescan)
    tab._toggle_selected(other.key, True)
    tab._search_entry.text = "worker-ID"
    tab._apply_search()
    tab._toggle_selected(main.key, True)
    assert tab._matching_records() == [main]
    assert tab._record_index() is index
    assert tab._hidden_selection_count(tab._selection_snapshot()) == 1
    assert tab._selected_session_count(tab._selection_snapshot()) == 2


@pytest.mark.parametrize("query", ["pAper", "  notes   C:/work/tpami  ", "worker-ID", "记忆", "sessions/PAPER"])
def test_session_search_includes_unpainted_rows_and_returns_worker_owner(query):
    tab, main, _ = _searchable_sessions()
    tab._search_entry.text = query
    tab._search_after_id = "before-click"
    cancelled = []
    tab.after_cancel = cancelled.append
    tab._select_visible()  # Click before the deferred search runs.
    assert cancelled == ["before-click"]
    assert tab._selection_snapshot() == {main.key}
    assert tab._matching_records() == [main]
    assert "匹配 1 条" in tab._stats_label.configurations[-1]["text"]
    assert tab._codex_groups_snapshot({main.key})[main.key] == (main.codex_auxiliary[0].key,)


def test_session_review_includes_hidden_choices_restores_search_and_does_not_change_selection():
    tab, main, other = _searchable_sessions()
    tab._search_entry.text = "paper"
    tab._select_visible()
    tab._search_entry.text = "other"
    tab._select_visible()
    assert tab._selection_snapshot() == {main.key, other.key}
    assert "搜索外另有 1 条已选" in tab._stats_label.configurations[-1]["text"]
    tab._toggle_review()
    assert tab._matching_records() == [other, main]
    assert tab._search_entry.get() == ""
    tab._toggle_selected(main.key, False)
    assert tab._matching_records() == [other]
    tab._toggle_review()
    assert tab._search_entry.get() == "other"
    assert tab._selection_snapshot() == {other.key}
    tab._search_entry.text = "no-such-term"
    tab._select_visible()
    assert tab._selection_snapshot() == {other.key}
    tab._reset_search()
    assert tab._matching_records() == [other, main]
    tab._clear_selection()
    assert tab._selection_snapshot() == set()


@pytest.mark.parametrize("transfer", [False, True])
@pytest.mark.parametrize("timing", ["applied", "pending", "before-key-release"])
def test_session_hidden_selection_warns_in_export_and_transfer_before_writing(monkeypatch, transfer, timing):
    tab, main, other = _searchable_sessions()
    tab._selected_keys = {main.key, other.key}
    tab._search_entry.text = "paper"
    if timing == "applied":
        tab._apply_search()
    elif timing == "pending":
        tab._search_after_id = "search"
        tab.after_cancel = lambda timer: None
    tab.winfo_toplevel = lambda: "top"
    tab._current_source_ssh_name = lambda: "gpu"
    tab._current_target_ssh_name = lambda: ""
    dialog = {}
    monkeypatch.setattr("ui.tabs.session_migration_tab.filedialog.asksaveasfilename",
                        lambda **kwargs: dialog.update(kwargs))
    monkeypatch.setattr("ui.tabs.session_migration_tab.ConfirmDialog",
                        lambda _top, **kwargs: dialog.update(kwargs))
    if transfer:
        tab._transfer_selected_to_target()
        assert "搜索外的 1 条" in dialog["message"]
    else:
        tab._export_selected()
        assert "搜索外 1 条" in dialog["title"]
    assert not getattr(tab, "_search_after_id", None)


@pytest.mark.parametrize("change", ["source", "type"])
def test_scope_change_while_scrolling_does_not_leave_stale_cards(monkeypatch, change):
    tab, main, _ = _searchable_sessions()
    tab._search_entry.text = "paper"
    tab._select_visible()
    tab._toggle_review()
    tab._search_entry.text = "other"
    assert tab._selected_keys == {main.key}
    tab._search_after_id = "pending"
    tab.after_cancel = lambda timer: None
    tab._refresh_generation = 0
    tab._record_checks[main.key] = object()
    tab._cancel_inactive_clear = tab._cancel_deferred_render = tab._refresh_location_options = lambda: None
    tab._current_source_ssh_name = lambda: "demo"
    tab._schedule_initial_refresh = lambda: None
    tab.refresh = SessionMigrationTab.refresh.__get__(tab)
    removed = []
    tab._cards_frame = SimpleNamespace(winfo_children=lambda: [SimpleNamespace(destroy=lambda: removed.append(True))])
    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _: True)
    monkeypatch.setattr("ui.tabs.session_migration_tab.recent_user_scroll", lambda *args, **kwargs: True)
    monkeypatch.setattr("ui.tabs.session_migration_tab.font", lambda *_args: None)
    monkeypatch.setattr("ui.tabs.session_migration_tab.ctk.CTkLabel",
                        lambda *args, **kwargs: SimpleNamespace(pack=lambda **kw: None))
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    if change == "source":
        tab._on_source_location_change("SSH: demo")
    else:
        tab._on_filter_change("Claude Code")
    assert not tab._selected_keys and not tab._records and not tab._review_selection
    assert tab._search_entry.get() == "paper" and tab._search_after_id is None
    assert removed == [True] and not tab._record_checks
    assert tab._refresh_in_progress and not tab._selection_snapshot()


@pytest.mark.parametrize("loading", [False, True])
def test_session_switching_tabs_keeps_loading_and_retry_placeholders(monkeypatch, loading):
    tab, _, _ = _searchable_sessions()
    # During a manual refresh the last scan is still cached. Repainting
    # it on resume would replace the loading message with stale rows.
    tab._refresh_in_progress = loading
    if not loading:
        tab._records = []
    tab._inactive_clear_after_id = None
    tab._deferred_render_pending = False
    queued = []
    tab.after = lambda delay, callback: queued.append(callback)
    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _: False)
    removed = []
    tab._cards_frame = SimpleNamespace(winfo_children=lambda: [SimpleNamespace(destroy=lambda: removed.append(True))])
    tab._schedule_inactive_clear()
    for callback in queued:
        callback()
    assert not removed and not tab._deferred_render_pending


def test_refresh_reapplies_search_when_renamed_records_reuse_the_same_keys():
    from dataclasses import replace

    tab, main, other = _searchable_sessions()
    # Match a term that doesn't occur in either of the old filenames.
    tab._search_entry.text = "记忆迁移"
    tab._apply_search()
    assert tab._matching_records() == [main]
    tab._refresh_generation = 5
    tab.winfo_exists = lambda: True
    tab._finish_refresh(5, {"error": None, "records": [
        replace(main, summary="edited"), replace(other, summary="记忆迁移"),
    ]})
    tab._select_visible()
    assert tab._selection_snapshot() == {other.key}


def test_session_show_more_appends_filtered_rows_without_touching_earlier_checks():
    tab, _, other = _searchable_sessions()
    tab._records.extend(_codex_record(f"other-{i}") for i in range(20))
    tab._search_entry.text = "other"
    tab._apply_search()
    tab._toggle_selected(other.key, True)
    check = tab._record_checks[other.key] = object()
    tab._render_records = lambda: pytest.fail("show more must preserve the existing cards")
    batches = []
    tab._schedule_record_batch = lambda *args, **kwargs: batches.append((args, kwargs))
    footer = SimpleNamespace(alive=True)
    footer.winfo_exists = lambda: footer.alive
    footer.destroy = lambda: setattr(footer, "alive", False)
    generation = tab._record_render_generation
    tab._show_more_records(footer, generation - 1)
    assert not batches and footer.alive
    tab._show_more_records(footer, generation)
    tab._show_more_records(footer, generation)
    assert len(batches) == 1 and not footer.alive
    (rows, _, start), options = batches[0]
    assert start == tab.MAX_VISIBLE_RECORDS
    assert len(rows) == start + tab.VISIBLE_RECORDS_STEP
    assert options["total_count"] == 21 and all("other" in record.title for record in rows)
    assert tab._record_checks[other.key] is check and tab._selected_keys == {other.key}


def test_session_show_more_during_pending_search_draws_only_new_first_page(monkeypatch):
    tab, main, other = _searchable_sessions()
    tab._records.extend(_codex_record(f"other-{i}") for i in range(20))
    tab._selected_keys = {other.key}
    tab._search_entry.text = "paper"
    tab._search_after_id = "pending"
    cancelled = []
    tab.after_cancel = cancelled.append
    tab._render_records = SessionMigrationTab._render_records.__get__(tab)
    footer = SimpleNamespace(alive=True)
    footer.destroy = lambda: setattr(footer, "alive", False)
    footer.winfo_exists = lambda: footer.alive
    tab._cards_frame = SimpleNamespace(winfo_children=lambda: [footer])
    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _: True)
    batches = []
    tab._schedule_record_batch = lambda rows, generation, start, **kwargs: batches.append((rows, start))
    tab._show_more_records(footer, tab._record_render_generation)
    assert cancelled == ["pending"] and not footer.alive
    assert batches == [([main], 0)] and tab._visible_limit == tab.MAX_VISIBLE_RECORDS
    assert tab._selection_snapshot() == {other.key}


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_session_operation_locks_scope_preserves_progress_and_coalesces_refresh(provider):
    tab = object.__new__(SessionMigrationTab)
    tab._provider_filter = provider
    tab._records = [SimpleNamespace(key="selected"), SimpleNamespace(key="other")]
    tab._selected_keys = {"selected"}
    tab._stats_label = _ConfigRecorder()
    tab._stats_label.configure(text="正在迁移")
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab._source_location_combo = _ConfigRecorder()
    tab._target_location_combo = _ConfigRecorder()
    tab._filter_combo = _ConfigRecorder()
    tab._compact_export_checkbox = _ConfigRecorder()
    tab._codex_auxiliary_checkbox = _ConfigRecorder()
    tab._select_visible_button = _ConfigRecorder()
    tab._clear_selection_button = _ConfigRecorder()
    tab._search_entry = _ConfigRecorder()
    tab._clear_search_button = _ConfigRecorder()
    tab._review_button = _ConfigRecorder()
    tab._record_checks = {"selected": _ConfigRecorder()}
    combos = [tab._source_location_combo, tab._target_location_combo, tab._filter_combo]
    controls = [
        *tab._header_action_buttons, tab._compact_export_checkbox, tab._select_visible_button,
        tab._clear_selection_button, tab._search_entry, tab._clear_search_button, tab._review_button,
        *tab._record_checks.values(),
    ]
    scheduled = []
    tab._schedule_initial_refresh = lambda: scheduled.append(True)
    assert tab._begin_session_operation()
    assert all(widget.configurations[-1]["state"] == "disabled"
               for widget in [*combos, *controls, tab._codex_auxiliary_checkbox])
    tab._on_source_location_change("本机")
    tab._on_filter_change("全部")
    tab._on_codex_auxiliary_change()
    tab._toggle_selected("selected", False)
    tab._clear_selection()
    tab._select_visible()
    tab.refresh()
    tab.refresh()
    tab._update_stats_label()
    assert tab._provider_filter == provider and tab._selected_keys == {"selected"}
    assert len(tab._records) == 2 and not scheduled
    assert tab._stats_label.configurations == [{"text": "正在迁移"}]
    tab._end_session_operation()
    assert scheduled == [True]
    assert all(widget.configurations[-1]["state"] == "readonly" for widget in combos)
    assert all(widget.configurations[-1]["state"] == "normal" for widget in controls)
    assert tab._codex_auxiliary_checkbox.configurations[-1]["state"] == (
        "disabled" if provider == "claude" else "normal"
    )


def test_session_migration_layout_breakpoints_keep_actions_reachable():
    assert _session_migration_layout(SESSION_MIGRATION_WIDE_MIN_WIDTH) == ("wide", 3)
    assert _session_migration_layout(SESSION_MIGRATION_WIDE_MIN_WIDTH - 1) == ("compact", 3)
    assert _session_migration_layout(SESSION_MIGRATION_THREE_ACTION_COLUMNS_MIN_WIDTH) == ("compact", 3)
    assert _session_migration_layout(SESSION_MIGRATION_THREE_ACTION_COLUMNS_MIN_WIDTH - 1) == ("compact", 2)


def test_session_migration_suspend_cancels_initial_refresh():
    tab = object.__new__(SessionMigrationTab)
    tab._initial_refresh_after_id = "initial"
    tab._record_render_after_id = None
    tab._deferred_refresh_pending = False
    tab._deferred_render_pending = False
    cancelled = []
    tab.after_cancel = lambda after_id: cancelled.append(after_id)
    tab._schedule_inactive_clear = lambda: None

    SessionMigrationTab._suspend_background_work(tab)

    assert cancelled == ["initial"]
    assert tab._initial_refresh_after_id is None
    assert tab._deferred_refresh_pending is True


def test_session_migration_refresh_defers_when_inactive(monkeypatch):
    tab = object.__new__(SessionMigrationTab)
    tab._destroyed = False
    tab._initial_refresh_after_id = "initial"
    tab._deferred_refresh_pending = False
    tab._cards_frame = object()
    cancelled = []
    tab.after_cancel = cancelled.append

    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _widget: False)

    SessionMigrationTab.refresh(tab)

    assert cancelled == ["initial"]
    assert tab._initial_refresh_after_id is None
    assert tab._deferred_refresh_pending is True


def test_session_migration_refresh_thread_start_failure_replaces_loading_state(monkeypatch):
    class Frame:
        def winfo_children(self):
            return []

    class Label(_ConfigRecorder):
        def pack(self, **_kwargs):
            return self

    class FailingThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    tab = object.__new__(SessionMigrationTab)
    tab._initial_refresh_after_id = "initial"
    tab._destroyed = False
    tab._deferred_refresh_pending = False
    tab._cards_frame = Frame()
    tab._stats_label = Label()
    tab._refresh_generation = 0
    tab._provider_filter = "all"
    tab._cancel_inactive_clear = lambda: None
    tab._refresh_location_options = lambda: None
    tab._cancel_record_render = lambda: None
    tab._cancel_deferred_render = lambda: None
    tab._current_source_ssh_name = lambda: ""
    tab._endpoint_label = lambda _ssh_name: "本机"
    errors = []
    tab._show_refresh_start_error = errors.append
    monkeypatch.setattr("ui.tabs.session_migration_tab.is_active_tab", lambda _widget: True)
    monkeypatch.setattr("ui.tabs.session_migration_tab.recent_user_scroll", lambda *_args, **_kwargs: False)
    monkeypatch.setattr("ui.tabs.session_migration_tab.font", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("ui.tabs.session_migration_tab.ctk.CTkLabel", lambda *_args, **_kwargs: Label())
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", FailingThread)

    SessionMigrationTab.refresh(tab)

    assert errors == ["thread unavailable"]


@pytest.mark.parametrize("action", [
    "confirm", "cancel", "changed", "stale", "remote", "mixed", "original",
    "single", "partial", "removed", "reparse",
])
def test_codex_multi_project_choice_is_bound_to_the_preview(monkeypatch, tmp_path, action):
    from ui.dialogs import codex_project_paths_dialog
    from ui.tabs import session_migration_tab as ui

    _ControlledThread.instances.clear()
    monkeypatch.setattr(ui.threading, "Thread", _ControlledThread)
    monkeypatch.setattr(ui, "is_active_tab", lambda _: True)
    rows = (("sessions/one.jsonl", "one", "same", "/old/A"),
            ("sessions/two.jsonl", "two", "same", "/old/B"))
    if action in {"single", "partial"}:
        rows = rows[:1]
    providers = {"codex": len(rows)}
    if action == "mixed":
        providers["claude"] = 1
    summary = SimpleNamespace(session_count=sum(providers.values()), file_count=5, total_bytes=80,
                              providers=providers, project_paths=[r[3] for r in rows],
                              invalid_group_count=int(action == "partial"),
                              codex_conversations=rows, content_mode="full")
    monkeypatch.setattr(ui.session_migration, "inspect_package", lambda *a, **kw: summary)
    dialogs, imported, choices, errors = [], [], [], []
    monkeypatch.setattr(ui, "ConfirmDialog", lambda _, **kw: dialogs.append(kw))
    monkeypatch.setattr(ui, "show_toast", lambda _, text, **kw: errors.append(text))
    monkeypatch.setattr(ui.session_migration, "import_sessions", lambda _, **kw: imported.append(kw))
    tab = object.__new__(SessionMigrationTab)
    top = _CriticalTop()
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    tab._stats_label = None
    tab._package_stamp = lambda _: 1
    tab._current_target_ssh_name = lambda: "gpu" if action == "remote" else ""
    tab._run_on_ui_thread = lambda fn: fn() or True
    tab._show_import_result = lambda _: None
    targets = {row[0]: str(tmp_path / row[1]) for row in rows}
    for _, sid, _, _ in rows:
        (tmp_path / sid).mkdir()

    def choose(parent, entries, source):
        choices.append((parent, entries, source))
        if action == "changed":
            tab._current_target_ssh_name = lambda: "gpu"
        return None if action == "cancel" else targets

    monkeypatch.setattr(codex_project_paths_dialog, "choose_codex_project_paths", choose)
    tab._confirm_package_import("package", tab._current_target_ssh_name(), None if action == "original" else str(tmp_path))
    _ControlledThread.instances[0].target()
    assert not imported
    if action in {"remote", "mixed", "original", "single"}:
        assert not choices and len(dialogs) == 1
        return
    assert choices == [(top, rows, str(tmp_path))]
    if action in {"cancel", "changed"}:
        assert not dialogs and not tab._session_operation_in_progress
        return
    [dialog] = dialogs
    for number, (key, sid, _, _) in enumerate(rows, 1):
        assert f"{number}  [{sid}]  same　→　{targets[key]}" in dialog["message"]
    if action == "partial":
        assert "另有 1 组" in dialog["message"]
    if action == "stale":
        tab._package_stamp = lambda _: 2
    dialog["on_confirm"]()
    if action == "removed":
        (tmp_path / "two").rmdir()
    elif action == "reparse":
        monkeypatch.setattr(codex_project_paths_dialog, "_local_directory_is_safe", lambda path: path.name != "two")
    _ControlledThread.instances[-1].target()
    if action == "stale":
        assert not imported and "迁移包已变化" in errors[-1]
    elif action in {"removed", "reparse"}:
        assert not imported and "项目目录已失效" in errors[-1] and not tab._session_operation_in_progress
    else:
        assert imported == [{"overwrite": False, "target_project_path": None, "codex_project_paths": targets}]


@pytest.mark.parametrize("target", ["", "gpu"])
@pytest.mark.parametrize("project", [None, "/new/project"])
@pytest.mark.parametrize("missing", [0, 2])
def test_codex_recovery_requires_an_explicit_warning_and_confirmation(monkeypatch, target, project, missing):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    monkeypatch.setattr("ui.tabs.session_migration_tab.filedialog.askdirectory", lambda **_kwargs: project)
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.ctk.CTkInputDialog",
        lambda **_kwargs: SimpleNamespace(get_input=lambda: project),
    )
    dialogs, imports, inspected, messages = [], [], [], []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.ConfirmDialog",
        lambda _top, **kwargs: dialogs.append(kwargs),
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **kwargs: messages.append((message, kwargs)),
    )
    summary = SimpleNamespace(
        session_count=3, file_count=4, total_bytes=100, providers={"codex": 3}, project_paths=["/original"],
        content_mode="full", incomplete_codex_count=missing,
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.session_migration.inspect_package",
        lambda path, **options: inspected.append((path, options)) or summary,
    )

    def do_import(*args, **kwargs):
        imports.append((args, kwargs))
        return SimpleNamespace(
            session_count=3, file_count=4, skipped_existing=0, skipped_invalid=0,
            recovered_codex_count=1 if missing else 0,
        )

    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.import_sessions", do_import)
    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.import_sessions_to_ssh", do_import)
    tab = object.__new__(SessionMigrationTab)
    top = _CriticalTop()
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    tab._stats_label = None
    tab._choose_package = lambda: "input.asxsession"
    tab._package_stamp = lambda path: (path, 1)
    tab._current_target_ssh_name = lambda: target
    pending = []
    tab._run_on_ui_thread = lambda callback: pending.append(callback) or True
    tab.refresh = lambda: None
    if project:
        tab._import_package_to_project()
    else:
        tab._import_package()
    assert not inspected and not dialogs
    [preview] = _ControlledThread.instances
    assert preview.name == "session-package-preview" and tab._session_operation_in_progress
    preview.target()
    assert not dialogs and not imports
    pending.pop()()
    [dialog] = dialogs
    assert inspected == [("input.asxsession", {"target_ssh_name": target, "target_project_path": project})]
    assert not imports and not tab._session_operation_in_progress
    if missing:
        assert "部分历史缺失" in dialog["title"]
        assert dialog["message"].startswith("有 2 条 Codex 会话缺少更早的分页")
        assert "最近可用的连续历史" in dialog["message"]
        assert "原迁移包保持不变" in dialog["message"] and "从原机重新导出" in dialog["message"]
    else:
        assert "部分历史缺失" not in dialog["title"] and "缺少更早的分页" not in dialog["message"]
    assert (target or "本机") in dialog["summary"]
    assert dialog["confirm_text"] == ("仅导入可用历史" if missing else "导入会话")
    assert dialog["confirm_style"] == ("warning" if missing else "primary")
    if project:
        assert project in dialog["summary"]
    dialog["on_confirm"]()
    assert not imports
    _ControlledThread.instances[1].target()
    pending.pop()()
    dialog["on_confirm"]()
    assert len(_ControlledThread.instances) == 2
    expected = {"overwrite": False, "target_project_path": project}
    if missing:
        expected["recover_incomplete"] = True
    path_args = (target, "input.asxsession") if target else ("input.asxsession",)
    assert imports == [(path_args, expected)]
    assert inspected == [("input.asxsession", {"target_ssh_name": target, "target_project_path": project})]
    [(text, style)] = messages
    if missing:
        assert "1 条 Codex 会话仅恢复了最近可用的连续历史" in text
        assert style == {"severity": "warning"}
    else:
        assert "仅恢复" not in text and not style


def test_incomplete_consent_does_not_leak_to_unreadable_packages_or_direct_transfers(monkeypatch):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    def inspect(path, **options):
        if path == "unreadable":
            raise ValueError("no preview")
        return SimpleNamespace(
            session_count=1, file_count=1, total_bytes=1, providers={}, project_paths=[],
            content_mode="full", incomplete_codex_count=1,
        )

    monkeypatch.setattr("ui.tabs.session_migration_tab.session_migration.inspect_package", inspect)
    confirmations, started, transfers, errors = [], [], [], []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **_kwargs: errors.append(message),
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.ConfirmDialog",
        lambda _top, **kwargs: confirmations.append(kwargs["on_confirm"]),
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.session_migration.import_sessions_to_ssh",
        lambda *_args, **kwargs: transfers.append(kwargs),
    )
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: "top"
    tab.winfo_exists = lambda: True
    tab._stats_label = None
    tab._package_stamp = lambda path: (path, 1)
    tab._run_on_ui_thread = lambda callback: callback() or True
    tab._current_target_ssh_name = lambda: "gpu"
    tab._start_import_task = lambda path, *_args, **kwargs: started.append((path, kwargs))
    tab._confirm_package_import("cancelled", "gpu")
    _ControlledThread.instances[-1].target()
    tab._confirm_package_import("partial", "gpu")
    _ControlledThread.instances[-1].target()
    confirmations[0]()
    confirmations[-1]()
    tab._confirm_package_import("unreadable", "gpu")
    _ControlledThread.instances[-1].target()
    assert len(confirmations) == 2 and len(errors) == 1 and "检查失败" in errors[0]
    assert started == [("partial", {"expected_stamp": ("partial", 1), "recover_incomplete": True})]
    tab._import_package_to_endpoint("direct", "gpu")
    assert transfers == [{"overwrite": False, "target_project_path": None}]


@pytest.mark.parametrize("change", ["during_preview", "after_preview", "target", "closed", "dispatch_failed"])
def test_import_preview_rejects_reentry_and_stale_confirmations(monkeypatch, change):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    confirmations, errors = [], []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.ConfirmDialog",
        lambda _top, **kwargs: confirmations.append(kwargs["on_confirm"]),
    )
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **_kwargs: errors.append(message),
    )
    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    tab._stats_label = None
    tab._current_target_ssh_name = lambda: "gpu"
    tab._run_on_ui_thread = lambda callback: False if change == "dispatch_failed" else callback() or True
    versions = iter([1, 2] if change == "during_preview" else [1, 1, 2])
    tab._package_stamp = lambda _path: next(versions)
    tab._package_preview = lambda _path, **options: ("部分历史缺失", True)
    tab._import_package_to_endpoint = lambda *_args, **_kw: pytest.fail("unconfirmed package must not be imported")
    tab._confirm_package_import("first", "gpu")
    tab._confirm_package_import("second", "gpu")
    assert len(_ControlledThread.instances) == 1 and "正在处理" in errors.pop()
    if change == "closed":
        tab._destroyed = True
    _ControlledThread.instances[0].target()
    assert not tab._session_operation_in_progress
    if change in {"closed", "dispatch_failed"}:
        assert not confirmations and not errors
        return
    if change == "during_preview":
        assert not confirmations
    else:
        if change == "target":
            tab._current_target_ssh_name = lambda: ""
        confirmations[0]()
        if change == "after_preview":
            _ControlledThread.instances[1].target()
            assert top.ended == ["session-package-import"]
    assert len(errors) == 1 and "已变化" in errors[0]
    assert not tab._session_operation_in_progress


def test_session_import_runs_in_worker_and_finishes_on_ui_callback(monkeypatch):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)

    tab = object.__new__(SessionMigrationTab)
    tab._destroyed = False
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab._stats_label = _ConfigRecorder()
    top = _CriticalTop()
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    callbacks = []
    tab._run_on_ui_thread = lambda callback: callbacks.append(callback) or True
    imported = []
    result = SimpleNamespace(session_count=1, file_count=2)
    tab._import_package_to_endpoint = (
        lambda input_path, ssh_name, project_path: imported.append((input_path, ssh_name, project_path)) or result
    )
    shown = []
    tab._show_import_result = shown.append

    SessionMigrationTab._start_import_task(tab, "in.asxsession", "server-a", "/new/project")

    assert imported == []
    assert tab._session_operation_in_progress is True
    assert [button.configurations[-1]["state"] for button in tab._header_action_buttons[:4]] == [
        "disabled"
    ] * 4
    assert len(_ControlledThread.instances) == 1
    thread = _ControlledThread.instances[0]
    assert thread.started is True
    assert thread.name == "session-package-import"
    assert top.begun == [("session-package-import", "正在导入会话迁移包")]
    assert top.ended == []

    thread.target()

    assert imported == [("in.asxsession", "server-a", "/new/project")]
    assert shown == []
    assert len(callbacks) == 1
    assert tab._session_operation_in_progress is True

    callbacks[0]()

    assert shown == [result]
    assert tab._session_operation_in_progress is False
    assert [button.configurations[-1]["state"] for button in tab._header_action_buttons[:4]] == ["normal"] * 4
    assert top.ended == ["session-package-import"]
    assert top.abandoned == []


def test_session_import_abandons_critical_operation_when_ui_dispatch_rejects(monkeypatch):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)

    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab._destroyed = False
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = []
    tab._stats_label = None
    tab.winfo_toplevel = lambda: top
    tab._run_on_ui_thread = lambda _callback: False
    tab._import_package_to_endpoint = lambda *_args: SimpleNamespace(session_count=1, file_count=1)

    SessionMigrationTab._start_import_task(tab, "in.asxsession", "")
    _ControlledThread.instances[0].target()

    assert tab._session_operation_in_progress is False
    assert top.begun == [("session-package-import", "正在导入会话迁移包")]
    assert top.ended == []
    assert top.abandoned == ["session-package-import"]


def test_session_direct_transfer_uses_critical_operation_until_ui_finish(monkeypatch):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda top, message, **kwargs: toasts.append((top, message, kwargs)),
    )

    top = _CriticalTop()
    callbacks = []
    tab = object.__new__(SessionMigrationTab)
    tab._destroyed = False
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = []
    tab._stats_label = None
    tab._selected_keys = {"claude:one"}
    tab._provider_filter = "claude"
    tab.winfo_toplevel = lambda: top
    tab.winfo_exists = lambda: True
    tab._run_on_ui_thread = lambda callback: callbacks.append(callback) or True
    tab._export_current_selection_to_package = lambda *_args, **_kwargs: SimpleNamespace(session_count=1, file_count=2)
    imported = SimpleNamespace(
        session_count=1,
        file_count=2,
        skipped_existing=0,
        skipped_invalid=0,
    )
    tab._import_package_to_endpoint = lambda *_args: imported
    refreshed = []
    tab.refresh = lambda: refreshed.append(True)

    SessionMigrationTab._run_transfer_task(tab, "", "server-a")

    assert top.begun == [("session-direct-transfer", "正在迁移选中会话")]
    assert len(_ControlledThread.instances) == 1
    _ControlledThread.instances[0].target()
    assert top.ended == []
    assert len(callbacks) == 1

    callbacks[0]()

    assert tab._session_operation_in_progress is False
    assert top.ended == ["session-direct-transfer"]
    assert top.abandoned == []
    assert refreshed == [True]
    assert toasts == [(top, "会话已迁移到目标: 1 个会话, 2 个文件", {})]


def test_session_direct_transfer_abandons_critical_operation_when_ui_dispatch_rejects(monkeypatch):
    _ControlledThread.instances.clear()
    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", _ControlledThread)

    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab._destroyed = False
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = []
    tab._stats_label = None
    tab._selected_keys = {"claude:one"}
    tab._provider_filter = "claude"
    tab.winfo_toplevel = lambda: top
    tab._run_on_ui_thread = lambda _callback: False
    tab._export_current_selection_to_package = lambda *_args, **_kwargs: SimpleNamespace(session_count=1, file_count=1)
    tab._import_package_to_endpoint = lambda *_args: SimpleNamespace(session_count=1, file_count=1)

    SessionMigrationTab._run_transfer_task(tab, "", "server-a")
    tab.winfo_toplevel = lambda: (_ for _ in ()).throw(
        AssertionError("transfer worker must use the captured critical callbacks")
    )
    _ControlledThread.instances[0].target()

    assert tab._session_operation_in_progress is False
    assert top.begun == [("session-direct-transfer", "正在迁移选中会话")]
    assert top.ended == []
    assert top.abandoned == ["session-direct-transfer"]
    assert tab._session_operation_lock.acquire(blocking=False) is True
    tab._session_operation_lock.release()


@pytest.mark.parametrize(
    ("operation", "expected_key", "expected_label"),
    [
        ("import", "session-package-import", "正在导入会话迁移包"),
        ("transfer", "session-direct-transfer", "正在迁移选中会话"),
    ],
)
def test_session_critical_rejection_does_not_start_worker_or_hold_local_lock(
    monkeypatch,
    operation,
    expected_key,
    expected_label,
):
    class UnexpectedThread:
        def __init__(self, **_kwargs):
            raise AssertionError("critical rejection must not create a worker")

    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", UnexpectedThread)
    monkeypatch.setattr("ui.tabs.session_migration_tab.show_toast", lambda *_args, **_kwargs: None)

    top = _CriticalTop(allow=False)
    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = []
    tab._stats_label = None
    tab._selected_keys = {"claude:one"}
    tab._provider_filter = "claude"
    tab.winfo_toplevel = lambda: top

    if operation == "import":
        SessionMigrationTab._start_import_task(tab, "in.asxsession", "")
    else:
        SessionMigrationTab._run_transfer_task(tab, "", "server-a")

    assert tab._session_operation_in_progress is False
    assert top.begun == [(expected_key, expected_label)]
    assert top.ended == []
    assert top.abandoned == []
    assert tab._session_operation_lock.acquire(blocking=False) is True
    tab._session_operation_lock.release()


def test_session_critical_rejection_tolerates_toast_failure_and_releases_lock(monkeypatch):
    top = _CriticalTop(allow=False)
    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = []
    tab._stats_label = None
    tab.winfo_toplevel = lambda: top
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("toast unavailable")),
    )

    SessionMigrationTab._start_import_task(tab, "in.asxsession", "")

    assert tab._session_operation_in_progress is False
    assert tab._session_operation_lock.acquire(blocking=False) is True
    tab._session_operation_lock.release()


def test_session_operation_mutex_rejects_second_task(monkeypatch):
    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab.winfo_toplevel = lambda: "top"
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda top, message, **kwargs: toasts.append((top, message, kwargs)),
    )

    assert SessionMigrationTab._begin_session_operation(tab) is True
    assert SessionMigrationTab._begin_session_operation(tab) is False

    assert tab._session_operation_in_progress is True
    assert toasts == [("top", "会话迁移任务正在处理，请稍候", {"is_error": True})]
    SessionMigrationTab._end_session_operation(tab)
    assert tab._session_operation_in_progress is False


def test_busy_session_operation_prevents_import_export_and_transfer_threads(monkeypatch):
    class UnexpectedThread:
        def __init__(self, **_kwargs):
            raise AssertionError("a second worker must not be created")

    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", UnexpectedThread)
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.filedialog.asksaveasfilename",
        lambda **_kwargs: "out.asxsession",
    )
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda _top, message, **_kwargs: toasts.append(message),
    )

    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab._selected_keys = {"selected"}
    tab._provider_filter = "all"
    tab._stats_label = None
    tab._compact_export_var = SimpleNamespace(get=lambda: False)
    tab.winfo_toplevel = lambda: "top"
    tab._current_source_ssh_name = lambda: ""

    assert SessionMigrationTab._begin_session_operation(tab) is True

    SessionMigrationTab._start_import_task(tab, "in.asxsession", "")
    SessionMigrationTab._export_selected(tab)
    SessionMigrationTab._run_transfer_task(tab, "", "server-a")

    assert toasts == ["会话迁移任务正在处理，请稍候"] * 3
    SessionMigrationTab._end_session_operation(tab)


def test_session_import_thread_start_failure_restores_operation_state(monkeypatch):
    class FailingThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", FailingThread)
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda top, message, **kwargs: toasts.append((top, message, kwargs)),
    )

    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab._stats_label = _ConfigRecorder()
    top = _CriticalTop()
    tab.winfo_toplevel = lambda: top
    stats_updates = []
    tab._update_stats_label = lambda: stats_updates.append(True)

    SessionMigrationTab._start_import_task(tab, "in.asxsession", "")

    assert tab._session_operation_in_progress is False
    assert stats_updates == [True]
    assert [button.configurations[-1]["state"] for button in tab._header_action_buttons[:4]] == ["normal"] * 4
    assert toasts == [
        (
            top,
            "无法启动导入任务: thread unavailable",
            {"is_error": True},
        )
    ]
    assert top.begun == [("session-package-import", "正在导入会话迁移包")]
    assert top.ended == ["session-package-import"]
    assert top.abandoned == []


def test_session_transfer_thread_start_failure_restores_critical_and_local_state(monkeypatch):
    class FailingThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr("ui.tabs.session_migration_tab.threading.Thread", FailingThread)
    toasts = []
    monkeypatch.setattr(
        "ui.tabs.session_migration_tab.show_toast",
        lambda top, message, **kwargs: toasts.append((top, message, kwargs)),
    )

    top = _CriticalTop()
    tab = object.__new__(SessionMigrationTab)
    tab._session_operation_lock = threading.Lock()
    tab._session_operation_in_progress = False
    tab._header_action_buttons = [_ConfigRecorder() for _ in range(5)]
    tab._stats_label = _ConfigRecorder()
    tab._selected_keys = {"claude:one"}
    tab._provider_filter = "claude"
    tab.winfo_toplevel = lambda: top
    stats_updates = []
    tab._update_stats_label = lambda: stats_updates.append(True)

    SessionMigrationTab._run_transfer_task(tab, "", "server-a")

    assert tab._session_operation_in_progress is False
    assert stats_updates == [True]
    assert [button.configurations[-1]["state"] for button in tab._header_action_buttons[:4]] == ["normal"] * 4
    assert top.begun == [("session-direct-transfer", "正在迁移选中会话")]
    assert top.ended == ["session-direct-transfer"]
    assert top.abandoned == []
    assert toasts == [
        (
            top,
            "无法启动迁移任务: thread unavailable",
            {"is_error": True},
        )
    ]
