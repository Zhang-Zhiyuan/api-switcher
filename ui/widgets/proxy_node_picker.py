import math
import time
from datetime import datetime, timezone

import customtkinter as ctk

from core.lazy_imports import LazyModule
from ui.tabs.tab_visibility import is_active_tab
from ui.theme import COLORS, bind_wraplength, button_style, combo_style, font, input_style, scroll_idle_remaining_ms


remote_proxy = LazyModule("core.remote_proxy")


def _proxy_node_picker_layout(width: int) -> tuple[int, bool]:
    """Return filter columns and whether scope actions need a second row."""

    available = max(1, int(width))
    return (4 if available >= 560 else (2 if available >= 360 else 1)), available < 420


def _node_selection_button_style(selected: bool) -> dict:
    # Selection changes colours, not geometry or fonts. Reapplying the full
    # CTk style also rebuilds the button grid and its font callbacks even when
    # those values are unchanged.
    style = button_style("primary" if selected else "secondary", compact=True)
    return {key: value for key, value in style.items()
            if key in {"fg_color", "hover_color", "text_color"}}


def _latency_transition_at(result, now):
    """Next freshness boundary; no timers or per-row clock reads."""
    if (result is None or remote_proxy.proxy_node_latency_cancelled(result)
            or remote_proxy.proxy_node_latency_incomplete(result)
            or remote_proxy.proxy_node_latency_invalid(result)):
        return None
    try:
        stamp = datetime.fromisoformat(remote_proxy.proxy_node_latency_measured_at(result).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        measured = stamp.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None
    # Match the core's five-minute tolerance for future timestamps. A clock
    # adjustment can make such a result usable later without reloading nodes.
    future_boundary = measured - 300
    if future_boundary > now:
        return future_boundary
    expires = measured + remote_proxy.PROXY_LATENCY_CACHE_TTL_SECONDS + 0.001
    return expires if expires > now else None


def _result_stamp(result):
    # Live results are frozen objects retained by the row metadata. Persisted
    # results are mutable dictionaries of scalars and source lists. Include the
    # value type so a malformed flag (e.g. 1 instead of True) invalidates a row.
    if isinstance(result, dict):
        # A new but equal dictionary must also replace the old reference.
        # Its former owner may continue mutating that old object.
        return id(result), tuple((key, type(value), tuple(value) if isinstance(value, list) else value)
                                 for key, value in result.items())
    return id(result)


class ProxyNodePicker(ctk.CTkFrame):
    """Searchable, scrollable picker for large proxy subscriptions."""

    FILTER_OPTIONS = ("全部", "待补测", "可连", "不可连", "未测速", "未完成", "已取消", "已过期")
    REGION_ALL = "全部地区"
    QUALITY_OPTIONS = ("全部质量", "家宽高质", "家宽/运营商", "低风险", "机房/商宽", "代理风险", "未测质量")
    RENDER_BATCH_SIZE = 3
    REUSE_BATCH_SIZE = 12
    RENDER_BATCH_DELAY_MS = 8
    UI_BATCH_BUDGET_SECONDS = 0.008
    TEARDOWN_BATCH_SIZE = 16
    TEARDOWN_BATCH_DELAY_MS = 8
    SCROLL_IDLE_RENDER_MS = 520
    SEARCH_RENDER_DELAY_MS = 220
    # Each row is a tree of native windows. Keep high-DPI scroll/reflow cost
    # bounded even with long names, and let users jump directly between pages.
    PAGE_SIZE = 40

    def __init__(self, master, on_select=None, on_scope_change=None, on_group_quality=None,
                 on_test_scope=None, **kwargs):
        super().__init__(master, fg_color="transparent", **kwargs)
        self._on_select = on_select
        self._on_scope_change = on_scope_change
        self._on_group_quality = on_group_quality
        self._on_test_scope = on_test_scope
        self._scope_test_visible = False
        self._nodes = []
        self._latency_results = {}
        self._quality_results = {}
        self._node_meta = {}
        self._region_items = {}
        self._region_counts = {}
        self._summary_counts = {
            "ok": 0,
            "measured": 0,
            "quality": 0,
            "high_quality": 0,
            "cached_quality": 0,
        }
        self._selected_key = ""
        self._checked_keys = set()
        self._enabled = True
        self._destroyed = False
        self._node_scope_generation = 0
        self._node_scope_signature = ()
        self._node_scope_keys = set()
        self._render_after_id = None
        self._render_batch_after_id = None
        self._render_generation = 0
        self._checkbox_sync_after_id = None
        self._checkbox_sync_generation = 0
        self._render_plan_pending = False
        self._render_deferred = False
        self._rendered_signature = None
        self._pending_render_signature = None
        self._row_cache = {}
        self._header_cache = {}
        self._empty_label = None
        self._last_match_count = 0
        self._last_visible_count = 0
        self._page_index = 0
        self._page_filter_snapshot = None
        self._page_match_snapshot = None
        self._page_bar = None
        self._page_label = None
        self._previous_page_button = None
        self._next_page_button = None
        self._metadata_version = 0
        self._metadata_checked_at = None
        self._metadata_next_expiry = None
        self._filter_cache_key = None
        self._filter_match_keys = set()
        self._filter_cache_nodes = ()
        self._search_entry = None
        self._filter_combo = None
        self._region_combo = None
        self._quality_combo = None
        self._filter_reset_button = None
        self._batch_buttons = []
        self._scope_label = None
        self._summary_label = None
        self._list_frame = None
        self._visible_group_headers = []
        self._visible_checkboxes = {}
        self._visible_node_rows = {}
        self._responsive_after_id = None
        self._responsive_state = None
        self._filter_bar = None
        self._filter_groups = []
        self._scope_bar = None
        self._build_ui()

    def _build_ui(self):
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x")
        toolbar.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(toolbar, text="搜索", text_color=COLORS["muted_soft"], font=font(11)).grid(
            row=0, column=0, sticky="w", padx=(0, 4),
        )
        self._search_entry = ctk.CTkEntry(
            toolbar,
            placeholder_text="搜索节点名、地区、类型、服务器",
            **input_style(),
        )
        self._search_entry.grid(row=0, column=1, columnspan=3, sticky="ew")
        self._search_entry.bind(
            "<KeyRelease>",
            lambda _event: self._request_render_nodes(self.SEARCH_RENDER_DELAY_MS),
        )
        for event in ("<<Paste>>", "<<Cut>>"):
            self._search_entry.bind(event, lambda _event: self._request_render_nodes(self.SEARCH_RENDER_DELAY_MS))
        self._search_entry.bind("<Escape>", self._clear_search)

        self._filter_bar = ctk.CTkFrame(toolbar, fg_color="transparent")
        self._filter_bar.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(6, 0))

        connectivity_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        connectivity_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(connectivity_group, text="连通", text_color=COLORS["muted_soft"], font=font(11)).grid(
            row=0, column=0, sticky="w", padx=(0, 4)
        )
        self._filter_combo = ctk.CTkComboBox(
            connectivity_group,
            values=list(self.FILTER_OPTIONS),
            width=88,
            command=lambda _value: self._request_render_nodes(20),
            **combo_style(),
        )
        self._filter_combo.set("全部")
        self._filter_combo.grid(row=0, column=1, sticky="ew")

        region_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        region_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(region_group, text="地区", text_color=COLORS["muted_soft"], font=font(11)).grid(
            row=0, column=0, sticky="w", padx=(0, 4)
        )
        self._region_combo = ctk.CTkComboBox(
            region_group,
            values=[self.REGION_ALL],
            width=106,
            command=lambda _value: self._request_render_nodes(20),
            **combo_style(),
        )
        self._region_combo.set(self.REGION_ALL)
        self._region_combo.grid(row=0, column=1, sticky="ew")

        quality_group = ctk.CTkFrame(self._filter_bar, fg_color="transparent")
        quality_group.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(quality_group, text="质量", text_color=COLORS["muted_soft"], font=font(11)).grid(
            row=0, column=0, sticky="w", padx=(0, 4)
        )
        self._quality_combo = ctk.CTkComboBox(
            quality_group,
            values=list(self.QUALITY_OPTIONS),
            width=110,
            command=lambda _value: self._request_render_nodes(20),
            **combo_style(),
        )
        self._quality_combo.set("全部质量")
        self._quality_combo.grid(row=0, column=1, sticky="ew")
        self._filter_reset_button = ctk.CTkButton(
            self._filter_bar,
            text="重置筛选",
            width=74,
            command=self._reset_filters,
            **button_style("secondary", compact=True),
        )
        self._filter_groups = [connectivity_group, region_group, quality_group]

        self._scope_bar = ctk.CTkFrame(toolbar, fg_color="transparent")
        self._scope_bar.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self._scope_bar.grid_columnconfigure(0, weight=1)

        self._scope_label = ctk.CTkLabel(
            self._scope_bar,
            text="检测范围: 全部 0 个节点",
            text_color=COLORS["muted_soft"],
            font=font(11, "bold"),
            anchor="w",
        )
        self._scope_label.grid(row=0, column=0, sticky="ew")

        match_button = ctk.CTkButton(
            self._scope_bar,
            text="全选匹配",
            width=84,
            command=self._set_matching_checked,
            **button_style("secondary", compact=True),
        )
        match_button.grid(row=0, column=1, sticky="e", padx=(8, 6))
        clear_button = ctk.CTkButton(
            self._scope_bar,
            text="清空勾选",
            width=84,
            command=self._clear_checked,
            state="disabled",
            **button_style("secondary", compact=True),
        )
        clear_button.grid(row=0, column=2, sticky="e")
        self._batch_buttons = [match_button, clear_button]
        self._scope_test_button = ctk.CTkButton(
            self._scope_bar, text="快测勾选", width=86, state="disabled",
            command=self._test_scope, **button_style("primary", compact=True),
        )

        self._summary_label = ctk.CTkLabel(
            self,
            text="暂无节点",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._summary_label.pack(fill="x", pady=(6, 5))
        bind_wraplength(self, self._summary_label, padding=8, max_width=1600)

        self._list_frame = ctk.CTkScrollableFrame(
            self,
            height=222,
            fg_color=COLORS["field_bg"],
            corner_radius=8,
            border_width=1,
            border_color=COLORS["border_soft"],
            scrollbar_button_color=COLORS["secondary"],
            scrollbar_button_hover_color=COLORS["secondary_hover"],
        )
        self._list_frame.pack(fill="both", expand=True)
        # Navigation lives above the fixed-height scrolling list, not at the
        # end of its native rows. Small subscriptions keep the original view.
        self._page_bar = ctk.CTkFrame(self, fg_color="transparent")
        self._page_bar.grid_columnconfigure(1, weight=1)
        self._previous_page_button = ctk.CTkButton(
            self._page_bar, text="上一页", width=64, **button_style("secondary", compact=True),
        )
        self._previous_page_button.grid(row=0, column=0, sticky="w", padx=(0, 6))
        self._page_picker = ctk.CTkComboBox(
            self._page_bar, width=128, state="readonly", values=[], **combo_style(),
        )
        self._page_picker.grid(row=0, column=1)
        self._page_label = ctk.CTkLabel(
            self._page_bar, text="", font=font(11), text_color=COLORS["muted_soft"],
            anchor="center", justify="center",
        )
        self._page_label.grid(row=1, column=0, columnspan=3, sticky="ew")
        self._next_page_button = ctk.CTkButton(
            self._page_bar, text="下一页", width=64, **button_style("secondary", compact=True),
        )
        self._next_page_button.grid(row=0, column=2, sticky="e", padx=(6, 0))
        bind_wraplength(self._page_bar, self._page_label, padding=8)
        self.bind("<Configure>", self._schedule_responsive_layout, add="+")
        self._schedule_responsive_layout(delay_ms=0)

    def _logical_layout_width(self) -> int:
        width = self.winfo_width()
        try:
            scaling = float(self._get_widget_scaling())
        except (AttributeError, TypeError, ValueError):
            scaling = 1.0
        return max(1, round(width / scaling)) if scaling > 0 else max(1, width)

    def _schedule_responsive_layout(self, _event=None, delay_ms: int = 20) -> None:
        if self._responsive_after_id is not None:
            return

        def apply_layout():
            self._responsive_after_id = None
            try:
                if self.winfo_exists():
                    self._apply_responsive_layout()
            except Exception:
                pass

        try:
            self._responsive_after_id = self.after_idle(apply_layout) if delay_ms <= 0 else self.after(delay_ms, apply_layout)
        except Exception:
            self._responsive_after_id = None

    def _apply_responsive_layout(self) -> None:
        width = self._logical_layout_width()
        filter_columns, scope_stacked = _proxy_node_picker_layout(width)
        if self._scope_test_visible and width < 520:
            scope_stacked = True
        state = (filter_columns, scope_stacked, self._scope_test_visible, width < 284)
        if state == self._responsive_state:
            return
        self._responsive_state = state

        for column in range(4):
            self._filter_bar.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
        # Give a lone reset button its natural width on the single-line bar.
        for column in range(min(filter_columns, 3)):
            self._filter_bar.grid_columnconfigure(column, weight=1, uniform="proxy-picker-filters")
        filter_items = [*self._filter_groups, self._filter_reset_button]
        for index, widget in enumerate(filter_items):
            widget.grid(
                row=index // filter_columns,
                column=index % filter_columns,
                sticky="ew",
                padx=(0 if index % filter_columns == 0 else 6, 0),
                pady=(0 if index < filter_columns else 5, 0),
            )

        buttons = list(self._batch_buttons)
        if self._scope_test_visible:
            buttons.append(self._scope_test_button)
        else:
            self._scope_test_button.grid_forget()
        columns = min(2, len(buttons)) if width < 284 else len(buttons)
        for column in range(4):
            stretch = column < columns if scope_stacked else column == 0
            self._scope_bar.grid_columnconfigure(column, weight=int(stretch), uniform="scope" if stretch else "")
        self._scope_label.grid(row=0, column=0, columnspan=columns if scope_stacked else 1, sticky="ew")
        for index, button in enumerate(buttons):
            column = index % columns if scope_stacked else index + 1
            button.grid(row=1 + index // columns if scope_stacked else 0, column=column,
                        columnspan=columns if index >= columns else 1, sticky="ew",
                        padx=(6 if column else 0, 0), pady=(5 if scope_stacked else 0, 0))

    def set_nodes(self, nodes, latency_results=None, selected_key: str = "", quality_results=None, *, prefer_quality=None):
        previous_key = self._selected_key
        self._prefer_quality_sort = prefer_quality
        self._nodes = list(nodes or [])
        self._latency_results = latency_results if isinstance(latency_results, dict) else {}
        self._quality_results = quality_results if isinstance(quality_results, dict) else {}
        self._build_node_metadata()
        # Old controls survive until batched teardown finishes. Their commands
        # must never act on a replacement subscription, even when it has a
        # group with the same region name. Identical result refreshes keep the
        # generation so retained row/header controls remain usable.
        # Latency/quality progress changes display order, not subscription
        # membership. Keep callback scope stable for a pure ranking change;
        # sorting (rather than a set) still detects duplicate-count changes.
        scope = tuple(sorted((self._node_key(item), self._node_region(item)) for item in self._nodes))
        if scope != self.__dict__.get("_node_scope_signature"):
            self._node_scope_generation = self.__dict__.get("_node_scope_generation", 0) + 1
            self._page_index = 0
            # Hidden tabs can visit A -> B -> A without painting B. The old A
            # signature may match again, but its callbacks now carry an expired
            # scope generation, so those controls must be rebuilt on activation.
            self._rendered_signature = None
            self._pending_render_signature = None
        self._node_scope_signature = scope
        self._node_scope_keys = {key for key, _region in scope}
        self._update_region_options()
        available_keys = self._node_scope_keys
        if selected_key and selected_key in available_keys:
            self._selected_key = selected_key
        elif self._selected_key and self._selected_key not in available_keys:
            self._selected_key = ""
        if not self._selected_key:
            # Screen the entire subscription only for an implicit first pick.
            # A manually chosen node remains selectable even when excluded.
            eligible = remote_proxy.automatic_ai_subscription_nodes(self._nodes, self._quality_results)
            if eligible:
                self._selected_key = self._node_key(eligible[0])
        if not self._nodes:
            self._selected_key = ""
        self._checked_keys.intersection_update(available_keys)
        if previous_key != self._selected_key:
            self._update_visible_selection(previous_key, self._selected_key)
        self._render_nodes()

    def destroy(self):
        self._destroyed = True
        self._cancel_checkbox_sync()
        self._cancel_pending_render()
        self._cancel_incremental_render()
        if self._responsive_after_id is not None:
            try:
                self.after_cancel(self._responsive_after_id)
            except Exception:
                pass
            self._responsive_after_id = None
        self._render_deferred = False
        super().destroy()

    def _suspend_background_work(self):
        self._cancel_checkbox_sync()
        if self._render_after_id or self._render_batch_after_id or self._render_plan_pending:
            self._render_deferred = True
        self._cancel_pending_render()
        self._cancel_incremental_render()
        self._render_plan_pending = False
        self._update_summary_label()

    def _resume_background_work(self):
        self._sync_visible_checkboxes()
        expired = self._ensure_temporal_metadata()
        if not self._render_deferred and not expired:
            return
        self._render_deferred = False
        self._request_render_nodes(20)

    def set_enabled(self, enabled: bool):
        enabled = bool(enabled)
        if self._enabled == enabled:
            return
        self._enabled = enabled
        state = "normal" if self._enabled else "disabled"
        for widget in (
            self._search_entry,
            self._filter_combo,
            self._region_combo,
            self._quality_combo,
            self._filter_reset_button,
            *self._batch_buttons,
        ):
            if widget:
                try:
                    widget.configure(state=state)
                except Exception:
                    pass
        self._set_visible_rows_enabled(self._enabled)
        self._update_page_controls()
        if self.__dict__.get("_scope_test_button") is not None:
            self._update_scope_label()

    def selected_key(self) -> str:
        return self._selected_key

    def selected_item(self):
        for item in self._nodes:
            if self._node_key(item) == self._selected_key:
                return item
        return None

    def checked_items(self) -> list:
        if not self._checked_keys:
            return []
        return [item for item in self._nodes if self._node_key(item) in self._checked_keys]

    def filtered_items(self) -> list:
        # A scope query can be the first interaction after a result expires.
        # If it consumes that boundary, activation alone won't see it again.
        # _render_nodes reads _filtered_nodes directly to avoid self-scheduling.
        version = self._metadata_version
        matches = self._filtered_nodes()
        if version != self._metadata_version and not self._destroyed:
            if not is_active_tab(self):
                self._render_deferred = True
            elif not self._render_after_id:
                self._request_render_nodes(20)
        return matches

    def group_items(self, region: str) -> list:
        """Return every node in a region, independent of filters and pagination."""

        target = str(region or "其他")
        return list(self._region_items.get(target, ()))

    def selected_group_items(self) -> list:
        region = self._active_group_region()
        if not region:
            return []
        return self.group_items(region)

    def selected_group_label(self) -> str:
        region = self._active_group_region()
        if not region:
            return "未选择分组"
        return f"{region}组 {len(self.group_items(region))} 个节点"

    def _active_group_region(self) -> str:
        region_combo = getattr(self, "_region_combo", None)
        if region_combo:
            try:
                region_filter = str(region_combo.get() or "")
            except Exception:
                region_filter = ""
            if region_filter and region_filter != self.REGION_ALL and self.group_items(region_filter):
                return region_filter
        selected = self.selected_item()
        return self._node_region(selected) if selected else ""

    def batch_items(self) -> list:
        checked = self.checked_items()
        if checked:
            return checked
        filtered = self.filtered_items()
        if self._has_active_filters():
            return filtered
        return list(self._nodes)

    def batch_scope_label(self) -> str:
        checked_count = len(self._checked_keys)
        if checked_count:
            return f"已勾选 {checked_count} 个节点"
        if self._has_active_filters():
            return f"当前筛选 {self._current_filtered_count()} 个节点"
        return f"全部 {len(self._nodes)} 个节点"

    def select_by_key(self, node_key: str) -> bool:
        key = str(node_key or "")
        if not key:
            return False
        for item in self._nodes:
            if self._node_key(item) == key:
                if self._selected_key == key:
                    return True
                previous_key = self._selected_key
                self._selected_key = key
                self._update_visible_selection(previous_key, key)
                return True
        return False

    def _clear_search(self, _event=None):
        if self._node_action_is_current() and self._search_entry.get():
            self._search_entry.delete(0, "end")
            self._render_nodes()
            return "break"

    def _reset_filters(self):
        self._page_index = 0
        try:
            if self._search_entry:
                self._search_entry.delete(0, "end")
            if self._filter_combo:
                self._filter_combo.set("全部")
            if self._region_combo:
                self._region_combo.set(self.REGION_ALL)
            if self._quality_combo:
                self._quality_combo.set("全部质量")
        except Exception:
            pass
        self._render_nodes()

    def _page_filter_state(self):
        def value(name, default):
            widget = self.__dict__.get(name)
            return widget.get() if widget is not None else default

        return (
            str(value("_search_entry", "")).strip().casefold(),
            value("_filter_combo", "全部"),
            value("_region_combo", self.REGION_ALL),
            value("_quality_combo", "全部质量"),
        )

    def _page_nodes(self, matches):
        """Bound native widgets only; all selection/testing APIs keep matches."""
        filters = self._page_filter_state()
        # Match sets are replaced on refresh. A scope query can refill the
        # cache before the toolbar has been redrawn.
        if self.__dict__.get("_scope_test_button") is not None:
            self._page_match_snapshot = self._matching_keys()
        if filters != self.__dict__.get("_page_filter_snapshot"):
            self._page_index = 0
            self._page_filter_snapshot = filters
        pages = max(1, (len(matches) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._page_index = max(0, min(self.__dict__.get("_page_index", 0), pages - 1))
        start = self._page_index * self.PAGE_SIZE
        return matches[start:start + self.PAGE_SIZE]

    def _update_page_controls(self):
        bar = self.__dict__.get("_page_bar")
        if bar is None:
            return
        count = self._last_match_count
        page = self.__dict__.get("_page_index", 0)
        pages = max(1, (count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        if count <= self.PAGE_SIZE:
            bar.pack_forget()
            return
        else:
            # CTkScrollableFrame.pack delegates to its outer frame. Its inner
            # content frame is a canvas child, not a sibling pack anchor.
            list_host = getattr(self._list_frame, "_parent_frame", self._list_frame)
            bar.pack(fill="x", pady=(0, 5), before=list_host)
        start, end = page * self.PAGE_SIZE + 1, min(count, (page + 1) * self.PAGE_SIZE)
        self._page_label.configure(
            text=f"显示 {start}–{end} / {count} · 翻页不改变勾选/检测范围",
        )
        token = (self.__dict__.get("_node_scope_generation", 0), self._render_generation, self._page_filter_state())
        enabled = self.__dict__.get("_enabled", True)
        if self.__dict__.get("_page_choices_count") != pages:
            self._page_choices_count = pages
            self._page_choices = {f"第 {i + 1}/{pages} 页": i for i in range(pages)}
            self._page_picker.configure(values=list(self._page_choices))
        choices = self._page_choices
        self._page_picker.configure(
            state="readonly" if enabled else "disabled",
            command=lambda value: self._show_node_page(choices.get(value, page), token),
        )
        self._page_picker.set(f"第 {page + 1}/{pages} 页")
        self._previous_page_button.configure(
            state="normal" if enabled and page > 0 else "disabled",
            command=lambda: self._show_node_page(page - 1, token),
        )
        self._next_page_button.configure(
            state="normal" if enabled and page + 1 < pages else "disabled",
            command=lambda: self._show_node_page(page + 1, token),
        )

    def _show_node_page(self, page, token):
        if not self.__dict__.get("_enabled", True) or self.__dict__.get("_destroyed", False):
            return
        current = (self.__dict__.get("_node_scope_generation", 0), self._render_generation, self._page_filter_state())
        if token != current or self._render_after_id:
            return
        pages = max(1, (self._last_match_count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        target = max(0, min(page, pages - 1))
        if target == self.__dict__.get("_page_index", 0):
            return
        self._page_index = target
        self._render_nodes()
        canvas = getattr(self._list_frame, "_parent_canvas", None)
        if canvas is not None:
            canvas.yview_moveto(0)

    def _render_nodes(self):
        pending_render = self._render_after_id
        self._render_after_id = None
        if pending_render:
            try:
                self.after_cancel(pending_render)
            except Exception:
                pass
        if not is_active_tab(self):
            self._cancel_incremental_render()
            self._render_deferred = True
            self._render_plan_pending = False
            self._update_summary_label()
            return
        self._render_deferred = False
        if not self._list_frame:
            self._cancel_incremental_render()
            self._render_plan_pending = False
            return

        matches = self._filtered_nodes()
        self._last_match_count = len(matches)
        total = len(self._nodes)
        quality_count = int(self._summary_counts.get("quality") or 0)
        visible = self._page_nodes(matches)
        self._last_visible_count = len(visible)
        empty_message = None if visible else self._empty_message(total, quality_count)
        signature = self._view_signature(visible, empty_message)
        # Repeated progress notifications can arrive faster than Tk can build
        # a page. Let an identical in-flight plan finish instead of tearing
        # down its partial rows and starting again at the first node.
        continuing = (
            self._render_plan_pending and self._render_batch_after_id is not None
            and signature is not None and signature == self._pending_render_signature
        )
        if not continuing:
            self._cancel_incremental_render()
            self._render_generation += 1
        generation = self._render_generation
        self._update_page_controls()
        self._update_scope_label()
        if continuing:
            self._update_summary_label(match_count=len(matches), visible_count=len(visible))
            self._emit_scope_change()
            return
        if signature is not None and signature == getattr(self, "_rendered_signature", None):
            # Only completed generations can be reused. Keep scroll position
            # and row controls when repeated refreshes produce the same view.
            self._render_plan_pending = False
            self._update_summary_label(match_count=len(matches), visible_count=len(visible))
            self._emit_scope_change()
            return
        # A cancelled filter can reuse fully built cached rows. The actual
        # pack order below, not a half-finished signature, is authoritative.
        previous_signature = (getattr(self, "_rendered_signature", None)
                              or getattr(self, "_pending_render_signature", None))
        self._render_plan_pending = True
        self._update_summary_label(match_count=len(matches), visible_count=len(visible))
        self._rendered_signature = None
        self._pending_render_signature = signature
        if self._reuse_rendered_rows(previous_signature, signature, visible, generation):
            self._emit_scope_change()
            return
        render_plan = self._build_render_plan(visible) if visible else []
        self._emit_scope_change()
        try:
            old_roots = tuple(self._list_frame.winfo_children())
        except Exception:
            old_roots = ()
        if old_roots:
            # A rapid A -> B -> A page change can interrupt destruction after
            # just one row. None of the outgoing rows is safe to reuse then.
            self._row_cache = {}
            self._header_cache = {}
            self._schedule_teardown_batch(generation, old_roots, render_plan, empty_message)
        else:
            self._schedule_render_plan(generation, render_plan, empty_message)

    def _schedule_teardown_batch(
        self,
        generation: int,
        old_roots: tuple,
        render_plan: list,
        empty_message: str | None,
        start_index: int = 0,
    ) -> None:
        try:
            self._render_batch_after_id = self.after(
                self.TEARDOWN_BATCH_DELAY_MS,
                lambda: self._teardown_roots_batch(
                    generation,
                    old_roots,
                    render_plan,
                    empty_message,
                    start_index,
                ),
            )
        except Exception:
            self._render_batch_after_id = None
            if generation != self._render_generation:
                return
            for root in old_roots[start_index:]:
                if generation != self._render_generation:
                    return
                try:
                    root.destroy()
                except Exception:
                    pass
            self._begin_render_plan(generation, render_plan, empty_message)

    def _reuse_rendered_rows(self, previous, current, visible, generation: int) -> bool:
        """Reuse existing controls across filters and latency/quality updates.

        A page turn can repaint existing native controls for different keys.
        Keep rows for overlapping matches, and reuse only off-page slots.
        Subscriptions with changed membership still take the teardown path.
        """
        if previous is None or current is None:
            return False
        # The view signature retains order so the desired pack order below is
        # updated, while ownership/reuse depends only on complete membership.
        if previous[1] != current[1] or len(self._node_scope_keys) != len(current[1]):
            return False
        rows = getattr(self, "_row_cache", {})
        headers = getattr(self, "_header_cache", {})
        if not rows and not headers:
            return False

        groups = self._group_visible_nodes(visible)
        keys = [self._node_key(item) for _, items in groups for item in items]
        missing = [key for key in keys if key not in rows]
        if missing:
            # Use the order of the actual widgets to avoid moving 40 native
            # rows when both pages are disjoint. Commands for the outgoing
            # keys become inert immediately, before the first paint batch.
            wanted_keys = set(keys)
            spare = {value["row"]: key for key, value in rows.items() if key not in wanted_keys}
            available = [spare.pop(row) for row in self._list_frame.pack_slaves() if row in spare]
            available.extend(spare.values())
            for old_key, key in zip(available, missing):
                rows[key] = rows.pop(old_key)

        # The first page can still be growing when a latency batch arrives.
        # Reorder retained widgets first, then insert missing controls before
        # their next retained neighbour. Adjacent inserts share that anchor.
        desired = []
        header_slots = {}
        row_slots = {}
        for region, items in groups:
            if region in headers:
                desired.append((headers[region]["frame"], {"fill": "x", "padx": 5, "pady": (6, 0)}))
            else:
                header_slots[region] = len(desired)
            for item in items:
                key = self._node_key(item)
                if key in rows:
                    desired.append((rows[key]["row"], {"fill": "x", "padx": 5, "pady": (4, 0)}))
                else:
                    row_slots[key] = len(desired)
        anchors = [widget for widget, _options in desired] + [None]
        if not visible and self._empty_label is not None:
            desired.append((self._empty_label, {"fill": "x", "padx": 12, "pady": 16}))
        packed = list(self._list_frame.pack_slaves())
        wanted = {widget for widget, _options in desired}
        plan = []
        # Work from the bottom upwards: removing the first row repeatedly would
        # reposition every following native child window at each yielded batch.
        plan.extend(("hide", widget, None) for widget in reversed(packed) if widget not in wanted)
        order = [widget for widget in packed if widget in wanted]
        for index, (widget, options) in enumerate(desired):
            if index < len(order) and order[index] is widget:
                continue
            if widget in order:
                order.remove(widget)
            if index < len(order):
                options = {**options, "before": order[index]}
            plan.append(("place_cached", widget, options))
            order.insert(index, widget)
        self._visible_group_headers = [headers[region] for region, _items in groups if region in headers]
        self._visible_checkboxes = {}
        self._visible_node_rows = {}
        # The signature already holds the complete presentation of each row.
        # Grouping can reorder a page, so look up by node key, not position.
        presentations = {row[0]: row for row in current[2]}
        for position, (region, items) in enumerate(groups):
            if region in headers:
                plan.append(("reuse_header", region, False))
            else:
                plan.append(("insert_header", region, (position, anchors[header_slots[region]])))
            for item in items:
                key = self._node_key(item)
                if key in row_slots:
                    plan.append(("row", item, anchors[row_slots[key]]))
                    continue
                cached = rows[key]
                self._visible_checkboxes[key] = (cached["checkbox"], cached["variable"])
                self._visible_node_rows[key] = (cached["row"], cached["button"])
                presentation = presentations[key]
                if (cached["presentation"] != presentation or cached["enabled"] != self._enabled
                        or cached["selected"] != (key == self._selected_key)
                        or bool(cached["variable"].get()) != (key in self._checked_keys)):
                    plan.append(("reuse_row", presentation, False))
        if not visible:
            plan.append(("reuse_empty", current[0], None))
        self._render_plan_batch(generation, plan, 0)
        return True

    def _teardown_roots_batch(
        self,
        generation: int,
        old_roots: tuple,
        render_plan: list,
        empty_message: str | None,
        start_index: int,
    ) -> None:
        if generation != self._render_generation:
            return
        self._render_batch_after_id = None
        if not self._list_frame:
            self._render_plan_pending = False
            return
        if not is_active_tab(self):
            self._render_deferred = True
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return

        deadline = time.perf_counter() + self.UI_BATCH_BUDGET_SECONDS
        end_index = start_index
        while end_index < len(old_roots) and end_index - start_index < self.TEARDOWN_BATCH_SIZE:
            if generation != self._render_generation:
                return
            try:
                old_roots[end_index].destroy()
            except Exception:
                pass
            end_index += 1
            if time.perf_counter() >= deadline:
                break
        if generation != self._render_generation:
            return
        if end_index < len(old_roots):
            self._schedule_teardown_batch(
                generation,
                old_roots,
                render_plan,
                empty_message,
                end_index,
            )
            return
        self._schedule_render_plan(generation, render_plan, empty_message)

    def _schedule_render_plan(
        self,
        generation: int,
        render_plan: list,
        empty_message: str | None,
    ) -> None:
        try:
            self._render_batch_after_id = self.after(
                12,
                lambda: self._begin_render_plan(generation, render_plan, empty_message),
            )
        except Exception:
            self._render_batch_after_id = None
            self._begin_render_plan(generation, render_plan, empty_message)

    def _begin_render_plan(
        self,
        generation: int,
        render_plan: list,
        empty_message: str | None,
    ) -> None:
        if generation != self._render_generation:
            return
        self._render_batch_after_id = None
        if not self._list_frame:
            self._render_plan_pending = False
            return
        if not is_active_tab(self):
            self._render_deferred = True
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return
        self._visible_group_headers = []
        self._visible_checkboxes = {}
        self._visible_node_rows = {}
        self._row_cache = {}
        self._header_cache = {}
        self._empty_label = None
        if empty_message is not None:
            try:
                ctk.CTkLabel(
                    self._list_frame,
                    text=empty_message,
                    text_color=COLORS["muted"],
                    font=font(12),
                ).pack(fill="x", padx=12, pady=16)
            except Exception:
                self._pending_render_signature = None
            self._rendered_signature = getattr(self, "_pending_render_signature", None)
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return
        if not render_plan:
            self._rendered_signature = getattr(self, "_pending_render_signature", None)
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return
        self._render_plan_batch(generation, render_plan, 0)

    def _render_plan_batch(self, generation: int, render_plan: list, start_index: int):
        if generation != self._render_generation:
            return
        if not self._list_frame:
            self._render_plan_pending = False
            return
        if not is_active_tab(self):
            self._render_batch_after_id = None
            self._render_deferred = True
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return
        remaining = scroll_idle_remaining_ms(self, idle_ms=self.SCROLL_IDLE_RENDER_MS)
        if remaining:
            try:
                self._render_batch_after_id = self.after(
                    remaining,
                    lambda: self._render_plan_batch(generation, render_plan, start_index),
                )
            except Exception:
                self._render_batch_after_id = None
            else:
                return
        deadline = time.perf_counter() + self.UI_BATCH_BUDGET_SECONDS
        end_index = start_index
        created = 0
        while end_index < len(render_plan) and end_index - start_index < self.REUSE_BATCH_SIZE:
            if generation != self._render_generation:
                return
            kind, payload, extra = render_plan[end_index]
            # Cached packing/paint is much cheaper than creating native rows.
            # Coalesce it within the same time budget instead of paying a
            # Windows timer tick for every three inexpensive operations.
            if kind not in {"hide", "place_cached", "reuse_row", "reuse_header"}:
                if created >= self.RENDER_BATCH_SIZE:
                    break
                created += 1
            try:
                self._render_plan_item(kind, payload, extra)
            except Exception:
                if generation == self._render_generation:
                    self._pending_render_signature = None
            end_index += 1
            if time.perf_counter() >= deadline:
                break
        if generation != self._render_generation:
            return
        if end_index >= len(render_plan):
            self._rendered_signature = getattr(self, "_pending_render_signature", None)
            self._render_batch_after_id = None
            self._render_plan_pending = False
            self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)
            return
        def resume():
            self._render_plan_batch(generation, render_plan, end_index)

        try:
            if not created and render_plan[end_index][0] == "reuse_row":
                self._render_batch_after_id = self._schedule_idle_batch("_render_batch_after_id", resume)
            else:
                self._render_batch_after_id = self.after(self.RENDER_BATCH_DELAY_MS, resume)
        except Exception:
            self._render_batch_after_id = None
            self._finish_render_plan_synchronously(generation, render_plan, end_index)

    def _schedule_idle_batch(self, slot: str, callback):
        """Schedule cached paint without a timer tick per small batch.

        Idle only queues a normal timer callback. Running widget creation in
        the idle handler itself could be reentered by update_idletasks() and
        drain the whole subscription synchronously. The slot always contains
        the currently cancellable stage, including during tab hide/destruction.
        Native row creation intentionally keeps its ordinary timer schedule:
        waiting for the much busier creation/layout idle queue is slower.
        """
        def ready():
            if self.__dict__.get(slot) != token:
                return
            try:
                self.__dict__[slot] = self.after(0, callback)
            except Exception:
                self.__dict__[slot] = None
                callback()

        token = self.after_idle(ready)
        return token

    def _render_plan_item(self, kind: str, payload, extra) -> None:
        if kind == "hide":
            payload.pack_forget()
        elif kind == "place_cached":
            payload.pack(**extra)
        elif kind == "header":
            self._render_group_header(payload, extra)
        elif kind == "insert_header":
            position, before = extra
            self._render_group_header(payload, None, before=before, position=position)
        elif kind == "row":
            self._render_row(payload, before=extra)
        elif kind == "reuse_row":
            self._reuse_row(payload, relayout=extra)
        elif kind == "reuse_header":
            self._reuse_header(payload, relayout=extra)
        elif kind == "reuse_empty":
            if self._empty_label is None:
                self._empty_label = ctk.CTkLabel(
                    self._list_frame, text=payload, text_color=COLORS["muted"], font=font(12),
                )
            else:
                self._empty_label.configure(text=payload)
            self._empty_label.pack(fill="x", padx=12, pady=16)

    def _finish_render_plan_synchronously(self, generation: int, render_plan: list, start_index: int) -> None:
        """Finish a generation if Tk can no longer schedule its next small batch."""

        if generation != self._render_generation:
            return
        for kind, payload, extra in render_plan[start_index:]:
            if generation != self._render_generation:
                return
            try:
                self._render_plan_item(kind, payload, extra)
            except Exception:
                self._pending_render_signature = None
        if generation != self._render_generation:
            return
        self._render_batch_after_id = None
        self._render_plan_pending = False
        self._rendered_signature = getattr(self, "_pending_render_signature", None)
        self._update_summary_label(match_count=self._last_match_count, visible_count=self._last_visible_count)

    def _group_visible_nodes(self, items):
        grouped = {}
        for item in items:
            region = self._node_region(item)
            grouped.setdefault(region, []).append(item)
        return list(grouped.items())

    def _build_render_plan(self, items) -> list[tuple[str, object, object]]:
        render_plan = []
        for region, group_items in self._group_visible_nodes(items):
            render_plan.append(("header", region, group_items))
            render_plan.extend(("row", item, None) for item in group_items)
        return render_plan

    def _render_group_header(self, region: str, items, *, before=None, position=None):
        scope = self.__dict__.get("_node_scope_generation", 0)
        group_items = self.group_items(region)
        keys = [self._node_key(item) for item in group_items]
        checked = sum(1 for key in keys if key in self._checked_keys)
        ok_count, high_count = self._region_counts.get(region, (0, 0))
        header = ctk.CTkFrame(self._list_frame, fg_color=COLORS["surface_alt"], corner_radius=6)
        header.pack(fill="x", padx=5, pady=(6, 0), before=before)
        header.grid_columnconfigure(0, weight=1)
        label = ctk.CTkLabel(
            header,
            text=self._group_header_text(region, len(group_items), ok_count, high_count, checked),
            text_color=COLORS["muted"],
            font=font(11, "bold"),
            anchor="w",
            justify="left",
        )
        label.grid(row=0, column=0, sticky="ew", padx=(9, 8), pady=4)
        bind_wraplength(header, label, padding=186 if self._on_group_quality else 102)
        header_entry = {
            "frame": header,
            "label": label,
            "keys": tuple(keys),
            "region": region,
            "total": len(group_items),
            "ok": ok_count,
            "high": high_count,
            "quality": None,
        }
        if position is None:
            self._visible_group_headers.append(header_entry)
        else:
            self._visible_group_headers.insert(position, header_entry)

        def check_quality():
            if header_entry in self._visible_group_headers:
                self._emit_group_quality(region, scope=scope)

        def toggle_group():
            if header_entry in self._visible_group_headers:
                self._toggle_group_checked(header_entry["keys"], scope=scope)

        action_column = 1
        if self._on_group_quality:
            quality_button = ctk.CTkButton(
                header,
                text="检测家宽",
                width=78,
                state="normal" if self._enabled else "disabled",
                command=check_quality,
                **button_style("accent", compact=True),
            )
            quality_button.grid(row=0, column=action_column, sticky="e", padx=(0, 6), pady=5)
            header_entry["quality"] = quality_button
            action_column += 1
        toggle_button = ctk.CTkButton(
            header,
            text="取消全选" if keys and checked == len(keys) else "全选本组",
            width=72,
            state="normal" if self._enabled else "disabled",
            command=toggle_group,
            **button_style("secondary", compact=True),
        )
        toggle_button.grid(row=0, column=action_column, sticky="e", padx=(0, 6), pady=5)
        header_entry["toggle"] = toggle_button
        self._header_cache[region] = header_entry

    def _row_presentation(self, item) -> tuple:
        """Immutable display values: compare output, never mutable result maps."""
        meta = self._metadata_for(item)
        node = item.node
        latency_detail = str(meta.get("latency_detail") or "")
        quality = meta.get("quality")
        quality_label = str(meta.get("quality_label") or "")
        region = str(meta.get("region") or "其他")
        node_type = str(node.get("type") or "").upper()
        server = str(node.get("server") or "")
        port = str(node.get("port") or "")
        meta_parts = [f"【{region}】", node_type, f"{server}:{port}" if port else server]
        if remote_proxy.proxy_node_quality_measured(quality):
            meta_parts.append(self._quality_summary_text(meta))
        elif quality:
            meta_parts.append(quality_label)
        if latency_detail:
            meta_parts.append(latency_detail)
        return (
            str(meta.get("key") or ""),
            str(node.get("name") or item.display_name()),
            " · ".join(part for part in meta_parts if part),
            str(meta.get("latency_label") or ""),
            self._latency_color(meta.get("latency"), fresh=meta.get("latency_fresh")),
            self._quality_badge_text(meta),
            self._quality_color(quality),
        )

    def _view_signature(self, visible, empty_message) -> tuple | None:
        # set_nodes already sorted the full membership. Only the visible
        # groups' totals and rows can change this page's presentation.
        try:
            regions = dict.fromkeys(self._node_region(item) for item in visible)
            # Multi-host mode changes the group caption, including when
            # measurements outside the visible page are the only change.
            multi_server = self._summary_counts.get("multi_server", False)
            totals = tuple((region, *self._region_counts[region], multi_server) for region in regions)
            return (empty_message, self._node_scope_signature,
                    tuple(self._row_presentation(item) for item in visible), totals)
        except Exception:
            # Retain the renderer's existing per-row failure isolation. A bad
            # display value must not prevent all the other rows from loading.
            return None

    def _row_commands(self, key, variable):
        """A queued click belongs only to the row that displayed that key."""
        scope = self.__dict__.get("_node_scope_generation", 0)
        binding = object()

        def select():
            if key in self._visible_node_rows and self._row_cache.get(key, {}).get("binding") is binding:
                self._select(key, scope=scope)

        def toggle():
            if key in self._visible_checkboxes and self._row_cache.get(key, {}).get("binding") is binding:
                self._toggle_checkbox_from_control(key, variable, scope=scope)

        return binding, select, toggle

    def _render_row(self, item, *, before=None):
        node_key, title, meta_text, latency_label, latency_color, quality_badge, quality_color = self._row_presentation(item)
        selected = node_key == self._selected_key

        row = ctk.CTkFrame(
            self._list_frame,
            fg_color=COLORS["surface_alt"] if selected else COLORS["field_bg"],
            corner_radius=6,
        )
        row.pack(fill="x", padx=5, pady=(4, 0), before=before)
        row.grid_columnconfigure(2, weight=1)

        checked_var = ctk.BooleanVar(value=node_key in self._checked_keys)
        binding, select, toggle = self._row_commands(node_key, checked_var)
        checkbox = ctk.CTkCheckBox(
            row,
            text="",
            width=24,
            checkbox_width=16,
            checkbox_height=16,
            variable=checked_var,
            state="normal" if self._enabled else "disabled",
            command=toggle,
            text_color=COLORS["muted"],
            font=font(11),
        )
        checkbox.grid(row=0, column=0, rowspan=2, sticky="w", padx=(7, 3), pady=6)
        self._visible_checkboxes[node_key] = (checkbox, checked_var)

        select_button = ctk.CTkButton(
            row,
            text="已选" if selected else "选择",
            width=50,
            state="normal" if self._enabled else "disabled",
            command=select,
            **button_style("primary" if selected else "secondary", compact=True),
        )
        select_button.grid(row=0, column=1, rowspan=2, sticky="w", padx=(3, 7), pady=6)
        self._visible_node_rows[node_key] = (row, select_button)

        title_label = ctk.CTkLabel(
            row,
            text=title,
            text_color=COLORS["text"],
            font=font(12, "bold"),
            anchor="w",
            justify="left",
            wraplength=680,
        )
        title_label.grid(row=0, column=2, sticky="ew", pady=(6, 0))

        meta_label = ctk.CTkLabel(
            row,
            text=meta_text,
            text_color=COLORS["muted"],
            font=font(11),
            anchor="w",
            justify="left",
            wraplength=680,
        )
        meta_label.grid(row=1, column=2, sticky="ew", pady=(0, 6))

        latency_widget = ctk.CTkLabel(
            row,
            text=latency_label,
            text_color=latency_color,
            font=font(12, "bold"),
            width=58,
            anchor="e",
        )
        latency_widget.grid(row=0, column=3, rowspan=2, sticky="e", padx=(7, 8))

        quality_widget = ctk.CTkLabel(
            row,
            text=quality_badge,
            text_color=quality_color,
            font=font(11, "bold"),
            width=92,
            anchor="e",
        )
        quality_widget.grid(row=0, column=4, rowspan=2, sticky="e", padx=(0, 8))
        self._row_cache[node_key] = {
            "row": row, "button": select_button, "checkbox": checkbox, "variable": checked_var,
            "binding": binding,
            "labels": (title_label, meta_label, latency_widget, quality_widget),
            "presentation": (node_key, title, meta_text, latency_label, latency_color, quality_badge, quality_color),
            "selected": selected, "enabled": self._enabled,
            "layout": (False, 680),  # Matches the initial wide-row geometry above.
        }
        cached = self._row_cache[node_key]
        row.bind("<Configure>", lambda event: self._layout_node_row(cached, event.width), add="+")
        self._layout_node_row(cached)

    def _layout_node_row(self, cached, width=None):
        """Keep long names and result badges readable, including narrow/high-DPI panes."""
        row = cached["row"]
        if width is None:
            width = row.winfo_width()
            parent = row.master
            while width <= 1 and parent is not None:
                width = parent.winfo_width()
                parent = getattr(parent, "master", None)
        scale = row._get_widget_scaling()
        width = round(width / scale)
        compact = width < 600
        title, detail, latency, quality = cached["labels"]
        controls = [cached["checkbox"], cached["button"]]
        if not compact:
            controls.extend((latency, quality))
        # Native font metrics can make controls slightly wider than CTk's
        # requested logical widths. Include grid padding and a rounding margin.
        padding = math.ceil(sum(control.winfo_reqwidth() for control in controls) / scale)
        padding += 36 if compact else 51
        wrap = max(1, min(680, width - padding))
        state = (compact, wrap)
        if cached.get("layout") == state:
            return
        previous = cached.get("layout")
        cached["layout"] = state
        title.configure(wraplength=wrap)
        detail.configure(wraplength=wrap)
        if previous is not None and previous[0] == compact:
            return
        title.grid(columnspan=3 if compact else 1)
        detail.grid(columnspan=3 if compact else 1)
        latency.configure(width=0 if compact else 58)
        quality.configure(width=0 if compact else 92)
        # At high widget scaling the detail column can be narrower than both
        # badges combined. Give the result line the full row, not just the
        # space remaining after the checkbox and action button.
        latency.grid(row=2 if compact else 0, column=0 if compact else 3,
                     columnspan=3 if compact else 1, rowspan=1 if compact else 2,
                     sticky="w" if compact else "e", padx=(7, 8), pady=(0, 6) if compact else 0)
        quality.grid(row=2 if compact else 0, column=3 if compact else 4,
                     columnspan=2 if compact else 1, rowspan=1 if compact else 2,
                     sticky="e", padx=(0, 8), pady=(0, 6) if compact else 0)

    def _reuse_row(self, presentation, *, relayout: bool):
        key, title, detail, latency, latency_color, quality, quality_color = presentation
        cached = self._row_cache[key]
        previous = cached["presentation"]
        title_label, detail_label, latency_label, quality_label = cached["labels"]
        if previous[1] != title:
            title_label.configure(text=title)
        if previous[2] != detail:
            detail_label.configure(text=detail)
        if previous[3:5] != (latency, latency_color):
            latency_label.configure(text=latency, text_color=latency_color)
        if previous[5:7] != (quality, quality_color):
            quality_label.configure(text=quality, text_color=quality_color)
        selected = key == self._selected_key
        if cached["selected"] != selected:
            cached["row"].configure(fg_color=COLORS["surface_alt"] if selected else COLORS["field_bg"])
            cached["button"].configure(
                text="已选" if selected else "选择",
                **_node_selection_button_style(selected),
            )
        if cached["enabled"] != self._enabled:
            state = "normal" if self._enabled else "disabled"
            cached["button"].configure(state=state)
            cached["checkbox"].configure(state=state)
        checked = key in self._checked_keys
        if bool(cached["variable"].get()) != checked:
            cached["variable"].set(checked)
        if previous[0] != key:
            binding, select, toggle = self._row_commands(key, cached["variable"])
            cached["button"].configure(command=select)
            cached["checkbox"].configure(command=toggle)
            cached["binding"] = binding
        cached.update(presentation=presentation, selected=selected, enabled=self._enabled)
        if relayout:
            cached["row"].pack(fill="x", padx=5, pady=(4, 0))
            self._visible_node_rows[key] = (cached["row"], cached["button"])
            self._visible_checkboxes[key] = (cached["checkbox"], cached["variable"])

    def _reuse_header(self, region: str, *, relayout: bool):
        header = self._header_cache[region]
        checked = sum(key in self._checked_keys for key in header["keys"])
        header["ok"], header["high"] = self._region_counts[region]
        header["label"].configure(text=self._group_header_text(
            region, header["total"], header["ok"], header["high"], checked,
        ))
        state = "normal" if self._enabled else "disabled"
        header["toggle"].configure(
            text="取消全选" if header["keys"] and checked == len(header["keys"]) else "全选本组",
            state=state,
        )
        if header.get("quality"):
            header["quality"].configure(state=state)
        if relayout:
            header["frame"].pack(fill="x", padx=5, pady=(6, 0))
            self._visible_group_headers.append(header)

    def _node_action_is_current(self, scope=None, keys=()) -> bool:
        if self.__dict__.get("_destroyed", False) or not self.__dict__.get("_enabled", True):
            return False
        if scope is not None and scope != self.__dict__.get("_node_scope_generation", 0):
            return False
        if keys:
            available = self.__dict__.get("_node_scope_keys")
            if available is None:
                available = {self._node_key(item) for item in self._nodes}
            # Reject the whole group instead of silently changing the batch
            # scope to its surviving subset.
            if any(key not in available for key in keys):
                return False
        return True

    def _select(self, node_key: str, *, scope=None):
        if not self._node_action_is_current(scope, (node_key,)):
            return
        previous_key = self._selected_key
        self._selected_key = node_key
        item = self.selected_item()
        self._update_visible_selection(previous_key, node_key)
        if item and self._on_select:
            self._on_select(item)

    def _update_visible_selection(self, previous_key: str, selected_key: str) -> None:
        if previous_key == selected_key:
            return
        for key in {str(previous_key or ""), str(selected_key or "")}:
            entry = getattr(self, "_visible_node_rows", {}).get(key)
            if not entry:
                continue
            row, button = entry
            selected = key == selected_key
            try:
                row.configure(fg_color=COLORS["surface_alt"] if selected else COLORS["field_bg"])
                button.configure(
                    text="已选" if selected else "选择",
                    **_node_selection_button_style(selected),
                )
                cached = getattr(self, "_row_cache", {}).get(key)
                if cached is not None:
                    cached["selected"] = selected
            except Exception:
                pass

    def _toggle_checkbox_from_control(self, node_key: str, variable, *, scope=None):
        # Scope/lifecycle validation must precede the Tcl variable read. A
        # queued native command can outlive its widget and Tk interpreter.
        if not self._node_action_is_current(scope, (node_key,)):
            return
        try:
            checked = bool(variable.get())
        except Exception:
            return
        self._toggle_checked(node_key, checked, scope=scope)

    def _toggle_checked(self, node_key: str, checked: bool, *, scope=None):
        if not self._node_action_is_current(scope, (node_key,)):
            return
        if checked:
            self._checked_keys.add(node_key)
        else:
            self._checked_keys.discard(node_key)
        self._update_scope_label()
        self._update_summary_label()
        self._update_group_headers()
        self._emit_scope_change()

    def _set_group_checked(self, keys, checked: bool, *, scope=None):
        keys = tuple(keys or ())
        if not keys or not self._node_action_is_current(scope, keys):
            return
        if checked:
            self._checked_keys.update(keys)
        else:
            for key in keys:
                self._checked_keys.discard(key)
        self._sync_visible_checkboxes()
        self._update_scope_label()
        self._update_summary_label()
        self._update_group_headers()
        self._emit_scope_change()

    def _toggle_group_checked(self, keys, *, scope=None):
        group_keys = tuple(keys or ())
        should_check = not group_keys or any(key not in self._checked_keys for key in group_keys)
        self._set_group_checked(group_keys, should_check, scope=scope)

    def _matching_keys(self):
        return self._node_scope_keys if self._filter_match_keys is None else self._filter_match_keys

    def _scope_action_is_current(self):
        # A pending search or an expired latency result can change both the
        # targets and the meaning of the toggle. Refresh before accepting it.
        if self._page_filter_state() == self._page_filter_snapshot:
            self.filtered_items()
            keys = self._matching_keys()
            if keys is self._page_match_snapshot or keys == self._page_match_snapshot:
                return True
        self._render_nodes()
        return False

    def _set_matching_checked(self, checked: bool | None = None):
        if not self._node_action_is_current():
            return
        if checked is None:
            if self._scope_action_is_current():
                self._toggle_group_checked(self._page_match_snapshot)
        else:
            keys = [self._node_key(item) for item in self.filtered_items()]
            self._set_group_checked(keys, checked)

    def _clear_checked(self):
        self._set_group_checked(tuple(self._checked_keys), False)

    def _test_scope(self):
        if not self._node_action_is_current() or not self._on_test_scope:
            return
        if not self._scope_action_is_current():
            return
        if self._checked_keys or (self._has_active_filters() and self._page_match_snapshot):
            self._on_test_scope()

    def _sync_visible_checkboxes(self):
        # Selection is already updated synchronously in _checked_keys. Only
        # expensive Tk traces/paint are batched; test scope remains complete.
        self._cancel_checkbox_sync()
        # Paint top-to-bottom, while retaining work from an interrupted earlier
        # selection rather than updating only the most recently changed group.
        pending = []
        for key, (_checkbox, variable) in tuple(self._visible_checkboxes.items()):
            try:
                if bool(variable.get()) != (key in self._checked_keys):
                    pending.append(key)
            except Exception:
                pass
        if pending:
            self._sync_checkbox_batch(pending, 0, self._checkbox_sync_generation)
        self._update_summary_label()

    def _cancel_checkbox_sync(self):
        self._checkbox_sync_generation = self.__dict__.get("_checkbox_sync_generation", 0) + 1
        token = self.__dict__.get("_checkbox_sync_after_id")
        if token is not None:
            try:
                self.after_cancel(token)
            except Exception:
                pass
        self._checkbox_sync_after_id = None

    def _sync_checkbox_batch(self, keys, start, generation):
        if generation != self._checkbox_sync_generation:
            return
        self._checkbox_sync_after_id = None
        if not is_active_tab(self):
            return
        deadline = time.perf_counter() + self.UI_BATCH_BUDGET_SECONDS
        end = start
        while end < len(keys) and end - start < self.REUSE_BATCH_SIZE:
            if generation != self._checkbox_sync_generation:
                return
            self._paint_checkbox(keys[end])
            end += 1
            if time.perf_counter() >= deadline:
                break
        if generation != self._checkbox_sync_generation:
            return
        if end < len(keys):
            try:
                self._checkbox_sync_after_id = self._schedule_idle_batch(
                    "_checkbox_sync_after_id", lambda: self._sync_checkbox_batch(keys, end, generation),
                )
            except Exception:
                self._checkbox_sync_after_id = None
                # Exceptional scheduling failure must not leave successful
                # logical selection looking only partially checked forever.
                for key in keys[end:]:
                    if generation != self._checkbox_sync_generation:
                        return
                    self._paint_checkbox(key)
        if self._checkbox_sync_after_id is None:
            self._update_summary_label()

    def _paint_checkbox(self, key):
        entry = self._visible_checkboxes.get(key)
        if entry:
            try:
                variable = entry[1]
                checked = key in self._checked_keys
                if bool(variable.get()) != checked:
                    variable.set(checked)
            except Exception:
                pass  # A cancelled render may already have destroyed this row.

    def _request_render_nodes(self, delay_ms: int = 60):
        self._cancel_pending_render()
        self._cancel_incremental_render()
        try:
            self._render_after_id = self.after(max(1, int(delay_ms)), self._render_nodes)
        except Exception:
            self._render_nodes()

    def _cancel_pending_render(self):
        if not self._render_after_id:
            return
        try:
            self.after_cancel(self._render_after_id)
        except Exception:
            pass
        self._render_after_id = None

    def _cancel_incremental_render(self):
        batch_after_id = getattr(self, "_render_batch_after_id", None)
        if batch_after_id or getattr(self, "_render_plan_pending", False):
            self._render_generation = int(getattr(self, "_render_generation", 0)) + 1
        if not batch_after_id:
            return
        try:
            self.after_cancel(batch_after_id)
        except Exception:
            pass
        self._render_batch_after_id = None

    def _update_scope_label(self):
        if not self._scope_label:
            return
        color = COLORS["accent"] if self._checked_keys else COLORS["warning"] if self._has_active_filters() else COLORS["muted_soft"]
        label = self.batch_scope_label()
        if self.__dict__.get("_scope_test_button") is not None:
            filtered = self._has_active_filters()
            checked = self._checked_keys
            keys = self._matching_keys() if filtered else self._node_scope_keys
            hidden = len(checked - keys) if filtered else 0
            if hidden:
                label += f" · 筛选外 {hidden} 个"
            match_button, clear_button = self._batch_buttons
            all_checked = bool(keys and keys <= checked)
            match_button.configure(text="取消匹配项" if all_checked and hidden else "全选匹配",
                                   state="normal" if self._enabled and keys and (not all_checked or hidden) else "disabled")
            clear_button.configure(state="normal" if self._enabled and checked else "disabled")
            show = bool(self._on_test_scope and (filtered or checked))
            self._scope_test_button.configure(text="快测勾选" if checked else "快测筛选",
                                              state="normal" if self._enabled and show and (checked or keys) else "disabled")
            if self._scope_test_visible != show:
                self._scope_test_visible = show
                self._apply_responsive_layout()
        self._scope_label.configure(text=label, text_color=color)

    def _update_summary_label(self, match_count: int | None = None, visible_count: int | None = None):
        if not self._summary_label:
            return
        if match_count is None:
            match_count = self._last_match_count
        total = len(self._nodes)
        ok_count = int(self._summary_counts.get("ok") or 0)
        measured_count = int(self._summary_counts.get("measured") or 0)
        pending_count = self._summary_counts.get("pending", total)
        unreachable_count = self._summary_counts.get("unreachable", 0)
        rejected_count = self._summary_counts.get("config_rejected", 0)
        cancelled_count = int(self._summary_counts.get("cancelled") or 0)
        incomplete_count = int(self._summary_counts.get("incomplete") or 0)
        expired_count = int(self._summary_counts.get("expired") or 0)
        quality_count = int(self._summary_counts.get("quality") or 0)
        high_quality_count = int(self._summary_counts.get("high_quality") or 0)
        cached_quality_count = int(self._summary_counts.get("cached_quality") or 0)
        checked_count = len(self._checked_keys)
        completed = total - pending_count
        parts = []
        if not total:
            parts.append("暂无节点")
        elif not measured_count:
            parts.append(f"{total} 个节点尚未测速")
            if not checked_count and match_count == total and self.__dict__.get("_on_test_scope"):
                parts.append("勾选节点后可单独快测")
        elif completed:
            parts.append(f"测速完成 {completed}/{total}")
        if completed and self._summary_counts.get("multi_server"):
            # Nodes with outstanding probes belong only in 待补测, even when
            # one of the other hosts already supplied a usable latency.
            mixed = self._summary_counts.get("mixed", 0)
            parts.append(f"全部可连 {completed - unreachable_count - mixed}")
            if mixed:
                parts.append(f"部分可连 {mixed}")
        elif completed:
            parts.append(f"可连 {ok_count}")
        if unreachable_count:
            parts.append(f"不可连 {unreachable_count}")
        if pending_count and measured_count:
            pending = f"待补测 {pending_count}"
            if cancelled_count or incomplete_count or expired_count:
                reasons = (("未测", total - measured_count), ("已取消", cancelled_count),
                           ("配置异常", rejected_count), ("未完成", incomplete_count - rejected_count),
                           ("已过期", expired_count))
                pending += "（" + "、".join(f"{label} {n}" for label, n in reasons if n > 0) + "）"
            parts.append(pending)
        if quality_count:
            parts.append(f"质量记录 {quality_count}")
        if high_quality_count:
            parts.append(f"高质 {high_quality_count}")
        if cached_quality_count:
            parts.append(f"质量缓存 {cached_quality_count}")
        if checked_count:
            parts.append(f"勾选 {checked_count}")
            if match_count != total:
                parts.append(f"匹配 {match_count}")
        if self._render_plan_pending:
            parts.append("正在加载节点列表")
        if self.__dict__.get("_checkbox_sync_after_id") is not None:
            parts.append("正在更新勾选显示")
        self._summary_label.configure(text="  ·  ".join(parts))

    def _group_header_text(self, region: str, total: int, ok_count: int, high_count: int, checked: int) -> str:
        reachable = "至少一台可连" if self._summary_counts.get("multi_server") else "可连"
        parts = [region or "其他", f"全组 {total} 个"]
        parts.extend(f"{name} {count}" for name, count in (
            (reachable, ok_count), ("高质", high_count), ("勾选", checked),
        ) if count)
        return " · ".join(parts)

    def _update_group_headers(self):
        alive_headers = []
        for header in self._visible_group_headers:
            label = header.get("label")
            try:
                if not label or not label.winfo_exists():
                    continue
                keys = tuple(header.get("keys") or ())
                checked = sum(1 for key in keys if key in self._checked_keys)
                label.configure(
                    text=self._group_header_text(
                        str(header.get("region") or ""),
                        int(header.get("total") or 0),
                        int(header.get("ok") or 0),
                        int(header.get("high") or 0),
                        checked,
                    )
                )
                toggle = header.get("toggle")
                if toggle:
                    toggle.configure(text="取消全选" if keys and checked == len(keys) else "全选本组")
                alive_headers.append(header)
            except Exception:
                continue
        self._visible_group_headers = alive_headers

    def _emit_scope_change(self):
        if not self._on_scope_change:
            return
        try:
            self._on_scope_change()
        except Exception:
            pass

    def _emit_group_quality(self, region: str, *, scope=None):
        if not self._node_action_is_current(scope):
            return
        if not self._on_group_quality:
            return
        items = tuple(self.group_items(region))
        if not items:
            return
        try:
            self._on_group_quality(str(region or "其他"), items)
        except Exception:
            pass

    def _filtered_nodes(self):
        self._ensure_temporal_metadata()
        query = self._search_text()
        mode = self._filter_combo.get() if self._filter_combo else "全部"
        if mode not in self.FILTER_OPTIONS:
            mode = "全部"
        region_filter = self._region_combo.get() if self._region_combo else self.REGION_ALL
        if not region_filter:
            region_filter = self.REGION_ALL
        quality_filter = self._quality_combo.get() if self._quality_combo else "全部质量"
        if quality_filter not in self.QUALITY_OPTIONS:
            quality_filter = "全部质量"
        cache_key = (self._metadata_version, query, mode, region_filter, quality_filter)
        if self._filter_cache_key == cache_key:
            return list(self._filter_cache_nodes)
        matches = []
        for item in self._nodes:
            meta = self._metadata_for(item)
            if region_filter and region_filter != self.REGION_ALL and self._node_region(item) != region_filter:
                continue
            latency_ok = bool(meta.get("latency_ok"))
            latency_measured = bool(meta.get("latency_measured"))
            latency_cancelled = bool(meta.get("latency_cancelled"))
            latency_expired = bool(meta.get("latency_expired"))
            if mode == "待补测" and not meta.get("latency_pending"):
                continue
            if mode == "可连" and not latency_ok:
                continue
            if mode == "不可连" and not meta.get("latency_unreachable"):
                continue
            if mode == "未测速" and latency_measured:
                continue
            if mode == "已取消" and not latency_cancelled:
                continue
            if mode == "未完成" and not meta.get("latency_incomplete"):
                continue
            if mode == "已过期" and not latency_expired:
                continue
            if not self._quality_matches(quality_filter, meta):
                continue
            if query and query not in self._search_blob(item):
                continue
            matches.append(item)
        self._filter_cache_key = cache_key
        self._filter_cache_nodes = tuple(matches)
        self._filter_match_keys = {self._node_key(item) for item in matches} if len(matches) < len(self._nodes) else None
        return matches

    def _empty_message(self, total: int, quality_count: int) -> str:
        if total <= 0:
            return "暂无节点，请先拉取订阅"
        if (getattr(self, "_filter_combo", None) and self._filter_combo.get() == "待补测"
                and self._summary_counts.get("pending") == 0):
            return "全部节点已测完，暂无待补测节点"
        mode = self._quality_combo.get() if self._quality_combo else "全部质量"
        if mode and mode != "全部质量" and quality_count <= 0:
            return "暂无质量结果，请先点击“IP 质量检测”"
        return "没有匹配的节点"

    def _search_text(self) -> str:
        if not self._search_entry:
            return ""
        return self._search_entry.get().strip().casefold()

    def _current_filtered_count(self) -> int:
        try:
            return len(self.filtered_items())
        except Exception:
            return int(self._last_match_count or 0)

    def _has_active_filters(self) -> bool:
        mode = self._filter_combo.get() if self._filter_combo else "全部"
        region_filter = self._region_combo.get() if self._region_combo else self.REGION_ALL
        quality_filter = self._quality_combo.get() if self._quality_combo else "全部质量"
        return bool(
            self._search_text()
            or mode != "全部"
            or (region_filter and region_filter != self.REGION_ALL)
            or quality_filter != "全部质量"
        )

    def _search_blob(self, item) -> str:
        return str(self._metadata_for(item).get("search_blob") or "")

    def _latency_for(self, item):
        return self._metadata_for(item).get("latency")

    def _quality_for(self, item):
        return self._metadata_for(item).get("quality")

    def _node_key(self, item) -> str:
        return str(self._metadata_for(item).get("key") or "")

    def _node_region(self, item) -> str:
        return str(self._metadata_for(item).get("region") or "其他")

    def _set_visible_rows_enabled(self, enabled: bool):
        if not self._list_frame:
            return
        state = "normal" if enabled else "disabled"
        controls = [entry[0] for entry in getattr(self, "_visible_checkboxes", {}).values()]
        controls.extend(entry[1] for entry in getattr(self, "_visible_node_rows", {}).values())
        for header in getattr(self, "_visible_group_headers", []):
            controls.extend(control for control in (header.get("quality"), header.get("toggle")) if control)
        for control in controls:
            try:
                control.configure(state=state)
            except Exception:
                pass
        for key in getattr(self, "_visible_node_rows", {}):
            cached = getattr(self, "_row_cache", {}).get(key)
            if cached is not None:
                cached["enabled"] = enabled

    def _metadata_for(self, item) -> dict:
        meta = self._node_meta.get(id(item))
        if meta is not None:
            return meta
        return self._build_item_metadata(item)

    def _build_node_metadata(self):
        now = time.time()
        next_expiry = None
        checked = self.__dict__.get("_metadata_checked_at")
        previous = self.__dict__.get("_node_meta", {}) if checked is not None and now >= checked else {}
        previous_by_slot = None
        self._node_meta = {}
        self._region_items = {}
        self._region_counts = {}
        counts = {
            "ok": 0,
            "mixed": 0,
            "measured": 0,
            "pending": 0,
            "unreachable": 0,
            "config_rejected": 0,
            "cancelled": 0,
            "incomplete": 0,
            "expired": 0,
            "quality": 0,
            "high_quality": 0,
            "cached_quality": 0,
        }
        for item in self._nodes:
            # A progress notification may re-sort the whole subscription
            # while only a few results changed. Retain at most one generation.
            stamp = self._metadata_stamp(item)
            meta = previous.get(id(item)) if stamp is not None else None
            if meta is None and stamp is not None and previous:
                # Revalidating a subscription can parse identical nodes into
                # new objects. Build this index only on an identity miss, not
                # for each in-place latency update. Include the source index
                # for duplicate keys, then check the entire stamp and expiry.
                if previous_by_slot is None:
                    previous_by_slot = {
                        old["stamp"][:3]: old for old in previous.values() if old.get("stamp") is not None
                    }
                meta = previous_by_slot.pop(stamp[:3], None)
            if (meta is None or meta.get("stamp") != stamp
                    or (meta["transition"] is not None and now >= meta["transition"])):
                meta = self._build_item_metadata(item)
                meta["stamp"] = stamp
                meta["transition"] = _latency_transition_at(meta.get("latency"), now)
            self._node_meta[id(item)] = meta
            region = meta["region"]
            self._region_items.setdefault(region, []).append(item)
            regional = self._region_counts.setdefault(region, [0, 0])
            if meta.get("latency_ok"):
                counts["ok"] += 1
                if meta.get("latency_mixed"):
                    counts["mixed"] += 1
                regional[0] += 1
            if meta.get("latency_measured"):
                counts["measured"] += 1
            if meta.get("latency_pending"):
                counts["pending"] += 1
            elif meta.get("latency_unreachable"):
                counts["unreachable"] += 1
            if meta.get("latency_multi_server"):
                counts["multi_server"] = True
            if meta.get("latency_cancelled"):
                counts["cancelled"] += 1
            if meta.get("latency_incomplete"):
                counts["incomplete"] += 1
                if meta.get("config_rejected"):
                    counts["config_rejected"] += 1
            if meta.get("latency_expired"):
                counts["expired"] += 1
            transition = meta["transition"]
            if transition is not None and (next_expiry is None or transition < next_expiry):
                next_expiry = transition
            if meta.get("quality_measured"):
                counts["quality"] += 1
            if meta.get("quality_ai_ok"):
                counts["high_quality"] += 1
                regional[1] += 1
            if meta.get("quality_cached"):
                counts["cached_quality"] += 1
        self._summary_counts = counts
        self._metadata_checked_at = now
        self._metadata_next_expiry = next_expiry
        self._metadata_version += 1
        self._invalidate_filter_cache()

    def _ensure_temporal_metadata(self):
        """Refresh on display/filter/activation, never poll a hidden tab."""
        checked = getattr(self, "_metadata_checked_at", None)
        if checked is None:
            return False
        now = time.time()
        deadline = getattr(self, "_metadata_next_expiry", None)
        if (deadline is not None and now >= deadline) or now < checked - 1:
            # Only tabs that supplied an explicit ranking mode own a sorted
            # list. Preserve caller order for a standalone, unranked picker.
            prefer_quality = self.__dict__.get("_prefer_quality_sort")
            if prefer_quality is not None:
                self._nodes = list(remote_proxy.sort_proxy_subscription_nodes(
                    self._nodes, self._latency_results, self._quality_results, prefer_quality,
                ))
            self._build_node_metadata()
            return True
        return False

    def _invalidate_filter_cache(self):
        self._filter_cache_key = None
        self._filter_cache_nodes = ()

    def _metadata_stamp(self, item):
        # Only parsed subscription items have an already validated key and
        # region. Ad-hoc entries must still be normalized on each refresh.
        key = getattr(item, "node_key", "")
        region = getattr(item, "region", "")
        if (not isinstance(key, str) or not key or not isinstance(region, str) or not region
                or type(item.index) is not int):
            return None
        node = item.node
        # The first three fields identify a slot across independent parses.
        return (
            key, region, item.index, str(node.get("name") or ""), str(node.get("type") or ""),
            str(node.get("server") or ""), str(node.get("port") or ""),
            _result_stamp(self._latency_results.get(key)), _result_stamp(self._quality_results.get(key)),
        )

    def _build_item_metadata(self, item) -> dict:
        from core import remote_proxy

        node = item.node
        try:
            node_key = remote_proxy.proxy_subscription_node_key(item)
        except Exception:
            node_key = f"invalid:{item.index}:{id(item)}"
        try:
            region = remote_proxy.proxy_subscription_node_region(item)
        except Exception:
            region = "其他"
        latency = self._latency_results.get(node_key)
        quality = self._quality_results.get(node_key)
        latency_invalid = remote_proxy.proxy_node_latency_invalid(latency)
        latency_fresh = not latency_invalid and remote_proxy.proxy_node_latency_fresh(latency)
        latency_cancelled = remote_proxy.proxy_node_latency_cancelled(latency)
        latency_incomplete = remote_proxy.proxy_node_latency_incomplete(latency)
        # One timestamp check for the row, labels, filters and summary. The
        # same decision drives the actual retry scope in subscription_view.
        latency_pending = remote_proxy.proxy_node_latency_needs_test(latency, fresh=latency_fresh)
        latency_ok = latency_fresh and remote_proxy.proxy_node_latency_ok(latency)
        latency_label = remote_proxy.proxy_node_latency_label(latency, fresh=latency_fresh)
        partial = remote_proxy.proxy_node_latency_partial_coverage(latency)
        # A finished multi-server check with at least one explicit failure
        # remains usable on its other hosts. It is not missing any probes.
        mixed = latency_ok and not latency_pending and remote_proxy.proxy_node_latency_partial_success(latency)
        if latency_fresh and partial:
            latency_incomplete = True
            latency_label += "\n部分未测"
        elif mixed:
            latency_label += "\n部分可连"
        latency_detail = remote_proxy.proxy_node_latency_detail(latency)
        quality_label = remote_proxy.proxy_node_quality_label(quality)
        quality_confidence = remote_proxy.proxy_node_quality_confidence(quality)
        quality_detail = remote_proxy.proxy_node_quality_detail(quality)
        quality_ip_type = remote_proxy.proxy_node_quality_ip_type(quality)
        quality_ip = remote_proxy.proxy_node_quality_ip(quality)
        quality_source_label = remote_proxy.proxy_node_quality_source_label(quality)
        quality_score = remote_proxy.proxy_node_quality_score(quality)
        quality_risk = remote_proxy.proxy_node_quality_risk_score(quality)
        quality_measured = remote_proxy.proxy_node_quality_measured(quality)
        quality_ai_ok = remote_proxy.proxy_node_quality_for_ai_proxy_ok(quality)
        quality_cached = remote_proxy.proxy_node_quality_cached(quality)
        quality_sources = remote_proxy.proxy_node_quality_sources(quality)
        quality_attempted_sources = remote_proxy.proxy_node_quality_attempted_sources(quality)
        quality_coverage_complete = remote_proxy.proxy_node_quality_coverage_complete(quality)
        static_parts = [
            str(item.index),
            str(node.get("name") or ""),
            str(node.get("type") or ""),
            str(node.get("server") or ""),
            region,
        ]
        search_parts = [
            *static_parts,
            latency_label,
            latency_detail,
            quality_label,
            quality_confidence,
            quality_detail,
            quality_ip_type,
            quality_ip,
            "缓存" if quality_cached else "",
        ]
        meta = {
            "key": node_key,
            "region": region,
            "search_static": " ".join(static_parts).casefold(),
            "search_blob": " ".join(part for part in search_parts if part).casefold(),
            "latency": latency,
            "latency_label": latency_label,
            "latency_detail": latency_detail,
            "latency_ok": latency_ok,
            "latency_mixed": mixed,
            "latency_pending": latency_pending,
            "latency_multi_server": partial or bool(getattr(latency, "server_results", ())),
            "latency_fresh": latency_fresh,
            "latency_unreachable": not latency_pending and not latency_ok,
            "latency_measured": latency is not None and not latency_invalid,
            "latency_cancelled": latency_cancelled,
            "latency_incomplete": latency_incomplete,
            "config_rejected": latency_incomplete and remote_proxy.proxy_node_latency_config_rejected(latency),
            "latency_expired": latency is not None and not latency_cancelled and not latency_incomplete and not latency_invalid and not latency_fresh,
            "quality": quality,
            "quality_label": quality_label,
            "quality_confidence": quality_confidence,
            "quality_detail": quality_detail,
            "quality_ip_type": quality_ip_type,
            "quality_ip": quality_ip,
            "quality_source_label": quality_source_label,
            "quality_measured": quality_measured,
            "quality_ai_ok": quality_ai_ok,
            "quality_cached": quality_cached,
            "quality_sources": quality_sources,
            "quality_attempted_sources": quality_attempted_sources,
            "quality_coverage_complete": quality_coverage_complete,
            "quality_score": quality_score,
            "quality_risk": quality_risk,
            "quality_label_text": quality_label.casefold(),
            "quality_ip_type_text": quality_ip_type.casefold(),
        }
        self._node_meta[id(item)] = meta
        return meta

    def _quality_summary_text(self, meta: dict) -> str:
        label = str(meta.get("quality_label") or "质量已测")
        score = int(meta.get("quality_score") or 0)
        risk = meta.get("quality_risk")
        ip = str(meta.get("quality_ip") or "")
        source = str(meta.get("quality_source_label") or "")
        parts = [f"{label} {score}"]
        if risk is not None:
            parts.append(f"风险{risk}%")
        confidence = str(meta.get("quality_confidence") or "")
        if confidence:
            parts.append(f"置信{confidence}")
        sources = tuple(meta.get("quality_sources") or ())
        attempted = tuple(meta.get("quality_attempted_sources") or ())
        if attempted:
            parts.append(f"源{len(sources)}/{len(attempted)}")
        if meta.get("quality_measured") and not meta.get("quality_coverage_complete"):
            parts.append("证据不完整")
        if ip:
            parts.append(ip)
        if source and source != "未标明检测源":
            parts.append(f"基于{source}")
        if meta.get("quality_cached"):
            parts.append("缓存")
        detail = self._compact_quality_detail(str(meta.get("quality_detail") or ""))
        if detail:
            parts.append(detail)
        return " ".join(parts)

    def _quality_badge_text(self, meta: dict) -> str:
        quality = meta.get("quality")
        if not quality:
            return "未测质量"
        label = str(meta.get("quality_label") or "质量")
        if not meta.get("quality_measured"):
            return label
        score = int(meta.get("quality_score") or 0)
        return f"{label} {score}"

    def _compact_quality_detail(self, detail: str) -> str:
        text = " ".join(str(detail or "").replace("；", " ").split())
        if not text:
            return ""
        if "缓存命中" in text:
            text = text.replace("缓存命中，跳过重复评测", "").strip()
        return text[:70] + ("..." if len(text) > 70 else "")

    def _latency_color(self, result, *, fresh=None) -> str:
        if remote_proxy.proxy_node_latency_incomplete(result):
            return COLORS["warning"]
        if fresh is None:
            fresh = remote_proxy.proxy_node_latency_fresh(result)
        if (remote_proxy.proxy_node_latency_cancelled(result) or remote_proxy.proxy_node_latency_invalid(result)
                or not fresh):
            return COLORS["muted_soft"]
        if remote_proxy.proxy_node_latency_partial_coverage(result):
            return COLORS["warning"]
        if remote_proxy.proxy_node_latency_ok(result):
            return COLORS["warning"] if remote_proxy.proxy_node_latency_partial_success(result) else COLORS["success"]
        if result is None:
            return COLORS["muted_soft"]
        return COLORS["danger"]

    def _quality_color(self, result) -> str:
        if not remote_proxy.proxy_node_quality_measured(result):
            if result and "解析失败" in remote_proxy.proxy_node_quality_label(result):
                return COLORS["danger"]
            return COLORS["muted_soft"]
        if remote_proxy.proxy_node_quality_for_ai_proxy_ok(result):
            return COLORS["success"]
        label = remote_proxy.proxy_node_quality_label(result)
        if any(marker in label for marker in ("代理", "机房", "高风险", "冲突")):
            return COLORS["danger"]
        if remote_proxy.proxy_node_quality_score(result) >= 65:
            return COLORS["warning"]
        return COLORS["muted"]

    def _quality_matches(self, mode: str, meta: dict) -> bool:
        if not mode or mode == "全部质量":
            return True
        measured = bool(meta.get("quality_measured"))
        if mode == "未测质量":
            return not measured
        if not measured:
            return False
        label_text = str(meta.get("quality_label_text") or "")
        ip_type_text = str(meta.get("quality_ip_type_text") or "")
        quality_score = int(meta.get("quality_score") or 0)
        risk = meta.get("quality_risk")
        if mode == "家宽高质":
            return bool(meta.get("quality_ai_ok"))
        if mode == "家宽/运营商":
            return any(marker in label_text or marker in ip_type_text for marker in ("家宽", "家庭", "住宅", "residential", "home", "broadband", "运营商/宽带"))
        if mode == "低风险":
            return quality_score >= 75 and (risk is None or risk <= 35)
        if mode == "机房/商宽":
            return any(marker in label_text or marker in ip_type_text for marker in ("机房", "idc", "hosting", "datacenter", "business", "商宽", "企业"))
        if mode == "代理风险":
            return quality_score <= 40 or any(
                marker in label_text or marker in ip_type_text
                for marker in ("代理", "vpn", "tor", "proxy", "匿名", "高风险", "冲突")
            )
        return True

    def _update_region_options(self):
        if not self._region_combo:
            return
        regions = self._region_items.keys()
        ordered = [region for region in remote_proxy.PROXY_REGION_ORDER if region in regions]
        ordered.extend(sorted(regions - set(ordered)))
        values = [self.REGION_ALL] + ordered
        current = self._region_combo.get() or self.REGION_ALL
        if values != self.__dict__.get("_region_choices"):
            self._region_combo.configure(values=values)
            self._region_choices = values
        if current not in values:
            self._region_combo.set(self.REGION_ALL)
