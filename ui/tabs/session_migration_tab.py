from __future__ import annotations

import logging
import tempfile
import threading
from collections import OrderedDict
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tkinter import TclError, filedialog

import customtkinter as ctk

from core import session_clients
from core.lazy_imports import LazyModule
from ui.dialogs.confirm_dialog import ConfirmDialog
from ui.tabs.tab_visibility import is_active_tab
from ui.theme import (
    COLORS, bind_wraplength, button_style, card_frame_kwargs, combo_style, configure_if_changed, font, input_style,
    recent_user_scroll, scroll_idle_remaining_ms,
)
from ui.widgets.empty_state import EmptyState
from ui.widgets.toast import show_toast

logger = logging.getLogger(__name__)

SESSION_MIGRATION_WIDE_MIN_WIDTH = 1000
SESSION_MIGRATION_THREE_ACTION_COLUMNS_MIN_WIDTH = 620
SESSION_IMPORT_CRITICAL_KEY = "session-package-import"
SESSION_TRANSFER_CRITICAL_KEY = "session-direct-transfer"


def _session_migration_layout(width: int) -> tuple[str, int]:
    """Return the responsive mode and header action column count."""

    try:
        available_width = max(1, int(width))
    except (TypeError, ValueError):
        available_width = 1
    if available_width >= SESSION_MIGRATION_WIDE_MIN_WIDTH:
        return "wide", 3
    if available_width >= SESSION_MIGRATION_THREE_ACTION_COLUMNS_MIN_WIDTH:
        return "compact", 3
    return "compact", 2


profile_manager = LazyModule("core.profile_manager")
session_migration = LazyModule("core.session_migration")


def _nonnegative_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _grouped_children(record):
    return (
        item for item in getattr(record, "codex_auxiliary", ())
        if item.codex_is_child and not item.codex_is_copy
    )


def _selectable_records(records):
    # Only hide a worker when this scan positively resolved its owner. An
    # orphan, a user fork or an explicitly requested copy stays selectable.
    included = {item.key for root in records for item in _grouped_children(root)}
    return [record for record in records if record.key not in included]


def _search_text(record) -> str:
    # Filter only metadata already scanned. A worker ID should lead to its
    # conversation, never a second selectable card or another SSH request.
    fields = ("title", "summary", "project_path", "project_key", "session_id", "relative_path", "codex_main_id")
    values = [getattr(record, name, "") or "" for name in fields]
    spec = session_clients.CLIENTS.get(getattr(record, "provider", ""))
    if spec:
        values.append(spec.name)
    values.extend(item.session_id for item in _grouped_children(record))
    return "\n".join(map(str, values)).casefold().replace("\\", "/")


def _session_size(record) -> int:
    return _nonnegative_int(getattr(record, "size_bytes", 0)) + sum(
        _nonnegative_int(item.size_bytes) for item in _grouped_children(record)
    )


class _SessionIndex:
    """Per-scan metadata. Selection changes touch only the selected records."""

    def __init__(self, records):
        self.records = records
        self.sizes = {}
        self.copies = {}
        self.main_copies = {}
        self.child_count = 0
        self.search = {}
        for root in records:
            self.sizes[root.key] = _session_size(root)
            self.child_count += _nonnegative_int(getattr(root, "codex_child_count", 0))
            self.search[root.key] = _search_text(root)
            for item in getattr(root, "codex_auxiliary", ()):
                if item.codex_is_copy:
                    self.copies[item.key] = (root.key, item.session_id or item.key)
                    if not item.codex_is_child:
                        self.main_copies[item.key] = root.key
        self.keys = set(self.sizes)
        self.session_count = len(self.keys.difference(self.copies))
        self.total_size = sum(self.sizes.values())

    def matches(self, terms):
        return {key for key, text in self.search.items() if all(term in text for term in terms)}

    def summary(self, selected_keys):
        selected = self.keys & selected_keys
        count = len(selected)
        if self.copies and selected:
            # A selected main copy can stand in for its root; otherwise group
            # copies of each worker by the worker's own thread ID.
            roots = selected.union(self.main_copies[k] for k in selected if k in self.main_copies)
            conversations = set()
            for key in selected:
                if key in self.copies:
                    root, thread = self.copies[key]
                    conversations.add(root if root in roots else (root, thread))
                else:
                    conversations.add(key)
            count = len(conversations)
        return {
            "visible_keys": self.keys,
            "session_count": self.session_count,
            "selected_count": count,
            "child_count": self.child_count,
            "copy_count": len(self.copies),
            "total_size": self.total_size,
            "selected_size": sum(self.sizes[key] for key in selected),
        }


def _session_record_summary(records, selected_keys: set[str]) -> dict:
    return _SessionIndex(records).summary(selected_keys)


def _session_badge(record) -> str:
    if record.provider == "claude":
        return "Claude"
    if record.provider != "codex":
        spec = session_clients.CLIENTS.get(record.provider)
        return spec.name if spec else record.provider
    kind = "子任务" if getattr(record, "codex_is_child", False) else ""
    if getattr(record, "codex_is_copy", False):
        kind += "副本"
    return f"Codex · {kind}" if kind else "Codex"


def _export_skipped_hint(result) -> str:
    count = len(getattr(result, "skipped_keys", ()) or ())
    hint = f"；{count} 个会话未导出，可能是文件缺失、无法读取或超过限制" if count else ""
    support = _nonnegative_int(getattr(result, "skipped_support_files", 0))
    if support:
        hint += f"；{support} 个辅助文件未导出"
    return hint


class SessionMigrationTab(ctk.CTkScrollableFrame):
    """Local and SSH session migration."""

    RENDER_BATCH_SIZE = 1
    RENDER_BATCH_DELAY_MS = 44
    REUSE_BATCH_DELAY_MS = 8
    INITIAL_REFRESH_DELAY_MS = 250
    SCROLL_IDLE_RENDER_MS = 180
    SCROLL_RETRY_RENDER_MS = 260
    MAX_VISIBLE_RECORDS = 3
    VISIBLE_RECORDS_STEP = 12
    RETAINED_CARDS = MAX_VISIBLE_RECORDS + VISIBLE_RECORDS_STEP

    FILTER_OPTIONS = {
        "全部": "all",
        **{spec.name: key for key, spec in session_clients.CLIENTS.items()},
    }

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.configure(fg_color="transparent")
        self._destroyed = False
        self._ui_dispatch = self._resolve_ui_dispatch()
        self._cards_frame = None
        self._stats_label = None
        self._filter_combo = None
        self._source_location_combo = None
        self._target_location_combo = None
        self._location_options: dict[str, str] = {"本机": ""}
        self._provider_filter = "all"
        self._client_homes: dict[str, Path] = {}
        self._records: list[session_migration.SessionRecord] = []
        self._index = None
        self._selected_keys: set[str] = set()
        self._record_checks: dict[str, ctk.CTkCheckBox] = {}
        self._parked_cards = OrderedDict()
        self._trim_after_id = None
        self._refresh_generation = 0
        self._refresh_in_progress = False
        self._refresh_requested = False
        self._refresh_after_operation = False
        self._record_render_generation = 0
        self._record_render_after_id = None
        self._deferred_render_after_id = None
        self._initial_refresh_after_id = None
        self._inactive_clear_after_id = None
        self._deferred_refresh_pending = False
        self._deferred_render_pending = False
        self._visible_limit = self.MAX_VISIBLE_RECORDS
        self._responsive_layout_after_id = None
        self._responsive_layout_state = None
        self._last_layout_width = None
        self._header = None
        self._title_area = None
        self._header_actions = None
        self._header_action_buttons = []
        self._filter_bar = None
        self._filter_groups = []
        self._select_visible_button = None
        self._clear_selection_button = None
        self._search_after_id = None
        self._search_terms = ()
        self._search_keys = None
        self._review_selection = False
        self._codex_auxiliary_var = ctk.BooleanVar(value=False)
        self._compact_export_var = ctk.BooleanVar(value=False)
        self._compact_export_checkbox = None
        self._extend_codex_var = ctk.BooleanVar(value=False)
        self._extend_codex_checkbox = None
        self._session_operation_lock = threading.Lock()
        self._session_operation_in_progress = False
        self._session_critical_key = ""
        self._session_critical_end = None
        self._session_critical_abandon = None
        self._build_ui()

    def destroy(self):
        self._destroyed = True
        self._refresh_in_progress = False
        self._refresh_requested = False
        self._cancel_record_render()
        self._cancel_search()
        self._cancel_deferred_render()
        self._cancel_initial_refresh()
        self._cancel_inactive_clear()
        self._cancel_responsive_layout()
        if self._trim_after_id is not None:
            with suppress(TclError):
                self.after_cancel(self._trim_after_id)
            self._trim_after_id = None
        self._parked_cards.clear()
        super().destroy()

    def _resolve_ui_dispatch(self):
        try:
            dispatch = getattr(self.winfo_toplevel(), "_run_on_ui_thread", None)
        except Exception:
            return None
        return dispatch if callable(dispatch) else None

    def _run_on_ui_thread(self, callback):
        if getattr(self, "_destroyed", False):
            return False
        dispatch = getattr(self, "_ui_dispatch", None)
        try:
            if callable(dispatch):
                return dispatch(callback) is not False
            self.after(0, callback)
        except Exception:
            logger.exception("Failed to schedule session migration UI callback")
            return False
        return True

    def _set_session_operation_busy(self, busy: bool) -> None:
        self._session_operation_in_progress = bool(busy)

        def set_state(widget, idle="normal"):
            if widget is None:
                return
            try:
                widget.configure(state="disabled" if busy else idle)
            except Exception:
                logger.debug("Session control no longer available", exc_info=True)

        for button in getattr(self, "_header_action_buttons", ()):
            set_state(button)
        for name in ("_source_location_combo", "_target_location_combo", "_filter_combo"):
            set_state(getattr(self, name, None), "readonly")
        for name in (
            "_compact_export_checkbox", "_extend_codex_checkbox", "_select_visible_button", "_clear_selection_button",
            "_search_entry", "_clear_search_button", "_review_button", "_tools_button", "_archives_button",
        ):
            set_state(getattr(self, name, None))
        set_state(
            getattr(self, "_codex_auxiliary_checkbox", None),
            "normal" if getattr(self, "_provider_filter", "all") in ("codex", "all") else "disabled",
        )
        for check in getattr(self, "_record_checks", {}).values():
            set_state(check)
        self._selection_action_state = None
        self._sync_selection_actions()

    def _sync_selection_actions(self, _target=None):
        """Keep package import independent of the selection and its destination."""
        if not self.__dict__.get("_selection_actions"):
            return
        busy = self._session_operation_in_progress or self._refresh_in_progress
        selected = bool(self._selected_keys)
        same = self._current_source_ssh_name() == self._current_target_ssh_name()
        reviewing = self._review_selection
        has_matches = bool(self._records) and (not self._search_terms or bool(self._query_keys()))
        local_only = self._needs_package(self._selected_keys)
        state = (busy, selected, same, reviewing, has_matches, local_only)
        if state == self.__dict__.get("_selection_action_state"):
            return
        self._selection_action_state = state
        for button, available in (
            (self._select_visible_button, has_matches and not reviewing),
            (self._clear_selection_button, selected),
            (self._review_button, selected or reviewing),
            (self._export_button, selected),
            (self._transfer_button, selected and not same and not local_only),
        ):
            configure_if_changed(button, state="normal" if available and not busy else "disabled")
        configure_if_changed(self._transfer_button, text=(
            "请用迁移包" if local_only else "迁移需不同目标" if same and selected else "迁移到目标"
        ))

    @staticmethod
    def _needs_package(keys):
        return any(key.partition(":")[0] in session_clients.LOCAL for key in keys)

    def _begin_session_operation(self, *, critical_key: str = "", critical_label: str = "") -> bool:
        operation_lock = getattr(self, "_session_operation_lock", None)
        if operation_lock is None:
            operation_lock = threading.Lock()
            self._session_operation_lock = operation_lock
        if not operation_lock.acquire(blocking=False):
            show_toast(self.winfo_toplevel(), "会话迁移任务正在处理，请稍候", is_error=True)
            return False

        def release_operation_lock() -> None:
            try:
                operation_lock.release()
            except RuntimeError:
                pass

        critical_key = str(critical_key or "").strip()
        critical_label = str(critical_label or "").strip() or "会话迁移关键操作"
        critical_end = None
        critical_abandon = None
        if critical_key:
            try:
                top = self.winfo_toplevel()
                begin_critical = getattr(top, "_begin_critical_operation", None)
                critical_end = getattr(top, "_end_critical_operation", None)
                critical_abandon = getattr(top, "_abandon_critical_operation", None)
                if not callable(begin_critical) or not callable(critical_end) or not callable(critical_abandon):
                    raise RuntimeError("应用缺少完整的关键操作生命周期接口")
                if not begin_critical(critical_key, critical_label):
                    release_operation_lock()
                    try:
                        show_toast(
                            top,
                            "当前有关键数据操作正在进行，请稍候",
                            is_error=True,
                        )
                    except Exception:
                        logger.exception("Failed to show rejected session migration toast")
                    return False
            except Exception as exc:
                release_operation_lock()
                logger.error("Failed to begin session migration critical operation: %s", exc, exc_info=True)
                try:
                    show_toast(
                        self.winfo_toplevel(),
                        f"无法启动会话迁移关键操作: {exc}",
                        is_error=True,
                    )
                except Exception:
                    logger.exception("Failed to show session migration critical-operation error")
                return False

        self._session_critical_key = critical_key
        self._session_critical_end = critical_end
        self._session_critical_abandon = critical_abandon
        self._import_preview_token = None
        self._set_session_operation_busy(True)
        return True

    def _end_session_operation(self) -> None:
        if not getattr(self, "_session_operation_in_progress", False):
            return
        self._set_session_operation_busy(False)
        operation_lock = getattr(self, "_session_operation_lock", None)
        if operation_lock is not None:
            try:
                operation_lock.release()
            except RuntimeError:
                logger.exception("Session migration operation lock was already released")
        critical_key = getattr(self, "_session_critical_key", "")
        critical_end = getattr(self, "_session_critical_end", None)
        self._session_critical_key = ""
        self._session_critical_end = None
        self._session_critical_abandon = None
        if critical_key and callable(critical_end):
            try:
                critical_end(critical_key)
            except Exception:
                logger.exception("Failed to end session migration critical operation")
        if getattr(self, "_refresh_after_operation", False):
            self._refresh_after_operation = False
            self._schedule_initial_refresh()

    def _abandon_session_operation(self) -> None:
        """Release the operation guard when no UI callback can be scheduled."""

        self._session_operation_in_progress = False
        operation_lock = getattr(self, "_session_operation_lock", None)
        if operation_lock is not None:
            try:
                operation_lock.release()
            except RuntimeError:
                logger.exception("Session migration operation lock was already released")
        critical_key = getattr(self, "_session_critical_key", "")
        critical_abandon = getattr(self, "_session_critical_abandon", None)
        self._session_critical_key = ""
        self._session_critical_end = None
        self._session_critical_abandon = None
        if critical_key and callable(critical_abandon):
            try:
                critical_abandon(critical_key)
            except Exception:
                logger.exception("Failed to abandon session migration critical operation")

    def _build_ui(self):
        self._header = ctk.CTkFrame(self, fg_color="transparent")
        self._header.pack(fill="x", padx=14, pady=(14, 8))
        self._header.grid_columnconfigure(0, weight=1)

        self._title_area = ctk.CTkFrame(self._header, fg_color="transparent")
        heading = ctk.CTkFrame(self._title_area, fg_color="transparent")
        heading.pack(anchor="w")
        ctk.CTkLabel(
            heading,
            text="会话迁移",
            text_color=COLORS["text"],
            font=font(18, "bold"),
        ).pack(side="left")
        self._tools_button = ctk.CTkButton(
            heading, text="工具与目录", width=100, command=self._show_tools,
            **button_style("secondary", compact=True),
        )
        self._tools_button.pack(side="left", padx=(12, 0))
        self._archives_button = ctk.CTkButton(
            heading, text="本机归档", width=86, command=self._show_archives,
            **button_style("secondary", compact=True),
        )
        self._archives_button.pack(side="left", padx=(6, 0))
        subtitle = ctk.CTkLabel(
            self._title_area,
            text=f"本机支持 {len(session_clients.CLIENTS)} 款工具。勾选会话后导出，已有迁移包可直接导入。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        subtitle.pack(anchor="w", fill="x", pady=(2, 0))
        self._subtitle = subtitle
        bind_wraplength(self._title_area, subtitle, padding=12, min_width=260, max_width=620)

        self._header_actions = ctk.CTkFrame(self._header, fg_color="transparent")
        import_project_button = ctk.CTkButton(
            self._header_actions,
            text="导入并改路径",
            width=128,
            command=self._import_package_to_project,
            **button_style("secondary"),
        )
        import_package_button = ctk.CTkButton(
            self._header_actions,
            text="按原路径导入",
            width=112,
            command=self._import_package,
            **button_style("accent"),
        )
        refresh_button = ctk.CTkButton(
            self._header_actions,
            text="刷新列表",
            width=82,
            command=self.refresh,
            **button_style("secondary"),
        )
        self._header_action_buttons = [
            import_package_button,
            import_project_button,
            refresh_button,
        ]

        self._filter_bar = ctk.CTkFrame(
            self,
            fg_color=COLORS["surface"],
            corner_radius=8,
            border_width=1,
            border_color=COLORS["border_soft"],
        )
        self._filter_bar.pack(fill="x", padx=14, pady=(0, 8))
        location_values = list(self._location_options.keys())
        source_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        source_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(source_group, text="读取位置", text_color=COLORS["muted"], font=font(12)).grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self._source_location_combo = ctk.CTkComboBox(
            source_group,
            values=location_values,
            state="readonly",
            width=150,
            command=self._on_source_location_change,
            **combo_style(),
        )
        self._source_location_combo.set(location_values[0])
        self._source_location_combo.grid(row=0, column=1, sticky="ew")

        target_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        target_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(target_group, text="导入目标", text_color=COLORS["muted"], font=font(12)).grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self._target_location_combo = ctk.CTkComboBox(
            target_group,
            values=location_values,
            state="readonly",
            width=150,
            command=self._sync_selection_actions,
            **combo_style(),
        )
        self._target_location_combo.set(location_values[0])
        self._target_location_combo.grid(row=0, column=1, sticky="ew")

        type_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        type_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(type_group, text="工具", text_color=COLORS["muted"], font=font(12)).grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self._filter_combo = ctk.CTkComboBox(
            type_group,
            values=list(self.FILTER_OPTIONS.keys()),
            state="readonly",
            width=120,
            command=self._on_filter_change,
            **combo_style(),
        )
        self._filter_combo.set("全部")
        self._filter_combo.grid(row=0, column=1, sticky="ew")
        self._filter_groups = [source_group, target_group, type_group]

        self._selection_actions = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        self._select_visible_button = ctk.CTkButton(
            self._selection_actions,
            text="全选匹配",
            width=92,
            command=self._select_visible,
            **button_style("secondary", compact=True),
        )
        self._clear_selection_button = ctk.CTkButton(
            self._selection_actions,
            text="清空勾选",
            width=92,
            command=self._clear_selection,
            **button_style("secondary", compact=True),
        )
        self._search_row = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        self._search_row.grid_columnconfigure(0, weight=1)
        self._search_entry = ctk.CTkEntry(
            self._search_row, width=1, placeholder_text="搜索工具、标题、项目或会话 ID", **input_style(),
        )
        self._search_entry.grid(row=0, column=0, sticky="ew")
        for event in ("<KeyRelease>", "<<Paste>>", "<<Cut>>"):
            self._search_entry.bind(event, self._schedule_search)
        self._search_entry.bind("<Return>", lambda _event: self._apply_search())
        self._search_entry.bind("<Escape>", lambda _event: self._reset_search())
        self._clear_search_button = ctk.CTkButton(
            self._search_row, text="清除", width=50, command=self._reset_search,
            **button_style("secondary", compact=True),
        )
        self._clear_search_button.grid(row=0, column=1, padx=(6, 0))
        self._review_button = ctk.CTkButton(
            self._search_row, text="查看已选", width=76, command=self._toggle_review,
            **button_style("secondary", compact=True),
        )
        self._review_button.grid(row=0, column=2, padx=(6, 0))
        self._export_button = ctk.CTkButton(
            self._selection_actions, text="导出已选", width=100,
            command=self._export_selected, **button_style("primary", compact=True),
        )
        self._transfer_button = ctk.CTkButton(
            self._selection_actions, text="迁移到目标", width=112,
            command=self._transfer_selected_to_target, **button_style("secondary", compact=True),
        )
        self._sync_selection_actions()
        self._codex_auxiliary_checkbox = ctk.CTkCheckBox(
            self._filter_bar,
            text="显示 Codex 副本",
            variable=self._codex_auxiliary_var,
            command=self._on_codex_auxiliary_change,
            text_color=COLORS["text"],
            font=font(12),
            checkbox_width=18,
            checkbox_height=18,
        )

        self._client_mode = ctk.CTkLabel(
            self._filter_bar, text="", text_color=COLORS["accent"], font=font(12, "bold"), anchor="w",
        )
        self._stats_label = ctk.CTkLabel(
            self._filter_bar, text="", text_color=COLORS["muted"], font=font(12),
            width=1, anchor="w", justify="left",
        )
        bind_wraplength(self._filter_bar, self._stats_label, padding=24, min_width=100)

        options = self._options_row = ctk.CTkFrame(self, fg_color="transparent")
        options.pack(fill="x", padx=14)
        self._compact_export_checkbox = ctk.CTkCheckBox(
            options,
            text="精简导出",
            variable=self._compact_export_var,
            command=self._update_option_note,
            text_color=COLORS["text"],
            font=font(12),
            checkbox_width=18,
            checkbox_height=18,
        )
        self._compact_export_checkbox.pack(side="left", padx=(0, 12))
        self._extend_codex_checkbox = ctk.CTkCheckBox(
            options, text="补齐已有 Codex 对话", variable=self._extend_codex_var,
            command=self._update_option_note,
            text_color=COLORS["text"], font=font(12), checkbox_width=18, checkbox_height=18,
        )
        self._extend_codex_checkbox.pack(side="left")
        self._option_note = ctk.CTkLabel(
            self, text="", text_color=COLORS["warning"], font=font(12), anchor="w", justify="left",
        )
        self._option_note.pack(fill="x", padx=14, pady=(2, 8))
        bind_wraplength(self, self._option_note, padding=42, min_width=210, max_width=1000)
        self._update_option_note()

        self._cards_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._cards_frame.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        ctk.CTkLabel(
            self._cards_frame,
            text="会话列表稍后读取...",
            text_color=COLORS["muted"],
            font=font(13),
        ).pack(fill="x", pady=(22, 6))

        self.bind("<Configure>", self._schedule_responsive_layout, add="+")
        self._schedule_responsive_layout(delay_ms=0)
        self._schedule_initial_refresh()

    def _update_option_note(self):
        notes = ["子任务随主对话迁移，副本需单独勾选。迁移包可能含敏感信息，请妥善保管。"]
        if self.__dict__.get("_provider_filter") in session_clients.LOCAL:
            notes = ["仅通过本机迁移包传输。会话可能含敏感信息，请妥善保管。"]
        if self._compact_export_var.get():
            notes.append("仅 Claude / Codex 省略单段超过 256 KB 的工具输出和 Claude 辅助文件，续聊时可能缺少上下文。")
        if self._extend_codex_var.get():
            notes.append("补齐前请停止在目标端续聊。只追加历史一致的消息，同时检查本机主对话的历史索引。")
        self._option_note.configure(text="\n".join(notes))

    def _logical_layout_width(self) -> int:
        width = self.winfo_width()
        try:
            scaling = float(self._get_widget_scaling())
        except (AttributeError, TypeError, ValueError):
            scaling = 1.0
        self._last_layout_width = (width, scaling)
        if scaling > 0:
            width = round(width / scaling)
        return max(1, width)

    def _schedule_responsive_layout(self, _event=None, delay_ms: int = 20) -> None:
        if getattr(self, "_destroyed", False) or self._responsive_layout_after_id is not None:
            return
        # Moving the canvas also sends Configure events. Only width or DPI
        # changes can affect the header; explicit tool changes bypass this guard.
        if _event is not None and self._last_layout_width == (_event.width, self._get_widget_scaling()):
            return

        def apply_layout():
            self._responsive_layout_after_id = None
            if not getattr(self, "_destroyed", False):
                self._apply_responsive_layout()

        try:
            if delay_ms <= 0:
                self._responsive_layout_after_id = self.after_idle(apply_layout)
            else:
                self._responsive_layout_after_id = self.after(delay_ms, apply_layout)
        except Exception:
            self._responsive_layout_after_id = None

    def _cancel_responsive_layout(self) -> None:
        after_id = getattr(self, "_responsive_layout_after_id", None)
        self._responsive_layout_after_id = None
        if after_id is None:
            return
        try:
            self.after_cancel(after_id)
        except Exception:
            pass

    def _apply_responsive_layout(self) -> None:
        width = self._logical_layout_width()
        mode, action_columns = _session_migration_layout(width)
        filter_columns = 1 if width < 520 else 2
        separate = self._provider_filter in session_clients.LOCAL
        state = (mode, action_columns, filter_columns, separate)
        if state == self._responsive_layout_state:
            return
        self._responsive_layout_state = state

        for column in range(6):
            self._header.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
            self._header_actions.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
            self._filter_bar.grid_columnconfigure(column, weight=0, minsize=0, uniform="")

        if mode == "wide":
            self._header.grid_columnconfigure(0, weight=1)
            self._title_area.grid(row=0, column=0, sticky="ew")
            self._header_actions.grid(row=0, column=1, sticky="e", padx=(12, 0))
        else:
            self._header.grid_columnconfigure(0, weight=1)
            self._title_area.grid(row=0, column=0, sticky="ew")
            self._header_actions.grid(row=1, column=0, sticky="ew", pady=(10, 0))

        for column in range(action_columns):
            self._header_actions.grid_columnconfigure(column, weight=1, uniform="session-actions")
        for index, button in enumerate(self._header_action_buttons):
            button.grid(
                row=index // action_columns,
                column=index % action_columns,
                columnspan=2 if index == 2 and action_columns == 2 else 1,
                sticky="ew",
                padx=(0 if index % action_columns == 0 else 6, 0),
                pady=(0 if index < action_columns else 6, 0),
            )

        if mode == "wide":
            filter_columns = 4
        for column in range(filter_columns):
            self._filter_bar.grid_columnconfigure(column, weight=1, uniform="session-filters")

        self._codex_auxiliary_checkbox.grid_remove()
        self._client_mode.grid_remove()
        items = [*self._filter_groups, self._client_mode if separate else self._codex_auxiliary_checkbox]
        for index, widget in enumerate(items):
            widget.grid(
                row=index // filter_columns,
                column=index % filter_columns,
                columnspan=1,
                sticky="ew",
                padx=(12 if index % filter_columns == 0 else 8, 12 if index % filter_columns == filter_columns - 1 else 0),
                pady=(9 if index < filter_columns else 0, 7),
            )
        search_row = (len(items) + filter_columns - 1) // filter_columns
        self._search_row.grid(row=search_row, column=0, columnspan=filter_columns, sticky="ew", padx=12, pady=(0, 7))
        self._selection_actions.grid(row=search_row + 1, column=0, columnspan=filter_columns, sticky="ew",
                                     padx=12, pady=(0, 7))
        columns = 2 if filter_columns == 1 else 4
        for col in range(4):
            self._selection_actions.grid_columnconfigure(col, weight=int(col < columns),
                                                         uniform="selection" if col < columns else "")
        for index, button in enumerate((self._select_visible_button, self._clear_selection_button,
                                        self._export_button, self._transfer_button)):
            button.grid(row=index // columns, column=index % columns, sticky="ew",
                        padx=(6 if index % columns else 0, 0), pady=(5 if index >= columns else 0, 0))
        self._stats_label.grid(
            row=search_row + 2,
            column=0,
            columnspan=filter_columns,
            sticky="ew",
            padx=12,
            pady=(0, 9),
        )

    def _schedule_initial_refresh(self):
        if self._initial_refresh_after_id or getattr(self, "_destroyed", False):
            return

        def run():
            self._initial_refresh_after_id = None
            self.refresh()

        try:
            self._initial_refresh_after_id = self.after(self.INITIAL_REFRESH_DELAY_MS, run)
        except Exception:
            self._initial_refresh_after_id = None
            self.refresh()

    def refresh(self):
        if getattr(self, "_destroyed", False):
            return
        # A manual or post-import refresh supersedes any delayed refresh.
        self._cancel_initial_refresh()
        if getattr(self, "_session_operation_in_progress", False):
            self._refresh_after_operation = True
            return
        if not is_active_tab(self):
            self._deferred_refresh_pending = True
            return
        # A source/type change clears the model immediately. Replace the
        # previous scope's cards even if the user has just scrolled them.
        if getattr(self, "_records", None) and recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_RENDER_MS):
            self._deferred_refresh_pending = True
            self._schedule_initial_refresh()
            return
        self._deferred_refresh_pending = False
        if not self._cards_frame:
            return
        if getattr(self, "_refresh_in_progress", False):
            self._refresh_requested = True
            return
        self._refresh_in_progress = True
        self._sync_selection_actions()
        self._refresh_requested = False
        try:
            self._cancel_inactive_clear()
            self._refresh_location_options()
            self._visible_limit = self.MAX_VISIBLE_RECORDS
            self._refresh_generation += 1
            generation = self._refresh_generation
            self._cancel_record_render()
            self._cancel_deferred_render()
            self._deferred_render_pending = False
            provider_filter = self._provider_filter
            scan_options = {"include_codex_auxiliary": True} if self._show_codex_auxiliary() else {}
            source_ssh_name = self._current_source_ssh_name()
            if not source_ssh_name and self.__dict__.get("_client_homes"):
                scan_options["client_homes"] = {
                    key: self._client_homes.get(key) or session_clients.home(key) for key in session_clients.LOCAL
                }
            source_label = self._endpoint_label(source_ssh_name)
            self._park_record_cards()

            if self._stats_label:
                self._stats_label.configure(text=f"正在读取{source_label}会话...")
            ctk.CTkLabel(
                self._cards_frame,
                text=f"正在读取{source_label}会话...",
                text_color=COLORS["muted"],
                font=font(13),
            ).pack(fill="x", pady=(22, 6))
        except Exception:
            self._refresh_in_progress = False
            self._refresh_requested = False
            raise

        def worker():
            try:
                records = session_migration.list_sessions(provider_filter, ssh_name=source_ssh_name, **scan_options)
                payload = {
                    "records": records,
                    "index": _SessionIndex(_selectable_records(records)),
                    "error": None,
                }
            except Exception as exc:
                payload = {"records": [], "error": str(exc)}

            def finish():
                self._finish_refresh(generation, payload)

            if not self._run_on_ui_thread(finish):
                self._refresh_in_progress = False
                self._refresh_requested = False

        try:
            threading.Thread(target=worker, name="session-migration-refresh", daemon=True).start()
        except Exception as exc:
            self._refresh_in_progress = False
            self._refresh_requested = False
            self._show_refresh_start_error(str(exc))

    def _finish_refresh(self, generation: int, payload: dict) -> None:
        """Apply one scan result, or replay the latest request after a busy scan."""

        if getattr(self, "_destroyed", False):
            self._refresh_in_progress = False
            self._refresh_requested = False
            return
        if generation != self._refresh_generation:
            return
        self._refresh_in_progress = False
        refresh_requested = bool(getattr(self, "_refresh_requested", False))
        self._refresh_requested = False
        if refresh_requested:
            self.refresh()
            return
        try:
            if not self.winfo_exists():
                return
            if payload["error"]:
                show_toast(self.winfo_toplevel(), f"读取会话失败: {payload['error']}", is_error=True)
            unavailable = getattr(payload["records"], "unavailable", ())
            if unavailable:
                show_toast(self.winfo_toplevel(), "部分工具未能读取，请单独检查 " + "、".join(unavailable),
                           severity="warning")
            self._index = payload.get("index") or _SessionIndex(_selectable_records(payload["records"]))
            self._records = self._index.records
            self._search_keys = None
            # A refresh may have grouped a former orphan under its newly
            # discovered parent. Drop stale checks even when painting is deferred.
            self._selected_keys.intersection_update(self._index.keys)
            self._render_records()
        except Exception:
            logger.exception("Failed to finish session migration refresh")

    def _show_refresh_start_error(self, message: str) -> None:
        """Replace the loading placeholder when no refresh worker can start."""

        self._records = []
        self._index = None
        self._search_keys = None
        self._selected_keys.clear()
        self._sync_selection_actions()
        self._park_record_cards()
        if self._stats_label:
            self._stats_label.configure(text="会话读取任务启动失败")
        EmptyState(
            self._cards_frame,
            "会话读取任务启动失败",
            str(message or "无法创建后台任务"),
            "重试",
            self.refresh,
        ).pack(fill="x", pady=(12, 4))
        show_toast(
            self.winfo_toplevel(),
            f"无法启动会话读取任务: {message}",
            is_error=True,
        )

    def _cancel_search(self):
        timer = getattr(self, "_search_after_id", None)
        if timer is not None:
            with suppress(TclError):
                self.after_cancel(timer)
            self._search_after_id = None

    def _schedule_search(self, _event=None):
        self._cancel_search()
        self._search_after_id = self.after(140, self._apply_search)

    def _apply_search(self, *, force=False):
        self._cancel_search()
        # A click can precede KeyRelease or an IME edit can arrive without
        # a timer. Read the actual text before selecting or confirming.
        entry = getattr(self, "_search_entry", None)
        if entry is None:
            return
        terms = tuple(entry.get().casefold().replace("\\", "/").split())
        if not force and terms == self._search_terms:
            return
        self._search_terms = terms
        self._search_keys = None
        self._visible_limit = self.MAX_VISIBLE_RECORDS
        # The worker will render the latest query when its result arrives.
        if not self._refresh_in_progress and (self._records or self._review_selection):
            self._render_records()

    def _reset_search(self):
        self._search_entry.delete(0, "end")
        self._apply_search()

    def _toggle_review(self):
        self._cancel_search()
        self._review_selection = not self._review_selection
        self._review_button.configure(text="返回列表" if self._review_selection else "查看已选")
        if self._review_selection:
            self._before_review = self._search_entry.get()
            self._search_entry.delete(0, "end")
        else:
            self._search_entry.delete(0, "end")
            if self._before_review:
                self._search_entry.insert(0, self._before_review)
        self._apply_search(force=True)

    def _record_index(self):
        index = self.__dict__.get("_index")
        if index is None or index.records is not self._records:
            index = self._index = _SessionIndex(self._records)
        return index

    def _query_keys(self):
        # Records are immutable within one scan. Reuse the same match set for
        # painting, bulk selection, the counter and the final confirmation.
        if not getattr(self, "_search_terms", ()):
            return None
        if self._search_keys is None:
            self._search_keys = self._record_index().matches(self._search_terms)
        return self._search_keys

    def _matching_records(self):
        keys = self._query_keys()
        if getattr(self, "_review_selection", False):
            keys = self._selected_keys if keys is None else keys & self._selected_keys
        return self._records if keys is None else [record for record in self._records if record.key in keys]

    def _hidden_selection_count(self, keys):
        matches = self._query_keys()
        return 0 if matches is None else len(keys - matches)

    def _park_record_cards(self):
        """Hide stale rows now, recycle unchanged cards, retire excess widgets gradually."""
        self._record_checks = {}
        frame = self._cards_frame
        # Refresh and search start at the top. Keep those rows most recent.
        for widget in reversed(getattr(frame, "pack_slaves", frame.winfo_children)()):
            row = getattr(widget, "_session_row", None)
            if row is None:  # Loading, footer or empty state
                widget.destroy()
                continue
            widget.pack_forget()
            self._parked_cards[row[0]] = widget
        self._schedule_trim()

    def _schedule_trim(self):
        parked = self.__dict__.get("_parked_cards")
        if not parked or len(parked) <= self.RETAINED_CARDS or self._trim_after_id is not None or self._destroyed:
            return

        def trim():
            self._trim_after_id = None
            if self._destroyed or len(parked) <= self.RETAINED_CARDS:
                return
            if not self._record_render_after_id and not recent_user_scroll(self):
                _, card = parked.popitem(last=False)
                with suppress(TclError):
                    card.destroy()
            self._schedule_trim()

        busy = self._record_render_after_id or recent_user_scroll(self)
        with suppress(TclError):
            self._trim_after_id = self.after(120 if busy else 16, trim)

    def _render_records(self):
        if not self._cards_frame:
            return
        if not is_active_tab(self):
            self._deferred_render_pending = True
            return
        self._cancel_record_render()
        self._record_render_generation += 1
        generation = self._record_render_generation
        self._park_record_cards()
        records = self._matching_records()
        self._update_stats_label(matched=len(records))

        if not records and self._records:
            if self._search_terms:
                EmptyState(
                    self._cards_frame, "没有匹配的会话", "可按标题、项目路径或会话 ID 搜索。",
                    "清除搜索", self._reset_search,
                ).pack(fill="x", pady=(12, 4))
            else:
                EmptyState(
                    self._cards_frame, "尚未选择会话", "返回列表勾选要导出或迁移的会话。",
                    "返回列表", self._toggle_review,
                ).pack(fill="x", pady=(12, 4))
            return
        if not records:
            ssh_name = self._current_source_ssh_name()
            source_label = self._endpoint_label(ssh_name).strip()
            provider = getattr(self, "_provider_filter", "all")
            hints = []
            if provider in {"codex", "all"}:
                hints.append("Codex 默认在 ~/.codex/sessions，自定义目录请检查 CODEX_HOME。")
            if provider in {"claude", "all"}:
                hints.append("Claude 默认在 ~/.claude/projects，自定义目录请检查 CLAUDE_CONFIG_DIR。")
            if provider in session_clients.LOCAL or (provider == "all" and not ssh_name):
                hints.append("在「工具与目录」中确认本机数据位置，也可以手动指定读取目录。")
            if ssh_name:
                hints.append("SSH 配置中手动指定的客户端目录优先。")
            EmptyState(
                self._cards_frame,
                f"没有找到{source_label}会话",
                "\n".join(hints),
                "刷新",
                self.refresh,
            ).pack(fill="x", pady=(12, 4))
            return

        visible_limit = max(self.MAX_VISIBLE_RECORDS, int(self._visible_limit or self.MAX_VISIBLE_RECORDS))
        visible_records = records[:visible_limit]
        self._schedule_record_batch(visible_records, generation, 0, total_count=len(records), delay_ms=8)

    def _schedule_record_batch(
        self,
        records: list[session_migration.SessionRecord],
        generation: int,
        start: int,
        total_count: int | None = None,
        delay_ms: int | None = None,
    ):
        if self._record_render_after_id:
            return

        def after_layout():
            self._record_render_after_id = None
            if generation == self._record_render_generation and not self._destroyed:
                # Repacking an existing row needs far less paint time than
                # creating native windows for the next page.
                reused = records[start].key in self._parked_cards
                delay = self.REUSE_BATCH_DELAY_MS if reused else self.RENDER_BATCH_DELAY_MS
                self._schedule_record_batch(records, generation, start, total_count, delay)

        def run():
            self._record_render_after_id = None
            self._render_record_batch(records, generation, start, total_count=total_count)

        try:
            # Let Tk finish the previous row's geometry before scheduling the next.
            if delay_ms is None:
                self._record_render_after_id = self.after_idle(after_layout)
            else:
                self._record_render_after_id = self.after(max(1, int(delay_ms)), run)
        except Exception:
            self._record_render_after_id = None
            # A failed timer cannot defer the very same row again.
            self._render_record_batch(records, generation, start, total_count=total_count, defer_scroll=False)

    def _update_stats_label(self, records=None, *, matched=None):
        if not self._stats_label or getattr(self, "_session_operation_in_progress", False):
            return
        self._sync_selection_actions()
        summary = (self._record_index().summary(self._selected_keys) if records is None
                   else _session_record_summary(records, self._selected_keys))
        children = summary["child_count"]
        copies = summary["copy_count"]
        copy_state = "另列" if self._show_codex_auxiliary() else "已隐藏"
        over_limit = summary["selected_size"] > session_migration.MAX_PACKAGE_TOTAL_BYTES
        prefix = "仅看已选  |  " if getattr(self, "_review_selection", False) else ""
        hidden = 0
        if getattr(self, "_search_terms", ()):
            if matched is None:
                matches = self._query_keys()
                matched = len(matches & self._selected_keys) if self._review_selection else len(matches)
            prefix += f"匹配 {matched} 条  |  "
            hidden = self._hidden_selection_count(self._selected_keys)
            if hidden:
                prefix += f"搜索外另有 {hidden} 条已选，将一起导出或迁移  |  "
        self._stats_label.configure(
            text_color=COLORS["warning"] if hidden or over_limit else COLORS["muted"],
            text=(
                f"{prefix}会话 {summary['session_count']}  |  已选 {summary['selected_count']}  |  "
                f"已选大小 {session_migration.format_size(summary['selected_size'])}  |  "
                f"全部 {session_migration.format_size(summary['total_size'])}"
                + (f"  |  含 {children} 个子任务" if children else "")
                + (f"  |  {copy_state} {copies} 个副本" if copies else "")
                + ("  |  已超过完整包 2 GB 上限，请分批导出" if over_limit else "")
            )
        )

    def _cancel_record_render(self):
        if not self._record_render_after_id:
            return
        try:
            self.after_cancel(self._record_render_after_id)
        except Exception:
            pass
        self._record_render_after_id = None

    def _cancel_deferred_render(self):
        if not self._deferred_render_after_id:
            return
        try:
            self.after_cancel(self._deferred_render_after_id)
        except Exception:
            pass
        self._deferred_render_after_id = None

    def _cancel_initial_refresh(self):
        if not getattr(self, "_initial_refresh_after_id", None):
            return
        try:
            self.after_cancel(self._initial_refresh_after_id)
        except Exception:
            pass
        self._initial_refresh_after_id = None

    def _cancel_inactive_clear(self):
        if not self._inactive_clear_after_id:
            return
        try:
            self.after_cancel(self._inactive_clear_after_id)
        except Exception:
            pass
        self._inactive_clear_after_id = None

    def _schedule_inactive_clear(self, delay_ms: int = 800):
        if self._inactive_clear_after_id or getattr(self, "_destroyed", False):
            return

        def run():
            self._inactive_clear_after_id = None
            if getattr(self, "_destroyed", False) or is_active_tab(self):
                return
            frame = self._cards_frame
            # Keep loading and retry placeholders. Repainting the previous
            # scan while a new one runs would expose stale rows on resume.
            if frame is None or self._refresh_in_progress or not self._records:
                return
            # Preserve a small finished page and its scroll position on tab switches.
            if len(self._record_checks) <= self.RETAINED_CARDS:
                return
            self._park_record_cards()
            self._deferred_render_pending = True

        try:
            self._inactive_clear_after_id = self.after(max(1, int(delay_ms)), run)
        except Exception:
            self._inactive_clear_after_id = None

    def _schedule_deferred_render(self, delay_ms: int = 1):
        if self._deferred_render_after_id or getattr(self, "_destroyed", False):
            return
        self._cancel_inactive_clear()

        def run():
            self._deferred_render_after_id = None
            if getattr(self, "_destroyed", False):
                return
            if not is_active_tab(self):
                self._deferred_render_pending = True
                return
            self._deferred_render_pending = False
            self._render_records()

        try:
            self._deferred_render_after_id = self.after(max(1, int(delay_ms)), run)
        except Exception:
            self._deferred_render_after_id = None
            if not getattr(self, "_destroyed", False):
                self._deferred_render_pending = False
                self._render_records()

    def _suspend_background_work(self):
        if self._initial_refresh_after_id:
            self._deferred_refresh_pending = True
            self._cancel_initial_refresh()
        if self._record_render_after_id:
            self._deferred_render_pending = True
            self._cancel_record_render()
        self._schedule_inactive_clear()

    def _resume_background_work(self):
        self._cancel_inactive_clear()
        if self._deferred_refresh_pending:
            self._deferred_refresh_pending = False
            self._schedule_initial_refresh()
        if not self._deferred_render_pending:
            return
        self._schedule_deferred_render()

    def _render_record_batch(
        self,
        records: list[session_migration.SessionRecord],
        generation: int,
        start: int,
        total_count: int | None = None,
        *,
        defer_scroll: bool = True,
    ):
        if generation != self._record_render_generation or not self._cards_frame:
            return
        if not is_active_tab(self):
            self._deferred_render_pending = True
            self._record_render_after_id = None
            return
        remaining_ms = scroll_idle_remaining_ms(self, idle_ms=self.SCROLL_IDLE_RENDER_MS) if defer_scroll else 0
        if remaining_ms:
            self._schedule_record_batch(records, generation, start, total_count=total_count, delay_ms=remaining_ms)
            return
        end = min(start + self.RENDER_BATCH_SIZE, len(records))
        for record in records[start:end]:
            self._add_record_card(record)
        if end >= len(records):
            self._record_render_after_id = None
            total = len(records) if total_count is None else int(total_count)
            remaining = max(0, total - len(records))
            if remaining:
                self._add_show_more_footer(remaining)
            return
        self._schedule_record_batch(records, generation, end, total_count=total_count)

    def _add_show_more_footer(self, remaining: int):
        footer = ctk.CTkFrame(self._cards_frame, **card_frame_kwargs())
        footer.pack(fill="x", pady=(4, 10))
        generation = self._record_render_generation
        ctk.CTkLabel(
            footer,
            text=f"还有 {remaining} 条记录未显示",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
        ).pack(side="left", padx=14, pady=12)
        ctk.CTkButton(
            footer,
            text="显示更多",
            width=92,
            command=lambda: self._show_more_records(footer, generation),
            **button_style("secondary", compact=True),
        ).pack(side="right", padx=14, pady=10)

    def _show_more_records(self, footer, generation):
        if self._refresh_in_progress or generation != self._record_render_generation:
            return
        self._apply_search()
        if generation != self._record_render_generation or self._record_render_after_id or not footer.winfo_exists():
            return
        # Keep the existing rows (and their scroll position) while appending
        # the next page. Rebuilding every preceding page was quadratic.
        records = self._matching_records()
        start = self._visible_limit
        self._visible_limit += self.VISIBLE_RECORDS_STEP
        footer.destroy()
        self._schedule_record_batch(
            records[:self._visible_limit], generation, start, total_count=len(records), delay_ms=1,
        )

    def _add_record_card(self, record: session_migration.SessionRecord):
        selected = record.key in self._selected_keys
        state = "disabled" if self._session_operation_in_progress else "normal"
        info = self._record_card_info(record)
        badge = _session_badge(record)
        badge_color = COLORS["primary"] if record.provider == "claude" else COLORS["accent"]
        cached = self._parked_cards.pop(record.key, None)
        if cached is not None:
            # A hidden row may have lost a child window. Only publish its
            # callback after the entire row has been updated and remapped.
            with suppress(TclError):
                if all(widget.winfo_exists() for widget in cached._session_row[1:]):
                    _, check, title_label, badge_label, info_label = cached._session_row
                    configure_if_changed(title_label, text=record.title)
                    configure_if_changed(badge_label, text=badge, fg_color=badge_color)
                    configure_if_changed(info_label, text=info)
                    configure_if_changed(check, state=state)
                    if bool(check.get()) != selected:
                        if selected:
                            check.select()
                        else:
                            check.deselect()
                    cached.pack(fill="x", pady=5)
                    self._record_checks[record.key] = check
                    return
            with suppress(TclError):
                cached.destroy()
            if self._destroyed:
                return
        card = ctk.CTkFrame(self._cards_frame, **card_frame_kwargs())
        card.pack(fill="x", pady=5)
        card.grid_columnconfigure(1, weight=1)
        key = record.key

        def toggle():
            if self._record_checks.get(key) is check:
                self._toggle_selected(key, bool(check.get()))

        check = ctk.CTkCheckBox(
            card,
            text="",
            width=20,
            checkbox_width=18,
            checkbox_height=18,
            state=state,
            command=toggle,
        )
        if selected:
            check.select()
        check.grid(row=0, column=0, padx=(14, 6), pady=(12, 4))
        self._record_checks[record.key] = check
        badge_label = ctk.CTkLabel(
            card,
            text=badge,
            fg_color=badge_color,
            corner_radius=4,
            text_color=COLORS["text"],
            font=font(11, "bold"),
            padx=7,
            pady=1,
        )
        badge_label.grid(row=0, column=2, padx=(8, 14), pady=(12, 4))
        title_label = ctk.CTkLabel(
            card,
            text=record.title,
            text_color=COLORS["text"],
            font=font(15, "bold"),
            anchor="w",
            justify="left",
            wraplength=780,
        )
        title_label.grid(row=0, column=1, sticky="ew", pady=(12, 4))
        info_label = ctk.CTkLabel(
            card, text=info, text_color=COLORS["muted"], font=font(12),
            anchor="w", justify="left", wraplength=900,
        )
        info_label.grid(row=1, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 10))
        # Grid stretches both columns to the available space. Measure the
        # title itself, as the provider badge varies in width.
        bind_wraplength(title_label, title_label, padding=4, min_width=120, max_width=1040)
        bind_wraplength(card, info_label, padding=32, max_width=1100)
        # Keep only presentation widgets, never a previous scan's raw Codex previews.
        card._session_row = (key, check, title_label, badge_label, info_label)

    def _record_card_info(self, record):
        # Worker previews read only their header. Even for a main thread the
        # scanner samples the beginning, so a count here is never a total.
        preview = f"  |  预览消息 {record.message_count} 条" if record.message_count else ""
        info_lines = [
            f"位置: {'SSH ' + record.ssh_name if record.origin == 'ssh' else '本机'}",
            f"更新时间: {self._display_time(record.updated_at)}{preview}  |  大小: {session_migration.format_size(_session_size(record))}",
            f"会话 ID: {record.session_id}",
            f"项目: {record.project_path or record.project_key or '(未知)'}",
            f"文件: {record.relative_path}",
        ]
        if record.model:
            info_lines.insert(1, f"模型/来源: {record.model}")
        if record.provider in session_clients.LOCAL:
            info_lines[0] = "本机  ·  " + session_clients.CLIENTS[record.provider].mode
        if record.codex_copy_count:
            info_lines.insert(0, f"另有 {record.codex_copy_count} 个副本，可单独勾选")
        if record.codex_child_count:
            info_lines.insert(0, f"含 {record.codex_child_count} 个子任务，随主对话一起迁移")
        if record.codex_is_child and record.codex_main_id:
            info_lines.insert(0, f"所属主对话 ID: {record.codex_main_id}")
        if record.summary and record.summary != record.title:
            info_lines.append(f"摘要: {record.summary}")

        return "\n".join(info_lines)

    def _show_codex_auxiliary(self) -> bool:
        option = getattr(self, "_codex_auxiliary_var", None)
        return bool(option is not None and self._provider_filter in {"codex", "all"} and option.get())

    def _show_archives(self):
        from ui.dialogs.session_archives_dialog import SessionArchivesDialog
        SessionArchivesDialog(self.winfo_toplevel())

    def _show_tools(self):
        from ui.dialogs.session_clients_dialog import SessionClientsDialog

        def select(key, homes):
            self._source_location_combo.set("本机")
            self._client_homes = homes
            label = session_clients.CLIENTS[key].name
            self._filter_combo.set(label)
            self._reset_search()
            self._on_filter_change(label)

        SessionClientsDialog(self.winfo_toplevel(), self._client_homes, select, self._provider_filter)

    def _sync_tools(self):
        if not self.__dict__.get("_subtitle"):
            return
        remote = bool(self._current_source_ssh_name())
        labels = [label for label, key in self.FILTER_OPTIONS.items() if not remote or key not in session_clients.LOCAL]
        self._filter_combo.configure(values=labels)
        if remote and self._provider_filter in session_clients.LOCAL:
            self._provider_filter = "all"
            self._filter_combo.set("全部")
        key = self._provider_filter
        spec = session_clients.CLIENTS.get(key)
        if spec:
            hint = spec.hint
        elif remote:
            hint = "SSH 可迁移 Claude Code 和 Codex CLI 会话。其他工具请在本机导出迁移包。"
        else:
            hint = f"本机支持 {len(session_clients.CLIENTS)} 款工具。勾选会话后导出，已有迁移包可直接导入。"
        self._subtitle.configure(text=hint)
        self._codex_auxiliary_checkbox.configure(state="normal" if key in {"codex", "all"} else "disabled")
        if key in session_clients.LOCAL:
            self._client_mode.configure(text=spec.mode + (" · 指定目录" if key in self._client_homes else ""))
            self._options_row.pack_forget()
            self._compact_export_var.set(False)
            self._extend_codex_var.set(False)
        else:
            if not self._options_row.winfo_manager():
                self._options_row.pack(fill="x", padx=14, before=self._option_note)
        self._update_option_note()
        self._schedule_responsive_layout(delay_ms=0)

    def _on_filter_change(self, label: str):
        if getattr(self, "_session_operation_in_progress", False):
            return
        self._provider_filter = self.FILTER_OPTIONS.get(label, "all")
        checkbox = getattr(self, "_codex_auxiliary_checkbox", None)
        if checkbox is not None:
            checkbox.configure(state="normal" if self._provider_filter in {"codex", "all"} else "disabled")
        self._sync_tools()
        self._refresh_scope(clear_selection=True)

    def _on_source_location_change(self, _label: str):
        self._sync_tools()
        self._refresh_scope(clear_selection=True)

    def _on_codex_auxiliary_change(self):
        self._refresh_scope(clear_selection=False)

    def _refresh_scope(self, *, clear_selection: bool):
        if getattr(self, "_session_operation_in_progress", False):
            return
        # Prevent a queued scan or a deferred refresh from re-exposing hidden
        # rows to "select all". Keep checks only if the next scan still shows them.
        if clear_selection:
            self._selected_keys.clear()
        self._records = []
        self._index = None
        self._search_keys = None
        if clear_selection and getattr(self, "_review_selection", False):
            self._toggle_review()
        self._record_render_generation = getattr(self, "_record_render_generation", 0) + 1
        if getattr(self, "_refresh_in_progress", False):
            self._refresh_requested = True
        self._visible_limit = self.MAX_VISIBLE_RECORDS
        self.refresh()

    def _selection_snapshot(self) -> set[str]:
        if getattr(self, "_refresh_in_progress", False):
            return set()
        keys = set(self._selected_keys)
        records = getattr(self, "_records", None)
        if records is not None:
            keys.intersection_update(self._record_index().keys)
        return keys

    def _selected_session_count(self, keys: set[str]) -> int:
        records = getattr(self, "_records", None)
        return self._record_index().summary(keys)["selected_count"] if records is not None else len(keys)

    def _codex_groups_snapshot(self, keys: set[str]) -> dict[str, tuple[str, ...]]:
        records = getattr(self, "_records", ())
        return session_migration.codex_export_groups(records, keys) if records else {}

    def _can_edit_selection(self) -> bool:
        return (
            not getattr(self, "_session_operation_in_progress", False)
            and not getattr(self, "_refresh_in_progress", False)
            and bool(self._records)
        )

    def _toggle_selected(self, key: str, selected: bool):
        if not self._can_edit_selection():
            return
        if selected:
            self._selected_keys.add(key)
        else:
            self._selected_keys.discard(key)
        self._update_stats_label()
        if getattr(self, "_review_selection", False):
            self._schedule_deferred_render()

    def _select_visible(self):
        if not self._can_edit_selection():
            return
        self._apply_search()
        self._selected_keys.update(record.key for record in self._matching_records())
        # Cards are rendered in batches. Keep the scroll position and let
        # newly rendered checkboxes pick up their state from _selected_keys.
        for check in getattr(self, "_record_checks", {}).values():
            check.select()
        self._update_stats_label()

    def _clear_selection(self):
        if not self._can_edit_selection():
            return
        self._selected_keys.clear()
        for check in getattr(self, "_record_checks", {}).values():
            check.deselect()
        self._update_stats_label()
        if getattr(self, "_review_selection", False):
            self._toggle_review()

    def _export_selected(self):
        selected_keys = self._selection_snapshot()
        if not selected_keys:
            show_toast(self.winfo_toplevel(), "请先选择要导出的会话", is_error=True)
            return
        source_ssh_name = self._current_source_ssh_name()
        provider_filter = self._provider_filter
        generation = getattr(self, "_refresh_generation", 0)
        self._apply_search()
        hidden = self._hidden_selection_count(selected_keys)
        output_path = filedialog.asksaveasfilename(
            parent=self.winfo_toplevel(),
            title="导出会话迁移包" + (f"（含搜索外 {hidden} 条已选记录）" if hidden else ""),
            defaultextension=session_migration.PACKAGE_EXTENSION,
            filetypes=[
                ("API切换器会话迁移包", f"*{session_migration.PACKAGE_EXTENSION}"),
                ("所有文件", "*.*"),
            ],
        )
        if not output_path:
            return
        if (
            selected_keys != self._selection_snapshot()
            or source_ssh_name != self._current_source_ssh_name()
            or generation != getattr(self, "_refresh_generation", 0)
        ):
            show_toast(self.winfo_toplevel(), "会话列表已变化，请重新确认选择后导出", is_error=True)
            return
        content_mode = (
            session_migration.CONTENT_MODE_COMPACT
            if self._compact_export_var.get()
            else session_migration.CONTENT_MODE_FULL
        )
        codex_groups = self._codex_groups_snapshot(selected_keys)
        count = self._selected_session_count(selected_keys)
        if not self._begin_session_operation():
            return
        if self._stats_label:
            self._stats_label.configure(text=f"正在从{self._endpoint_label(source_ssh_name)}导出 {count} 个会话...")

        def worker():
            try:
                result = self._export_current_selection_to_package(
                    output_path,
                    source_ssh_name,
                    selected_keys=selected_keys,
                    provider_filter=provider_filter,
                    content_mode=content_mode,
                    codex_groups=codex_groups,
                )
                # The destination may be on a network share. Keep filesystem
                # access off the Tk thread, including the final size lookup.
                package_size = None
                if result.session_count and result.file_count:
                    try:
                        package_size = result.path.stat().st_size
                    except OSError:
                        package_size = result.total_bytes
                payload = {"result": result, "package_size": package_size, "error": None}
            except Exception as exc:
                payload = {"result": None, "error": str(exc)}

            def finish():
                self._end_session_operation()
                if not self.winfo_exists():
                    return
                if payload["error"]:
                    show_toast(self.winfo_toplevel(), f"导出失败: {payload['error']}", is_error=True)
                    self._update_stats_label()
                    return
                result = payload["result"]
                skipped = _export_skipped_hint(result)
                if not result.session_count or not result.file_count:
                    show_toast(
                        self.winfo_toplevel(),
                        "未导出任何会话，请刷新列表后重试" + skipped,
                        severity="warning",
                    )
                    self._update_stats_label()
                    return
                mode_label = "精简" if result.content_mode == session_migration.CONTENT_MODE_COMPACT else "完整"
                message = (
                    f"{mode_label}会话迁移包已导出: {result.session_count} 个会话, "
                    f"{result.file_count} 个文件, 包大小 {session_migration.format_size(payload['package_size'])}"
                )
                if stamp := getattr(result, "last_event_at", ""):
                    message += f"。主对话末条记录 {self._display_time(stamp)}"
                if result.omitted_output_count:
                    message += (
                        f"，省略 {result.omitted_output_count} 段超大工具输出"
                        f"（约 {session_migration.format_size(result.omitted_bytes)}）"
                    )
                show_toast(self.winfo_toplevel(), message + skipped, severity="warning" if skipped else None)
                self._update_stats_label()

            if not self._run_on_ui_thread(finish):
                self._abandon_session_operation()

        try:
            threading.Thread(target=worker, name="session-package-export", daemon=True).start()
        except Exception as exc:
            self._end_session_operation()
            self._update_stats_label()
            show_toast(self.winfo_toplevel(), f"无法启动导出任务: {exc}", is_error=True)

    def _import_package(self):
        input_path = self._choose_package()
        if input_path:
            self._confirm_package_import(input_path, self._current_target_ssh_name())

    def _import_package_to_project(self):
        input_path = self._choose_package()
        if not input_path:
            return
        target_ssh_name = self._current_target_ssh_name()
        target_label = self._endpoint_label(target_ssh_name)
        if target_ssh_name:
            dialog = ctk.CTkInputDialog(
                title="输入远端项目目录",
                text=f"请输入 {target_label} 上的新项目目录，例如 /home/user/project",
            )
            target_project = (dialog.get_input() or "").strip()
        else:
            target_project = filedialog.askdirectory(
                parent=self.winfo_toplevel(),
                title="选择本机项目目录（多条 Codex 对话可选共同父目录，再逐条核对）",
                mustexist=True,
            )
        if target_project:
            self._confirm_package_import(input_path, target_ssh_name, target_project)

    def _confirm_package_import(self, input_path, target_ssh_name: str, target_project: str | None = None):
        if getattr(self, "_destroyed", False) or not self._begin_session_operation():
            return
        token = self._import_preview_token = object()
        if self._stats_label:
            self._stats_label.configure(text="正在校验迁移包、历史分页和目标端记录…")

        def worker():
            try:
                stamp = self._package_stamp(input_path)
                codex_rows = []
                preview, incomplete = self._package_preview(
                    input_path, target_ssh_name=target_ssh_name, target_project=target_project,
                    codex_rows=codex_rows,
                )
                if stamp != self._package_stamp(input_path):
                    raise ValueError("迁移包已变化，请重新选择")
                error = None
            except Exception as exc:
                error = str(exc) or "无法读取会话摘要"

            def finish():
                if self._import_preview_token is not token:
                    return
                self._end_session_operation()
                if getattr(self, "_destroyed", False) or not self.winfo_exists():
                    return
                self._update_stats_label()
                if error:
                    show_toast(self.winfo_toplevel(), f"未导入，导入前检查失败：{error}", is_error=True)
                    return
                if not is_active_tab(self) or target_ssh_name != self._current_target_ssh_name():
                    show_toast(self.winfo_toplevel(), "页面或导入目标已变化，请重新选择迁移包", severity="warning")
                    return
                paths = None
                if codex_rows:
                    from ui.dialogs.codex_project_paths_dialog import choose_codex_project_paths, project_row_label

                    paths = choose_codex_project_paths(self.winfo_toplevel(), tuple(codex_rows), target_project)
                    if getattr(self, "_destroyed", False) or self._import_preview_token is not token:
                        return
                    if not paths:
                        self._import_preview_token = None
                        return
                    if not is_active_tab(self) or self._current_target_ssh_name() != target_ssh_name:
                        self._import_preview_token = None
                        show_toast(self.winfo_toplevel(), "导入目标已变化，请重新选择迁移包", severity="warning")
                        return
                details = preview
                if paths:
                    pairs = [f"{project_row_label(number, sid, title)}　→　{paths[key]}"
                             for number, (key, sid, title, _) in enumerate(codex_rows[:5], 1)]
                    if len(codex_rows) > len(pairs):
                        pairs.append(f"另有 {len(codex_rows) - len(pairs)} 条，按已核对的目录导入。")
                    details += "\n\n本机目录\n" + "\n".join(pairs)
                self._show_import_confirmation(
                    input_path, target_ssh_name, None if paths else target_project, details, incomplete, stamp, token,
                    codex_project_paths=paths,
                )

            if not self._run_on_ui_thread(finish):
                self._abandon_session_operation()

        try:
            threading.Thread(target=worker, name="session-package-preview", daemon=True).start()
        except Exception as exc:
            self._end_session_operation()
            self._update_stats_label()
            show_toast(self.winfo_toplevel(), f"无法检查迁移包：{exc}", is_error=True)

    @staticmethod
    def _package_stamp(input_path):
        info = Path(input_path).stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _extend_requested(self) -> bool:
        var = getattr(self, "_extend_codex_var", None)
        return bool(var is not None and var.get())

    @staticmethod
    def _existing_files_hint(extend_codex: bool) -> str:
        if extend_codex:
            return "已启用补齐。只追加历史一致的 Codex 消息，保留目标端分支。"
        return "原生会话已有文件将跳过。归档内容有变化时另存为新版本。"

    def _show_import_confirmation(
        self, input_path, target_ssh_name, target_project, preview, incomplete, stamp, token,
        *, codex_project_paths=None,
    ):
        target_label = self._endpoint_label(target_ssh_name)
        extend_codex = self._extend_requested()
        title = "确认导入并更改项目路径" if target_project else "确认导入会话"
        destination = f"导入目标　{target_label.strip()}"
        if codex_project_paths:
            codex_project_paths = dict(codex_project_paths)
            title = "确认按对话导入 Codex 会话"
            destination += (f"\n{len(codex_project_paths)} 条主对话 → "
                            f"{len(set(codex_project_paths.values()))} 个项目目录，子代理跟随主对话")
        elif target_project:
            destination += f"\n新项目路径　{target_project}"

        def do_import():
            # A confirmation is single-use, even after an earlier worker has
            # finished or a different package has replaced the current preview.
            if getattr(self, "_destroyed", False) or self._import_preview_token is not token:
                return
            self._import_preview_token = None
            if target_ssh_name != self._current_target_ssh_name():
                show_toast(self.winfo_toplevel(), "导入目标已变化，请重新确认", is_error=True)
                return
            if extend_codex != self._extend_requested():
                show_toast(self.winfo_toplevel(), "补齐选项已变化，请重新确认", severity="warning")
                return
            self._start_import_task(
                input_path, target_ssh_name, target_project, expected_stamp=stamp, recover_incomplete=incomplete,
                **({"extend_codex": True} if extend_codex else {}),
                **({"codex_project_paths": codex_project_paths} if codex_project_paths else {}),
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="部分历史缺失，确认导入？" if incomplete else title,
            summary=f"{destination}\n{self._existing_files_hint(extend_codex)}",
            message=preview,
            confirm_text="仅导入可用历史" if incomplete else ("导入并补齐" if extend_codex else "导入会话"),
            confirm_style="warning" if incomplete else "primary",
            on_confirm=do_import,
        )

    def _start_import_task(
        self,
        input_path,
        target_ssh_name: str,
        target_project_path: str | None = None,
        *,
        expected_stamp=None,
        recover_incomplete: bool = False,
        extend_codex: bool = False,
        codex_project_paths: dict[str, str] | None = None,
    ) -> None:
        if not self._begin_session_operation(
            critical_key=SESSION_IMPORT_CRITICAL_KEY,
            critical_label="正在导入会话迁移包",
        ):
            return
        target_label = self._endpoint_label(target_ssh_name)
        if self._stats_label:
            hint = "" if target_ssh_name else "，大型 Codex 对话还需核对历史索引"
            self._stats_label.configure(text=f"正在导入会话到{target_label}{hint}…")

        def worker():
            try:
                if expected_stamp is not None and expected_stamp != self._package_stamp(input_path):
                    raise ValueError("迁移包已变化，请重新选择并确认")
                if codex_project_paths is not None:
                    from ui.dialogs.codex_project_paths_dialog import unavailable_project_paths

                    if unavailable_project_paths(codex_project_paths):
                        raise ValueError("项目目录已失效或变成链接，请重新选择并确认")
                result = self._import_package_to_endpoint(
                    input_path,
                    target_ssh_name,
                    target_project_path,
                    **({"recover_incomplete": True} if recover_incomplete else {}),
                    **({"extend_codex": True} if extend_codex else {}),
                    **({"codex_project_paths": codex_project_paths} if codex_project_paths is not None else {}),
                )
                payload = {"result": result, "error": None}
            except Exception as exc:
                payload = {"result": None, "error": str(exc)}

            def finish():
                self._end_session_operation()
                if not self.winfo_exists():
                    return
                if payload["error"]:
                    show_toast(self.winfo_toplevel(), f"导入失败: {payload['error']}", is_error=True)
                    self._update_stats_label()
                    return
                self._show_import_result(payload["result"])

            if not self._run_on_ui_thread(finish):
                self._abandon_session_operation()

        try:
            threading.Thread(target=worker, name="session-package-import", daemon=True).start()
        except Exception as exc:
            self._end_session_operation()
            self._update_stats_label()
            show_toast(self.winfo_toplevel(), f"无法启动导入任务: {exc}", is_error=True)

    def _choose_package(self):
        return filedialog.askopenfilename(
            parent=self.winfo_toplevel(),
            title="导入会话迁移包",
            filetypes=[
                ("API切换器会话迁移包", f"*{session_migration.PACKAGE_EXTENSION}"),
                ("所有文件", "*.*"),
            ],
        )

    def _package_preview(self, input_path: str, *, target_ssh_name=None, target_project=None,
                         codex_rows=None) -> tuple[str, bool]:
        summary = session_migration.inspect_package(
            input_path, target_ssh_name=target_ssh_name, target_project_path=target_project,
        )
        invalid = _nonnegative_int(getattr(summary, "invalid_group_count", 0))
        if not summary.session_count or not summary.file_count:
            if invalid:
                raise ValueError("所有会话均有文件缺失、路径无效或超出大小限制。请从原机重新导出。")
            raise ValueError("迁移包中没有可导入的会话")
        archived = _nonnegative_int(getattr(summary, "archived_codex_count", 0))
        existing = _nonnegative_int(getattr(summary, "existing_codex_count", 0))
        if archived == summary.session_count:
            raise ValueError("目标端已归档所有可导入的 Codex 对话或其子代理。请核对并取消归档，再勾选“补齐已有 Codex 对话”重试。")
        incomplete = _nonnegative_int(getattr(summary, "incomplete_codex_count", 0))
        names = {key: spec.name for key, spec in session_clients.CLIENTS.items()}
        names["codex"] = "Codex"
        provider_text = " · ".join(
            f"{names.get(name, name)} {count} 条" for name, count in sorted(summary.providers.items())
        )
        lines = [
            f"通过校验　{summary.session_count} 个会话 · {summary.file_count} 个文件 · {session_migration.format_size(summary.total_bytes)}",
        ]
        if existing:
            lines.append(f"目标端已有 {existing} 条 Codex 主对话。需要追加消息时，请勾选“补齐已有 Codex 对话”。")
        if archived:
            lines.append(f"目标端已归档 {archived} 组，整组跳过。如需更新，请先取消归档。")
        if invalid:
            lines.append(f"另有 {invalid} 组文件缺失、路径无效或超出大小限制，整组跳过。")
        if stamp := getattr(summary, "last_event_at", ""):
            lines.append(f"主对话末条记录 {self._display_time(stamp)}（本机时间）")
        if incomplete:
            lines.insert(0, (
                f"有 {incomplete} 条 Codex 会话缺少更早的分页。确认后仅恢复这些会话最近可用的连续历史，"
                "原迁移包保持不变。如需更早的记录，请从原机重新导出。\n"
            ))
        if provider_text:
            lines.append(f"来源　{provider_text}")
        revisions = _nonnegative_int(getattr(summary, "revision_count", 0))
        duplicates = _nonnegative_int(getattr(summary, "identical_archive_count", 0))
        existing_clients = _nonnegative_int(getattr(summary, "existing_client_count", 0))
        if revisions or duplicates:
            lines.append(f"归档比对　{revisions} 条将另存新版本，{duplicates} 条内容相同将跳过。")
        if existing_clients:
            lines.append(f"目标客户端已有 {existing_clients} 条同名会话，为保护本地记录，整组跳过。")
        if target_project and "kimi" in summary.providers:
            lines.append("将在 Kimi 项目索引中登记所选目录，保留现有项目和最近会话。")
        for key in summary.providers:
            if key in session_clients.LOCAL:
                spec = session_clients.CLIENTS[key]
                lines.append(f"{spec.name} · {spec.mode}　{spec.hint}")
        if any(key in session_clients.ARCHIVE for key in summary.providers):
            lines.append(f"归档和官方导入文件保存到 {session_clients.archive_root()}，不会写入原工具。")
        if target_project and not target_ssh_name and set(summary.providers) == {"codex"} and codex_rows is not None:
            # If only one group survived validation, the chosen folder may
            # still be a common parent. Do not assume it is the project itself.
            conversations = getattr(summary, "codex_conversations", ())
            if len(conversations) > 1 or invalid:
                codex_rows.extend(conversations)
        if target_project and len(summary.project_paths) > 1 and not codex_rows:
            lines.append("当前导入将使用同一个项目目录。需要不同目录时请分开导出。")
        if summary.project_paths:
            shown = summary.project_paths[:3]
            lines.append("原项目　" + " | ".join(shown))
            if len(summary.project_paths) > len(shown):
                lines.append(f"另有 {len(summary.project_paths) - len(shown)} 个项目路径")
        if summary.content_mode == session_migration.CONTENT_MODE_COMPACT:
            compact_text = "精简包"
            if summary.omitted_output_count:
                compact_text += (
                    f"，已省略 {summary.omitted_output_count} 段超大工具输出"
                    f"（约 {session_migration.format_size(summary.omitted_bytes)}）"
                )
            lines.append("内容模式: " + compact_text)
        return "\n".join(lines), bool(incomplete)

    def _show_import_result(self, result: session_migration.SessionImportResult, *, exported=None):
        skipped = _export_skipped_hint(exported)
        repaired = _nonnegative_int(getattr(result, "repaired_indexes", 0))
        recovered = _nonnegative_int(getattr(result, "recovered_codex_count", 0))
        extended = _nonnegative_int(getattr(result, "extended_codex_count", 0))
        conflicts = _nonnegative_int(getattr(result, "conflicting_codex_count", 0))
        workers = _nonnegative_int(getattr(result, "extended_worker_count", 0))
        worker_conflicts = _nonnegative_int(getattr(result, "conflicting_worker_count", 0))
        unchanged = _nonnegative_int(getattr(result, "unchanged_codex_count", 0))
        archived = _nonnegative_int(getattr(result, "archived_codex_count", 0))
        archives = _nonnegative_int(getattr(result, "archive_count", 0))
        revisions = _nonnegative_int(getattr(result, "revision_count", 0))
        duplicates = _nonnegative_int(getattr(result, "identical_archive_count", 0))
        existing_clients = _nonnegative_int(getattr(result, "existing_client_count", 0))
        if archives:
            message = f"已保存 {archives} 条归档"
            if revisions:
                message += f"，其中 {revisions} 条另存新版本"
            message += "。点击「本机归档」查看。"
            if result.session_count > archives:
                message += f"另已原生恢复 {result.session_count - archives} 条会话"
        elif result.session_count and result.file_count:
            action = "会话已迁移到目标" if exported is not None else "会话迁移包已导入"
            message = f"{action}: {result.session_count} 个会话, {result.file_count} 个文件"
        elif extended:
            message = f"已补齐 {extended} 条 Codex 主对话"
            if result.file_count > extended + workers:
                message += f"，另写入 {result.file_count - extended - workers} 个文件"
        elif workers:
            message = f"已更新 {result.file_count} 个文件"
        elif result.file_count:
            message = f"已向已有会话补充 {result.file_count} 个文件"
        elif unchanged:
            message = f"已核对 {unchanged} 个 Codex 文件，内容一致"
        elif repaired:
            message = "已保留目标上的对话文件"
        elif duplicates:
            message = "本机已有相同归档，可在「本机归档」查看"
        elif existing_clients:
            message = "目标客户端已保留原会话"
        else:
            message = f"目标未新增会话，写入 {result.file_count} 个文件"
        if extended and result.session_count:
            message += f"，已补齐 {extended} 条 Codex 主对话"
        if repaired:
            message += f"，已补回 {repaired} 条 Codex 会话索引"
        indexed = _nonnegative_int(getattr(result, "indexed_codex_count", 0))
        pending = _nonnegative_int(getattr(result, "pending_codex_count", 0))
        if indexed:
            message += f"，已重建 {indexed} 条 Codex 对话历史"
        if workers:
            message += f"，已补齐 {workers} 个子代理"
        if unchanged and result.file_count:
            message += f"，另有 {unchanged} 个文件内容一致"
        if duplicates:
            message += f"，跳过 {duplicates} 条相同归档"
        if existing_clients:
            message += f"，跳过 {existing_clients} 条已有会话，未追加新消息"
        skipped_existing = max(0, result.skipped_existing - max(repaired, unchanged)
                               - conflicts - worker_conflicts - duplicates - existing_clients)
        if skipped_existing:
            message += f"，跳过已有文件 {skipped_existing} 个"
        if result.skipped_invalid:
            message += f"，跳过无效条目 {result.skipped_invalid} 个"
        if recovered:
            message += f"。{recovered} 条 Codex 会话仅恢复了最近可用的连续历史。如需更早的记录，请从原机重新导出。"
        if conflicts:
            message += f"。{conflicts} 条 Codex 主对话未补齐，目标内容不同、较新或无法安全更新，已保留原记录。"
        if worker_conflicts:
            message += f"。{worker_conflicts} 个子代理无法安全补齐，已保留目标记录。"
        if archived:
            message += (f"。已跳过 {archived} 组 Codex 对话，目标端已归档主对话或子代理。"
                        "请在目标端核对并取消归档，再勾选“补齐已有 Codex 对话”重试。")
        if pending:
            message += (f"。{pending} 条 Codex 对话未能核实历史索引。请保留原包并核对最后一轮。"
                        "若历史缺失，更新 Codex 后勾选“补齐已有 Codex 对话”，按原映射重试。")
        if (pending or archived or conflicts or worker_conflicts or recovered or skipped or skipped_existing or existing_clients
                or result.skipped_invalid or not (repaired or result.file_count or unchanged or duplicates)):
            show_toast(self.winfo_toplevel(), message + skipped, severity="warning")
        else:
            show_toast(self.winfo_toplevel(), message)
        self.refresh()

    def _transfer_selected_to_target(self):
        selected_keys = self._selection_snapshot()
        if self._needs_package(selected_keys):
            show_toast(self.winfo_toplevel(), "所选工具需先导出迁移包，再到目标电脑本机导入。", severity="warning")
            return
        if not selected_keys:
            show_toast(self.winfo_toplevel(), "请先选择要迁移的会话", is_error=True)
            return
        source_ssh_name = self._current_source_ssh_name()
        target_ssh_name = self._current_target_ssh_name()
        source_label = self._endpoint_label(source_ssh_name)
        target_label = self._endpoint_label(target_ssh_name)
        if source_ssh_name == target_ssh_name:
            show_toast(self.winfo_toplevel(), "读取位置和导入目标相同，请选择不同目标", is_error=True)
            return
        generation = getattr(self, "_refresh_generation", 0)
        count = self._selected_session_count(selected_keys)
        extend_codex = self._extend_requested()
        self._apply_search()
        hidden = self._hidden_selection_count(selected_keys)
        selection_note = f"将一并迁移搜索外的 {hidden} 条已选记录。" if hidden else ""

        def do_transfer():
            if (
                selected_keys != self._selection_snapshot()
                or source_ssh_name != self._current_source_ssh_name()
                or target_ssh_name != self._current_target_ssh_name()
                or extend_codex != self._extend_requested()
                or generation != getattr(self, "_refresh_generation", 0)
            ):
                show_toast(self.winfo_toplevel(), "会话或位置已变化，请重新确认后迁移", is_error=True)
                return
            self._run_transfer_task(source_ssh_name, target_ssh_name)

        ConfirmDialog(
            self.winfo_toplevel(),
            title="迁移选中会话",
            summary=f"从 {source_label.strip()} 迁移到 {target_label.strip()}\n{self._existing_files_hint(extend_codex)}",
            message=f"已选 {count} 个会话。{selection_note}将先生成临时会话包，检查通过后再写入目标。",
            confirm_text="迁移并补齐" if extend_codex else "迁移会话",
            confirm_style="primary",
            on_confirm=do_transfer,
        )

    def _run_transfer_task(self, source_ssh_name: str, target_ssh_name: str):
        selected_keys = self._selection_snapshot()
        if not selected_keys:
            show_toast(self.winfo_toplevel(), "请先选择要迁移的会话", is_error=True)
            return
        codex_groups = self._codex_groups_snapshot(selected_keys)
        count = self._selected_session_count(selected_keys)
        if not self._begin_session_operation(
            critical_key=SESSION_TRANSFER_CRITICAL_KEY,
            critical_label="正在迁移选中会话",
        ):
            return
        provider_filter = self._provider_filter
        extend_codex = self._extend_requested()
        if self._stats_label:
            self._stats_label.configure(
                text=f"正在将 {count} 个会话从{self._endpoint_label(source_ssh_name)}"
                     f"迁移到{self._endpoint_label(target_ssh_name)}..."
            )

        def worker():
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(delete=False, suffix=session_migration.PACKAGE_EXTENSION) as handle:
                    temp_path = Path(handle.name)
                exported = self._export_current_selection_to_package(
                    temp_path,
                    source_ssh_name,
                    selected_keys=selected_keys,
                    provider_filter=provider_filter,
                    content_mode=session_migration.CONTENT_MODE_FULL,
                    codex_groups=codex_groups,
                )
                if not exported.session_count or not exported.file_count:
                    raise ValueError("未导出任何会话，未写入目标" + _export_skipped_hint(exported))
                imported = self._import_package_to_endpoint(
                    temp_path, target_ssh_name, **({"extend_codex": True} if extend_codex else {}),
                )
                payload = {"ok": True, "exported": exported, "imported": imported, "error": None}
            except Exception as exc:
                payload = {"ok": False, "exported": None, "imported": None, "error": str(exc)}
            finally:
                if temp_path:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except Exception:
                        pass

            def finish():
                self._end_session_operation()
                if not self.winfo_exists():
                    return
                if not payload["ok"]:
                    show_toast(self.winfo_toplevel(), f"迁移失败: {payload['error']}", is_error=True)
                    self.refresh()
                    return
                self._show_import_result(payload["imported"], exported=payload["exported"])

            if not self._run_on_ui_thread(finish):
                self._abandon_session_operation()

        try:
            threading.Thread(target=worker, name="session-direct-transfer", daemon=True).start()
        except Exception as exc:
            self._end_session_operation()
            self._update_stats_label()
            show_toast(self.winfo_toplevel(), f"无法启动迁移任务: {exc}", is_error=True)

    def _export_current_selection_to_package(
        self,
        output_path,
        source_ssh_name: str,
        selected_keys: set[str] | None = None,
        provider_filter: str | None = None,
        content_mode: str = "full",
        *,
        codex_groups: dict[str, tuple[str, ...]] | None = None,
    ):
        keys = self._selected_keys if selected_keys is None else selected_keys
        provider = self._provider_filter if provider_filter is None else provider_filter
        options = {"codex_groups": codex_groups} if codex_groups is not None else {}
        if source_ssh_name:
            return session_migration.export_remote_sessions(
                source_ssh_name,
                output_path,
                keys,
                provider=provider,
                content_mode=content_mode,
                **options,
            )
        if self.__dict__.get("_client_homes"):
            options["client_homes"] = self._client_homes.copy()
        return session_migration.export_sessions(output_path, keys, content_mode=content_mode, **options)

    @staticmethod
    def _import_package_to_endpoint(
        input_path, target_ssh_name: str, target_project_path: str | None = None, *,
        recover_incomplete: bool = False,
        extend_codex: bool = False,
        codex_project_paths: dict[str, str] | None = None,
    ):
        options = {"recover_incomplete": True} if recover_incomplete else {}
        if extend_codex:
            options["extend_codex"] = True
        if codex_project_paths is not None:
            if target_ssh_name or target_project_path is not None:
                raise ValueError("按对话设置目录仅支持本机，不能同时指定统一项目目录")
            options["codex_project_paths"] = codex_project_paths
        if target_ssh_name:
            return session_migration.import_sessions_to_ssh(
                target_ssh_name,
                input_path,
                overwrite=False,
                target_project_path=target_project_path,
                **options,
            )
        return session_migration.import_sessions(
            input_path,
            overwrite=False,
            target_project_path=target_project_path,
            **options,
        )

    def _refresh_location_options(self):
        current_source = self._source_location_combo.get() if self._source_location_combo else "本机"
        current_target = self._target_location_combo.get() if self._target_location_combo else "本机"
        options = {"本机": ""}
        try:
            for profile in profile_manager.list_ssh_profiles():
                options[f"SSH: {profile.name}"] = profile.name
        except Exception:
            pass
        self._location_options = options
        values = list(options.keys())
        for combo, current in ((self._source_location_combo, current_source), (self._target_location_combo, current_target)):
            if not combo:
                continue
            try:
                combo.configure(values=values)
                combo.set(current if current in options else "本机")
            except Exception:
                pass
        self._sync_tools()

    def _current_source_ssh_name(self) -> str:
        label = self._source_location_combo.get() if self._source_location_combo else "本机"
        return self._location_options.get(label, "")

    def _current_target_ssh_name(self) -> str:
        label = self._target_location_combo.get() if self._target_location_combo else "本机"
        return self._location_options.get(label, "")

    @staticmethod
    def _endpoint_label(ssh_name: str | None) -> str:
        return f" SSH: {ssh_name} " if ssh_name else "本机"

    def _display_time(self, value: str) -> str:
        if not value:
            return "未知"
        text = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text).astimezone()
        except (ValueError, OSError, OverflowError):
            return value[:19]
        return parsed.strftime("%Y-%m-%d %H:%M")
