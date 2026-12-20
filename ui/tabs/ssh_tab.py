import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk
from core.lazy_imports import LazyAttribute, LazyModule
from core.proxy_update_result import ProxyUpdateResult, with_update_message
from ui import subscription_fetch, subscription_view
from ui.async_progress import CoalescedProgress
from ui.ssh_latency import SSHLatencyPlan
from ui.feedback import infer_feedback_severity, safe_feedback_text
from ui.proxy_node_draft import (
    discard_generated_node, forget_generated_node, has_manual_node_draft, remember_generated_node,
    switch_node_draft_source,
)
from ui.widgets.empty_state import EmptyState
from ui.widgets.toast import show_toast
from ui.dialogs.ssh_editor import SSHEditorDialog
from ui.dialogs.confirm_dialog import ConfirmDialog
from ui.tabs.tab_visibility import is_active_tab
from ui.ui_dispatch import dispatch_ui_callback
from ui.theme import COLORS, bind_wraplength, button_style, card_frame_kwargs, combo_style, font, input_style, recent_user_scroll, textbox_style
from ui.widgets.proxy_node_picker import ProxyNodePicker
from ui.widgets.action_group import wrap_action_group
from ui.subscription_health import cache_feedback, saved_cache_feedback, show_subscription_health
from ui.widgets.subscription_disclosure import SubscriptionDisclosure
from ui.widgets.service_route_overview import RuntimeRouteOverview


profile_manager = LazyModule("core.profile_manager")
network_diagnostic_settings = LazyModule("core.network_diagnostic_settings")
local_proxy = LazyModule("core.local_proxy")
remote_auto_continue = LazyModule("core.remote_auto_continue")
remote_git_login = LazyModule("core.remote_git_login")
remote_proxy = LazyModule("core.remote_proxy")
ssh_manager = LazyModule("core.ssh_manager")
sync_manager = LazyModule("core.sync_manager")
auto_continue_manager = LazyAttribute("core.auto_continue.manager", "auto_continue_manager")
training_prompt_template_by_key = LazyAttribute("models.auto_continue", "training_prompt_template_by_key")
SSH_TAB_STACK_MAX_WIDTH = 820
SSH_PROXY_FORM_STACK_MAX_WIDTH = 1000
SSH_NETWORK_TEST_SERVER_MAX_WORKERS = 4
NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL = "＋ 新建订阅"


def _ssh_tab_stacked(width: int) -> bool:
    """Return whether dense SSH controls need a vertical layout."""

    return int(width) <= SSH_TAB_STACK_MAX_WIDTH


def _ssh_proxy_form_stacked(width: int) -> bool:
    """Return whether the wider proxy deployment form must be stacked."""

    return int(width) <= SSH_PROXY_FORM_STACK_MAX_WIDTH


def _format_server_batch_item(server_name: str, result) -> str:
    text = str(result or "操作完成")
    if not text.startswith((f"{server_name}:", f"{server_name}：")):
        text = f"{server_name}: {text}"
    # Deployment can reuse the existing core via a typed automatic update.
    # Keep its outcome; a failed result may still mention a successful probe.
    return with_update_message(result, text) if isinstance(result, ProxyUpdateResult) else text


def _proxy_deployment_feedback(payload) -> tuple[str, str]:
    if not payload.get("ok"):
        return f"AI 代理部署失败: {payload.get('error') or '任务未完成'}", "error"
    batch = payload.get("result") or {}
    results = list(batch.get("results") or ())
    failures = list(batch.get("failures") or ())
    applied = 0
    warning = False
    failed = bool(failures)
    for result in results:
        if isinstance(result, ProxyUpdateResult):
            applied += result.applied
            warning = warning or result.warning or not result.applied
            failed = failed or result.outcome == "failed"
            continue
        # First-time deployment still has a legacy string contract. Require
        # evidence of both a committed deployment and successful validation;
        # unknown/retained text must never become a green completion notice.
        text = str(result)
        committed = "已部署到" in text or "已自动切换到" in text
        retained = any(marker in text for marker in (
            "未修改正式代理", "已保留当前运行节点", "已恢复更新前", "已恢复原节点", "跳过",
        ))
        severity = infer_feedback_severity(text)
        confirmed = committed and "验证通过" in text and not retained
        applied += confirmed
        warning = warning or not confirmed or severity in {"warning", "error"}
        failed = failed or (not confirmed and severity == "error")
    count = max(len(batch.get("server_names") or ()), len(results) + len(failures))
    if applied and applied < count:
        summary, severity = f"AI 代理部署部分完成（确认 {applied}/{count} 台）", "warning"
    elif applied:
        summary = f"AI 代理部署{'已应用，但需检查' if warning else '完成'}（{applied} 台）"
        severity = "warning" if warning else "success"
    else:
        summary, severity = "AI 代理部署未完成", "error" if failed else "warning"
    details = " | ".join(str(item) for item in (*results, *failures))
    return summary + (f": {details}" if details else "；未收到可确认的目标结果，请检查状态"), severity


def _proxy_probe_feedback(payload) -> tuple[str, str]:
    if not payload.get("ok"):
        return f"AI 代理连通性测试失败: {payload.get('error') or '任务未完成'}", "error"
    batch = payload.get("result") or {}
    results = list(batch.get("results") or ())
    failures = list(batch.get("failures") or ())
    names = set(batch.get("server_names") or ())
    count = max(len(names), len(results) + len(failures))
    # A status line from the old transport-only test is never proof that
    # all services responded as expected. Count each requested host once.
    healthy = len({
        result.server for result in results
        if isinstance(result, remote_proxy.RemoteAIServiceCheck) and result.server in names and result.passed
    })
    if failures and not results:
        summary, severity = "AI 代理连通性测试失败", "error"
    elif healthy and healthy == count:
        summary, severity = f"AI 服务预检通过（{healthy} 台）", "success"
    else:
        summary, severity = f"AI 服务预检需检查（通过 {healthy}/{count} 台）", "warning"
    summary += "。未使用账号，登录和长连接仍需单独确认。"
    details = " | ".join(str(item) for item in (*results, *failures))
    return summary + (details or "未得到有效测试结果，请重试。"), severity


def _run_parallel_server_actions(
    server_names,
    action,
    *,
    max_workers: int = SSH_NETWORK_TEST_SERVER_MAX_WORKERS,
):
    """Run read-only network checks concurrently while preserving UI order."""

    names = [str(name) for name in (server_names or ())]
    if not names:
        return []
    try:
        requested_workers = int(max_workers)
    except (TypeError, ValueError, OverflowError):
        requested_workers = SSH_NETWORK_TEST_SERVER_MAX_WORKERS
    worker_count = min(max(1, requested_workers), len(names))
    outcomes = [None] * len(names)
    futures = {}
    scheduler_error = None

    def collect(future):
        index = futures[future]
        try:
            outcomes[index] = (names[index], True, future.result())
        except Exception as exc:
            outcomes[index] = (names[index], False, exc)

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for index, server_name in enumerate(names):
                try:
                    futures[executor.submit(action, server_name)] = index
                except Exception as exc:
                    outcomes[index] = (server_name, False, exc)
            for future in as_completed(futures):
                collect(future)
    except Exception as exc:
        scheduler_error = exc

    # An interrupted completion iterator or a failed shutdown can leave
    # completed checks unreported. Recover them without repeating SSH work.
    for future, index in futures.items():
        if outcomes[index] is None and future.done():
            collect(future)
    for index, server_name in enumerate(names):
        if outcomes[index] is None:
            error = scheduler_error or RuntimeError("服务器检测任务调度未完成，请重试")
            outcomes[index] = (server_name, False, error)
    return outcomes


class SSHTab(ctk.CTkScrollableFrame):
    """Tab for managing SSH servers and syncing configs."""

    SERVER_RENDER_BATCH_SIZE = 1
    SERVER_RENDER_BATCH_DELAY_MS = 280
    INITIAL_REFRESH_DELAY_MS = 1150
    PROXY_PICKER_BUILD_DELAY_MS = 900
    PROXY_SAVED_SUBSCRIPTION_DELAY_MS = 1450
    REMOTE_AUTO_SECTION_DELAY_MS = 1850
    PROXY_STARTUP_REFRESH_DELAY_MS = 2500
    SCROLL_IDLE_BUILD_MS = 850
    SCROLL_RETRY_BUILD_MS = 260

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.configure(fg_color="transparent")
        self._ui_dispatch = self._resolve_ui_dispatch()
        self._cards_frame = None
        self._server_refresh_generation = 0
        self._server_render_after_id = None
        self._server_resume_render_after_id = None
        self._server_refresh_finish_after_id = None
        self._deferred_server_render_pending = False
        self._deferred_server_payload = None
        self._deferred_server_cards = None
        self._deferred_initial_refresh_pending = False
        self._initial_refresh_after_id = None
        self._server_profiles_loaded = False
        self._server_profiles = []
        self._server_profile_map = {}
        self._server_selection_vars = {}
        self._proxy_saved_subscription_after_id = None
        self._destroyed = False
        self._deployment_sections_frame = None
        self._deployment_sections_after_id = None
        self._deployment_sections_built = False
        self._deferred_deployment_sections_pending = False
        self._remote_auto_section_host = None
        self._remote_auto_section_after_id = None
        self._remote_auto_section_built = False
        self._deferred_remote_auto_section_pending = False
        self._sync_frame = None
        self._sync_kind_combo = None
        self._profile_combo = None
        self._remote_pull_type_combo = None
        self._remote_pull_combo = None
        self._remote_pull_hint = None
        self._remote_inspect_button = None
        self._remote_pull_button = None
        self._codex_wire_api_combo = None
        self._codex_wire_api_hint = None
        self._clear_api_combo = None
        self._target_summary_label = None
        self._target_hint_label = None
        self._sync_current_button = None
        self._sync_selected_button = None
        self._git_login_status_label = None
        self._sync_status_label = None
        self._ssh_busy = False
        self._remote_config_candidates = []
        self._remote_pull_options = {}
        self._remote_pull_all_label = "全部可拉取配置"
        self._remote_pull_server_name = None
        self._selected_server_names: set[str] = set()
        self._batch_target_label = None
        self._batch_select_all_button = None
        self._batch_clear_button = None
        self._proxy_subscription_entry = None
        self._proxy_subscription_profile_combo = None
        self._proxy_subscription_name_entry = None
        self._proxy_subscription_profile_save_button = None
        self._proxy_subscription_tags_button = None
        self._proxy_subscription_tags_dialog = None
        self._proxy_subscription_profile_reset_button = None
        self._proxy_subscription_profile_delete_button = None
        self._proxy_subscription_profile_options = {}
        self._proxy_subscription_profile_loading = False
        self._proxy_subscription_profile_edit_id = ""
        self._proxy_subscription_form_snapshot = None
        self._proxy_subscription_profile_new_mode_selected = False
        self._proxy_subscription_picker = None
        self._proxy_subscription_picker_host = None
        self._proxy_subscription_picker_after_id = None
        self._deferred_proxy_subscription_picker_pending = False
        self._proxy_fetch_button = None
        self._proxy_manual_hot_update_button = None
        self._proxy_use_node_button = None
        self._proxy_hot_update_button = None
        self._proxy_latency_button = None
        self._proxy_latency_all_button = None
        self._proxy_latency_missing_button = None
        self._proxy_quality_button = None
        self._proxy_quality_cancel_button = None
        self._proxy_quality_cancel_event = None
        self._proxy_latency_cancel_event = None
        self._proxy_latency_progress = None
        self._proxy_quality_settings_button = None
        self._proxy_ping0_button = None
        self._proxy_subscription_action_hint_label = None
        self._proxy_auto_refresh_var = ctk.BooleanVar(value=False)
        self._proxy_auto_refresh_check = None
        self._proxy_periodic_update_var = ctk.BooleanVar(value=False)
        self._proxy_periodic_update_check = None
        self._proxy_periodic_update_entry = None
        self._proxy_strict_privacy_var = ctk.BooleanVar(value=False)
        self._proxy_strict_privacy_check = None
        self._proxy_strict_privacy_explicit = False
        self._proxy_privacy_notice_label = None
        self._proxy_periodic_update_after_id = None
        self._proxy_periodic_update_deadline = None
        self._proxy_periodic_update_poll_after_id = None
        self._proxy_periodic_update_interval_saved = 60
        self._proxy_periodic_update_servers = ()
        self._proxy_periodic_update_running = False
        self._proxy_subscription_hot_update_lock_owned = False
        self._proxy_startup_refresh_after_id = None
        self._proxy_subscription_nodes = []
        self._proxy_subscription_options = {}
        self._proxy_latency_results = {}
        self._proxy_latency_server_count = 0
        self._proxy_latency_target_signature = None
        self._proxy_latency_target_generation = 0
        self._proxy_quality_results = {}
        self._proxy_prefer_quality_sort = False
        self._proxy_busy = False
        self._proxy_saved_subscription_loaded = False
        self._proxy_saved_subscription_load_generation = 0
        self._deferred_proxy_saved_subscription_pending = False
        self._proxy_node_text = None
        self._proxy_node_editor_expanded = False
        self._proxy_maintenance_expanded = False
        self._proxy_target_label = None
        self._proxy_cache_label = None
        self._proxy_selected_label = None
        self._proxy_load_file_button = None
        self._proxy_deploy_button = None
        self._proxy_inspect_button = None
        self._proxy_remote_core_button = None
        self._proxy_remote_test_button = None
        self._codex_diagnostic_button = None
        self._proxy_remote_stale_cleanup_button = None
        self._proxy_remote_cleanup_button = None
        self._proxy_status_label = None
        self._remote_pull_type_options = {
            "全部项目": "all",
            "仅 API": "api",
            "仅账号": "account",
            "仅 Claude": "claude",
            "仅 Codex": "codex",
        }
        self._remote_auto_provider_combo = None
        self._remote_auto_feature_label = None
        self._remote_auto_status_label = None
        self._remote_auto_buttons = []
        self._remote_auto_switches = []
        self._remote_auto_refreshing = False
        self._remote_auto_continue_var = ctk.BooleanVar(value=False)
        self._remote_git_snapshot_var = ctk.BooleanVar(value=False)
        self._remote_git_snapshot_on_start_var = ctk.BooleanVar(value=False)
        self._remote_git_snapshot_on_recovery_var = ctk.BooleanVar(value=False)
        self._remote_git_auto_push_var = ctk.BooleanVar(value=False)
        self._remote_training_auto_continue_var = ctk.BooleanVar(value=False)
        self._remote_error_recovery_var = ctk.BooleanVar(value=False)
        self._remote_permission_auto_approve_var = ctk.BooleanVar(value=False)
        self._remote_permission_auto_approve_switch = None
        self._remote_git_snapshot_on_start_switch = None
        self._remote_git_snapshot_on_recovery_switch = None
        self._remote_git_auto_push_switch = None
        self._remote_auto_last_statuses = {}
        self._remote_auto_last_payload = None
        self._remote_auto_busy = False
        self._sync_kind_options = {
            "Claude API": "claude_api",
            "Claude 账号": "claude_account",
            "Codex API": "codex_api",
            "Codex 账号": "codex_account",
        }
        self._remote_auto_options = {
            "Claude": "claude",
            "Codex": "codex",
            "Claude + Codex": "all",
        }
        self._codex_wire_api_options = {
            "远端自测选择": "auto",
            "使用本地配置": "profile",
            "强制 responses": "responses",
        }
        self._clear_api_options = {
            "Claude + Codex": "all",
            "Claude API": "claude",
            "Codex API": "codex",
        }
        self._responsive_after_id = None
        self._responsive_state = None
        self._proxy_grid_layout = None
        self._remote_auto_action_bar = None
        self._remote_switch_frame = None
        self._remote_switch_layout = None
        self._build_ui()

    def _build_ui(self):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(14, 8))

        title_area = ctk.CTkFrame(header, width=1, fg_color="transparent")
        title_area.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(
            title_area,
            text="SSH 服务器",
            text_color=COLORS["text"],
            font=font(20, "bold"),
        ).pack(anchor="w")
        subtitle_label = ctk.CTkLabel(
            title_area,
            text="管理远端连接，把 API、账号、Git 登录、AI 代理和自动续跑部署到 SSH 环境。",
            text_color=COLORS["muted"],
            font=font(12),
            width=1,
            anchor="w",
            justify="left",
        )
        subtitle_label.pack(anchor="w", fill="x", pady=(2, 0))
        bind_wraplength(title_area, subtitle_label, padding=20, max_width=760)

        new_server_button = ctk.CTkButton(
            header,
            text="+ 新建服务器",
            width=126,
            command=self._create_server,
            **button_style("primary"),
        )
        self._bind_compact_header(header, title_area, new_server_button)

        self._workflow_hint = ctk.CTkLabel(
            self,
            text="使用顺序：勾选服务器 → 同步 API / 账号 / Git 登录 → 按需部署代理与自动续跑",
            fg_color=COLORS["surface_alt"],
            text_color=COLORS["muted"],
            corner_radius=6,
            font=font(12),
            width=1,
            height=28,
            padx=10,
            pady=6,
            anchor="w",
            justify="left",
        )
        self._workflow_hint.pack(fill="x", padx=14, pady=(0, 10))
        bind_wraplength(self, self._workflow_hint, padding=52, min_width=80)

        self._cards_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._cards_frame.pack(fill="x", padx=14, pady=(0, 8))

        sync_header = ctk.CTkFrame(self, fg_color="transparent")
        sync_header.pack(fill="x", padx=14, pady=(8, 5))
        sync_title_area = ctk.CTkFrame(sync_header, width=1, fg_color="transparent")
        ctk.CTkLabel(
            sync_title_area,
            text="配置同步",
            text_color=COLORS["text"],
            font=font(16, "bold"),
        ).pack(anchor="w")
        self._batch_target_label = ctk.CTkLabel(
            sync_title_area,
            text="目标: 未勾选服务器",
            text_color=COLORS["warning"],
            font=font(12, "bold"),
            width=1,
            anchor="w",
            justify="left",
        )
        self._batch_target_label.pack(fill="x")
        bind_wraplength(sync_title_area, self._batch_target_label, padding=0, min_width=80)
        sync_header_actions = ctk.CTkFrame(sync_header, width=1, height=1, fg_color="transparent")
        self._batch_select_all_button = ctk.CTkButton(
            sync_header_actions,
            text="全选目标",
            width=86,
            command=self._select_all_batch_servers,
            **button_style("secondary", compact=True),
        )
        self._batch_select_all_button.pack(side="right", padx=(6, 0))
        self._batch_clear_button = ctk.CTkButton(
            sync_header_actions,
            text="清空目标",
            width=78,
            command=self._clear_batch_servers,
            **button_style("secondary", compact=True),
        )
        self._batch_clear_button.pack(side="right")
        self._bind_compact_header(sync_header, sync_title_area, sync_header_actions)

        self._sync_frame = ctk.CTkFrame(self, **card_frame_kwargs())
        self._sync_frame.pack(fill="x", padx=14, pady=(0, 12))

        # Sync controls
        self._sync_controls = ctk.CTkFrame(self._sync_frame, fg_color="transparent")
        self._sync_controls.pack(fill="x", padx=14, pady=14)
        sync_controls = self._sync_controls
        self._sync_controls.grid_columnconfigure(1, weight=1, minsize=190)
        self._sync_controls.grid_columnconfigure(2, weight=2, minsize=240)
        self._sync_controls.grid_columnconfigure(3, weight=0, minsize=240)

        self._target_summary_label = ctk.CTkLabel(
            self._sync_controls,
            text="未选择目标服务器",
            text_color=COLORS["warning"],
            font=font(13, "bold"),
            width=1,
            anchor="w",
            justify="left",
        )
        self._target_summary_label.grid(row=0, column=0, columnspan=4, sticky="ew")
        bind_wraplength(self._sync_controls, self._target_summary_label, padding=0, min_width=80)
        self._target_hint_label = ctk.CTkLabel(
            self._sync_controls,
            text="在上方服务器卡片勾选目标。选 1 台就是单台操作，选多台就是批量；远端拉取、Git 检查/导入和远端自动续跑需要刚好选 1 台。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._target_hint_label.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        bind_wraplength(self._sync_controls, self._target_hint_label, padding=20)

        self._push_content_label = ctk.CTkLabel(
            sync_controls,
            text="推送内容",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._push_content_label.grid(row=2, column=0, sticky="w", pady=(12, 0))
        self._sync_kind_combo = ctk.CTkComboBox(
            sync_controls,
            values=list(self._sync_kind_options.keys()),
            width=132,
            command=lambda _value: self._on_sync_kind_change(),
            **combo_style(),
        )
        self._sync_kind_combo.grid(row=2, column=1, sticky="w", padx=(8, 12), pady=(12, 0))
        self._sync_kind_combo.set("Claude API")

        self._profile_combo = ctk.CTkComboBox(
            sync_controls,
            values=["(无)"],
            width=220,
            **combo_style(),
        )
        self._profile_combo.grid(row=2, column=2, sticky="ew", padx=(0, 8), pady=(12, 0))

        self._push_button_frame = ctk.CTkFrame(sync_controls, width=1, height=1, fg_color="transparent")
        self._push_button_frame.grid(row=2, column=3, sticky="e", pady=(12, 0))
        self._sync_current_button = ctk.CTkButton(
            self._push_button_frame,
            text="推送当前生效",
            width=132,
            command=self._sync_current,
            **button_style("primary", compact=True),
        )
        self._sync_current_button.pack(side="left", padx=(0, 6))
        self._sync_selected_button = ctk.CTkButton(
            self._push_button_frame,
            text="推送所选配置",
            width=132,
            command=self._sync_selected,
            **button_style("primary", compact=True),
        )
        self._sync_selected_button.pack(side="left")

        self._remote_pull_label = ctk.CTkLabel(
            sync_controls,
            text="远端拉取",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._remote_pull_label.grid(row=3, column=0, sticky="w", pady=(10, 0))
        self._remote_pull_type_combo = ctk.CTkComboBox(
            sync_controls,
            values=list(self._remote_pull_type_options.keys()),
            width=132,
            command=lambda _value: self._refresh_remote_pull_combo(),
            state="disabled",
            **combo_style(),
        )
        self._remote_pull_type_combo.grid(row=3, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._remote_pull_type_combo.set("全部项目")
        self._remote_pull_combo = ctk.CTkComboBox(
            sync_controls,
            values=["请先读取远端配置"],
            width=220,
            state="disabled",
            **combo_style(),
        )
        self._remote_pull_combo.grid(row=3, column=2, sticky="ew", padx=(0, 8), pady=(10, 0))
        self._remote_pull_combo.set("请先读取远端配置")
        self._remote_pull_button_frame = ctk.CTkFrame(sync_controls, width=1, height=1, fg_color="transparent")
        self._remote_pull_button_frame.grid(row=3, column=3, sticky="e", pady=(10, 0))
        self._remote_inspect_button = ctk.CTkButton(
            self._remote_pull_button_frame,
            text="读取目标",
            width=86,
            command=self._inspect_remote_configs,
            **button_style("secondary", compact=True),
        )
        self._remote_inspect_button.pack(side="left", padx=(0, 6))
        self._remote_pull_button = ctk.CTkButton(
            self._remote_pull_button_frame,
            text="拉取到本机",
            width=86,
            command=self._pull_from_server,
            state="disabled",
            **button_style("accent", compact=True),
        )
        self._remote_pull_button.pack(side="left")
        self._remote_pull_hint = ctk.CTkLabel(
            sync_controls,
            text="需要刚好勾选 1 台目标后读取；读取实际存在的配置，再按 API/账号或 Claude/Codex 过滤。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._remote_pull_hint.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        bind_wraplength(sync_controls, self._remote_pull_hint, padding=20)

        self._codex_wire_api_label = ctk.CTkLabel(
            sync_controls,
            text="Codex Wire API",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._codex_wire_api_label.grid(row=5, column=0, sticky="w", pady=(10, 0))
        self._codex_wire_api_combo = ctk.CTkComboBox(
            sync_controls,
            values=list(self._codex_wire_api_options.keys()),
            width=160,
            **combo_style(),
        )
        self._codex_wire_api_combo.grid(row=5, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._codex_wire_api_combo.set("远端自测选择")
        self._codex_wire_api_hint = ctk.CTkLabel(
            sync_controls,
            text="推送 Codex API 时生效；远端自测会在服务器上各跑 3 次并回写最稳选项",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._codex_wire_api_hint.grid(row=5, column=2, columnspan=2, sticky="ew", pady=(10, 0))
        bind_wraplength(sync_controls, self._codex_wire_api_hint, padding=20)

        self._clear_api_label = ctk.CTkLabel(
            sync_controls,
            text="远端清理",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._clear_api_label.grid(row=6, column=0, sticky="w", pady=(10, 0))
        self._clear_api_combo = ctk.CTkComboBox(
            sync_controls,
            values=list(self._clear_api_options.keys()),
            width=160,
            **combo_style(),
        )
        self._clear_api_combo.grid(row=6, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._clear_api_combo.set("Claude + Codex")
        self._clear_api_hint = ctk.CTkLabel(
            sync_controls,
            text="移除服务器当前 API Key/Token、Base URL 覆盖和本工具写入的相关远端环境变量。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._clear_api_hint.grid(row=6, column=2, sticky="ew", pady=(10, 0))
        bind_wraplength(sync_controls, self._clear_api_hint, padding=20)
        self._clear_api_button = ctk.CTkButton(
            sync_controls,
            text="清除远端 API",
            width=126,
            command=self._clear_remote_api_info,
            **button_style("danger"),
        )
        self._clear_api_button.grid(row=6, column=3, sticky="e", pady=(10, 0))

        self._git_login_label = ctk.CTkLabel(
            sync_controls,
            text="Git 登录",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._git_login_label.grid(row=7, column=0, sticky="w", pady=(10, 0))
        self._git_login_status_label = ctk.CTkLabel(
            sync_controls,
            text="检查/从 SSH 导入需要刚好勾选 1 台；同步到 SSH 使用所有已勾选目标。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._git_login_status_label.grid(row=7, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(10, 0))
        bind_wraplength(sync_controls, self._git_login_status_label, padding=20)
        self._git_button_frame = ctk.CTkFrame(sync_controls, width=1, height=1, fg_color="transparent")
        self._git_button_frame.grid(row=7, column=3, sticky="e", pady=(10, 0))
        ctk.CTkButton(
            self._git_button_frame,
            text="检查",
            width=58,
            command=self._inspect_git_login,
            **button_style("secondary", compact=True),
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            self._git_button_frame,
            text="同步到 SSH",
            width=84,
            command=self._sync_git_login,
            **button_style("accent", compact=True),
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            self._git_button_frame,
            text="从 SSH 导入",
            width=86,
            command=self._import_git_login,
            **button_style("secondary", compact=True),
        ).pack(side="left")

        self._sync_action_groups = tuple(
            (frame, tuple(frame.pack_slaves()), columns)
            for frame, columns in ((self._push_button_frame, 2),
                                   (self._remote_pull_button_frame, 2), (self._git_button_frame, 3))
        )

        self._sync_status_label = ctk.CTkLabel(
            sync_controls,
            text="就绪",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._sync_status_label.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        bind_wraplength(sync_controls, self._sync_status_label, padding=20)

        self.bind("<Configure>", self._schedule_responsive_layout, add="+")
        self._schedule_responsive_layout(delay_ms=0)
        self._install_deployment_sections_placeholder()
        self._initial_refresh_after_id = self.after(self.INITIAL_REFRESH_DELAY_MS, self.refresh)

    def _logical_layout_width(self) -> int:
        width = self.winfo_width()
        try:
            scaling = float(self._get_widget_scaling())
        except (AttributeError, TypeError, ValueError):
            scaling = 1.0
        return max(1, round(width / scaling)) if scaling > 0 else max(1, width)

    @staticmethod
    def _bind_compact_header(header, title_area, actions) -> None:
        """Give a title/description the full row before its actions squeeze it."""
        title_area.pack_forget()
        actions.pack_forget()
        previous = None

        def layout(event=None):
            nonlocal previous
            width = (event.width if event else header.winfo_width()) / header._get_widget_scaling()
            narrow = width < 560
            if narrow == previous:
                return
            previous = narrow
            header.grid_columnconfigure(0, weight=1)
            header.grid_columnconfigure(1, weight=0)
            title_area.grid(row=0, column=0, sticky="ew")
            actions.grid(row=1 if narrow else 0, column=0 if narrow else 1,
                         sticky="w" if narrow else "e", padx=0 if narrow else (12, 0),
                         pady=(6, 0) if narrow else 0)

        header.bind("<Configure>", layout, add="+")
        layout()

    @staticmethod
    def _grid_action_buttons(frame, buttons, columns) -> None:
        # Tk prohibits grid while any sibling still uses pack. Detach the
        # whole group before placing its first button in the new manager.
        for button in buttons:
            button.pack_forget()
        for column in range(len(buttons)):
            frame.grid_columnconfigure(column, weight=1 if column < columns else 0,
                                       minsize=0, uniform="ssh-actions" if column < columns else "")
        for index, button in enumerate(buttons):
            button.grid(row=index // columns, column=index % columns, sticky="ew",
                        padx=(0, 6) if index % columns < columns - 1 else 0,
                        pady=(0, 5) if index + columns < len(buttons) else 0)

    @staticmethod
    def _bind_server_card_layout(row, target, status, text_area, actions) -> None:
        # Geometry-only: selection variables, connection callbacks and enabled
        # states stay on the original widgets through every resize.
        binder = getattr(row, "bind", None)
        if not callable(binder):
            return
        buttons = tuple(actions.pack_slaves())
        previous = None

        def layout(event=None):
            nonlocal previous
            width = (event.width if event else row.winfo_width()) / row._get_widget_scaling()
            narrow = width < 600
            columns = 3 if width >= 240 else 2 if width >= 160 else 1
            state = (narrow, columns)
            if state == previous:
                return
            previous = state
            for column in range(4):
                row.grid_columnconfigure(column, weight=1 if column == (2 if not narrow else 3) else 0,
                                         minsize=0)
            target.grid(row=0, column=0, rowspan=1 if narrow else 2, sticky="w", padx=(0, 8))
            status.grid(row=0, column=1, rowspan=1 if narrow else 2, sticky="w", padx=(0, 8))
            text_area.grid(row=1 if narrow else 0, column=0 if narrow else 2,
                           rowspan=1 if narrow else 2, columnspan=4 if narrow else 1,
                           sticky="ew", padx=0, pady=(6, 0) if narrow else 0)
            actions.grid(row=2 if narrow else 0, column=0 if narrow else 3,
                         rowspan=1 if narrow else 2, columnspan=4 if narrow else 1,
                         sticky="ew" if narrow else "e", padx=0 if narrow else (10, 0),
                         pady=(6, 0) if narrow else 0)
            SSHTab._grid_action_buttons(actions, buttons, columns)

        binder("<Configure>", layout, add="+")
        layout()

    def _schedule_responsive_layout(self, _event=None, delay_ms: int = 20) -> None:
        if self._destroyed or self._responsive_after_id is not None:
            return

        def apply_layout():
            self._responsive_after_id = None
            if not self._destroyed:
                self._apply_responsive_layout()

        try:
            self._responsive_after_id = self.after_idle(apply_layout) if delay_ms <= 0 else self.after(delay_ms, apply_layout)
        except Exception:
            self._responsive_after_id = None

    def _apply_responsive_layout(self) -> None:
        logical_width = self._logical_layout_width()
        stacked = _ssh_tab_stacked(logical_width)
        proxy_stacked = _ssh_proxy_form_stacked(logical_width)
        ultra_narrow = logical_width <= 420
        responsive_state = (stacked, proxy_stacked, ultra_narrow)
        if responsive_state == self._responsive_state:
            return
        self._responsive_state = responsive_state
        for frame, buttons, columns in getattr(self, "_sync_action_groups", ()):
            self._grid_action_buttons(frame, buttons, 1 if ultra_narrow else columns)

        widgets = (
            self._target_summary_label,
            self._target_hint_label,
            self._push_content_label,
            self._sync_kind_combo,
            self._profile_combo,
            self._push_button_frame,
            self._remote_pull_label,
            self._remote_pull_type_combo,
            self._remote_pull_combo,
            self._remote_pull_button_frame,
            self._remote_pull_hint,
            self._codex_wire_api_label,
            self._codex_wire_api_combo,
            self._codex_wire_api_hint,
            self._clear_api_label,
            self._clear_api_combo,
            self._clear_api_hint,
            self._clear_api_button,
            self._git_login_label,
            self._git_login_status_label,
            self._git_button_frame,
            self._sync_status_label,
        )
        for widget in widgets:
            widget.grid_forget()
        for column in range(4):
            self._sync_controls.grid_columnconfigure(column, weight=0, minsize=0, uniform="")

        if stacked:
            self._sync_controls.grid_columnconfigure(0, weight=0)
            self._sync_controls.grid_columnconfigure(1, weight=1)
            self._target_summary_label.grid(row=0, column=0, columnspan=2, sticky="ew")
            self._target_hint_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            self._push_content_label.grid(row=2, column=0, sticky="w", pady=(12, 0))
            self._sync_kind_combo.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(12, 0))
            self._profile_combo.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._push_button_frame.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._remote_pull_label.grid(row=5, column=0, sticky="w", pady=(12, 0))
            self._remote_pull_type_combo.grid(row=5, column=1, sticky="ew", padx=(8, 0), pady=(12, 0))
            self._remote_pull_combo.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._remote_pull_button_frame.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._remote_pull_hint.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._codex_wire_api_label.grid(row=9, column=0, sticky="w", pady=(12, 0))
            self._codex_wire_api_combo.grid(row=9, column=1, sticky="ew", padx=(8, 0), pady=(12, 0))
            self._codex_wire_api_hint.grid(row=10, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._clear_api_label.grid(row=11, column=0, sticky="w", pady=(12, 0))
            self._clear_api_combo.grid(row=11, column=1, sticky="ew", padx=(8, 0), pady=(12, 0))
            self._clear_api_hint.grid(row=12, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._clear_api_button.grid(row=13, column=0, columnspan=2, sticky="w", pady=(8, 0))
            self._git_login_label.grid(row=14, column=0, columnspan=2, sticky="w", pady=(12, 0))
            self._git_login_status_label.grid(row=15, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            self._git_button_frame.grid(row=16, column=0, columnspan=2, sticky="ew", pady=(8, 0))
            self._sync_status_label.grid(row=17, column=0, columnspan=2, sticky="ew", pady=(10, 0))
            if ultra_narrow:
                self._sync_controls.grid_columnconfigure(0, weight=1)
                self._sync_controls.grid_columnconfigure(1, weight=0)
                # Even a 160px combo plus its label cannot share a row when
                # high widget scaling leaves only ~240 logical pixels.
                for row, widget in enumerate(widgets):
                    widget.grid(row=row, column=0, columnspan=2, sticky="ew", padx=0,
                                pady=0 if row == 0 else (6, 0))
            self._apply_deployment_responsive_layout(stacked=True)
            return

        self._sync_controls.grid_columnconfigure(1, weight=1, minsize=190)
        self._sync_controls.grid_columnconfigure(2, weight=2, minsize=240)
        self._sync_controls.grid_columnconfigure(3, weight=0, minsize=240)
        self._target_summary_label.grid(row=0, column=0, columnspan=4, sticky="ew")
        self._target_hint_label.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self._push_content_label.grid(row=2, column=0, sticky="w", pady=(12, 0))
        self._sync_kind_combo.grid(row=2, column=1, sticky="w", padx=(8, 12), pady=(12, 0))
        self._profile_combo.grid(row=2, column=2, sticky="ew", padx=(0, 8), pady=(12, 0))
        self._push_button_frame.grid(row=2, column=3, sticky="e", pady=(12, 0))
        self._remote_pull_label.grid(row=3, column=0, sticky="w", pady=(10, 0))
        self._remote_pull_type_combo.grid(row=3, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._remote_pull_combo.grid(row=3, column=2, sticky="ew", padx=(0, 8), pady=(10, 0))
        self._remote_pull_button_frame.grid(row=3, column=3, sticky="e", pady=(10, 0))
        self._remote_pull_hint.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        self._codex_wire_api_label.grid(row=5, column=0, sticky="w", pady=(10, 0))
        self._codex_wire_api_combo.grid(row=5, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._codex_wire_api_hint.grid(row=5, column=2, columnspan=2, sticky="ew", pady=(10, 0))
        self._clear_api_label.grid(row=6, column=0, sticky="w", pady=(10, 0))
        self._clear_api_combo.grid(row=6, column=1, sticky="w", padx=(8, 12), pady=(10, 0))
        self._clear_api_hint.grid(row=6, column=2, sticky="ew", pady=(10, 0))
        self._clear_api_button.grid(row=6, column=3, sticky="e", pady=(10, 0))
        self._git_login_label.grid(row=7, column=0, sticky="w", pady=(10, 0))
        self._git_login_status_label.grid(row=7, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(10, 0))
        self._git_button_frame.grid(row=7, column=3, sticky="e", pady=(10, 0))
        self._sync_status_label.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self._apply_deployment_responsive_layout(stacked=proxy_stacked)

    @staticmethod
    def _capture_grid_layout(frame) -> tuple[tuple[object, dict], ...]:
        layout = []
        for widget in frame.grid_slaves():
            info = dict(widget.grid_info())
            info.pop("in", None)
            if isinstance(widget, ctk.CTkBaseClass):
                # Tk reports physical padding, but CTk.grid expects logical
                # padding and scales it again. Prefer the original arguments
                # (also avoiding rounding loss at fractional DPI settings).
                call = getattr(widget, "_last_geometry_manager_call", None) or {}
                original = call.get("kwargs", {}) if getattr(call.get("function"), "__name__", "") in {
                    "grid", "grid_configure",
                } else {}
                scale = widget._get_widget_scaling()
                for key in ("padx", "pady"):
                    if key in original:
                        info[key] = original[key]
                    elif key in info and scale > 0:
                        value = info[key]
                        info[key] = (tuple(float(part) / scale for part in value)
                                     if isinstance(value, (tuple, list)) else float(value) / scale)
            layout.append((widget, info))
        return tuple(
            sorted(
                layout,
                key=lambda item: (int(item[1].get("row", 0)), int(item[1].get("column", 0))),
            )
        )

    @staticmethod
    def _restore_grid_layout(frame, layout: tuple[tuple[object, dict], ...], column_count: int) -> None:
        for widget, _info in layout:
            widget.grid_forget()
        for column in range(column_count):
            frame.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
        for widget, info in layout:
            widget.grid(**info)

    def _apply_deployment_responsive_layout(self, stacked: bool) -> None:
        layout = self._proxy_grid_layout
        proxy_controls = getattr(self, "_proxy_controls", None)
        if layout and proxy_controls is not None:
            if stacked:
                for widget, _info in layout:
                    widget.grid_forget()
                for column in range(4):
                    proxy_controls.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
                proxy_controls.grid_columnconfigure(0, weight=1)
                for row, (widget, _info) in enumerate(layout):
                    widget.grid(row=row, column=0, sticky="ew", padx=0, pady=(6, 0))
            else:
                self._restore_grid_layout(proxy_controls, layout, 4)
                proxy_controls.grid_columnconfigure(1, weight=1, minsize=260)
                proxy_controls.grid_columnconfigure(2, weight=1, minsize=220)
                proxy_controls.grid_columnconfigure(3, weight=0, minsize=190)
            disclosure = getattr(self, "_subscription_disclosure", None)
            if disclosure is not None:
                disclosure.reflow()

        proxy_header = getattr(self, "_proxy_header", None)
        if proxy_header is not None:
            for widget in (
                self._proxy_header_title,
                self._proxy_header_subtitle,
                self._proxy_header_spacer,
                self._proxy_target_label,
            ):
                widget.pack_forget()
            if stacked:
                self._proxy_header_title.pack(anchor="w")
                self._proxy_header_subtitle.pack(fill="x", pady=(3, 0))
                self._proxy_target_label.pack(anchor="w", pady=(5, 0))
            else:
                self._proxy_header_title.pack(side="left")
                self._proxy_header_subtitle.pack(side="left", padx=(10, 0))
                self._proxy_header_spacer.pack(side="left", fill="x", expand=True)
                self._proxy_target_label.pack(side="right")

        auto_header = getattr(self, "_remote_auto_header", None)
        if auto_header is not None:
            self._remote_auto_header_title.pack_forget()
            self._remote_auto_header_subtitle.pack_forget()
            if stacked:
                self._remote_auto_header_title.pack(anchor="w")
                self._remote_auto_header_subtitle.pack(fill="x", pady=(3, 0))
            else:
                self._remote_auto_header_title.pack(side="left")
                self._remote_auto_header_subtitle.pack(side="left", padx=(10, 0))

        action_bar = self._remote_auto_action_bar
        if action_bar is not None:
            columns = 2 if stacked else 6
            for column in range(6):
                action_bar.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
            for column in range(columns):
                action_bar.grid_columnconfigure(column, weight=1 if stacked else 0, uniform="remote_auto_actions" if stacked else "")
            for index, button in enumerate(self._remote_auto_buttons):
                button.grid(
                    row=index // columns,
                    column=index % columns,
                    sticky="ew" if stacked else "w",
                    padx=(0, 8),
                    pady=(0, 6 if stacked else 4),
                )

        switch_layout = self._remote_switch_layout
        switch_frame = self._remote_switch_frame
        if switch_layout and switch_frame is not None:
            if stacked:
                for widget, _info in switch_layout:
                    widget.grid_forget()
                for column in range(5):
                    switch_frame.grid_columnconfigure(column, weight=0, minsize=0, uniform="")
                for column in range(2):
                    switch_frame.grid_columnconfigure(column, weight=1, uniform="remote_auto_switches")
                self._remote_switch_title.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
                for index, switch in enumerate(self._remote_auto_switches):
                    switch.grid(row=1 + index // 2, column=index % 2, sticky="w", padx=(0, 8), pady=3)
            else:
                self._restore_grid_layout(switch_frame, switch_layout, 5)

    def _install_deployment_sections_placeholder(self):
        self._deployment_sections_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._deployment_sections_frame.pack(fill="x")
        placeholder = ctk.CTkFrame(self._deployment_sections_frame, **card_frame_kwargs())
        placeholder.pack(fill="x", padx=14, pady=(4, 12))
        ctk.CTkLabel(
            placeholder,
            text="远端代理与自动续跑",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 8))
        ctk.CTkButton(
            placeholder,
            text="加载",
            width=132,
            command=self._build_deployment_sections,
            **button_style("secondary", compact=True),
        ).pack(anchor="w", padx=14, pady=(0, 12))

    def _build_deployment_sections(self):
        self._deployment_sections_after_id = None
        if self._destroyed or self._deployment_sections_built:
            return
        if not is_active_tab(self):
            self._deferred_deployment_sections_pending = True
            return
        if recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_BUILD_MS):
            self._schedule_after_once("_deployment_sections_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_deployment_sections)
            return
        self._deferred_deployment_sections_pending = False
        deployment_parent = self._deployment_sections_frame or self
        try:
            for child in deployment_parent.winfo_children():
                child.destroy()
        except Exception:
            pass
        self._deployment_sections_built = True
        self._proxy_header = ctk.CTkFrame(deployment_parent, fg_color="transparent")
        self._proxy_header.pack(fill="x", padx=14, pady=(4, 5))
        self._proxy_header_title = ctk.CTkLabel(
            self._proxy_header,
            text="SSH 远端 AI 代理",
            text_color=COLORS["text"],
            font=font(16, "bold"),
        )
        self._proxy_header_title.pack(side="left")
        self._proxy_header_subtitle = ctk.CTkLabel(
            self._proxy_header,
            text="写入 VS Code Remote/Codex/Claude Code 的远端代理入口；Win11 本机代理已移到单独标签页",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._proxy_header_subtitle.pack(side="left", padx=(10, 0))
        bind_wraplength(self._proxy_header, self._proxy_header_subtitle, padding=220, min_width=220, max_width=680)
        self._proxy_header_spacer = ctk.CTkFrame(self._proxy_header, width=1, height=1, fg_color="transparent")
        self._proxy_header_spacer.pack(side="left", fill="x", expand=True)
        self._proxy_target_label = ctk.CTkLabel(
            self._proxy_header,
            text="已选目标: 未勾选服务器",
            text_color=COLORS["warning"],
            font=font(12, "bold"),
        )
        self._proxy_target_label.pack(side="right")

        routes_card = ctk.CTkFrame(deployment_parent, **card_frame_kwargs())
        routes_card.pack(fill="x", padx=14, pady=(0, 10))
        ctk.CTkLabel(routes_card, text="目标分流 · 每台服务器独立保存", font=font(13, "bold"),
                     text_color=COLORS["text"]).pack(anchor="w", padx=14, pady=(10, 2))
        route_hint = ctk.CTkLabel(
            routes_card, text="为已勾选的服务器设置网站线路。可套用智能方案，也可逐网站调整；先预览，再保存并应用。",
            font=font(12), text_color=COLORS["muted"], anchor="w", justify="left",
        )
        route_hint.pack(fill="x", padx=14)
        bind_wraplength(routes_card, route_hint, padding=32)
        route_actions = ctk.CTkFrame(routes_card, fg_color="transparent")
        route_actions.pack(fill="x", padx=14, pady=(8, 6))
        self._proxy_route_preset_button = ctk.CTkButton(
            route_actions, text="一键套用智能分流方案", width=196, command=self._open_proxy_route_preset,
            **button_style("primary", compact=True),
        )
        self._proxy_route_preset_button.pack(anchor="w")
        self._proxy_service_routes_button = ctk.CTkButton(
            route_actions, text="设置网站线路", command=self._open_proxy_service_routes,
            **button_style("secondary", compact=True),
        )
        self._proxy_service_routes_button.pack(anchor="w")
        self._proxy_route_diagnostics_button = ctk.CTkButton(
            route_actions, text="检查网址去向", command=self._open_route_diagnostics,
            **button_style("secondary", compact=True),
        )
        self._proxy_route_diagnostics_button.pack(anchor="w")
        wrap_action_group(route_actions)
        self._proxy_runtime_overview = RuntimeRouteOverview(routes_card)
        self._proxy_runtime_overview.pack(fill="x", padx=14, pady=(0, 12))

        proxy_frame = ctk.CTkFrame(deployment_parent, **card_frame_kwargs())
        proxy_frame.pack(fill="x", padx=14, pady=(0, 12))
        self._proxy_controls = ctk.CTkFrame(proxy_frame, fg_color="transparent")
        self._proxy_controls.pack(fill="x", padx=14, pady=14)
        proxy_controls = self._proxy_controls
        proxy_controls.grid_columnconfigure(1, weight=1, minsize=260)
        proxy_controls.grid_columnconfigure(2, weight=1, minsize=220)
        proxy_controls.grid_columnconfigure(3, weight=0, minsize=190)

        ctk.CTkLabel(
            proxy_controls,
            text="1 选择订阅",
            text_color=COLORS["text"],
            font=font(13, "bold"),
            anchor="w",
        ).grid(row=0, column=0, columnspan=4, sticky="ew")
        ctk.CTkLabel(
            proxy_controls,
            text="订阅配置",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._proxy_subscription_profile_combo = ctk.CTkComboBox(
            proxy_controls,
            values=[NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL],
            command=self._on_proxy_subscription_profile_selected,
            state="readonly",
            **combo_style(),
        )
        self._proxy_subscription_profile_combo.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(8, 0))
        self._proxy_subscription_profile_combo.set(
            NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL
        )
        self._proxy_subscription_tags_button = ctk.CTkButton(
            proxy_controls, text="标记家宽 / 非家宽", width=164,
            command=self._open_proxy_subscription_tags,
            **button_style("secondary", compact=True),
        )
        self._proxy_subscription_tags_button.grid(row=1, column=3, sticky="e", pady=(8, 0))
        self._proxy_subscription_name_label = ctk.CTkLabel(
            proxy_controls,
            text="显示名称",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._proxy_subscription_name_label.grid(row=2, column=0, sticky="w", pady=(8, 0))
        self._proxy_subscription_name_entry = ctk.CTkEntry(
            proxy_controls,
            placeholder_text="可选，例如 香港家宽 / 备用机场",
            **input_style(),
        )
        self._proxy_subscription_name_entry.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(8, 0))
        proxy_profile_actions = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        proxy_profile_actions.grid(row=2, column=3, sticky="e", pady=(8, 0))
        self._proxy_subscription_profile_save_button = ctk.CTkButton(
            proxy_profile_actions,
            text="新增订阅",
            width=76,
            command=self._save_proxy_subscription_profile,
            **button_style("accent", compact=True),
        )
        self._proxy_subscription_profile_save_button.pack(side="left", padx=(0, 6))
        self._proxy_subscription_profile_reset_button = ctk.CTkButton(
            proxy_profile_actions,
            text="清空",
            width=52,
            command=self._reset_proxy_subscription_profile_form,
            **button_style("secondary", compact=True),
        )
        self._proxy_subscription_profile_reset_button.pack(side="left", padx=(0, 6))
        self._proxy_subscription_profile_delete_button = ctk.CTkButton(
            proxy_profile_actions,
            text="删除",
            width=56,
            command=self._delete_proxy_subscription_profile,
            **button_style("secondary", compact=True),
        )
        self._proxy_subscription_profile_delete_button.pack(side="left")
        self._proxy_subscription_link_label = ctk.CTkLabel(
            proxy_controls,
            text="订阅链接",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        )
        self._proxy_subscription_link_label.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self._proxy_subscription_entry = ctk.CTkEntry(
            proxy_controls,
            placeholder_text="粘贴 Clash/mihomo 订阅链接；只保存在本机缓存，不写入远端",
            **input_style(),
        )
        self._proxy_subscription_entry.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(8, 0))
        for entry in (self._proxy_subscription_name_entry, self._proxy_subscription_entry):
            entry.bind("<KeyRelease>", self._on_proxy_subscription_profile_form_edited, add="+")
            entry.bind("<<Paste>>", self._on_proxy_subscription_profile_clipboard_edit, add="+")
            entry.bind("<<Cut>>", self._on_proxy_subscription_profile_clipboard_edit, add="+")
            entry.bind("<FocusOut>", self._update_proxy_subscription_profile_form_controls, add="+")
            entry.bind("<Return>", self._submit_proxy_subscription_profile_form, add="+")
            entry.bind("<Escape>", self._reset_proxy_subscription_profile_form, add="+")
        proxy_sub_action_frame = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        proxy_sub_action_frame.grid(row=3, column=3, sticky="e", pady=(8, 0))
        self._proxy_fetch_button = ctk.CTkButton(
            proxy_sub_action_frame,
            text="拉取订阅",
            width=86,
            command=self._fetch_proxy_subscription,
            **button_style("secondary", compact=True),
        )
        self._proxy_fetch_button.grid(row=0, column=0, sticky="ew")
        self._proxy_manual_hot_update_button = ctk.CTkButton(
            proxy_sub_action_frame,
            text="刷新并热更新",
            width=104,
            command=self._run_proxy_manual_hot_update,
            **button_style("accent", compact=True),
        )
        self._proxy_manual_hot_update_button.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self._proxy_auto_refresh_check = ctk.CTkCheckBox(
            proxy_sub_action_frame,
            text="启动时刷新",
            width=84,
            checkbox_width=16,
            checkbox_height=16,
            variable=self._proxy_auto_refresh_var,
            command=self._on_proxy_auto_refresh_toggle,
            text_color=COLORS["muted"],
            font=font(12),
        )
        self._proxy_auto_refresh_check.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self._proxy_periodic_update_check = ctk.CTkCheckBox(
            proxy_sub_action_frame,
            text="定时热更新",
            width=96,
            checkbox_width=16,
            checkbox_height=16,
            variable=self._proxy_periodic_update_var,
            command=self._on_proxy_periodic_update_toggle,
            text_color=COLORS["muted"],
            font=font(12),
        )
        self._proxy_periodic_update_check.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(6, 0))
        proxy_interval_group = ctk.CTkFrame(proxy_sub_action_frame, fg_color="transparent")
        proxy_interval_group.grid_columnconfigure(0, weight=1)
        self._proxy_periodic_update_entry = ctk.CTkEntry(
            proxy_interval_group,
            width=48,
            placeholder_text="60",
            **input_style(),
        )
        self._proxy_periodic_update_entry.grid(row=0, column=0, sticky="ew")
        if getattr(self, "_subscription_timer_restored", False):
            self._proxy_periodic_update_entry.insert(0, str(self._proxy_periodic_update_interval_saved))
        self._proxy_periodic_update_entry.bind("<Return>", self._on_proxy_periodic_interval_edited, add="+")
        self._proxy_periodic_update_entry.bind("<FocusOut>", self._on_proxy_periodic_interval_edited, add="+")
        ctk.CTkLabel(
            proxy_interval_group,
            text="分钟",
            text_color=COLORS["muted"],
            font=font(12),
        ).grid(row=0, column=1, sticky="w", padx=(4, 0))
        self._subscription_disclosure = SubscriptionDisclosure(
            proxy_sub_action_frame,
            fields=(self._proxy_subscription_name_label, self._proxy_subscription_name_entry,
                    proxy_profile_actions, self._proxy_subscription_link_label, self._proxy_subscription_entry),
            items=(self._proxy_fetch_button, self._proxy_manual_hot_update_button,
                   self._proxy_auto_refresh_check, self._proxy_periodic_update_check, proxy_interval_group),
            refresh=self._proxy_manual_hot_update_button,
            health_command=lambda: show_subscription_health(self, "ssh"),
        )
        self._proxy_cache_label = ctk.CTkLabel(
            proxy_controls,
            text="本机缓存: 未加载",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._proxy_cache_label.grid(row=4, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=(6, 0))
        bind_wraplength(proxy_controls, self._proxy_cache_label, padding=20)

        ctk.CTkLabel(
            proxy_controls,
            text="2 选择默认节点",
            text_color=COLORS["text"],
            font=font(13, "bold"),
            anchor="w",
        ).grid(row=5, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        ctk.CTkLabel(
            proxy_controls,
            text="订阅节点",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        ).grid(row=6, column=0, sticky="w", pady=(8, 0))
        self._proxy_subscription_picker_host = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        self._proxy_subscription_picker_host.grid(row=6, column=1, columnspan=2, sticky="nsew", padx=(8, 8), pady=(8, 0))
        ctk.CTkLabel(
            self._proxy_subscription_picker_host,
            text="节点列表稍后加载...",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
        ).pack(fill="x", padx=10, pady=12)
        self._proxy_subscription_picker_after_id = self.after(
            self.PROXY_PICKER_BUILD_DELAY_MS,
            self._build_proxy_subscription_picker,
        )
        proxy_node_actions = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        proxy_node_actions.grid(row=6, column=3, sticky="new", pady=(8, 0))
        ctk.CTkLabel(
            proxy_node_actions,
            text="检测",
            text_color=COLORS["muted"],
            font=font(11, "bold"),
            anchor="e",
        ).pack(anchor="e", pady=(0, 4))
        self._proxy_latency_button = ctk.CTkButton(
            proxy_node_actions,
            text="快测勾选/筛选",
            width=112,
            command=self._measure_proxy_subscription_latencies,
            state="disabled",
            **button_style("secondary", compact=True),
        )
        self._proxy_latency_button.pack(anchor="e", pady=(0, 6))
        self._proxy_latency_all_button = ctk.CTkButton(
            proxy_node_actions,
            text="快测全部节点",
            width=112,
            command=lambda: self._measure_proxy_subscription_latencies(all_nodes=True),
            state="disabled",
            **button_style("secondary", compact=True),
        )
        self._proxy_latency_all_button.pack(anchor="e", pady=(0, 6))
        self._proxy_latency_missing_button = ctk.CTkButton(
            proxy_node_actions, text="补测缺项", width=118,
            command=lambda: self._measure_proxy_subscription_latencies(missing_only=True),
            state="disabled", **button_style("secondary", compact=True),
        )
        self._proxy_latency_missing_button.pack(anchor="e", pady=(0, 6))
        self._proxy_quality_button = ctk.CTkButton(
            proxy_node_actions,
            text="IP质量检测",
            width=112,
            command=self._measure_proxy_subscription_qualities,
            state="disabled",
            **button_style("secondary", compact=True),
        )
        self._proxy_quality_button.pack(anchor="e", pady=(0, 6))
        self._proxy_quality_cancel_button = ctk.CTkButton(
            proxy_node_actions,
            text="取消检测",
            width=112,
            command=self._cancel_proxy_subscription_quality,
            state="disabled",
            **button_style("secondary", compact=True),
        )
        self._proxy_quality_cancel_button.pack(anchor="e", pady=(0, 6))
        ctk.CTkLabel(
            proxy_node_actions,
            text="所选节点",
            text_color=COLORS["muted"],
            font=font(11, "bold"),
            anchor="e",
        ).pack(anchor="e", pady=(2, 4))
        self._proxy_use_node_button = ctk.CTkButton(
            proxy_node_actions,
            text="填入待部署",
            width=112,
            command=self._use_selected_proxy_subscription_node,
            state="disabled",
            **button_style("accent", compact=True),
        )
        self._proxy_use_node_button.pack(anchor="e")
        self._proxy_hot_update_button = ctk.CTkButton(
            proxy_node_actions,
            text="切换默认节点",
            width=112,
            command=self._hot_update_selected_proxy_subscription_node,
            state="disabled",
            **button_style("secondary", compact=True),
        )
        self._proxy_hot_update_button.pack(anchor="e", pady=(6, 0))
        ctk.CTkLabel(
            proxy_node_actions,
            text="设置",
            text_color=COLORS["muted"],
            font=font(11, "bold"),
            anchor="e",
        ).pack(anchor="e", pady=(8, 4))
        self._proxy_quality_settings_button = ctk.CTkButton(
            proxy_node_actions,
            text="质量源/Key",
            width=112,
            command=self._open_proxy_quality_dialog,
            **button_style("primary", compact=True),
        )
        self._proxy_quality_settings_button.pack(anchor="e")
        self._proxy_subscription_action_hint_label = ctk.CTkLabel(
            proxy_node_actions,
            text=(
                "勾选/筛选范围: -\n"
                "全部和补测忽略勾选与筛选。补测只查各服务器缺失或过期的结果。\n"
                "自动选优不选香港；香港仍可手动使用\n"
                "质量源: -"
            ),
            text_color=COLORS["muted_soft"],
            font=font(11),
            width=120,
            anchor="e",
            justify="right",
            wraplength=120,
        )
        self._proxy_subscription_action_hint_label.pack(anchor="e", pady=(8, 0))
        self._proxy_node_tools_toggle = wrap_action_group(
            proxy_node_actions, hint=self._proxy_subscription_action_hint_label,
            advanced=(self._proxy_latency_button, self._proxy_quality_button,
                      self._proxy_quality_settings_button, self._proxy_subscription_action_hint_label),
        )
        self._proxy_selected_label = ctk.CTkLabel(
            proxy_controls,
            text="待部署节点: 未选择",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._proxy_selected_label.grid(row=7, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=(6, 0))
        bind_wraplength(proxy_controls, self._proxy_selected_label, padding=20)

        ctk.CTkLabel(
            proxy_controls,
            text="3 应用到目标",
            text_color=COLORS["text"],
            font=font(13, "bold"),
            anchor="w",
        ).grid(row=8, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        ctk.CTkLabel(
            proxy_controls,
            text="隐私模式",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        ).grid(row=9, column=0, sticky="w", pady=(8, 0))
        self._proxy_strict_privacy_check = ctk.CTkCheckBox(
            proxy_controls,
            text="严格隐私（应用层：进入 mihomo 的公网流量全部走节点）",
            variable=self._proxy_strict_privacy_var,
            command=self._on_proxy_strict_privacy_toggle,
            text_color=COLORS["warning"],
            font=font(12, "bold"),
        )
        self._proxy_strict_privacy_check.grid(
            row=9,
            column=1,
            columnspan=3,
            sticky="w",
            padx=(8, 0),
            pady=(8, 0),
        )
        self._proxy_privacy_notice_label = ctk.CTkLabel(
            proxy_controls,
            text=(
                "非 VPN/TUN：仅保护已进入 mihomo 的流量，不能拦截忽略代理的程序、"
                "系统 DNS/IPv6 或 WebRTC/UDP。应用模式后请重启远端 Codex、Claude Code、"
                "VS Code Server，并打开新 shell。"
            ),
            text_color=COLORS["danger"],
            font=font(12, "bold"),
            anchor="w",
            justify="left",
        )
        self._proxy_privacy_notice_label.grid(
            row=10,
            column=0,
            columnspan=4,
            sticky="ew",
            pady=(6, 0),
        )
        bind_wraplength(proxy_controls, self._proxy_privacy_notice_label, padding=20)

        ctk.CTkLabel(
            proxy_controls,
            text="手工节点配置",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        ).grid(row=11, column=0, sticky="nw", pady=(8, 0))
        self._proxy_node_editor_host = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        self._proxy_node_editor_host.grid(row=11, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(8, 0))
        self._proxy_node_editor_toggle = ctk.CTkButton(
            self._proxy_node_editor_host, text="展开节点配置 / 导入文件 ▾",
            command=self._toggle_proxy_node_editor, **button_style("secondary", compact=True),
        )
        self._proxy_node_editor_toggle.pack(fill="x")
        self._proxy_node_text = ctk.CTkTextbox(
            self._proxy_node_editor_host,
            height=96,
            **textbox_style(monospace=True),
        )

        proxy_button_frame = ctk.CTkFrame(proxy_controls, fg_color="transparent")
        proxy_button_frame.grid(row=11, column=3, sticky="ne", pady=(8, 0))
        self._proxy_load_file_button = ctk.CTkButton(
            self._proxy_node_editor_host,
            text="导入文件",
            width=96,
            command=self._load_proxy_node_file,
            **button_style("secondary", compact=True),
        )
        common_actions = ctk.CTkFrame(proxy_button_frame, fg_color="transparent")
        common_actions.pack(fill="x")
        self._proxy_maintenance_toggle = ctk.CTkButton(
            proxy_button_frame, text="维护工具 ▾", command=self._toggle_proxy_maintenance,
            **button_style("secondary", compact=True),
        )
        self._proxy_maintenance_toggle.pack(fill="x", pady=(8, 0))
        maintenance = ctk.CTkFrame(proxy_button_frame, fg_color="transparent")
        self._proxy_maintenance_tools = maintenance
        ctk.CTkLabel(
            common_actions,
            text="SSH 远端",
            text_color=COLORS["muted"],
            font=font(11, "bold"),
            anchor="e",
        ).pack(anchor="e", pady=(0, 4))
        self._proxy_deploy_button = ctk.CTkButton(
            common_actions,
            text="部署远端",
            width=96,
            command=self._deploy_ai_proxy,
            **button_style("accent", compact=True),
        )
        self._proxy_deploy_button.pack(anchor="e", pady=(0, 6))
        self._proxy_inspect_button = ctk.CTkButton(
            common_actions,
            text="检查远端",
            width=96,
            command=self._inspect_ai_proxy,
            **button_style("secondary", compact=True),
        )
        self._proxy_inspect_button.pack(anchor="e", pady=(0, 6))
        self._proxy_remote_core_button = ctk.CTkButton(
            maintenance,
            text="更新内核",
            width=96,
            command=self._update_remote_proxy_core,
            **button_style("secondary", compact=True),
        )
        self._proxy_remote_core_button.pack(anchor="e", pady=(0, 6))
        self._proxy_remote_test_button = ctk.CTkButton(
            common_actions,
            text="测试 AI 服务",
            width=96,
            command=self._probe_ai_proxy,
            **button_style("secondary", compact=True),
        )
        self._proxy_remote_test_button.pack(anchor="e", pady=(0, 6))
        self._codex_diagnostic_button = ctk.CTkButton(
            common_actions, text="诊断 Codex", width=96,
            command=self._diagnose_codex,
            **button_style("secondary", compact=True),
        )
        self._codex_diagnostic_button.pack(anchor="e", pady=(0, 6))
        self._proxy_remote_stale_cleanup_button = ctk.CTkButton(
            maintenance,
            text="清理脏代理",
            width=96,
            command=self._cleanup_stale_ai_proxy,
            **button_style("warning", compact=True),
        )
        self._proxy_remote_stale_cleanup_button.pack(anchor="e", pady=(0, 6))
        self._proxy_remote_cleanup_button = ctk.CTkButton(
            common_actions,
            text="清理远端",
            width=96,
            command=self._cleanup_ai_proxy,
            **button_style("danger", compact=True),
        )
        self._proxy_remote_cleanup_button.pack(anchor="e", pady=(0, 10))
        wrap_action_group(common_actions)
        wrap_action_group(maintenance)

        self._proxy_status_label = ctk.CTkLabel(
            proxy_controls,
            text="本页只影响已勾选的 SSH 目标服务器；Win11 本机代理请使用“Win11 代理”标签页。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._proxy_status_label.grid(row=12, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        bind_wraplength(proxy_controls, self._proxy_status_label, padding=20)
        # Keep subscription actions on a full row so they do not widen the node sidebar.
        for widget in proxy_controls.grid_slaves():
            row = int(widget.grid_info()["row"])
            if row >= 4:
                widget.grid_configure(row=row + 1)
        proxy_sub_action_frame.grid(row=4, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=(8, 0))
        self._proxy_grid_layout = self._capture_grid_layout(proxy_controls)
        self._apply_deployment_responsive_layout(_ssh_proxy_form_stacked(self._logical_layout_width()))
        self._update_proxy_target_label()

        self._install_remote_auto_section_placeholder(deployment_parent)
        self._update_proxy_target_label()
        self._proxy_saved_subscription_after_id = self.after(
            self.PROXY_SAVED_SUBSCRIPTION_DELAY_MS,
            self._load_saved_proxy_subscription_ui,
        )
        self._remote_auto_section_after_id = self.after(
            self.REMOTE_AUTO_SECTION_DELAY_MS,
            self._build_remote_auto_section,
        )

    def _toggle_proxy_node_editor(self):
        self._proxy_node_editor_expanded = not self._proxy_node_editor_expanded
        if self._proxy_node_editor_expanded:
            self._proxy_node_text.pack(fill="x", pady=(6, 0))
            self._proxy_load_file_button.pack(anchor="w", pady=(6, 0))
        else:
            self._proxy_node_text.pack_forget()
            self._proxy_load_file_button.pack_forget()
        self._proxy_node_editor_toggle.configure(
            text="收起手工节点配置 ▴" if self._proxy_node_editor_expanded else "展开节点配置 / 导入文件 ▾",
        )

    def _toggle_proxy_maintenance(self):
        self._proxy_maintenance_expanded = not self._proxy_maintenance_expanded
        if self._proxy_maintenance_expanded:
            self._proxy_maintenance_tools.pack(fill="x", pady=(6, 0))
        else:
            self._proxy_maintenance_tools.pack_forget()
        self._proxy_maintenance_toggle.configure(
            text="收起维护工具 ▴" if self._proxy_maintenance_expanded else "维护工具 ▾",
        )

    def _build_proxy_subscription_picker(self):
        self._proxy_subscription_picker_after_id = None
        if self._destroyed or self._proxy_subscription_picker:
            return
        if not self._proxy_subscription_picker_host:
            return
        if not is_active_tab(self):
            self._deferred_proxy_subscription_picker_pending = True
            return
        if recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_BUILD_MS):
            self._schedule_after_once("_proxy_subscription_picker_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_proxy_subscription_picker)
            return
        self._deferred_proxy_subscription_picker_pending = False
        try:
            for child in self._proxy_subscription_picker_host.winfo_children():
                child.destroy()
        except Exception:
            pass
        self._proxy_subscription_picker = ProxyNodePicker(
            self._proxy_subscription_picker_host,
            on_select=lambda _item: self._use_selected_proxy_subscription_node(show_message=False),
            on_scope_change=self._refresh_proxy_subscription_action_hint,
            on_group_quality=self._measure_proxy_subscription_qualities,
        )
        self._proxy_subscription_picker.pack(fill="both", expand=True)
        self._proxy_subscription_picker.set_enabled(False)
        if self._proxy_subscription_nodes:
            self._set_proxy_subscription_nodes(self._proxy_subscription_nodes, preserve_key=self._selected_proxy_subscription_node_key())
        else:
            self._refresh_proxy_subscription_action_hint()

    def _install_remote_auto_section_placeholder(self, parent):
        self._remote_auto_section_host = ctk.CTkFrame(parent, fg_color="transparent")
        self._remote_auto_section_host.pack(fill="x")
        placeholder = ctk.CTkFrame(self._remote_auto_section_host, **card_frame_kwargs())
        placeholder.pack(fill="x", padx=14, pady=(4, 12))
        ctk.CTkLabel(
            placeholder,
            text="远端自动续跑稍后加载...",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
        ).pack(fill="x", padx=14, pady=12)

    def _build_remote_auto_section(self):
        self._remote_auto_section_after_id = None
        if self._destroyed or self._remote_auto_section_built:
            return
        if not is_active_tab(self):
            self._deferred_remote_auto_section_pending = True
            return
        if recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_BUILD_MS):
            self._schedule_after_once("_remote_auto_section_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_remote_auto_section)
            return
        self._deferred_remote_auto_section_pending = False
        parent = self._remote_auto_section_host or self._deployment_sections_frame
        if parent is None:
            return
        try:
            for child in parent.winfo_children():
                child.destroy()
        except Exception:
            pass
        self._remote_auto_section_built = True
        self._remote_auto_buttons = []
        self._remote_auto_switches = []

        self._remote_auto_header = ctk.CTkFrame(parent, fg_color="transparent")
        self._remote_auto_header.pack(fill="x", padx=14, pady=(4, 5))
        self._remote_auto_header_title = ctk.CTkLabel(
            self._remote_auto_header,
            text="远端自动续跑",
            text_color=COLORS["text"],
            font=font(16, "bold"),
        )
        self._remote_auto_header_title.pack(side="left")
        self._remote_auto_header_subtitle = ctk.CTkLabel(
            self._remote_auto_header,
            text="按需开启；关闭全部自动化会移除本软件的触发器并保留设置",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._remote_auto_header_subtitle.pack(side="left", padx=(10, 0))
        bind_wraplength(self._remote_auto_header, self._remote_auto_header_subtitle, padding=160, min_width=220, max_width=680)

        auto_frame = ctk.CTkFrame(parent, **card_frame_kwargs())
        auto_frame.pack(fill="x", padx=14, pady=(0, 12))
        auto_controls = ctk.CTkFrame(auto_frame, fg_color="transparent")
        auto_controls.pack(fill="x", padx=14, pady=14)
        auto_controls.grid_columnconfigure(1, weight=1)
        auto_controls.grid_columnconfigure(5, weight=1)

        ctk.CTkLabel(
            auto_controls,
            text="安装对象",
            text_color=COLORS["muted"],
            width=82,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")
        self._remote_auto_provider_combo = ctk.CTkComboBox(
            auto_controls,
            values=list(self._remote_auto_options.keys()),
            width=160,
            command=lambda _value: self._on_remote_auto_provider_change(),
            **combo_style(),
        )
        self._remote_auto_provider_combo.grid(row=0, column=1, sticky="w", padx=(8, 12))
        self._remote_auto_provider_combo.set("Claude + Codex")

        self._remote_auto_action_bar = ctk.CTkFrame(auto_controls, fg_color="transparent")
        action_bar = self._remote_auto_action_bar
        action_bar.grid(row=1, column=0, columnspan=8, sticky="ew", pady=(10, 0))
        for column in range(6):
            action_bar.grid_columnconfigure(column, weight=0)

        check_button = ctk.CTkButton(
            action_bar,
            text="一致性检查",
            width=104,
            command=self._check_remote_auto_continue,
            **button_style("secondary", compact=True),
        )
        check_button.grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 4))
        git_snapshot_button = ctk.CTkButton(
            action_bar,
            text="只修复 Git 快照",
            width=116,
            command=self._install_remote_git_snapshot,
            **button_style("secondary", compact=True),
        )
        git_snapshot_button.grid(row=0, column=1, sticky="w", padx=(0, 8), pady=(0, 4))
        install_button = ctk.CTkButton(
            action_bar,
            text="安装/修复全部",
            width=124,
            command=self._install_remote_auto_continue,
            **button_style("primary", compact=True),
        )
        install_button.grid(row=0, column=2, sticky="w", padx=(0, 8), pady=(0, 4))
        pause_button = ctk.CTkButton(
            action_bar,
            text="关闭全部自动化",
            width=124,
            command=self._disable_remote_automation,
            **button_style("warning", compact=True),
        )
        pause_button.grid(row=0, column=3, sticky="w", padx=(0, 8), pady=(0, 4))
        uninstall_button = ctk.CTkButton(
            action_bar,
            text="卸载 Hook",
            width=88,
            command=self._uninstall_remote_auto_continue,
            **button_style("danger", compact=True),
        )
        uninstall_button.grid(row=0, column=4, sticky="w", padx=(0, 8), pady=(0, 4))
        copy_diag_button = ctk.CTkButton(
            action_bar,
            text="复制诊断",
            width=96,
            command=self._copy_remote_auto_diagnostics,
            **button_style("secondary", compact=True),
        )
        copy_diag_button.grid(row=0, column=5, sticky="w", padx=(0, 8), pady=(0, 4))
        self._remote_auto_buttons = [
            check_button,
            git_snapshot_button,
            install_button,
            pause_button,
            uninstall_button,
            copy_diag_button,
        ]

        self._remote_switch_frame = ctk.CTkFrame(auto_controls, fg_color="transparent")
        remote_switch_frame = self._remote_switch_frame
        remote_switch_frame.grid(row=2, column=0, columnspan=8, sticky="ew", pady=(8, 0))
        for col in range(1, 5):
            remote_switch_frame.grid_columnconfigure(col, weight=0)
        self._remote_switch_title = ctk.CTkLabel(
            remote_switch_frame,
            text="远端开关",
            text_color=COLORS["muted"],
            font=font(12, "bold"),
        )
        self._remote_switch_title.grid(row=0, column=0, rowspan=3, sticky="w", padx=(0, 10))

        def add_remote_switch(text, variable, feature, row, column, color="success"):
            switch = ctk.CTkSwitch(
                remote_switch_frame,
                text=text,
                variable=variable,
                command=lambda: self._toggle_remote_auto_feature(feature),
                text_color=COLORS["text"],
                progress_color=COLORS[color],
                button_color=COLORS["text"],
            )
            switch.grid(row=row, column=column, sticky="w", padx=(0, 14), pady=2)
            self._remote_auto_switches.append(switch)
            return switch

        add_remote_switch("Stop 续跑", self._remote_auto_continue_var, "auto_continue", 0, 1)
        add_remote_switch("训练达标续跑", self._remote_training_auto_continue_var, "training_auto_continue", 0, 2, color="accent")
        add_remote_switch("Git 本地快照", self._remote_git_snapshot_var, "git_snapshot", 0, 3)
        add_remote_switch("API 恢复", self._remote_error_recovery_var, "error_recovery", 0, 4)
        self._remote_git_snapshot_on_start_switch = add_remote_switch(
            "开局/消息/Stop",
            self._remote_git_snapshot_on_start_var,
            "git_snapshot_on_start",
            1,
            1,
        )
        self._remote_git_snapshot_on_recovery_switch = add_remote_switch(
            "恢复前快照",
            self._remote_git_snapshot_on_recovery_var,
            "git_snapshot_on_recovery",
            1,
            2,
        )
        self._remote_git_auto_push_switch = add_remote_switch(
            "推送已有 Git remote",
            self._remote_git_auto_push_var,
            "git_auto_push",
            1,
            3,
            color="accent",
        )
        self._remote_permission_auto_approve_switch = add_remote_switch(
            "权限自动确认",
            self._remote_permission_auto_approve_var,
            "permission_auto_approve",
            2,
            1,
            color="warning",
        )

        self._remote_auto_feature_label = ctk.CTkLabel(
            auto_controls,
            text="",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._remote_auto_feature_label.grid(row=3, column=0, columnspan=8, sticky="ew", pady=(10, 0))
        bind_wraplength(auto_controls, self._remote_auto_feature_label, padding=20)

        self._remote_auto_status_label = ctk.CTkLabel(
            auto_controls,
            text="未检查。安装/修复会写入远端 Hook 与设置；Git 初始化发生在目标项目第一次触发快照时。",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
            justify="left",
        )
        self._remote_auto_status_label.grid(row=4, column=0, columnspan=8, sticky="ew", pady=(8, 0))
        bind_wraplength(auto_controls, self._remote_auto_status_label, padding=20)

        self._remote_switch_layout = self._capture_grid_layout(remote_switch_frame)
        self._apply_deployment_responsive_layout(_ssh_proxy_form_stacked(self._logical_layout_width()))
        self._update_remote_auto_feature_label()
        self._refresh_remote_auto_switch_availability()

    def destroy(self):
        self._destroyed = True
        event = getattr(self, "_proxy_latency_cancel_event", None)
        if event is not None:
            event.set()
        progress = getattr(self, "_proxy_latency_progress", None)
        if progress is not None:
            progress.close()
        if self._proxy_quality_cancel_event is not None:
            self._proxy_quality_cancel_event.set()
        self._server_refresh_generation += 1
        self.__dict__.get("_server_selection_vars", {}).clear()
        if self._responsive_after_id is not None:
            try:
                self.after_cancel(self._responsive_after_id)
            except Exception:
                pass
            self._responsive_after_id = None
        self._cancel_initial_after_callbacks()
        self._cancel_server_render()
        self._cancel_server_resume_render()
        self._cancel_server_refresh_finish()
        self._cancel_proxy_startup_refresh()
        self._cancel_proxy_periodic_update()
        if getattr(self, "_proxy_periodic_update_poll_after_id", None) is not None:
            try:
                self.after_cancel(self._proxy_periodic_update_poll_after_id)
            except Exception:
                pass
            self._proxy_periodic_update_poll_after_id = None
        super().destroy()

    def _resolve_ui_dispatch(self):
        try:
            dispatch = getattr(self.winfo_toplevel(), "_run_on_ui_thread", None)
        except Exception:
            return None
        return dispatch if callable(dispatch) else None

    def _run_on_ui_thread(self, callback):
        return dispatch_ui_callback(self, callback, self.__dict__.get("_ui_dispatch"))

    def _cancel_initial_after_callbacks(self):
        for attr in (
            "_initial_refresh_after_id",
            "_proxy_saved_subscription_after_id",
            "_deployment_sections_after_id",
            "_proxy_subscription_picker_after_id",
            "_remote_auto_section_after_id",
        ):
            self._cancel_after_callback(attr)

    def _cancel_after_callback(self, attr: str):
        after_id = getattr(self, attr, None)
        if not after_id:
            return
        try:
            self.after_cancel(after_id)
        except Exception:
            pass
        setattr(self, attr, None)

    def _cancel_server_render(self):
        if not self._server_render_after_id:
            return
        try:
            self.after_cancel(self._server_render_after_id)
        except Exception:
            pass
        self._server_render_after_id = None

    def _cancel_server_resume_render(self):
        if not self._server_resume_render_after_id:
            return
        try:
            self.after_cancel(self._server_resume_render_after_id)
        except Exception:
            pass
        self._server_resume_render_after_id = None

    def _suspend_background_work(self):
        subscription_view.cancel_wait(self)
        if self._initial_refresh_after_id:
            self._deferred_initial_refresh_pending = True
            self._cancel_after_callback("_initial_refresh_after_id")
        if self._deployment_sections_after_id:
            self._deferred_deployment_sections_pending = True
            self._cancel_after_callback("_deployment_sections_after_id")
        if self._proxy_subscription_picker_after_id:
            self._deferred_proxy_subscription_picker_pending = True
            self._cancel_after_callback("_proxy_subscription_picker_after_id")
        if self._proxy_saved_subscription_after_id:
            self._deferred_proxy_saved_subscription_pending = True
            self._cancel_after_callback("_proxy_saved_subscription_after_id")
        if self._remote_auto_section_after_id:
            self._deferred_remote_auto_section_pending = True
            self._cancel_after_callback("_remote_auto_section_after_id")
        if self._server_render_after_id:
            self._deferred_server_render_pending = True
            self._cancel_server_render()

    def _iter_background_work_targets(self):
        yield self
        if self._proxy_subscription_picker:
            yield self._proxy_subscription_picker

    def _resume_background_work(self):
        if not is_active_tab(self):
            return
        if self._deferred_initial_refresh_pending:
            self._deferred_initial_refresh_pending = False
            self._schedule_after_once("_initial_refresh_after_id", self.SCROLL_RETRY_BUILD_MS, self.refresh)
        if self._deferred_deployment_sections_pending and not self._deployment_sections_built:
            self._deferred_deployment_sections_pending = False
            self._schedule_after_once("_deployment_sections_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_deployment_sections)
        if self._deferred_proxy_subscription_picker_pending and not self._proxy_subscription_picker:
            self._deferred_proxy_subscription_picker_pending = False
            self._schedule_after_once("_proxy_subscription_picker_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_proxy_subscription_picker)
        if self._deferred_proxy_saved_subscription_pending and not self._proxy_saved_subscription_loaded:
            self._deferred_proxy_saved_subscription_pending = False
            self._schedule_after_once("_proxy_saved_subscription_after_id", self.SCROLL_RETRY_BUILD_MS, self._load_saved_proxy_subscription_ui)
        if self._deferred_remote_auto_section_pending and not self._remote_auto_section_built:
            self._deferred_remote_auto_section_pending = False
            self._schedule_after_once("_remote_auto_section_after_id", self.SCROLL_RETRY_BUILD_MS, self._build_remote_auto_section)
        if self._deferred_server_render_pending:
            self._schedule_server_resume_render()
        self._sync_shared_proxy_subscription_profile()

    def _current_proxy_subscription_profile_id(self) -> str:
        combo = getattr(self, "_proxy_subscription_profile_combo", None)
        if not combo:
            return ""
        try:
            label = combo.get()
        except Exception:
            return ""
        options = getattr(self, "_proxy_subscription_profile_options", {}) or {}
        return str(options.get(label) or "")

    def _sync_shared_proxy_subscription_profile(self) -> bool:
        """Load the saved version another tab activated or refreshed, without fetching."""

        if (
            getattr(self, "_proxy_busy", False)
            or getattr(self, "_ssh_busy", False)
            or getattr(self, "_proxy_periodic_update_running", False)
            or not getattr(self, "_proxy_saved_subscription_loaded", False)
            or self._proxy_subscription_profile_blocks_automatic_refresh()
        ):
            return False
        try:
            state = remote_proxy.load_proxy_subscription_state()
        except Exception:
            return False
        active_id = str(state.get("active_profile_id") or "")
        same_profile = active_id == self._current_proxy_subscription_profile_id()
        if same_profile and not subscription_view.cache_changed(self, state, self._proxy_saved_subscription_load_generation):
            return False

        self._refresh_proxy_subscription_profile_options(state)
        self._apply_proxy_subscription_profile_inputs(state)
        if not (same_profile and state.get("saved_path") and subscription_view.same_source(self, state)):
            self._proxy_latency_results = {}
            self._proxy_latency_server_count = 0
            self._proxy_quality_results = {}
            self._proxy_prefer_quality_sort = False
            self._set_proxy_subscription_nodes(())
        self._proxy_saved_subscription_load_generation += 1
        generation = self._proxy_saved_subscription_load_generation
        if str(state.get("saved_path") or "").strip():
            self._load_proxy_subscription_cache_for_state(state, generation)
        else:
            self._set_proxy_cache_status("本机缓存: 当前分组尚无缓存", "warning")
            self._set_proxy_status("已同步其他代理页选择的订阅分组；当前分组尚无本机缓存。", "warning")
        return True

    def _schedule_server_resume_render(self):
        if self._server_resume_render_after_id or not self._is_alive():
            return

        def run():
            self._server_resume_render_after_id = None
            if not self._is_alive():
                return
            if not is_active_tab(self):
                self._deferred_server_render_pending = True
                return
            self._deferred_server_render_pending = False
            cards = self._deferred_server_cards
            payload = self._deferred_server_payload
            self._deferred_server_cards = None
            self._deferred_server_payload = None
            if cards:
                profile_items, generation, start = cards
                if generation == self._server_refresh_generation:
                    self._render_server_cards_batch(profile_items, generation, start)
                    return
            if payload:
                payload_data, generation = payload
                if generation == self._server_refresh_generation:
                    self._render_server_refresh_payload(payload_data, generation)

        try:
            self._server_resume_render_after_id = self.after(1, run)
        except Exception:
            self._server_resume_render_after_id = None
            run()

    def _schedule_after_once(self, attr: str, delay_ms: int, callback):
        if getattr(self, attr, None):
            return
        try:
            setattr(self, attr, self.after(max(1, int(delay_ms)), callback))
        except Exception:
            setattr(self, attr, None)
            callback()

    def _cancel_server_refresh_finish(self):
        if not self._server_refresh_finish_after_id:
            return
        try:
            self.after_cancel(self._server_refresh_finish_after_id)
        except Exception:
            pass
        self._server_refresh_finish_after_id = None

    def refresh(self):
        self._initial_refresh_after_id = None
        if not self._cards_frame:
            return
        if recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_BUILD_MS):
            self._schedule_after_once("_initial_refresh_after_id", self.SCROLL_RETRY_BUILD_MS, self.refresh)
            return
        self._sync_shared_proxy_subscription_profile()
        self._server_refresh_generation += 1
        generation = self._server_refresh_generation
        self._cancel_server_render()
        self._cancel_server_resume_render()
        self._deferred_server_payload = None
        self._deferred_server_cards = None

        self._clear_server_cards()
        ctk.CTkLabel(
            self._cards_frame,
            text="正在后台读取 SSH 服务器...",
            text_color=COLORS["muted"],
            font=font(12),
            anchor="w",
        ).pack(fill="x", pady=(12, 4))

        def worker():
            try:
                summary = profile_manager.get_ssh_profiles_summary()
                profiles = summary["profiles"]
                active = summary["active"]
                payload = {
                    "ok": True,
                    "profiles": [
                        {
                            "profile": profile,
                            "is_active": profile.name == active,
                            "is_connected": ssh_manager.ssh_manager.is_connected(profile.name),
                        }
                        for profile in profiles
                    ],
                    "error": "",
                }
            except Exception as exc:
                payload = {"ok": False, "profiles": [], "error": str(exc)}

            def finish():
                self._server_refresh_finish_after_id = None
                if generation != self._server_refresh_generation or not self._is_alive():
                    return
                self._render_server_refresh_payload(payload, generation)

            self._run_on_ui_thread(finish)

        threading.Thread(target=worker, name="ssh-tab-refresh", daemon=True).start()

    def _is_alive(self) -> bool:
        if self._destroyed:
            return False
        try:
            return bool(self.winfo_exists())
        except Exception:
            return False

    def _render_server_refresh_payload(self, payload: dict, generation: int):
        if not self._cards_frame:
            return
        if not is_active_tab(self):
            self._deferred_server_render_pending = True
            self._deferred_server_payload = (payload, generation)
            self._deferred_server_cards = None
            return
        self._clear_server_cards()
        if not payload.get("ok"):
            ctk.CTkLabel(
                self._cards_frame,
                text=safe_feedback_text(
                    f"读取 SSH 服务器失败: {payload.get('error') or '-'}"
                ),
                text_color=COLORS["danger"],
                font=font(12),
                anchor="w",
                justify="left",
            ).pack(fill="x", pady=(12, 4))
            return

        profile_items = list(payload.get("profiles") or [])
        profiles = [item["profile"] for item in profile_items]
        self._set_server_profile_cache(profiles)

        if not profiles:
            EmptyState(
                self._cards_frame,
                "暂无 SSH 服务器",
                "添加一台服务器后，可以把本机配置同步到远程环境。",
                "新建服务器",
                self._create_server,
            ).pack(fill="x", pady=(12, 4))
        else:
            self._render_server_cards_batch(profile_items, generation)

        server_names = [p.name for p in profiles]
        previous_selection = set(self._selected_server_names)
        self._selected_server_names.intersection_update(server_names)
        if self._selected_server_names != previous_selection:
            self._reset_remote_pull_options("目标服务器已变化，请重新读取远端配置。")
        self._update_batch_target_label(server_names)
        self._refresh_sync_profile_combo()
        self._update_remote_auto_feature_label()
        self._refresh_remote_auto_switch_availability()
        if not server_names:
            self._set_remote_auto_status("\u8bf7\u5148\u6dfb\u52a0\u5e76\u52fe\u9009 1 \u53f0 SSH \u670d\u52a1\u5668", severity="warning")

    def _set_server_profile_cache(self, profiles):
        self._server_profiles_loaded = True
        self._server_profiles = list(profiles or [])
        self._server_profile_map = {profile.name: profile for profile in self._server_profiles}

    def _clear_server_cards(self):
        # Drop Tk variables with their widgets; a later batch creates fresh
        # variables from the latest selection, including mid-render changes.
        self._server_selection_vars.clear()
        for widget in self._cards_frame.winfo_children():
            widget.destroy()

    def _render_server_cards_batch(self, profile_items: list[dict], generation: int, start: int = 0):
        if generation != self._server_refresh_generation or not self._is_alive():
            return
        if not is_active_tab(self):
            self._deferred_server_render_pending = True
            self._deferred_server_cards = (profile_items, generation, start)
            self._server_render_after_id = None
            return
        if recent_user_scroll(self, idle_ms=self.SCROLL_IDLE_BUILD_MS):
            try:
                self._server_render_after_id = self.after(
                    self.SERVER_RENDER_BATCH_DELAY_MS,
                    lambda: self._render_server_cards_batch(profile_items, generation, start),
                )
            except Exception:
                self._server_render_after_id = None
            return
        batch_size = self.SERVER_RENDER_BATCH_SIZE
        end = min(len(profile_items), start + batch_size)
        for item in profile_items[start:end]:
            self._render_server_card(item)
        if end >= len(profile_items):
            self._server_render_after_id = None
            return
        self._server_render_after_id = self.after(
            self.SERVER_RENDER_BATCH_DELAY_MS,
            lambda: self._render_server_cards_batch(profile_items, generation, end),
        )

    def _render_server_card(self, item: dict):
        p = item["profile"]
        is_active = bool(item.get("is_active"))
        is_connected = bool(item.get("is_connected"))
        status = "已连接" if is_connected else "未连接"
        info = [
            f"{p.host}:{p.port}  ·  {p.username}  ·  {p.auth_type}",
        ]
        remote_dirs = []
        if getattr(p, "remote_claude_dir", None):
            remote_dirs.append(f"Claude: {p.remote_claude_dir}")
        if getattr(p, "remote_codex_dir", None):
            remote_dirs.append(f"Codex: {p.remote_codex_dir}")
        if remote_dirs:
            info.append("目录 " + "  ·  ".join(remote_dirs))

        card_frame = ctk.CTkFrame(
            self._cards_frame,
            **card_frame_kwargs(COLORS["success"] if is_connected else COLORS["border_soft"]),
        )
        card_frame.pack(fill="x", pady=3)

        row = ctk.CTkFrame(card_frame, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=8)
        row.grid_columnconfigure(2, weight=1)

        selected_var = ctk.BooleanVar(master=self, value=p.name in self._selected_server_names)
        self._server_selection_vars[p.name] = selected_var
        target_checkbox = ctk.CTkCheckBox(
            row,
            text="目标",
            width=52,
            checkbox_width=16,
            checkbox_height=16,
            text_color=COLORS["muted"],
            font=font(11),
            variable=selected_var,
            command=lambda n=p.name, v=selected_var: self._toggle_batch_server(n, v.get()),
        )
        target_checkbox.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 8))

        status_pill = ctk.CTkLabel(
            row,
            text=status,
            fg_color=COLORS["success"] if is_connected else COLORS["surface_alt"],
            corner_radius=999,
            text_color=COLORS["text"] if is_connected else COLORS["muted"],
            font=font(11, "bold"),
            padx=7,
            pady=1,
        )
        status_pill.grid(row=0, column=1, rowspan=2, sticky="w", padx=(0, 8))

        text_area = ctk.CTkFrame(row, width=1, fg_color="transparent")
        text_area.grid(row=0, column=2, rowspan=2, sticky="ew")
        title_line = ctk.CTkFrame(text_area, fg_color="transparent")
        title_line.pack(fill="x")

        name_label = ctk.CTkLabel(
            title_line,
            text=p.name,
            text_color=COLORS["text"],
            font=font(14, "bold"),
            width=1,
            anchor="w",
        )
        name_label.pack(side="left", fill="x", expand=True)
        bind_wraplength(name_label, name_label, padding=0, min_width=80, max_width=860)

        if is_active:
            ctk.CTkLabel(
                title_line,
                text="当前",
                fg_color=COLORS["primary"],
                corner_radius=999,
                text_color=COLORS["text"],
                font=font(11, "bold"),
                padx=7,
                pady=1,
            ).pack(side="left", padx=(8, 0))

        info_label = ctk.CTkLabel(
            text_area,
            text="  |  ".join(info),
            text_color=COLORS["muted"],
            font=font(11),
            width=1,
            anchor="w",
            justify="left",
        )
        info_label.pack(fill="x", pady=(1, 0))
        bind_wraplength(text_area, info_label, padding=24, min_width=260, max_width=860)

        btn_frame = ctk.CTkFrame(row, width=1, height=1, fg_color="transparent")
        btn_frame.grid(row=0, column=3, rowspan=2, sticky="e", padx=(10, 0))

        if is_connected:
            ctk.CTkButton(
                btn_frame,
                text="断开",
                width=54,
                command=lambda n=p.name: self._disconnect(n),
                **button_style("danger", compact=True),
            ).pack(side="left", padx=(0, 5))
        else:
            ctk.CTkButton(
                btn_frame,
                text="连接",
                width=54,
                command=lambda n=p.name: self._connect(n),
                **button_style("primary", compact=True),
            ).pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            btn_frame,
            text="编辑",
            width=50,
            command=lambda n=p.name: self._edit_server(n),
            **button_style("secondary", compact=True),
        ).pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            btn_frame,
            text="删除",
            width=50,
            command=lambda n=p.name: self._delete_server(n),
            **button_style("danger", compact=True),
        ).pack(side="left")
        self._bind_server_card_layout(row, target_checkbox, status_pill, text_area, btn_frame)

    def _create_server(self):
        def on_save(profile, _, secret_updates):
            profile_manager.save_ssh_profile_with_secrets(profile, secret_updates)
            show_toast(self.winfo_toplevel(), f"已创建: {profile.name}")
            self.refresh()

        SSHEditorDialog(self.winfo_toplevel(), title="新建 SSH 服务器", on_save=on_save)

    def _edit_server(self, name):
        profile = self._server_profile_by_name(name)

        def on_save(new_profile, old_profile, secret_updates):
            previous_name = old_profile.name if old_profile else None
            profile_manager.save_ssh_profile_with_secrets(
                new_profile,
                secret_updates,
                previous_name=previous_name,
            )
            show_toast(self.winfo_toplevel(), f"已保存: {new_profile.name}")
            self.refresh()

        SSHEditorDialog(self.winfo_toplevel(), title="编辑 SSH 服务器",
                        profile=profile, on_save=on_save)

    def _delete_server(self, name):
        def do_delete():
            ssh_manager.ssh_manager.disconnect(name)
            profile_manager.delete_ssh_profile(name)
            show_toast(self.winfo_toplevel(), f"已删除: {name}")
            self.refresh()

        ConfirmDialog(self.winfo_toplevel(), title="删除服务器",
                      message=f"确定要删除 \"{name}\" 吗？\n关联的密钥也会被清除。",
                      on_confirm=do_delete)

    def _set_sync_status(self, message: str, severity: str = "info"):
        if not self._sync_status_label:
            return
        color = {
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }.get(severity, COLORS["muted"])
        self._sync_status_label.configure(
            text=safe_feedback_text(message),
            text_color=color,
        )

    def _profile_server_names(self) -> list[str]:
        if not self._server_profiles_loaded:
            self._set_server_profile_cache(profile_manager.list_ssh_profiles())
        return [p.name for p in self._server_profiles]

    def _server_profile_by_name(self, name: str):
        if not self._server_profiles_loaded:
            self._set_server_profile_cache(profile_manager.list_ssh_profiles())
        return self._server_profile_map.get(name)

    def _ordered_server_names(self, selected_names: set[str] | list[str] | tuple[str, ...]) -> list[str]:
        selected = set(selected_names)
        return [name for name in self._profile_server_names() if name in selected]

    def _format_server_target(self, server_names: list[str]) -> str:
        if len(server_names) == 1:
            return server_names[0]
        preview = "、".join(server_names[:3])
        suffix = "..." if len(server_names) > 3 else ""
        return f"{len(server_names)} 台服务器（{preview}{suffix}）"

    def _update_target_context_ui(self, selected: list[str] | None = None):
        selected = selected if selected is not None else self._ordered_server_names(self._selected_server_names)
        self._sync_proxy_latency_target_context(selected)
        overview = self.__dict__.get("_proxy_runtime_overview")
        if overview is not None:
            signature = self._proxy_latency_source_signature(selected)
            if signature != self.__dict__.get("_proxy_runtime_target_signature"):
                self._proxy_runtime_target_signature = signature
                overview.invalidate_runtime("目标服务器已变化，请重新检查；不会自动连接其他服务器")
        if selected:
            summary = f"已选目标: {self._format_server_target(selected)}"
            hint = "所有写入/部署操作使用已选目标；远端拉取、Git 检查/导入和远端自动续跑需要刚好选 1 台。"
            summary_color = COLORS["accent"]
            current_text = "推送当前生效"
            selected_text = "推送所选配置"
        else:
            summary = "未选择目标服务器"
            hint = "请先在上方服务器卡片勾选目标。选 1 台就是单台操作，选多台就是批量。"
            summary_color = COLORS["warning"]
            current_text = "推送当前生效"
            selected_text = "推送所选配置"

        if self._target_summary_label:
            self._target_summary_label.configure(text=summary, text_color=summary_color)
        if self._target_hint_label:
            self._target_hint_label.configure(text=hint)
        if self._sync_current_button:
            self._sync_current_button.configure(text=current_text)
        if self._sync_selected_button:
            self._sync_selected_button.configure(text=selected_text)
        self._update_proxy_target_label()

    def _proxy_latency_source_signature(self, server_names):
        # Cached endpoint metadata is sufficient; never read secrets or perform
        # profile/network I/O merely to compare where measurements originated.
        profiles = getattr(self, "_server_profile_map", {}) or {}
        return tuple(
            (name, str(getattr(profiles.get(name), "host", "") or ""),
             str(getattr(profiles.get(name), "port", "") or ""),
             str(getattr(profiles.get(name), "username", "") or ""))
            for name in sorted(set(server_names))
        )

    def _sync_proxy_latency_target_context(self, server_names, *, repaint=True):
        """Never display/merge another machine's endpoint measurements."""
        signature = self._proxy_latency_source_signature(server_names)
        if signature == getattr(self, "_proxy_latency_target_signature", None):
            return
        subscription_view.cancel_wait(self, announce=True)
        # A -> B -> A must invalidate the first A task, including pending
        # probes that have not yet resolved a server alias to its endpoint.
        self._proxy_latency_target_generation = getattr(self, "_proxy_latency_target_generation", 0) + 1
        event = getattr(self, "_proxy_latency_cancel_event", None)
        if event is not None:
            event.set()
        had_results = bool(getattr(self, "_proxy_latency_results", {}))
        self._proxy_latency_target_signature = signature
        self._proxy_latency_results = {}
        self._proxy_latency_server_count = 0
        if repaint and had_results and getattr(self, "_proxy_subscription_nodes", ()):
            self._set_proxy_subscription_nodes(self._proxy_subscription_nodes)

    def _retain_proxy_subscription_latencies(self, nodes, *, profile=None):
        """Keep SSH measurements inside the verified subscription and target scope."""
        self._sync_proxy_latency_target_context(getattr(self, "_selected_server_names", ()), repaint=False)
        previous = self.__dict__.get("_displayed_subscription_cache")
        profile = profile or {}
        source = (profile.get("id"), profile.get("source_revision"))
        if subscription_view.measurement_source_changed(self, profile):
            self._proxy_latency_results = {}
        if not self._proxy_latency_results:
            self._proxy_latency_server_count = 0
            return
        from core.remote_proxy import retain_ssh_latencies

        allow_rename = (bool(previous) and all(source) and previous[:2] == source
                        and not self.__dict__.get("_displayed_cache_from_other_source")
                        and profile.get("cache_source_revision", source[1]) == source[1])
        self._proxy_latency_results = retain_ssh_latencies(
            getattr(self, "_proxy_subscription_nodes", ()), nodes, self._proxy_latency_results,
            allow_rename=allow_rename,
        )
        if not self._proxy_latency_results:
            self._proxy_latency_server_count = 0

    def _update_batch_target_label(self, server_names: list[str] | None = None):
        all_names = server_names if server_names is not None else self._profile_server_names()
        self._selected_server_names.intersection_update(all_names)
        self._sync_server_selection_vars()
        selected = [name for name in all_names if name in self._selected_server_names]
        if self._batch_target_label:
            if selected:
                self._batch_target_label.configure(
                    text=f"目标: {self._format_server_target(selected)}",
                    text_color=COLORS["accent"],
                )
            else:
                self._batch_target_label.configure(
                    text="目标: 未勾选服务器",
                    text_color=COLORS["warning"],
                )
        action_state = "normal" if all_names else "disabled"
        for button in (self._batch_select_all_button, self._batch_clear_button):
            if button:
                try:
                    button.configure(state=action_state)
                except Exception:
                    pass
        self._update_target_context_ui(selected)

    def _sync_server_selection_vars(self):
        # Selection is UI-only: avoid rereading profiles and rebuilding every
        # card (including connection actions) for a select-all/clear operation.
        for name, variable in self._server_selection_vars.items():
            selected = name in self._selected_server_names
            if bool(variable.get()) != selected:
                variable.set(selected)

    def _toggle_batch_server(self, server_name: str, selected: bool):
        if selected:
            self._selected_server_names.add(server_name)
        else:
            self._selected_server_names.discard(server_name)
        self._reset_remote_pull_options("目标服务器已变化，请重新读取远端配置。")
        self._update_batch_target_label()
        self._on_remote_auto_provider_change()

    def _select_all_batch_servers(self):
        self._selected_server_names = set(self._profile_server_names())
        self._reset_remote_pull_options("目标服务器已变化，请重新读取远端配置。")
        self._update_batch_target_label()
        self._on_remote_auto_provider_change()

    def _clear_batch_servers(self):
        self._selected_server_names.clear()
        self._reset_remote_pull_options("目标服务器已变化，请重新读取远端配置。")
        self._update_batch_target_label()
        self._on_remote_auto_provider_change()

    def _selected_sync_server_names(self) -> list[str]:
        return self._ordered_server_names(self._selected_server_names)

    def _require_selected_servers(self, status_setter=None) -> list[str]:
        server_names = self._selected_sync_server_names()
        if server_names:
            return server_names
        message = "请先在上方服务器卡片勾选目标服务器。"
        if status_setter:
            status_setter(message, "warning")
        else:
            self._set_sync_status(message, "warning")
        show_toast(self.winfo_toplevel(), message, is_error=True)
        return []

    def _require_single_selected_server(self, status_setter=None) -> str | None:
        server_names = self._selected_sync_server_names()
        if len(server_names) == 1:
            return server_names[0]
        message = "此操作需要刚好勾选 1 台服务器。"
        if not server_names:
            message = "请先勾选 1 台服务器。"
        if status_setter:
            status_setter(message, "warning")
        else:
            self._set_sync_status(message, "warning")
        show_toast(self.winfo_toplevel(), message, is_error=True)
        return None

    def _run_server_batch(self, server_names: list[str], action):
        results = []
        failures = []
        for server_name in server_names:
            try:
                result = action(server_name)
                results.append(_format_server_batch_item(server_name, result))
            except Exception as e:
                failures.append(f"{server_name}: {e}")
        return {"results": results, "failures": failures, "server_names": server_names}

    def _run_server_batch_parallel(self, server_names: list[str], action, *, format_results=True):
        """Parallelize only read-only status/connectivity checks."""

        outcomes = _run_parallel_server_actions(server_names, action)
        results = [
            _format_server_batch_item(server_name, value) if format_results else value
            for server_name, ok, value in outcomes
            if ok
        ]
        failures = [
            f"{server_name}: {str(value).strip() or type(value).__name__}"
            for server_name, ok, value in outcomes
            if not ok
        ]
        return {
            "results": results,
            "failures": failures,
            "server_names": list(server_names),
        }

    def _show_server_batch_result(self, payload, success_message: str):
        result = payload.get("result") or {}
        server_count = len(result.get("server_names", []) or [])
        operation_label = "批量操作" if server_count > 1 else "操作"
        if not payload["ok"]:
            message = f"{operation_label}失败: {payload['error']}"
            self._set_sync_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        results = result.get("results", [])
        failures = result.get("failures", [])
        if failures and results:
            message = " | ".join(results) + " | 部分失败: " + "；".join(failures)
            severity = "warning"
        elif failures:
            message = f"{operation_label}失败: " + "；".join(failures)
            severity = "error"
        else:
            message = " | ".join(results) if results else success_message
            severity = "success"
        self._set_sync_status(message, severity)
        show_toast(self.winfo_toplevel(), message, is_error=bool(failures))

    def _set_proxy_status(self, message: str, severity: str = "info"):
        if not self._proxy_status_label:
            return
        color = {
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }.get(severity, COLORS["muted"])
        self._proxy_status_label.configure(
            text=safe_feedback_text(message),
            text_color=color,
        )

    def _set_proxy_cache_status(self, message: str, severity: str = "info"):
        if not getattr(self, "_proxy_cache_label", None):
            return
        color = {
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }.get(severity, COLORS["muted"])
        self._proxy_cache_label.configure(
            text=safe_feedback_text(message),
            text_color=color,
        )

    def _set_proxy_selected_summary(self, message: str, severity: str = "info"):
        if not self._proxy_selected_label:
            return
        color = {
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }.get(severity, COLORS["muted"])
        self._proxy_selected_label.configure(
            text=safe_feedback_text(message),
            text_color=color,
        )

    def _update_proxy_target_label(self):
        if not self._proxy_target_label:
            return
        selected = self._ordered_server_names(self._selected_server_names)
        if selected:
            self._proxy_target_label.configure(
                text=f"已选目标: {self._format_server_target(selected)}",
                text_color=COLORS["accent"],
            )
        else:
            self._proxy_target_label.configure(text="已选目标: 未勾选服务器", text_color=COLORS["warning"])

    def _set_proxy_busy(self, busy: bool):
        if busy:
            subscription_view.cancel_wait(self)
        self._proxy_busy = busy
        if busy:
            self._invalidate_proxy_runtime("代理操作进行中，完成后请重新检查运行状态")
        state = "disabled" if busy else "normal"
        for button in (
            self._proxy_fetch_button,
            getattr(self, "_proxy_manual_hot_update_button", None),
            self._proxy_latency_button,
            getattr(self, "_proxy_latency_all_button", None),
            getattr(self, "_proxy_latency_missing_button", None),
            self._proxy_quality_button,
            self._proxy_use_node_button,
            self._proxy_hot_update_button,
            self._proxy_quality_settings_button,
            self._proxy_ping0_button,
            self._proxy_load_file_button,
            self._proxy_deploy_button,
            self._proxy_inspect_button,
            getattr(self, "_proxy_remote_core_button", None),
            getattr(self, "_proxy_service_routes_button", None),
            getattr(self, "_proxy_route_preset_button", None),
            self._proxy_remote_test_button,
            getattr(self, "_codex_diagnostic_button", None),
            getattr(self, "_proxy_remote_stale_cleanup_button", None),
            self._proxy_remote_cleanup_button,
            self._proxy_subscription_profile_save_button,
            getattr(self, "_proxy_subscription_profile_reset_button", None),
            self._proxy_subscription_profile_delete_button,
            getattr(self, "_proxy_subscription_tags_button", None),
        ):
            if not button:
                continue
            try:
                if button in (
                    self._proxy_use_node_button,
                    self._proxy_hot_update_button,
                    self._proxy_latency_button,
                    getattr(self, "_proxy_latency_all_button", None),
                    getattr(self, "_proxy_latency_missing_button", None),
                    self._proxy_quality_button,
                    self._proxy_ping0_button,
                ) and not self._proxy_subscription_options:
                    button.configure(state="disabled")
                else:
                    button.configure(state=state)
            except Exception:
                pass
        if self._proxy_quality_cancel_button:
            try:
                latency_event = getattr(self, "_proxy_latency_cancel_event", None)
                cancel_event = latency_event or getattr(self, "_proxy_quality_cancel_event", None)
                can_cancel = bool(
                    busy
                    and cancel_event is not None
                    and not cancel_event.is_set()
                )
                self._proxy_quality_cancel_button.configure(
                    state="normal" if can_cancel else "disabled",
                    text="取消测速" if latency_event is not None else "取消检测",
                )
            except Exception:
                pass
        if self._proxy_auto_refresh_check:
            try:
                self._proxy_auto_refresh_check.configure(state=state)
            except Exception:
                pass
        if self._proxy_periodic_update_check:
            try:
                self._proxy_periodic_update_check.configure(state=state)
            except Exception:
                pass
        if getattr(self, "_proxy_strict_privacy_check", None):
            try:
                self._proxy_strict_privacy_check.configure(state=state)
            except Exception:
                pass
        if self._proxy_subscription_picker:
            try:
                self._proxy_subscription_picker.set_enabled((not busy) and bool(self._proxy_subscription_options))
            except Exception:
                pass
        if self._proxy_subscription_profile_combo:
            try:
                self._proxy_subscription_profile_combo.configure(
                    state="disabled" if busy else "readonly"
                )
            except Exception:
                pass
        for widget in (
            self._proxy_subscription_name_entry,
            self._proxy_subscription_entry,
        ):
            if not widget:
                continue
            try:
                widget.configure(state=state)
            except Exception:
                pass
        self._update_proxy_subscription_profile_form_controls()

    def _set_proxy_entry_text(self, entry, value: str):
        if not entry:
            return
        entry.delete(0, "end")
        if value:
            entry.insert(0, value)

    def _open_proxy_subscription_tags(self):
        """Classifications are local metadata; no SSH connection or route apply."""
        if self._proxy_busy or getattr(self, "_ssh_busy", False) or getattr(self, "_proxy_periodic_update_running", False):
            self._set_proxy_status("代理操作正在进行，请完成后再标记订阅类型。", "warning")
            return
        existing = getattr(self, "_proxy_subscription_tags_dialog", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus()
            return
        try:
            from ui.dialogs.subscription_tags_dialog import SubscriptionTagsDialog

            catalog = [
                {key: profile.get(key) for key in ("id", "name", "network_type")}
                for profile in remote_proxy.list_proxy_subscription_profiles()
            ]
            self._proxy_subscription_tags_dialog = SubscriptionTagsDialog(
                self.winfo_toplevel(), catalog=catalog, on_saved=self._proxy_subscription_tags_saved,
            )
        except Exception as exc:
            self._set_proxy_status(
                "打开订阅类型标记失败：" + safe_feedback_text(str(exc).strip() or type(exc).__name__), "error",
            )

    def _proxy_subscription_tags_saved(self):
        if getattr(self, "_destroyed", False):
            return
        self._refresh_proxy_subscription_profile_options(preserve_editor=True)
        routes_dialog = getattr(self, "_proxy_service_routes_dialog", None)
        if routes_dialog is not None and routes_dialog.winfo_exists() and not routes_dialog._closed:
            routes_dialog._reload_catalog()
        self._update_proxy_subscription_profile_form_controls()
        self._set_proxy_status("标记已保存，可点击“智能分流方案”预览分配，再保存并应用；名称/链接草稿及服务器线路未改动。", "success")

    def _proxy_subscription_profile_label(self, profile: dict) -> str:
        name = str(profile.get("name") or "未命名订阅").strip()
        if profile.get("network_type") in {"residential", "datacenter"}:
            name += " · " + remote_proxy.proxy_subscription_network_type_label(profile["network_type"])
        url = str(profile.get("url") or "").strip()
        host = ""
        if url:
            try:
                from urllib import parse as urlparse

                host = urlparse.urlparse(url).netloc.split("@")[-1].split(":")[0]
            except Exception:
                host = ""
        if host and host.casefold() not in name.casefold():
            return f"{name} · {host}"
        return name

    def _refresh_proxy_subscription_profile_options(
        self,
        state: dict | None = None,
        *,
        preserve_editor: bool = False,
    ):
        resolved_state = (
            state
            if isinstance(state, dict)
            else remote_proxy.load_proxy_subscription_state()
        )
        profiles = remote_proxy.list_proxy_subscription_profiles(resolved_state)
        active_id = str(resolved_state.get("active_profile_id") or "")
        values = [NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL]
        mapping = {}
        seen = {NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL}
        active_label = NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL
        for index, profile in enumerate(profiles, 1):
            label = self._proxy_subscription_profile_label(profile)
            base_label = label
            suffix = index
            while label in seen:
                label = f"{base_label} ({suffix})"
                suffix += 1
            seen.add(label)
            values.append(label)
            mapping[label] = str(profile.get("id") or "")
            if profile.get("id") == active_id:
                active_label = label
        previous_options = getattr(self, "_proxy_subscription_profile_options", {}) or {}
        self._proxy_subscription_profile_options = mapping
        if self._proxy_subscription_profile_combo:
            selected_label = ""
            if preserve_editor:
                try:
                    selected_label = str(
                        self._proxy_subscription_profile_combo.get() or ""
                    )
                    selected_id = previous_options.get(selected_label)
                    if selected_id:
                        selected_label = next((label for label, key in mapping.items() if key == selected_id), "")
                except Exception:
                    selected_label = ""
            self._proxy_subscription_profile_loading = True
            try:
                self._proxy_subscription_profile_combo.configure(values=values)
                self._proxy_subscription_profile_combo.set(
                    (
                        selected_label
                        if selected_label in values
                        else NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL
                    )
                    if preserve_editor
                    else active_label
                )
            finally:
                self._proxy_subscription_profile_loading = False

    def _apply_proxy_subscription_profile_inputs(self, state: dict):
        active_id = str(state.get("active_profile_id") or "")
        if not state.get("saved_path"):
            subscription_view.mark_snapshot(self, state)
        switch_node_draft_source(
            self, self.__dict__.get("_proxy_node_text"), active_id,
            self._set_proxy_selected_summary, "待部署节点",
        )
        profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
        profile = dict(profiles.get(active_id) or {})
        if not profile and active_id:
            profile = remote_proxy.active_proxy_subscription_profile()
        name = str(profile.get("name") or "").strip()
        url = str(profile.get("url") or state.get("url") or "").strip()
        self._set_proxy_entry_text(self._proxy_subscription_name_entry, name)
        self._set_proxy_entry_text(self._proxy_subscription_entry, url)
        self._proxy_subscription_profile_edit_id = active_id if profile else ""
        self._proxy_subscription_profile_new_mode_selected = False
        self._proxy_subscription_form_snapshot = (
            self._proxy_subscription_profile_edit_id,
            name,
            url,
        )
        self._update_proxy_subscription_profile_form_controls()

    def _proxy_subscription_profile_form_values(self) -> tuple[str, str]:
        try:
            name = self._proxy_subscription_name_entry.get().strip()
        except Exception:
            name = ""
        try:
            url = self._proxy_subscription_entry.get().strip()
        except Exception:
            url = ""
        return name, url

    def _proxy_subscription_profile_form_dirty(self) -> bool:
        snapshot = getattr(self, "_proxy_subscription_form_snapshot", None)
        name, url = self._proxy_subscription_profile_form_values()
        if not isinstance(snapshot, tuple) or len(snapshot) != 3:
            combo = getattr(self, "_proxy_subscription_profile_combo", None)
            try:
                is_unloaded_new_form = bool(
                    combo
                    and combo.get() == NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL
                )
            except Exception:
                is_unloaded_new_form = False
            return bool(name or url) and (
                is_unloaded_new_form
                or bool(
                    getattr(
                        self,
                        "_proxy_subscription_profile_new_mode_selected",
                        False,
                    )
                )
            )
        current = (
            str(getattr(self, "_proxy_subscription_profile_edit_id", "") or ""),
            name,
            url,
        )
        return current != snapshot

    def _proxy_subscription_profile_is_new_draft(self) -> bool:
        if str(getattr(self, "_proxy_subscription_profile_edit_id", "") or ""):
            return False
        return bool(
            getattr(
                self,
                "_proxy_subscription_profile_new_mode_selected",
                False,
            )
        )

    def _proxy_subscription_profile_blocks_automatic_refresh(self) -> bool:
        return (
            self._proxy_subscription_profile_is_new_draft()
            or self._proxy_subscription_profile_form_dirty()
        )

    def _update_proxy_subscription_profile_form_controls(self, _event=None):
        profile_id = str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        )
        name, url = self._proxy_subscription_profile_form_values()
        dirty = self._proxy_subscription_profile_form_dirty()
        busy = bool(getattr(self, "_proxy_busy", False))
        is_new = not profile_id
        save_button = getattr(self, "_proxy_subscription_profile_save_button", None)
        reset_button = getattr(self, "_proxy_subscription_profile_reset_button", None)
        delete_button = getattr(self, "_proxy_subscription_profile_delete_button", None)
        if save_button:
            try:
                save_button.configure(
                    text="新增订阅" if is_new else "保存修改",
                    state=(
                        "normal"
                        if not busy and ((is_new and bool(url)) or (not is_new and dirty))
                        else "disabled"
                    ),
                )
            except Exception:
                pass
        if reset_button:
            try:
                reset_button.configure(
                    text="清空" if is_new else "撤销",
                    state=(
                        "normal"
                        if not busy and bool(name or url) and (is_new or dirty)
                        else "disabled"
                    ),
                )
            except Exception:
                pass
        if delete_button:
            try:
                delete_button.configure(
                    state="normal" if not busy and not is_new else "disabled"
                )
            except Exception:
                pass
        disclosure = getattr(self, "_subscription_disclosure", None)
        if disclosure is not None:
            disclosure.set_context(profile_id, dirty=dirty, busy=busy)

    def _on_proxy_subscription_profile_form_edited(self, _event=None):
        subscription_view.cancel_wait(self, announce=True)
        if not str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        ):
            self._proxy_subscription_profile_new_mode_selected = True
        self._update_proxy_subscription_profile_form_controls()

    def _on_proxy_subscription_profile_clipboard_edit(self, _event=None):
        subscription_view.cancel_wait(self, announce=True)
        if not str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        ):
            self._proxy_subscription_profile_new_mode_selected = True
        try:
            self.after_idle(self._update_proxy_subscription_profile_form_controls)
        except Exception:
            self._update_proxy_subscription_profile_form_controls()

    def _submit_proxy_subscription_profile_form(self, _event=None):
        self._save_proxy_subscription_profile()
        return "break"

    def _proxy_subscription_profile_combo_label_for_id(self, profile_id: str) -> str:
        clean_id = str(profile_id or "")
        for label, candidate_id in self._proxy_subscription_profile_options.items():
            if str(candidate_id or "") == clean_id:
                return label
        return NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL

    def _restore_proxy_subscription_profile_combo(self):
        combo = getattr(self, "_proxy_subscription_profile_combo", None)
        if not combo:
            return
        label = self._proxy_subscription_profile_combo_label_for_id(
            str(getattr(self, "_proxy_subscription_profile_edit_id", "") or "")
        )
        self._proxy_subscription_profile_loading = True
        try:
            combo.set(label)
        finally:
            self._proxy_subscription_profile_loading = False

    def _enter_new_proxy_subscription_profile(self, *, announce: bool = True):
        subscription_view.cancel_wait(self)
        switch_node_draft_source(
            self, self.__dict__.get("_proxy_node_text"), "", self._set_proxy_selected_summary, "待部署节点",
        )
        had_loaded_form = self._proxy_subscription_form_snapshot is not None
        combo = getattr(self, "_proxy_subscription_profile_combo", None)
        if combo:
            self._proxy_subscription_profile_loading = True
            try:
                combo.set(NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL)
            finally:
                self._proxy_subscription_profile_loading = False
        self._proxy_subscription_profile_edit_id = ""
        self._proxy_subscription_profile_new_mode_selected = True
        self._set_proxy_entry_text(self._proxy_subscription_name_entry, "")
        self._set_proxy_entry_text(self._proxy_subscription_entry, "")
        self._proxy_subscription_form_snapshot = ("", "", "")
        self._proxy_latency_results = {}
        self._proxy_latency_server_count = 0
        self._proxy_quality_results = {}
        self._proxy_prefer_quality_sort = False
        if had_loaded_form:
            self._proxy_saved_subscription_load_generation += 1
        self._set_proxy_subscription_nodes(())
        self._set_proxy_cache_status("本机缓存: 新订阅尚未保存")
        if announce:
            self._set_proxy_status("正在新建订阅：填写名称和链接后点击“新增订阅”。")
        try:
            self._proxy_subscription_name_entry.focus_set()
        except Exception:
            pass
        self._update_proxy_subscription_profile_form_controls()

    def _reset_proxy_subscription_profile_form(self, _event=None):
        profile_id = str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        )
        if not profile_id:
            self._enter_new_proxy_subscription_profile(announce=False)
            self._set_proxy_status("已清空新订阅草稿。")
            return "break"
        try:
            state = remote_proxy.load_proxy_subscription_state()
            profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
            profile = dict(profiles.get(profile_id) or {})
            if not profile:
                raise ValueError("订阅配置已被删除")
            name = str(profile.get("name") or "").strip()
            url = str(profile.get("url") or "").strip()
            self._set_proxy_entry_text(self._proxy_subscription_name_entry, name)
            self._set_proxy_entry_text(self._proxy_subscription_entry, url)
            self._proxy_subscription_form_snapshot = (profile_id, name, url)
            self._restore_proxy_subscription_profile_combo()
            self._update_proxy_subscription_profile_form_controls()
            self._set_proxy_status("已撤销未保存的订阅修改。")
        except Exception as exc:
            self._refresh_proxy_subscription_profile_options()
            message = f"订阅草稿恢复失败: {exc}"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
        return "break"

    def _save_proxy_subscription_profile(self, show_message: bool = True):
        if self._proxy_busy:
            if show_message:
                show_toast(self.winfo_toplevel(), "当前代理操作正在运行，请稍后再保存订阅配置", is_error=True)
            return None
        profile_id = str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        )
        if not profile_id:
            profile_id = self._current_proxy_subscription_profile_id()
        name, url = self._proxy_subscription_profile_form_values()
        snapshot = getattr(self, "_proxy_subscription_form_snapshot", None)
        if (
            profile_id
            and isinstance(snapshot, tuple)
            and not self._proxy_subscription_profile_form_dirty()
        ):
            try:
                state = remote_proxy.load_proxy_subscription_state()
                profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
                existing = dict(profiles.get(profile_id) or {})
            except Exception:
                existing = {}
            if existing:
                if show_message:
                    message = "订阅名称和链接没有变化，无需保存。"
                    self._set_proxy_status(message)
                    show_toast(self.winfo_toplevel(), message)
                return existing
        if not url:
            try:
                state = remote_proxy.load_proxy_subscription_state()
                profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
                existing = dict(profiles.get(profile_id) or {})
            except Exception:
                existing = {}
            if existing.get("source_path"):
                return self._rename_proxy_local_subscription_profile(
                    existing,
                    show_message=show_message,
                )
            message = "请先填写订阅链接，再保存订阅配置"
            self._set_proxy_status(message, "warning")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return None
        lock_owned = False
        try:
            if not getattr(self, "_proxy_subscription_hot_update_lock_owned", False):
                if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                    raise RuntimeError("另一个标签页正在热更新订阅，请稍后再保存或切换分组")
                lock_owned = True
            if profile_id:
                current_state = remote_proxy.load_proxy_subscription_state()
                current_profiles = (
                    current_state.get("profiles")
                    if isinstance(current_state.get("profiles"), dict)
                    else {}
                )
                if profile_id not in current_profiles:
                    raise ValueError("订阅配置已被其他操作删除，请重新选择")
            profile = remote_proxy.save_proxy_subscription_profile(
                name,
                url,
                profile_id=profile_id,
                activate=True,
            )
            state = remote_proxy.load_proxy_subscription_state()
        except Exception as exc:
            message = f"订阅配置保存失败: {exc}"
            self._set_proxy_status(message, "error")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return None
        finally:
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()
        self._refresh_proxy_subscription_profile_options(state)
        self._proxy_saved_subscription_load_generation += 1
        self._apply_proxy_subscription_profile_inputs(state)
        if show_message:
            action = "保存订阅修改" if profile_id else "新增订阅"
            message = f"已{action}: {profile.get('name') or '未命名订阅'}"
            self._set_proxy_status(message, "success")
            show_toast(self.winfo_toplevel(), message)
        return profile

    def _rename_proxy_local_subscription_profile(
        self,
        profile: dict,
        *,
        show_message: bool,
    ):
        profile_id = str(profile.get("id") or "")
        name, _url = self._proxy_subscription_profile_form_values()
        if not name:
            name = Path(str(profile.get("source_path") or "")).stem or "本地 Clash 配置"
        lock_owned = False
        try:
            if not getattr(self, "_proxy_subscription_hot_update_lock_owned", False):
                if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                    raise RuntimeError("另一个标签页正在热更新订阅，请稍后再改名")
                lock_owned = True
            updated = remote_proxy.rename_proxy_subscription_profile(profile_id, name)
            state = remote_proxy.load_proxy_subscription_state()
        except Exception as exc:
            message = f"本地 Clash 配置改名失败: {exc}"
            self._set_proxy_status(message, "error")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return None
        finally:
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()
        self._refresh_proxy_subscription_profile_options(state)
        self._proxy_saved_subscription_load_generation += 1
        self._apply_proxy_subscription_profile_inputs(state)
        if show_message:
            message = f"已保存本地 Clash 配置名称: {updated.get('name')}"
            self._set_proxy_status(message, "success")
            show_toast(self.winfo_toplevel(), message)
        return updated

    def _delete_proxy_subscription_profile(self):
        if self._proxy_busy:
            show_toast(self.winfo_toplevel(), "当前代理操作正在运行，请稍后再删除订阅配置", is_error=True)
            return
        if not self._proxy_subscription_profile_combo:
            return
        label = self._proxy_subscription_profile_combo.get()
        profile_id = self._proxy_subscription_profile_options.get(label)
        if not profile_id:
            message = "当前没有可删除的订阅配置"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        try:
            local_bindings = local_proxy.local_proxy_service_bindings_for_profile(
                profile_id
            )
            ssh_bindings = remote_proxy.proxy_routing.ssh_bindings_for_profile(profile_id)
            if ssh_bindings:
                message = "该订阅正被 SSH 目标分流使用，请先在目标分流中解除绑定: " + "、".join(ssh_bindings)
                self._set_proxy_status(message, "warning")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return
        except Exception as exc:
            message = f"无法确认该订阅是否正被 Win11 服务分流使用，已取消删除: {exc}"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        if local_bindings:
            message = (
                "该订阅正被 Win11 服务分流使用；请先在“Win11 本机代理”中"
                "把对应服务改为“默认代理线路”或其他订阅，再删除"
            )
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        def do_delete():
            lock_owned = False
            try:
                if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                    raise RuntimeError("另一个标签页正在热更新订阅，请稍后再删除分组")
                lock_owned = True
                try:
                    latest_bindings = (
                        local_proxy.local_proxy_service_bindings_for_profile(
                            profile_id
                        )
                    )
                except Exception as exc:
                    message = (
                        "删除前无法重新确认该订阅是否正被 Win11 服务分流使用，"
                        f"已取消删除: {exc}"
                    )
                    self._set_proxy_status(message, "warning")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return
                if latest_bindings:
                    message = (
                        "删除前检测到该订阅已被 Win11 服务分流使用；"
                        "已取消删除，请先调整对应服务线路"
                    )
                    self._set_proxy_status(message, "warning")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return
                remote_proxy.delete_proxy_subscription_profile(profile_id)
                state = remote_proxy.load_proxy_subscription_state()
            except Exception as exc:
                message = f"订阅配置删除失败: {exc}"
                self._set_proxy_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return
            finally:
                if lock_owned:
                    remote_proxy.release_proxy_subscription_hot_update()
            self._refresh_proxy_subscription_profile_options(state)
            self._proxy_saved_subscription_load_generation += 1
            self._apply_proxy_subscription_profile_inputs(state)
            self._proxy_latency_results = {}
            self._proxy_latency_server_count = 0
            self._proxy_quality_results = {}
            self._proxy_prefer_quality_sort = False
            self._set_proxy_subscription_nodes(())
            message = "已删除订阅配置"
            self._set_proxy_status(message, "success")
            show_toast(self.winfo_toplevel(), message)
            if state.get("saved_path"):
                self._load_proxy_subscription_cache_for_state(state, self._proxy_saved_subscription_load_generation)

        ConfirmDialog(
            self.winfo_toplevel(),
            title="删除订阅配置",
            message=f"将删除订阅配置“{label}”及其本地缓存引用。确定继续吗？",
            on_confirm=do_delete,
        )

    def _on_proxy_subscription_profile_selected(self, label: str):
        if self._proxy_subscription_profile_loading:
            return
        if self._proxy_busy:
            self._restore_proxy_subscription_profile_combo()
            show_toast(self.winfo_toplevel(), "当前代理操作正在运行，请稍后再切换订阅配置", is_error=True)
            return
        target_label = str(label or "")
        profile_id = str(self._proxy_subscription_profile_options.get(target_label) or "")
        current_id = str(
            getattr(self, "_proxy_subscription_profile_edit_id", "") or ""
        )
        if profile_id == current_id and (
            profile_id or target_label == NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL
        ):
            self._restore_proxy_subscription_profile_combo()
            return
        if not profile_id and target_label != NEW_PROXY_SUBSCRIPTION_PROFILE_LABEL:
            self._restore_proxy_subscription_profile_combo()
            return
        if self._proxy_subscription_profile_form_dirty():
            self._restore_proxy_subscription_profile_combo()
            ConfirmDialog(
                self.winfo_toplevel(),
                title="放弃未保存的订阅修改？",
                message=(
                    "当前订阅名称或链接尚未保存。切换后这些修改会丢失；"
                    "如需保留，请先点击“保存修改”。"
                ),
                on_confirm=lambda: self._select_proxy_subscription_profile(
                    target_label,
                    profile_id,
                ),
            )
            return
        self._select_proxy_subscription_profile(target_label, profile_id)

    def _select_proxy_subscription_profile(self, label: str, profile_id: str):
        if not profile_id:
            self._enter_new_proxy_subscription_profile()
            return
        lock_owned = False
        try:
            if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                raise RuntimeError("另一个标签页正在热更新订阅，请稍后再切换分组")
            lock_owned = True
            remote_proxy.set_active_proxy_subscription_profile(profile_id)
            state = remote_proxy.load_proxy_subscription_state()
        except Exception as exc:
            try:
                self._restore_proxy_subscription_profile_combo()
            except Exception:
                pass
            message = f"订阅配置切换失败: {exc}"
            self._set_proxy_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        finally:
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()
        if self._proxy_subscription_profile_combo:
            self._proxy_subscription_profile_loading = True
            try:
                self._proxy_subscription_profile_combo.set(label)
            finally:
                self._proxy_subscription_profile_loading = False
        self._apply_proxy_subscription_profile_inputs(state)
        self._proxy_latency_results = {}
        self._proxy_latency_server_count = 0
        self._proxy_quality_results = {}
        self._proxy_prefer_quality_sort = False
        self._set_proxy_subscription_nodes(())
        self._proxy_saved_subscription_load_generation += 1
        self._load_proxy_subscription_cache_for_state(state, self._proxy_saved_subscription_load_generation)

    def _load_saved_proxy_subscription_ui(self):
        self._proxy_saved_subscription_after_id = None
        if not is_active_tab(self):
            self._deferred_proxy_saved_subscription_pending = True
            return
        if self._proxy_saved_subscription_loaded:
            return
        self._proxy_saved_subscription_loaded = True
        self._proxy_saved_subscription_load_generation += 1
        generation = self._proxy_saved_subscription_load_generation
        try:
            state = remote_proxy.load_proxy_subscription_state()
            auto_refresh = remote_proxy.proxy_subscription_auto_refresh_enabled("ssh")
        except Exception as exc:
            self._proxy_saved_subscription_loaded = False
            self._deferred_proxy_saved_subscription_pending = True
            self._set_proxy_cache_status("本机缓存: 订阅状态读取失败", "error")
            self._set_proxy_status(
                f"读取 SSH 代理订阅状态失败: {exc}",
                "error",
            )
            return
        preserve_editor = self._proxy_subscription_profile_blocks_automatic_refresh()
        if preserve_editor:
            self._refresh_proxy_subscription_profile_options(
                state,
                preserve_editor=True,
            )
        else:
            self._refresh_proxy_subscription_profile_options(state)
        if not preserve_editor:
            self._apply_proxy_subscription_profile_inputs(state)
        url = str(state.get("url") or "").strip()
        saved_path = str(state.get("saved_path") or "").strip()
        periodic_update = bool(state.get("ssh_periodic_update_enabled"))
        interval_minutes = str(state.get("ssh_periodic_update_interval_minutes") or "60")
        from core.subscription_auto_refresh import saved_server_names

        self._proxy_auto_refresh_var.set(auto_refresh)
        if not getattr(self, "_subscription_timer_restored", False):
            self._proxy_periodic_update_interval_saved = interval_minutes
            self._proxy_periodic_update_servers = saved_server_names(state.get("ssh_periodic_update_servers"))
            self._proxy_periodic_update_var.set(periodic_update)
            if self._proxy_periodic_update_entry:
                self._proxy_periodic_update_entry.delete(0, "end")
                self._proxy_periodic_update_entry.insert(0, interval_minutes)
            self._subscription_timer_restored = True
        self._proxy_strict_privacy_explicit = "ssh_strict_privacy" in state
        strict_privacy_var = getattr(self, "_proxy_strict_privacy_var", None)
        if strict_privacy_var is not None:
            strict_privacy_var.set(bool(state.get("ssh_strict_privacy")))

        if preserve_editor:
            self._set_proxy_cache_status("本机缓存: 已读取订阅列表，暂未切换草稿")
            self._set_proxy_status(
                "订阅状态已加载；检测到未保存输入，已保留当前草稿，未自动覆盖。",
                "warning",
            )
            self._schedule_proxy_periodic_update(initial=True)
            return

        if not saved_path:
            if url and auto_refresh:
                self._schedule_proxy_startup_refresh()
            self._schedule_proxy_periodic_update(initial=True)
            return

        self._load_proxy_subscription_cache_for_state(state, generation, auto_refresh=auto_refresh, schedule_periodic=True)

    def _load_proxy_subscription_cache_for_state(
        self,
        state: dict,
        generation: int,
        *,
        auto_refresh: bool = False,
        schedule_periodic: bool = False,
    ):
        url = str(state.get("url") or "").strip()
        saved_path = str(state.get("saved_path") or "").strip()
        if not saved_path:
            return
        self._set_proxy_cache_status("本机缓存: 正在后台恢复订阅...", "info")
        self._set_proxy_status("正在后台恢复本机缓存订阅；页面可先操作。")
        read = subscription_view.begin_read(self, state, generation)
        completed = False

        def finish(payload=None, *, error=""):
            nonlocal completed
            if completed or getattr(self, "_destroyed", False):
                return
            try:
                if not self.winfo_exists():
                    return
                if generation != self._proxy_saved_subscription_load_generation:
                    subscription_view.finish_read(self, read)
                    return
            except Exception:
                return
            completed = True
            if not subscription_view.finish_read(self, read):
                # A newer fetch has already updated this view.
                if schedule_periodic:
                    self._schedule_proxy_periodic_update(initial=True)
                return
            if error:
                # Keep the current nodes, measurement source and connection
                # fields together when any cache/metadata read fails.
                self._set_proxy_cache_status("本机缓存: 恢复失败，已保留当前节点", "error")
                self._set_proxy_status(
                    f"恢复本机订阅缓存失败: {error}；当前节点及未保存输入未改动。"
                    "可重新拉取订阅或在 Win11 代理页导入本地 YAML；已启用的自动刷新仍会按计划执行。",
                    "error",
                )
            else:
                cached_result = payload["cached"]
                if cached_result and cached_result.nodes:
                    self._retain_proxy_subscription_latencies(
                        cached_result.nodes, profile=(state.get("profiles") or {}).get(state.get("active_profile_id")),
                    )
                    self._proxy_quality_results = payload["qualities"]
                    self._proxy_prefer_quality_sort = bool(self._proxy_quality_results)
                    selected_key = subscription_view.selection_for_restore(self, state, getattr(self, "_proxy_subscription_picker", None))
                    self._set_proxy_subscription_nodes(cached_result.nodes, preserve_key=selected_key)
                    subscription_view.mark_snapshot(self, state)
                    self._select_proxy_subscription_node_by_key(selected_key)
                    self._use_selected_proxy_subscription_node(
                        show_message=False, persist_selection=False, preserve_manual=True,
                    )
                    source_label = "本地 YAML" if state.get("source_path") and not url else "订阅"
                    updated_at = state.get("last_fetched_at") or "-"
                    self._set_proxy_cache_status(*saved_cache_feedback(cached_result, state=state))
                    self._set_proxy_status(
                        f"已加载{source_label}缓存: {len(cached_result.nodes)} 个节点；更新时间 {updated_at}"
                    )
                else:
                    self._set_proxy_cache_status("本机缓存: 未找到可用节点", "warning")
                    self._set_proxy_status("未找到可用本机缓存；可在 Win11 代理页重新导入本地 YAML。", "warning")

            # Continue the existing refresh policy once; never retry a failed
            # disk-cache load recursively from its completion callback.
            if url and auto_refresh:
                self._schedule_proxy_startup_refresh()
            if schedule_periodic:
                self._schedule_proxy_periodic_update(initial=True)
            if not error and cached_result and cached_result.nodes:
                subscription_view.resume_quick_test(self, read, remote_proxy)

        def run():
            try:
                cached = remote_proxy.load_cached_proxy_subscription(state)
                payload = {
                    "cached": cached,
                    "qualities": remote_proxy.load_proxy_subscription_qualities(state) if cached and cached.nodes else {},
                }
            except Exception as exc:
                detail = safe_feedback_text(f"{type(exc).__name__}: {exc}")
                self._run_on_ui_thread(lambda: finish(error=detail))
                return
            self._run_on_ui_thread(lambda: finish(payload))

        try:
            threading.Thread(target=run, name="ssh-proxy-cache-load", daemon=True).start()
        except Exception as exc:
            finish(error=safe_feedback_text(f"无法启动缓存恢复任务 ({type(exc).__name__}): {exc}"))

    def _select_proxy_subscription_node_by_key(self, node_key: str) -> bool:
        if not node_key or not self._proxy_subscription_picker:
            return False
        return self._proxy_subscription_picker.select_by_key(node_key)

    def _on_proxy_auto_refresh_toggle(self):
        enabled = bool(self._proxy_auto_refresh_var.get())
        remote_proxy.set_proxy_subscription_auto_refresh(enabled, scope="ssh")
        if enabled:
            self._set_proxy_status("已开启 SSH 代理启动时刷新；下次打开 SSH 页会自动重新拉取订阅并保留可用缓存。", "success")
            if self._proxy_subscription_url_input():
                self._fetch_proxy_subscription(auto=True, show_message=False)
        else:
            self._cancel_proxy_startup_refresh()
            self._set_proxy_status("已关闭 SSH 代理启动时刷新。")

    def _schedule_proxy_startup_refresh(self):
        self._cancel_proxy_startup_refresh()
        self._proxy_startup_refresh_after_id = self.after(self.PROXY_STARTUP_REFRESH_DELAY_MS, self._run_proxy_startup_refresh)

    def _run_proxy_startup_refresh(self):
        self._proxy_startup_refresh_after_id = None
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        if self._proxy_subscription_url_input() and bool(self._proxy_auto_refresh_var.get()):
            self._fetch_proxy_subscription(auto=True, show_message=False)

    def _cancel_proxy_startup_refresh(self):
        if not self._proxy_startup_refresh_after_id:
            return
        try:
            self.after_cancel(self._proxy_startup_refresh_after_id)
        except Exception:
            pass
        self._proxy_startup_refresh_after_id = None

    def _proxy_periodic_update_interval_minutes(self) -> int:
        raw = self._proxy_periodic_update_entry.get().strip() if self._proxy_periodic_update_entry else ""
        try:
            value = int(raw or getattr(self, "_proxy_periodic_update_interval_saved", 60))
        except ValueError:
            value = 60
        value = min(max(value, 5), 1440)
        if self._proxy_periodic_update_entry and raw != str(value):
            self._proxy_periodic_update_entry.delete(0, "end")
            self._proxy_periodic_update_entry.insert(0, str(value))
        return value

    def _on_proxy_periodic_update_toggle(self):
        self._subscription_timer_restored = True
        enabled = bool(self._proxy_periodic_update_var.get())
        interval = self._proxy_periodic_update_interval_minutes()
        from core.subscription_auto_refresh import saved_server_names

        names = saved_server_names(self._selected_sync_server_names()) if enabled else ()
        if enabled and not names:
            self._proxy_periodic_update_var.set(False)
            self._cancel_proxy_periodic_update()
            self._set_proxy_status("请先勾选要定时刷新的 SSH 服务器，再开启定时热更新。", "warning")
            return
        self._proxy_periodic_update_servers = names
        self._proxy_periodic_update_interval_saved = interval
        try:
            remote_proxy.save_proxy_subscription_state(
                ssh_periodic_update_enabled=enabled,
                ssh_periodic_update_interval_minutes=interval,
                ssh_periodic_update_servers=list(names),
            )
        except Exception as exc:
            self._set_proxy_status(f"定时设置保存失败，仅本次运行生效：{exc}", "warning")
            self._schedule_proxy_periodic_update()
            return
        if enabled:
            self._set_proxy_status(f"已开启 SSH 定时刷新：每 {interval} 分钟更新已保存订阅及 {len(names)} 台已确认服务器；切换页面勾选不改变目标，退出程序后暂停。", "success")
        else:
            self._set_proxy_status("已关闭 SSH 代理定时热更新。")
        self._schedule_proxy_periodic_update(initial=not enabled)

    def _proxy_strict_privacy_setting(self) -> bool | None:
        """Return None until the user explicitly chooses, preserving each managed server."""

        variable = getattr(self, "_proxy_strict_privacy_var", None)
        if variable is None:
            return None
        explicit = getattr(self, "_proxy_strict_privacy_explicit", None)
        if explicit is False:
            return None
        try:
            return bool(variable.get())
        except Exception:
            return None

    def _on_proxy_strict_privacy_toggle(self):
        enabled = bool(self._proxy_strict_privacy_var.get())
        # Do not visually commit a routing-mode change before confirmation.
        self._proxy_strict_privacy_var.set(not enabled)
        if enabled:
            title = "开启 SSH 应用层严格隐私"
            message = (
                "开启后，凡是已进入远端 mihomo 的公网流量都不再 DIRECT，"
                "并使用代理内 DoH、关闭 mihomo IPv6。\n\n"
                "这不是 VPN/TUN，无法阻止忽略代理的程序、系统 DNS/IPv6 或 WebRTC/UDP 绕过。\n\n"
                "本次只保存模式；下次部署、手动热更新或定时热更新时应用。"
                "应用后请重启远端 Codex、Claude Code、VS Code Server，并打开新 shell。"
            )
        else:
            title = "关闭 SSH 应用层严格隐私"
            message = (
                "关闭后，远端 mihomo 恢复兼容分流；未命中 AI 规则的流量可能 DIRECT。\n\n"
                "本次只保存模式；下次部署、手动热更新或定时热更新时应用。"
                "应用后请重启远端 Codex、Claude Code、VS Code Server，并打开新 shell。"
            )

        def commit():
            try:
                remote_proxy.save_proxy_subscription_state(ssh_strict_privacy=enabled)
            except Exception as exc:
                error = f"保存 SSH 严格隐私模式失败: {exc}"
                self._set_proxy_status(error, "error")
                show_toast(self.winfo_toplevel(), error, is_error=True)
                return
            self._proxy_strict_privacy_explicit = True
            self._proxy_strict_privacy_var.set(enabled)
            mode = "严格隐私" if enabled else "兼容分流"
            status = (
                f"已保存 SSH {mode}模式；下次部署/热更新时应用。"
                "应用后请重启远端 Codex、Claude Code、VS Code Server，并打开新 shell。"
            )
            self._set_proxy_status(status, "warning" if enabled else "info")
            show_toast(self.winfo_toplevel(), status)

        ConfirmDialog(
            self.winfo_toplevel(),
            title=title,
            message=message,
            on_confirm=commit,
        )

    def _on_proxy_periodic_interval_edited(self, _event=None):
        interval = self._proxy_periodic_update_interval_minutes()
        if str(interval) == str(getattr(self, "_proxy_periodic_update_interval_saved", 60)):
            return
        self._proxy_periodic_update_interval_saved = interval
        try:
            remote_proxy.save_proxy_subscription_state(ssh_periodic_update_interval_minutes=interval)
        except Exception as exc:
            self._set_proxy_status(f"刷新间隔保存失败，仅本次运行生效：{exc}", "warning")
        self._schedule_proxy_periodic_update()

    def _restore_periodic_subscription_timer(self, state: dict):
        """Restore a confirmed host allowlist without creating a remote session."""
        if getattr(self, "_subscription_timer_restored", False):
            return
        from core.subscription_auto_refresh import saved_server_names

        self._proxy_periodic_update_var.set(bool(state.get("ssh_periodic_update_enabled")))
        self._proxy_periodic_update_servers = saved_server_names(state.get("ssh_periodic_update_servers"))
        try:
            interval = min(max(int(state.get("ssh_periodic_update_interval_minutes") or 60), 5), 1440)
        except (TypeError, ValueError):
            interval = 60
        self._proxy_periodic_update_interval_saved = interval
        if self._proxy_periodic_update_entry:
            self._proxy_periodic_update_entry.delete(0, "end")
            self._proxy_periodic_update_entry.insert(0, str(interval))
        if bool(self._proxy_periodic_update_var.get()) and not self._proxy_periodic_update_servers:
            self._set_proxy_status("旧定时设置尚未确认 SSH 目标；请勾选服务器后重新开启定时热更新。", "warning")
        if not getattr(self, "_proxy_periodic_update_after_id", None) and not self._proxy_periodic_update_running:
            self._schedule_proxy_periodic_update(initial=True)
        self._subscription_timer_restored = True

    def _schedule_proxy_periodic_update(self, initial: bool = False, *, retry: bool = False, delay_seconds=None):
        if getattr(self, "_destroyed", False) or not bool(self._proxy_periodic_update_var.get()):
            self._cancel_proxy_periodic_update()
            return
        # Background completion must not consume an unconfirmed entry draft.
        try:
            interval_minutes = min(max(int(self._proxy_periodic_update_interval_saved), 5), 1440)
        except (AttributeError, TypeError, ValueError, OverflowError):
            interval_minutes = 60
        delay_minutes = 1 if initial or retry else interval_minutes
        from ui.subscription_auto_refresh import periodic_refresh_delay_ms

        delay_ms = periodic_refresh_delay_ms(delay_minutes * 60, delay_seconds)
        replacement = self.after(delay_ms, self._run_proxy_periodic_update)
        # A scheduling error must not discard a still-valid earlier timer.
        self._cancel_proxy_periodic_update()
        self._proxy_periodic_update_after_id = replacement
        self._proxy_periodic_update_deadline = time.monotonic() + delay_ms / 1000

    def _cancel_proxy_periodic_update(self):
        self._proxy_periodic_update_deadline = None
        if not self._proxy_periodic_update_after_id:
            return
        try:
            self.after_cancel(self._proxy_periodic_update_after_id)
        except Exception:
            pass
        self._proxy_periodic_update_after_id = None

    def _run_proxy_manual_hot_update(self):
        self._start_proxy_subscription_hot_update(manual=True)

    def _run_proxy_periodic_update(self):
        self._proxy_periodic_update_after_id = None
        self._proxy_periodic_update_deadline = None
        if getattr(self, "_destroyed", False) or not bool(self._proxy_periodic_update_var.get()):
            return
        try:
            self._start_proxy_subscription_hot_update(manual=False)
        except Exception as exc:
            self._set_proxy_status(f"SSH 定时刷新未启动，1 分钟后重试：{exc}", "warning")
            self._schedule_proxy_periodic_update(retry=True)

    def _start_proxy_subscription_hot_update(self, *, manual: bool):
        if not manual:
            from ui.subscription_auto_refresh import start_saved_refresh

            start_saved_refresh(self, scope="ssh", thread_factory=threading.Thread)
            return
        mode = "手动" if manual else "定时"
        if self._proxy_periodic_update_running or self._proxy_busy or self._ssh_busy:
            if manual:
                message = "已有 SSH 或代理操作正在进行，请稍等"
                self._set_proxy_status(message, "warning")
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self._schedule_proxy_periodic_update()
            return
        if not manual and self._proxy_subscription_profile_blocks_automatic_refresh():
            self._set_proxy_status(
                "检测到正在新建订阅或存在未保存修改，本次 SSH 定时热更新已延后。",
                "warning",
            )
            self._schedule_proxy_periodic_update()
            return
        url = self._proxy_subscription_url_input()
        if not url:
            message = f"SSH 代理{mode}热更新跳过：尚未设置订阅链接。"
            self._set_proxy_status(message, "warning")
            if manual:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self._schedule_proxy_periodic_update()
            return
        server_names = tuple(self._selected_sync_server_names())
        if not server_names:
            message = f"SSH 代理{mode}热更新跳过：尚未选择 SSH 目标。"
            self._set_proxy_status(message, "warning")
            if manual:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self._schedule_proxy_periodic_update()
            return
        lock_owned = False
        busy_started = False
        try:
            if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                message = "另一个订阅热更新正在进行，请稍后再试"
                self._set_proxy_status(message, "warning")
                if manual:
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                self._schedule_proxy_periodic_update()
                return
            lock_owned = True

            # 保存订阅会激活对应分组；必须与后续拉取和运行态更新共用同一把
            # 跨标签锁，避免先切换全局分组、随后才发现另一页正在热更新。
            profile = subscription_fetch.save_reserved_profile(self, scope="ssh")
            if not profile:
                remote_proxy.release_proxy_subscription_hot_update()
                lock_owned = False
                self._schedule_proxy_periodic_update()
                return
            profile_id = str(profile.get("id") or "")
            if not profile_id:
                raise RuntimeError("订阅分组 ID 为空")
            strict_privacy = self._proxy_strict_privacy_setting()

            self._cancel_proxy_periodic_update()
            self._proxy_saved_subscription_load_generation += 1
            generation = self._proxy_saved_subscription_load_generation
            selected_key_before = str(
                profile.get("selected_node_key") or self._selected_proxy_subscription_node_key()
            )
            self._proxy_periodic_update_running = True
            self._set_proxy_busy(True)
            busy_started = True
            self._set_proxy_cache_status(f"本机缓存: SSH {mode}热更新中...")
            self._set_proxy_status(
                f"正在{mode}刷新订阅，并热更新 "
                f"{self._format_server_target(list(server_names))} 上运行中的代理..."
            )
        except Exception as exc:
            self._proxy_periodic_update_running = False
            if busy_started:
                self._set_proxy_busy(False)
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()
                lock_owned = False
            message = safe_feedback_text(f"SSH 代理{mode}热更新启动失败: {exc}")
            self._set_proxy_cache_status(f"本机缓存: SSH {mode}热更新未启动", "warning")
            self._set_proxy_status(message, "error" if manual else "warning")
            if manual:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self._schedule_proxy_periodic_update()
            return

        def run():
            payload = {
                "fetch_ok": False,
                "result": None,
                "fetch_error": "",
                "batch": None,
                "apply_error": "",
                "profile": dict(profile),
                "profile_changed": False,
            }
            try:
                try:
                    allow_direct_fallback = (
                        local_proxy.local_proxy_subscription_direct_fallback_allowed()
                    )
                    result = remote_proxy.fetch_proxy_subscription(
                        url,
                        profile_id=profile_id,
                        activate=False,
                        **subscription_fetch.download_options(profile),
                        allow_direct_fallback=allow_direct_fallback,
                        recovery_proxy_provider=(
                            local_proxy.local_proxy_subscription_recovery_session
                        ),
                    )
                except Exception as exc:
                    payload["fetch_error"] = str(exc)
                else:
                    payload["fetch_ok"] = True
                    payload["result"] = result
                    try:
                        state = remote_proxy.load_proxy_subscription_state()
                        subscription_fetch.check_current(state, profile, result)
                        profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
                        profile_snapshot = dict(profiles.get(profile_id) or profile)
                        payload["profile"] = profile_snapshot
                        if str(state.get("active_profile_id") or "") != profile_id:
                            payload["profile_changed"] = True
                        else:
                            quality_results = dict(profile_snapshot.get("node_qualities") or {})
                            persist_selection = len(server_names) == 1
                            refresh_kwargs = {
                                "quality_results": quality_results,
                                "profile_id": profile_id,
                                "persist_selection": persist_selection,
                            }
                            if strict_privacy is not None:
                                refresh_kwargs["strict_privacy"] = strict_privacy
                            try:
                                payload["batch"] = self._run_server_batch(
                                    list(server_names),
                                    lambda server_name: remote_proxy.refresh_running_ai_proxy_from_subscription(
                                        server_name,
                                        result.nodes,
                                        **refresh_kwargs,
                                    ),
                                )
                            except Exception as exc:
                                payload["apply_error"] = str(exc)
                            try:
                                refreshed_state = remote_proxy.load_proxy_subscription_state()
                                refreshed_profiles = (
                                    refreshed_state.get("profiles")
                                    if isinstance(refreshed_state.get("profiles"), dict)
                                    else {}
                                )
                                payload["profile"] = dict(
                                    refreshed_profiles.get(profile_id) or profile_snapshot
                                )
                            except Exception:
                                pass
                    except Exception as exc:
                        payload["apply_error"] = f"无法确认当前订阅分组，已跳过运行态更新: {exc}"
            finally:
                remote_proxy.release_proxy_subscription_hot_update()

            def finish():
                if not self.winfo_exists():
                    return
                self._proxy_periodic_update_running = False
                self._set_proxy_busy(False)
                try:
                    if generation != self._proxy_saved_subscription_load_generation:
                        return
                    if not payload["fetch_ok"]:
                        message = f"SSH 代理{mode}热更新拉取失败: {payload['fetch_error']}"
                        self._set_proxy_cache_status(
                            f"本机缓存: SSH {mode}热更新拉取失败，继续使用已有节点",
                            "warning",
                        )
                        self._set_proxy_status(message, "error" if manual else "warning")
                        if manual:
                            show_toast(self.winfo_toplevel(), message, is_error=True)
                        return

                    result = payload["result"]
                    proxy_warning = str(getattr(result, "proxy_warning", "") or "").strip()

                    if payload["profile_changed"]:
                        message = (
                            f"SSH 代理{mode}热更新已刷新原分组缓存；"
                            "检测到当前订阅分组已切换，未修改远端运行节点"
                        )
                        if proxy_warning:
                            message = f"{proxy_warning}；{message}"
                        self._set_proxy_status(message, "warning")
                        if manual:
                            show_toast(self.winfo_toplevel(), message, is_error=True)
                        return

                    current_state = remote_proxy.load_proxy_subscription_state()
                    if str(current_state.get("active_profile_id") or "") != profile_id:
                        message = (
                            f"SSH 代理{mode}热更新已完成，但当前分组已切换；"
                            "新节点保存在原分组，当前界面保持不变"
                        )
                        if proxy_warning:
                            message = f"{proxy_warning}；{message}"
                        self._set_proxy_status(message, "warning")
                        if manual:
                            show_toast(self.winfo_toplevel(), message, is_error=True)
                        return
                    subscription_fetch.check_current(current_state, profile, result)
                    current_profiles = (
                        current_state.get("profiles")
                        if isinstance(current_state.get("profiles"), dict)
                        else {}
                    )
                    profile_snapshot = dict(
                        current_profiles.get(profile_id) or payload.get("profile") or {}
                    )
                    # Retain our own source-qualified SSH results; never import
                    # the shared Win11 measurements into a remote view.
                    self._retain_proxy_subscription_latencies(result.nodes, profile=profile_snapshot)
                    self._proxy_quality_results = dict(profile_snapshot.get("node_qualities") or {})
                    self._proxy_prefer_quality_sort = bool(self._proxy_quality_results)
                    selected_key = (
                        str(profile_snapshot.get("selected_node_key") or selected_key_before)
                        if len(server_names) == 1
                        else selected_key_before
                    )
                    self._set_proxy_subscription_nodes(result.nodes, preserve_key=selected_key)
                    subscription_view.mark_displayed_cache(self, current_profiles, profile_id, result)
                    self._set_proxy_cache_status(*cache_feedback(
                        f"本机缓存: SSH {mode}热更新已保存 {len(result.nodes)} 个节点", result,
                    ))

                    if payload["apply_error"]:
                        message = (
                            "SSH 订阅已刷新；远端运行代理热更新失败，原节点保持不变: "
                            f"{payload['apply_error']}"
                        )
                        severity = "warning"
                    else:
                        batch = payload.get("batch") or {}
                        results = list(batch.get("results") or [])
                        failures = list(batch.get("failures") or [])
                        successful = [
                            item for item in results if self._proxy_hot_update_result_successful(item)
                        ]
                        incomplete = [item for item in results if item not in successful]
                        skipped = [
                            item for item in incomplete if self._proxy_hot_update_result_skipped(item)
                        ]
                        result_failures = [item for item in incomplete if item not in skipped]
                        if successful and (incomplete or failures):
                            message = (
                                f"SSH 代理{mode}热更新部分成功: "
                                + " | ".join(results)
                            )
                            if failures:
                                message += " | 失败: " + "；".join(failures)
                            severity = "warning"
                        elif successful:
                            message = f"SSH 代理{mode}热更新完成: " + " | ".join(results)
                            severity = "success"
                        elif result_failures or failures:
                            details = [*result_failures, *failures]
                            message = f"SSH 代理{mode}热更新失败: " + " | ".join(details)
                            severity = "warning"
                        elif skipped:
                            message = f"SSH 代理{mode}热更新未执行: " + " | ".join(skipped)
                            severity = "warning"
                        else:
                            message = f"SSH 代理{mode}热更新未执行: 无运行中代理需要更新"
                            severity = "warning"
                    if proxy_warning:
                        message = f"{proxy_warning}；{message}"
                        severity = "warning"
                    self._set_proxy_status(message, severity)
                    if manual:
                        show_toast(self.winfo_toplevel(), message, is_error=severity != "success")
                except Exception as exc:
                    message = safe_feedback_text(f"SSH 订阅已刷新，但界面同步失败: {exc}")
                    self._set_proxy_cache_status("本机缓存: 未同步到当前列表，请重新查看", "warning")
                    self._set_proxy_status(message, "warning")
                    if manual:
                        show_toast(self.winfo_toplevel(), message, is_error=True)
                finally:
                    self._schedule_proxy_periodic_update()

            self._run_on_ui_thread(subscription_fetch.once_on_ui(finish))

        try:
            subscription_fetch.start_thread(run, name=f"ssh-proxy-{mode}-hot-update")
            lock_owned = False
        except Exception as exc:
            self._proxy_periodic_update_running = False
            if busy_started:
                self._set_proxy_busy(False)
            message = safe_feedback_text(f"SSH 代理{mode}热更新启动失败: {exc}")
            self._set_proxy_cache_status(f"本机缓存: SSH {mode}热更新未启动", "warning")
            self._set_proxy_status(message, "error" if manual else "warning")
            if manual:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self._schedule_proxy_periodic_update()
        finally:
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()

    def _proxy_periodic_update_message_severity(self, message: str) -> str:
        text = str(message or "")
        if any(
            marker in text
            for marker in ("失败", "未完全", "跳过", "不可用", "没有测到", "已保留", "不合格")
        ):
            return "warning"
        return "success"

    def _proxy_subscription_url_input(self) -> str:
        if not self._proxy_subscription_entry:
            return ""
        return self._proxy_subscription_entry.get().strip()

    def _selected_proxy_subscription_node_key(self) -> str:
        if not self._proxy_subscription_picker:
            return ""
        return self._proxy_subscription_picker.selected_key()

    def _set_proxy_subscription_nodes(self, nodes, preserve_key: str = ""):
        current_key = preserve_key or self._selected_proxy_subscription_node_key()
        self._proxy_subscription_nodes = list(
            remote_proxy.sort_proxy_subscription_nodes(
                nodes or [],
                self._proxy_latency_results,
                self._proxy_quality_results,
                self._proxy_prefer_quality_sort,
            )
        )
        options = {}
        for item in self._proxy_subscription_nodes:
            options[remote_proxy.proxy_subscription_node_key(item)] = item
        self._proxy_subscription_options = options

        if not self._proxy_subscription_picker:
            return
        self._proxy_subscription_picker.set_nodes(
            self._proxy_subscription_nodes,
            self._proxy_latency_results,
            current_key,
            self._proxy_quality_results,
            prefer_quality=self._proxy_prefer_quality_sort,
        )
        self._proxy_subscription_picker.set_enabled(bool(options) and not self._proxy_busy)
        if current_key:
            self._select_proxy_subscription_node_by_key(current_key)
        if self._proxy_use_node_button:
            self._proxy_use_node_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if self._proxy_hot_update_button:
            self._proxy_hot_update_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if self._proxy_latency_button:
            self._proxy_latency_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if getattr(self, "_proxy_latency_all_button", None):
            self._proxy_latency_all_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if getattr(self, "_proxy_latency_missing_button", None):
            self._proxy_latency_missing_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if self._proxy_quality_button:
            self._proxy_quality_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        if self._proxy_ping0_button:
            self._proxy_ping0_button.configure(state="normal" if options and not self._proxy_busy else "disabled")
        self._refresh_proxy_subscription_action_hint()

    def _refresh_proxy_subscription_action_hint(self):
        if not self._proxy_subscription_action_hint_label:
            return
        scope = self._proxy_subscription_batch_scope_label()
        settings = network_diagnostic_settings.load_settings()
        configured_services = settings.enabled_services()
        services = remote_proxy.proxy_quality_effective_services(settings, configured_services)
        skipped_services = [service for service in configured_services if service not in services]
        if services:
            source_text = (
                "可执行质量源: "
                + remote_proxy.quality_source_label_from_settings(settings, services)
            )
            if skipped_services:
                source_text += (
                    "\n缺 Key 已跳过: "
                    + remote_proxy.quality_source_label_from_settings(settings, skipped_services)
                )
        else:
            source_text = "可执行质量源: 无"
            if skipped_services:
                source_text += (
                    "\n已启用但缺 Key: "
                    + remote_proxy.quality_source_label_from_settings(settings, skipped_services)
                )
            else:
                source_text += "\n请先启用检测源"
        color = COLORS["warning"] if skipped_services or not services else COLORS["muted_soft"]
        self._proxy_subscription_action_hint_label.configure(
            text=(
                f"勾选/筛选范围: {scope}\n"
                "全部和补测忽略勾选与筛选。补测只查各服务器缺失或过期的结果。\n"
                "自动选优不选香港；香港仍可手动使用\n"
                f"{source_text}"
            ),
            text_color=color,
        )

    def _fetch_proxy_subscription(self, auto: bool = False, show_message: bool = True):
        if self._proxy_busy or self._proxy_periodic_update_running:
            if show_message:
                show_toast(self.winfo_toplevel(), "订阅正在拉取中，请稍等", is_error=True)
            return
        if auto and self._proxy_subscription_profile_blocks_automatic_refresh():
            self._set_proxy_status(
                "检测到正在新建订阅或存在未保存修改，本次启动自动刷新已跳过。",
                "warning",
            )
            return
        url = self._proxy_subscription_url_input()
        if not url:
            message = "请先粘贴订阅链接"
            self._set_proxy_status(message, "warning")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        try:
            previous_active_id = str(
                remote_proxy.load_proxy_subscription_state().get("active_profile_id") or ""
            )
        except Exception:
            previous_active_id = ""
        release = subscription_fetch.reserve_download()
        if release is None:
            message = "另一项订阅更新正在进行，请稍后再拉取"
            self._set_proxy_status(message, "warning")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        ready = False
        try:
            profile = subscription_fetch.save_reserved_profile(self, scope="ssh")
            if not profile:
                return
            self._proxy_saved_subscription_load_generation += 1
            generation = self._proxy_saved_subscription_load_generation
            profile_id = str(profile.get("id") or "")
            self._set_proxy_busy(True)
            self._set_proxy_cache_status("本机缓存: 正在刷新订阅..." if auto else "本机缓存: 正在拉取订阅...")
            self._set_proxy_status("正在自动刷新订阅..." if auto else "正在拉取订阅并解析节点...")
            ready = True
        finally:
            if not ready:
                release()

        def run():
            try:
                allow_direct_fallback = (
                    local_proxy.local_proxy_subscription_direct_fallback_allowed()
                )
                result = remote_proxy.fetch_proxy_subscription(
                    url,
                    profile_id=profile_id,
                    activate=False,
                    **subscription_fetch.download_options(profile),
                    allow_direct_fallback=allow_direct_fallback,
                    recovery_proxy_provider=(
                        local_proxy.local_proxy_subscription_recovery_session
                    ),
                )
                payload = {
                    "ok": True,
                    "result": result,
                    "error": None,
                    "cached": None,
                    "cached_state": {},
                    "qualities": {},
                }
            except Exception as e:
                cached = None
                cached_state = {}
                qualities = {}
                try:
                    failed_state = remote_proxy.load_proxy_subscription_state()
                    profiles = failed_state.get("profiles")
                    if isinstance(profiles, dict):
                        cached_state = dict(profiles.get(profile_id) or {})
                    if cached_state:
                        cached = remote_proxy.load_cached_proxy_subscription(cached_state)
                        if cached and cached.nodes:
                            qualities = remote_proxy.load_proxy_subscription_qualities(cached_state)
                except Exception:
                    cached = None
                    cached_state = {}
                    qualities = {}
                payload = {
                    "ok": False,
                    "result": None,
                    "error": str(e),
                    "cached": cached,
                    "cached_state": cached_state,
                    "qualities": qualities,
                }
            finally:
                release()

            def finish():
                if not self.winfo_exists():
                    return
                self._set_proxy_busy(False)
                if generation != self._proxy_saved_subscription_load_generation:
                    return
                try:
                    current_state = remote_proxy.load_proxy_subscription_state()
                    if str(current_state.get("active_profile_id") or "") == profile_id:
                        subscription_fetch.check_current(
                            current_state, profile, payload["result"], cached=payload["cached_state"],
                        )
                except Exception as exc:
                    message = safe_feedback_text(f"未覆盖当前节点列表: {exc}")
                    self._set_proxy_cache_status("本机缓存: 订阅状态有变，请重新查看", "warning")
                    self._set_proxy_status(message, "warning")
                    if show_message:
                        show_toast(self.winfo_toplevel(), message, is_error=True)
                    return
                if str(current_state.get("active_profile_id") or "") != profile_id:
                    self._refresh_proxy_subscription_profile_options(current_state)
                    self._apply_proxy_subscription_profile_inputs(current_state)
                    self._proxy_latency_results = {}
                    self._proxy_latency_server_count = 0
                    self._proxy_quality_results = {}
                    self._proxy_prefer_quality_sort = False
                    self._set_proxy_subscription_nodes(())
                    message = "订阅操作完成时当前分组已切换，未覆盖当前页面。"
                    if not payload["ok"]:
                        message = f"订阅拉取失败，且当前分组已切换: {payload['error']}"
                    self._set_proxy_status(message, "warning")
                    if str(current_state.get("saved_path") or "").strip():
                        self._load_proxy_subscription_cache_for_state(current_state, generation)
                    if show_message:
                        show_toast(self.winfo_toplevel(), message, is_error=not payload["ok"])
                    return
                if not payload["ok"]:
                    cached = payload.get("cached")
                    if cached and cached.nodes:
                        cached_state = payload.get("cached_state") or {}
                        self._retain_proxy_subscription_latencies(cached.nodes, profile=cached_state)
                        self._proxy_quality_results = payload.get("qualities") or {}
                        self._proxy_prefer_quality_sort = bool(self._proxy_quality_results)
                        selected_key = str(cached_state.get("selected_node_key") or "")
                        self._set_proxy_subscription_nodes(cached.nodes, preserve_key=selected_key)
                        subscription_view.mark_displayed_cache(self, {profile_id: cached_state}, profile_id, cached)
                        self._select_proxy_subscription_node_by_key(selected_key)
                        self._use_selected_proxy_subscription_node(
                            show_message=False,
                            persist_selection=False,
                            preserve_manual=True,
                        )
                    retain_in_memory = (
                        previous_active_id == profile_id and bool(self._proxy_subscription_options)
                    )
                    if (cached and cached.nodes) or retain_in_memory:
                        prefix = "自动刷新" if auto else "订阅拉取"
                        message = f"{prefix}失败，已保留本机缓存: {payload['error']}"
                        severity = "warning"
                        self._set_proxy_cache_status(*cache_feedback(
                            "本机缓存: 拉取失败，继续使用已有节点", cached, "warning",
                        ))
                    else:
                        self._set_proxy_subscription_nodes(())
                        message = f"订阅拉取失败: {payload['error']}"
                        severity = "error"
                        self._set_proxy_cache_status("本机缓存: 拉取失败", "error")
                    self._set_proxy_status(message, severity)
                    if show_message:
                        show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                result = payload["result"]
                state = current_state
                self._retain_proxy_subscription_latencies(result.nodes, profile=(state.get("profiles") or {}).get(profile_id))
                self._proxy_quality_results = remote_proxy.load_proxy_subscription_qualities(state)
                self._proxy_prefer_quality_sort = bool(self._proxy_quality_results)
                selected_key = str(state.get("selected_node_key") or "")
                self._set_proxy_subscription_nodes(result.nodes, preserve_key=selected_key)
                subscription_view.mark_displayed_cache(self, state.get("profiles") or {}, profile_id, result)
                if not self._select_proxy_subscription_node_by_key(selected_key):
                    self._use_selected_proxy_subscription_node(
                        show_message=False,
                        profile_id=profile_id,
                        preserve_manual=True,
                    )
                else:
                    self._use_selected_proxy_subscription_node(show_message=False, persist_selection=False, preserve_manual=True)
                self._set_proxy_cache_status(*cache_feedback(
                    f"本机缓存: 已保存 {len(result.nodes)} 个节点", result,
                ))
                selected = self._proxy_subscription_picker.selected_item() if self._proxy_subscription_picker else None
                if selected:
                    message = f"订阅已保存到本机缓存；识别到 {len(result.nodes)} 个节点，已填入当前选择。"
                    severity = "success"
                else:
                    message = (
                        f"订阅已保存到本机缓存；识别到 {len(result.nodes)} 个节点。"
                        "没有可自动选择的非香港节点；香港节点仍可手动选择。"
                    )
                    severity = "warning"
                proxy_warning = str(getattr(result, "proxy_warning", "") or "").strip()
                if proxy_warning:
                    message = f"{proxy_warning}；{message}"
                    severity = "warning"
                self._set_proxy_status(message, severity)
                if show_message:
                    show_toast(self.winfo_toplevel(), message)

            self._run_on_ui_thread(subscription_fetch.once_on_ui(finish))

        try:
            subscription_fetch.start_thread(run, name="ssh-proxy-subscription-fetch")
        except Exception as exc:
            release()
            self._set_proxy_busy(False)
            message = safe_feedback_text(
                f"订阅拉取任务未能启动 ({type(exc).__name__}): {exc}；已有节点及缓存未改动，可重新拉取。"
            )
            self._set_proxy_cache_status("本机缓存: 拉取任务未启动，已有节点未改动", "warning")
            self._set_proxy_status(message, "warning" if auto else "error")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)

    def _open_proxy_quality_dialog(self):
        top = self.winfo_toplevel()
        if hasattr(top, "_show_proxy_quality_dialog"):
            dialog = top._show_proxy_quality_dialog()
            if dialog is not None:
                self._refresh_proxy_subscription_action_hint()
                self._set_proxy_status("已打开代理质量检测；可配置检测源和 API Key 池。")
                show_toast(top, "已打开代理质量检测，可选择 Net.Coffee / Ping0 / ProxyCheck / ipapi.is / VPNAPI")
            else:
                self._set_proxy_status("代理质量检测窗口打开失败。", "error")
                show_toast(top, "代理质量检测窗口打开失败", is_error=True)
            return
        self._set_proxy_status("无法打开代理质量检测窗口。", "error")
        show_toast(top, "无法打开代理质量检测窗口", is_error=True)

    def _measure_selected_proxy_subscription_quality(self):
        self._measure_proxy_subscription_qualities()

    def _measure_proxy_subscription_latencies(self, *, all_nodes: bool = False, missing_only: bool = False, _restored=False):
        if self._proxy_busy or getattr(self, "_ssh_busy", False):
            show_toast(self.winfo_toplevel(), "远端代理操作正在进行中，请稍等", is_error=True)
            return
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        if not _restored and self.__dict__.get("_displayed_subscription_cache"):
            self._sync_shared_proxy_subscription_profile()
        if subscription_view.loading(self, self._proxy_saved_subscription_load_generation):
            subscription_view.wait_for_cache(self, all_nodes=all_nodes, missing_only=missing_only, server_names=server_names)
            return
        if not self._proxy_subscription_nodes:
            message = "请先拉取订阅，再对 SSH 目标测速"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        target_label = self._format_server_target(server_names)
        self._sync_proxy_latency_target_context(server_names)
        target_signature = self._proxy_latency_source_signature(server_names)
        target_generation = getattr(self, "_proxy_latency_target_generation", 0)
        if missing_only:
            scope_nodes = subscription_view.missing_nodes(self._proxy_subscription_nodes, self._proxy_latency_results)
            if not scope_nodes:
                self._set_proxy_status("当前订阅已全部测完且结果未过期，无需补测。")
                return
        else:
            scope_nodes = tuple(self._proxy_subscription_nodes if all_nodes else self._proxy_subscription_batch_nodes())
            scope_label = (
                f"当前订阅全部 {len(scope_nodes)} 个节点（忽略筛选与勾选）"
                if all_nodes else self._proxy_subscription_batch_scope_label()
            )
        if not scope_nodes:
            message = "当前节点分组没有可测速的节点"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        profile_id = self._current_proxy_subscription_profile_id()
        generation = self._proxy_saved_subscription_load_generation
        origin = subscription_view.measurement_origin(self)
        selected_key = (self._selected_proxy_subscription_node_key()
                        if getattr(self, "_proxy_subscription_picker", None) else "")
        scope_by_key = {remote_proxy.proxy_subscription_node_key(item): item for item in scope_nodes}
        scope_keys = scope_by_key.keys()
        plan = SSHLatencyPlan(server_names, scope_by_key, self._proxy_latency_results, missing_only=missing_only)
        expected_count = plan.count
        if missing_only:
            if not expected_count:
                self._set_proxy_status("当前订阅已全部测完且结果未过期，无需补测。")
                return
            scope_label = f"补测当前订阅 {len(scope_keys)} 个节点（忽略筛选与勾选）"
            if plan.reused:
                scope_label = f"补测 {len(scope_keys)} 个节点（本次 {expected_count} 项，沿用 {plan.reused} 项）"
        cancel_event = threading.Event()
        self._proxy_latency_cancel_event = cancel_event

        def coverage(values):
            # A node can be usable on one server and untested on another.
            # Count the same (server, node) pairs during progress and at finish.
            passed = failed = cancelled = incomplete = 0
            for value in values:
                if remote_proxy.proxy_node_latency_ok(value):
                    passed += 1
                elif remote_proxy.proxy_node_latency_cancelled(value):
                    cancelled += 1
                elif (value is None or remote_proxy.proxy_node_latency_incomplete(value)
                      or remote_proxy.proxy_node_latency_invalid(value)):
                    incomplete += 1
                else:
                    failed += 1
            return f"可连 {passed}，失败 {failed}，取消 {cancelled}，未完成 {incomplete}", passed, bool(cancelled)

        def same_targets():
            return (target_generation == getattr(self, "_proxy_latency_target_generation", 0)
                    and target_signature == self._proxy_latency_source_signature(
                        getattr(self, "_selected_server_names", server_names),
                    ))

        def same_context():
            return bool(
                not getattr(self, "_destroyed", False)
                and generation == self._proxy_saved_subscription_load_generation
                and profile_id == self._current_proxy_subscription_profile_id()
                and subscription_view.measurement_current(self, profile_id, origin)
                and same_targets()
            )

        previous_snapshot = {}
        by_server = plan.combined({})

        def show_progress(partial):
            nonlocal previous_snapshot
            if not same_context() or self._proxy_latency_cancel_event is not cancel_event:
                return
            changed_keys = set()
            for pair, value in partial.items():
                if previous_snapshot.get(pair) is not value:
                    name, key = pair
                    by_server[name][key] = plan.display_value(name, key, value)
                    changed_keys.add(key)
            previous_snapshot = partial
            # A failure on the first server is not a verdict for the other
            # servers. Do not re-date unchanged verdicts on each partial paint.
            completed_nodes = [scope_by_key[key] for key in changed_keys
                               if all(key in values for values in by_server.values())]
            if completed_nodes:
                updated = self._aggregate_proxy_latency_results(by_server, len(server_names), completed_nodes)
                self._proxy_latency_results = {**self._proxy_latency_results, **updated}
                self._proxy_prefer_quality_sort = False
                self._set_proxy_subscription_nodes(self._proxy_subscription_nodes, preserve_key=selected_key)
            summary, _, _ = coverage(partial.values())
            phase = "正在停止，等待当前 SSH 建连或远端小批结束" if cancel_event.is_set() else "正在快测"
            self._set_proxy_status(
                f"{target_label}：{scope_label} {phase}，已返回 {len(partial)}/{expected_count} 项；"
                f"{summary}。"
                "仅测 TCP 端口，不代表 UDP/AI 可用。"
            )

        progress = CoalescedProgress(self._run_on_ui_thread, show_progress, interval=1.0)
        self._proxy_latency_progress = progress

        def report(server_name, _completed, _total, result):
            if result.node_key in plan.requests.get(server_name, {}):
                progress.update((server_name, result.node_key), result)

        def clear_task():
            progress.close()
            if getattr(self, "_proxy_latency_cancel_event", None) is cancel_event:
                self._proxy_latency_cancel_event = None
            if getattr(self, "_proxy_latency_progress", None) is progress:
                self._proxy_latency_progress = None
            button = getattr(self, "_proxy_quality_cancel_button", None)
            if button:
                button.configure(state="disabled", text="取消检测")

        def measure():
            try:
                return self._measure_proxy_nodes_for_servers(
                    list(plan.requests), scope_nodes, quick=True, nodes_by_server=plan.requests,
                    cancel_event=cancel_event, progress_callback=report,
                )
            finally:
                # Queued partial paints may not overwrite the final results.
                progress.close()

        def done(payload):
            if getattr(self, "_destroyed", False) or self._proxy_latency_cancel_event is not cancel_event:
                progress.close()
                return
            clear_task()
            if not payload["ok"]:
                message = f"远端节点测速失败: {payload.get('error') or '未返回有效结果'}"
                self._set_proxy_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return

            result = payload.get("result") or {}
            failures = result.get("failures", [])
            returned = result.get("results") or {}
            if (
                generation != self._proxy_saved_subscription_load_generation
                or profile_id != self._current_proxy_subscription_profile_id()
            ):
                message = "原订阅的远端测速已完成；页面分组已变更，未覆盖当前节点与选择。"
                self._set_proxy_status(message, "warning")
                show_toast(self.winfo_toplevel(), message)
                return
            if not subscription_view.measurement_current(self, profile_id, origin, remote_proxy):
                self._sync_shared_proxy_subscription_profile()
                self._set_proxy_status("订阅来源已变化，未覆盖当前延迟或节点选择。", "warning")
                return
            if not same_targets():
                message = "原服务器的测速已完成；目标服务器已变化，未覆盖当前延迟或节点选择，请重新测速。"
                self._set_proxy_status(message, "warning")
                show_toast(self.winfo_toplevel(), message)
                return
            self._proxy_latency_server_count = len(server_names)
            aggregate = self._aggregate_proxy_latency_results(plan.combined(returned), len(server_names), scope_nodes)
            self._proxy_latency_results = {**self._proxy_latency_results, **aggregate}
            self._proxy_prefer_quality_sort = False
            self._set_proxy_subscription_nodes(self._proxy_subscription_nodes, preserve_key=selected_key)
            summary, passed, stopped = coverage(
                (returned.get(name) or {}).get(key) for name, keys in plan.requests.items() for key in keys
            )
            scope_count = ""
            if len(server_names) > 1 and not plan.reused:
                scope_count = f"（{len(server_names)} 台 × {len(scope_keys)} 个节点）"
            phase = "已停止" if stopped else "完成"
            coverage_label = (
                f"{target_label}：{scope_label} TCP 端口快测{phase}{scope_count}，{summary}。"
                "TCP 端口结果不代表 UDP 协议或 AI 服务已可用。"
            )
            message = f"{coverage_label}结果保留在当前服务器范围，未自动更换或保存节点选择。"
            if stopped:
                message += " 取消项如有上次有效结果，按原时间保留。"
            if failures:
                message += " 部分服务器失败: " + "；".join(failures)
            severity = "warning" if failures or stopped or passed < expected_count else "success"
            self._set_proxy_status(message, severity)
            show_toast(
                self.winfo_toplevel(), message, severity=severity,
                title="快测已取消" if stopped else "快测已结束",
            )

        try:
            started = self._run_proxy_ssh_task(
                f"正在从 {target_label} 快测 {scope_label} 的远端 TCP 端口延迟（单次、非 UDP/AI 可用性），"
                f"每台最多 {remote_proxy.PROXY_LATENCY_DEFAULT_MAX_WORKERS} 个节点并行、"
                f"最多 {SSH_NETWORK_TEST_SERVER_MAX_WORKERS} 台服务器并行；"
                "可取消，停止时等待当前 SSH 建连或远端小批结束；不会更换当前节点...",
                measure,
                on_done=done,
            )
        except Exception as exc:
            clear_task()
            self._set_proxy_busy(False)
            message = f"启动远端测速失败: {str(exc).strip() or type(exc).__name__}"
            self._set_proxy_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)
        else:
            if started is False:
                clear_task()

    def _proxy_subscription_batch_nodes(self):
        if self._proxy_subscription_picker:
            return self._proxy_subscription_picker.batch_items()
        return list(self._proxy_subscription_nodes)

    def _proxy_subscription_batch_scope_label(self) -> str:
        if self._proxy_subscription_picker:
            return self._proxy_subscription_picker.batch_scope_label()
        return f"全部 {len(self._proxy_subscription_nodes)} 个节点"

    def _proxy_quality_candidate_nodes(self, nodes=None):
        return list(nodes if nodes is not None else self._proxy_subscription_batch_nodes())

    def _proxy_subscription_quality_scope(self, region: str = "", nodes=None):
        """Resolve an explicit group action or the picker-wide batch scope."""

        if nodes is not None:
            candidates = list(nodes)
            if not region and candidates:
                region = remote_proxy.proxy_subscription_node_region(candidates[0])
            return candidates, f"{region or '当前'}组全部 {len(candidates)} 个节点"
        if region and self._proxy_subscription_picker:
            candidates = self._proxy_subscription_picker.group_items(region)
            return candidates, f"{region}组全部 {len(candidates)} 个节点"
        return self._proxy_quality_candidate_nodes(), self._proxy_subscription_batch_scope_label()

    def _cancel_proxy_subscription_quality(self):
        if subscription_view.cancel_wait(self, announce=True):
            return
        latency_event = getattr(self, "_proxy_latency_cancel_event", None)
        if latency_event is not None:
            if not latency_event.is_set():
                latency_event.set()
                if self._proxy_quality_cancel_button:
                    self._proxy_quality_cancel_button.configure(state="disabled")
                self._set_proxy_status(
                    "正在停止测速，等待当前 SSH 建连或远端小批结束；已完成结果会保留，不会断开共享 SSH 连接。", "warning",
                )
            return
        event = self._proxy_quality_cancel_event
        if event is None or event.is_set():
            return
        event.set()
        if self._proxy_quality_cancel_button:
            self._proxy_quality_cancel_button.configure(state="disabled")
        self._set_proxy_status("正在停止家宽检测；已开始的 DNS 解析/网络请求结束后即停止...", "warning")

    def _measure_proxy_subscription_qualities(self, region: str = "", nodes=None):
        if self._proxy_busy:
            show_toast(self.winfo_toplevel(), "远端代理操作正在进行中，请稍等", is_error=True)
            return
        if self.__dict__.get("_displayed_subscription_cache"):
            self._sync_shared_proxy_subscription_profile()
        generation = getattr(self, "_proxy_saved_subscription_load_generation", 0)
        if subscription_view.loading(self, generation):
            self._set_proxy_status("订阅正在加载，请稍后确认节点再检测质量。", "warning")
            return
        if not self._proxy_subscription_nodes:
            message = "请先拉取订阅，再检测节点 IP 质量"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        candidates, scope_label = self._proxy_subscription_quality_scope(region, nodes)
        if not candidates:
            message = "当前检测范围没有可检测的节点"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        node_count = len(candidates)
        settings = network_diagnostic_settings.load_settings()
        configured_services = settings.enabled_services()
        services = remote_proxy.proxy_quality_effective_services(settings, configured_services)
        skipped_services = [service for service in configured_services if service not in services]
        source_label = remote_proxy.quality_source_label_from_settings(settings, services)
        if not services:
            message = "请启用至少一个可执行检测源；Ping0、IPQS、VPNAPI 评估服务器 IP 时需要 API Key"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        skipped_note = ""
        if skipped_services:
            skipped_note = (
                "；已跳过缺 Key 的 "
                + remote_proxy.quality_source_label_from_settings(settings, skipped_services)
            )
        cancel_event = threading.Event()
        self._proxy_quality_cancel_event = cancel_event
        self._set_proxy_busy(True)
        self._set_proxy_status(
            f"正在基于 {source_label} 检测 {scope_label}{skipped_note}；"
            "范围已在启动时锁定，后续筛选或勾选变化不会影响本次任务..."
        )
        candidate_nodes = tuple(candidates)
        existing_quality_results = dict(self._proxy_quality_results)
        existing_latency_results = dict(self._proxy_latency_results)
        profile_id = self._current_proxy_subscription_profile_id()
        origin = subscription_view.measurement_origin(self)

        def run():
            try:
                progress = {"cached": 0, "complete": 0, "partial": 0, "failed": 0, "reported": 0}

                def report(completed, total, result):
                    result_cancelled = remote_proxy.proxy_node_quality_cancelled(result)
                    if remote_proxy.proxy_node_quality_cached(result) and not result_cancelled:
                        progress["cached"] += 1
                    if remote_proxy.proxy_node_quality_measured(result) and not result_cancelled:
                        bucket = "complete" if remote_proxy.proxy_node_quality_coverage_complete(result) else "partial"
                        progress[bucket] += 1
                    else:
                        progress["failed"] += 1
                    report_step = max(1, total // 20)
                    if completed != total and completed != 1 and completed - progress["reported"] < report_step:
                        return
                    progress["reported"] = completed
                    reused = max(
                        0,
                        completed
                        - progress["cached"]
                        - progress["complete"]
                        - progress["partial"]
                        - progress["failed"],
                    )
                    message = (
                        f"正在检测 {scope_label}: {completed}/{total}；"
                        f"缓存 {progress['cached']}，同 IP 复用 {reused}，完整 {progress['complete']}，"
                        f"部分 {progress['partial']}，失败 {progress['failed']}..."
                    )
                    self._run_on_ui_thread(lambda text=message: self._set_proxy_status(text))

                results = remote_proxy.assess_proxy_node_qualities(
                    candidate_nodes,
                    cached_quality_results=existing_quality_results,
                    timeout=5.0,
                    max_workers=8,
                    settings=settings,
                    enabled_services=services,
                    progress_callback=report,
                    cancel_event=cancel_event,
                )
                completed_results = {
                    key: value
                    for key, value in (results or {}).items()
                    if remote_proxy.proxy_node_quality_measured(value)
                    and not remote_proxy.proxy_node_quality_cancelled(value)
                }
                merged_results, persisted_results = remote_proxy.merge_proxy_quality_refresh_results(
                    existing_quality_results,
                    completed_results,
                )
                selection_results = {
                    key: merged_results[key]
                    for key in completed_results
                    if key in merged_results
                }
                best = remote_proxy.best_proxy_subscription_node_for_ai_proxy(
                    candidate_nodes,
                    selection_results,
                    existing_latency_results,
                )
                save_error = ""
                try:
                    if not profile_id:
                        raise ValueError("当前页面未绑定订阅分组，质量结果未写入其他分组")
                    remote_proxy.merge_proxy_subscription_qualities(
                        persisted_results,
                        profile_id=profile_id,
                        **subscription_view.measurement_options(origin),
                    )
                except Exception as exc:
                    save_error = str(exc)
                payload = {
                    "ok": True,
                    "result": results,
                    "merged_result": merged_results,
                    "best_key": remote_proxy.proxy_node_key(best.node) if best else "",
                    "preserved_complete_count": max(0, len(completed_results) - len(persisted_results)),
                    "save_error": save_error,
                    "cancelled": cancel_event.is_set(),
                    "error": None,
                }
            except Exception as e:
                payload = {"ok": False, "result": None, "error": str(e)}

            def finish():
                if not self.winfo_exists():
                    return
                if not payload["ok"]:
                    self._proxy_quality_cancel_event = None
                    self._set_proxy_busy(False)
                    message = f"节点 IP 质量检测失败: {payload['error']}"
                    self._set_proxy_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                if (
                    generation != getattr(self, "_proxy_saved_subscription_load_generation", 0)
                    or profile_id != self._current_proxy_subscription_profile_id()
                    or not subscription_view.measurement_current(self, profile_id, origin, remote_proxy)
                ):
                    self._proxy_quality_cancel_event = None
                    self._set_proxy_busy(False)
                    self._sync_shared_proxy_subscription_profile()
                    self._set_proxy_status("订阅来源已变化，未覆盖当前质量结果或节点选择。", "warning")
                    return
                batch_results = payload["result"] or {}
                cached_count = sum(
                    1
                    for item in batch_results.values()
                    if remote_proxy.proxy_node_quality_cached(item)
                    and not remote_proxy.proxy_node_quality_cancelled(item)
                )
                reused_ip_count = sum(
                    1
                    for item in batch_results.values()
                    if "同一 IP 批次复用" in remote_proxy.proxy_node_quality_detail(item)
                    and not remote_proxy.proxy_node_quality_cancelled(item)
                )
                self._proxy_quality_results = dict(payload.get("merged_result") or self._proxy_quality_results)
                self._proxy_prefer_quality_sort = True
                save_error = str(payload.get("save_error") or "")
                cancelled = bool(payload.get("cancelled"))
                best_key = str(payload.get("best_key") or "")
                preserved_complete_count = int(payload.get("preserved_complete_count") or 0)
                self._set_proxy_subscription_nodes(self._proxy_subscription_nodes, preserve_key=best_key)
                self._proxy_quality_cancel_event = None
                self._set_proxy_busy(False)
                tested_count = sum(
                    1
                    for item in candidate_nodes
                    if remote_proxy.proxy_node_quality_measured(
                        batch_results.get(remote_proxy.proxy_subscription_node_key(item))
                    )
                )
                high_count = sum(
                    1
                    for item in candidate_nodes
                    if remote_proxy.proxy_node_quality_for_ai_proxy_ok(
                        batch_results.get(remote_proxy.proxy_subscription_node_key(item))
                    )
                )
                complete_count = sum(
                    1
                    for item in candidate_nodes
                    if remote_proxy.proxy_node_quality_coverage_complete(
                        batch_results.get(remote_proxy.proxy_subscription_node_key(item))
                    )
                )
                partial_count = max(0, tested_count - complete_count)
                failed_count = max(0, node_count - tested_count)
                completion_label = "家宽检测已停止" if cancelled else "家宽检测完成"
                if not best_key:
                    message = (
                        f"{completion_label}: {scope_label}；完整 {complete_count}，"
                        f"部分 {partial_count}，失败/取消 {failed_count}"
                    )
                    if cached_count:
                        message += f"，缓存命中 {cached_count}"
                    if reused_ip_count:
                        message += f"，同 IP 复用 {reused_ip_count}"
                    message += "；暂无可自动选择的非香港高质量结果。香港节点仍可手动选择。"
                    if save_error:
                        message += f" 质量结果缓存失败: {save_error}"
                    self._set_proxy_status(message, "warning")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                selected = self._proxy_subscription_picker.selected_item() if self._proxy_subscription_picker else None
                selected_node = selected.node if selected else {}
                quality = batch_results.get(best_key) or self._proxy_quality_results.get(best_key)
                region = remote_proxy.proxy_node_region(selected_node)
                label = remote_proxy.proxy_node_quality_label(quality)
                score = remote_proxy.proxy_node_quality_score(quality)
                basis = remote_proxy.proxy_node_quality_source_label(quality)
                severity = (
                    "success"
                    if remote_proxy.proxy_node_quality_for_ai_proxy_ok(quality)
                    and not save_error
                    else "warning"
                )
                message = (
                    f"{completion_label}: 基于 {basis}，{scope_label}；成功 {tested_count}/{node_count}，"
                    f"完整 {complete_count}，部分 {partial_count}，家宽高质 {high_count}，"
                    f"失败/取消 {failed_count}；已定位服务器 IP 预筛最佳【{region}】{label} 评分{score}。"
                )
                if cached_count:
                    message += f" 缓存命中 {cached_count} 个。"
                if reused_ip_count:
                    message += f" 同 IP 复用 {reused_ip_count} 个。"
                if preserved_complete_count:
                    message += f" 本次 {preserved_complete_count} 个部分结果未覆盖上次完整证据。"
                message += " 检测未切换远端代理；确认后点击“填入待部署”并按需部署。"
                if save_error:
                    message += f" 质量结果缓存失败: {save_error}"
                self._set_proxy_status(message, severity)
                show_toast(self.winfo_toplevel(), message, is_error=bool(save_error))

            self._run_on_ui_thread(finish)

        try:
            threading.Thread(target=run, name="ssh-proxy-quality", daemon=True).start()
        except Exception as exc:
            cancel_event.set()
            self._proxy_quality_cancel_event = None
            self._set_proxy_busy(False)
            message = f"节点 IP 质量检测未启动，已保留原有结果，可重试: {exc}"
            self._set_proxy_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)

    def _measure_proxy_nodes_for_servers(
        self, server_names: list[str], nodes=None, *, quick=False, cancel_event=None, progress_callback=None,
        nodes_by_server=None,
    ) -> dict:
        measure_nodes = tuple(nodes if nodes is not None else self._proxy_subscription_nodes)
        if nodes_by_server is None:
            shared = {remote_proxy.proxy_subscription_node_key(item): item for item in measure_nodes}
            nodes_by_server = dict.fromkeys(server_names, shared)
        server_names = [name for name in server_names if nodes_by_server.get(name)]
        partial = {name: {} for name in server_names}
        lock = threading.Lock()

        def report(server_name, value):
            key = getattr(value, "node_key", None)
            if not isinstance(key, str) or key not in nodes_by_server[server_name]:
                return
            with lock:
                # Streaming adapters also return the full result map. Avoid
                # replaying completed nodes or resetting the progress counter.
                received = partial[server_name]
                previous = received.get(key)
                if previous is not None and (previous == value or not (previous.cancelled or previous.incomplete)):
                    return
                if remote_proxy.proxy_node_latency_invalid(value):
                    return
                received[key] = value
                completed = len(received)
            if progress_callback is not None:
                try:
                    progress_callback(server_name, completed, len(nodes_by_server[server_name]), value)
                except Exception:
                    pass

        def measure(server_name):
            if cancel_event is not None and cancel_event.is_set():
                return {}
            extra = {}
            if quick or cancel_event is not None or progress_callback is not None:
                extra = {
                    "quick": quick, "cancel_event": cancel_event,
                    "progress_callback": lambda _completed, _total, result: report(server_name, result),
                }
            values = remote_proxy.measure_proxy_node_latencies_on_server(
                server_name,
                tuple(nodes_by_server[server_name].values()),
                timeout=3.0,
                attempts=1 if quick else 2,
                max_workers=remote_proxy.PROXY_LATENCY_DEFAULT_MAX_WORKERS,
                **extra,
            )
            if extra:
                for key, value in (values or {}).items():
                    if key == getattr(value, "node_key", None):
                        report(server_name, value)
            return values

        try:
            outcomes = _run_parallel_server_actions(server_names, measure)
        except Exception as exc:
            if not quick and cancel_event is None:
                raise
            outcomes = [(name, False, exc) for name in server_names]
        results = {
            server_name: value
            for server_name, ok, value in outcomes
            if ok
        }
        failures = [
            f"{server_name}: {value}"
            for server_name, ok, value in outcomes
            if not ok
        ]
        if quick or cancel_event is not None:
            # Complete every captured (server, node) terminal state, including
            # cancelled sources and a failed connection after streamed results.
            errors = {name: str(value).strip() or type(value).__name__
                      for name, ok, value in outcomes if not ok}
            for name in server_names:
                with lock:
                    values = dict(partial[name])
                for key in nodes_by_server[name]:
                    if key not in values:
                        cancelled = cancel_event is not None and cancel_event.is_set()
                        detail = "测速已取消，未获得结果" if cancelled else errors.get(name) or "远端未返回测速结果，请重试"
                        values[key] = remote_proxy.ProxyNodeLatencyResult(
                            key, False, detail=detail, cancelled=cancelled, incomplete=not cancelled,
                        )
                        report(name, values[key])
                results[name] = values
        return {
            "results": results,
            "failures": failures,
            "server_names": list(server_names),
        }

    def _aggregate_proxy_latency_results(self, server_results: dict, server_count: int, nodes=None) -> dict:
        aggregate = {}
        for item in (nodes if nodes is not None else self._proxy_subscription_nodes):
            key = remote_proxy.proxy_subscription_node_key(item)
            latencies = []
            details = []
            attempts = 0
            cancelled = 0
            incomplete = max(0, server_count - len(server_results or {}))
            sources = []
            verdicts = []
            for server_name, results in (server_results or {}).items():
                result = (results or {}).get(key)
                if result is None or remote_proxy.proxy_node_latency_invalid(result):
                    incomplete += 1
                    continue
                attempts = max(attempts, remote_proxy.proxy_node_latency_attempts(result))
                if remote_proxy.proxy_node_latency_cancelled(result):
                    cancelled += 1
                elif remote_proxy.proxy_node_latency_incomplete(result):
                    incomplete += 1
                else:
                    verdicts.append(result)
                    if server_count > 1 and type(result) is remote_proxy.ProxyNodeLatencyResult and result.node_key == key:
                        sources.append((server_name, result))
                    if remote_proxy.proxy_node_latency_ok(result):
                        latencies.append(remote_proxy.proxy_node_latency_ms(result))
                        continue
                detail = remote_proxy.proxy_node_latency_detail(result)
                if detail:
                    details.append(f"{server_name}: {detail}")
            measured_at = remote_proxy.proxy_latency_aggregate_time(verdicts)
            if latencies:
                label = f"{len(latencies)}/{server_count} 可用" if server_count > 1 else ""
                if cancelled:
                    label += f"；{cancelled} 台取消，非全部测完"
                if incomplete:
                    label += f"；{incomplete} 台未完成，非全部测完"
                aggregate[key] = remote_proxy.SSHNodeLatencyResult(
                    node_key=key,
                    ok=True,
                    measured_at=measured_at,
                    server_results=tuple(sources),
                    latency_ms=int(sum(latencies) / len(latencies)),
                    detail=label,
                    attempts=attempts,
                    partial_coverage=bool(cancelled or incomplete),
                )
            else:
                if incomplete:
                    details.insert(0, f"{incomplete} 台未完成")
                aggregate[key] = remote_proxy.SSHNodeLatencyResult(
                    node_key=key,
                    ok=False,
                    measured_at=measured_at,
                    server_results=tuple(sources),
                    latency_ms=None,
                    detail="；".join(details[:2]),
                    attempts=attempts,
                    cancelled=bool(cancelled),
                    incomplete=bool(incomplete) and not cancelled,
                )
        return aggregate

    def _fastest_proxy_subscription_node(self, nodes=None):
        return remote_proxy.best_proxy_subscription_node_by_latency(
            nodes if nodes is not None else self._proxy_subscription_nodes,
            self._proxy_latency_results,
            self._proxy_quality_results,
        )

    def _use_selected_proxy_subscription_node(
        self,
        show_message: bool = True,
        persist_selection: bool = True,
        profile_id: str = "",
        preserve_manual: bool = False,
    ):
        if preserve_manual and has_manual_node_draft(self, self.__dict__.get("_proxy_node_text")):
            self._set_proxy_selected_summary("待部署节点: 手工配置已保留（优先于订阅选择）", "warning")
            return
        if not self.__dict__.get("_proxy_subscription_picker"):
            if preserve_manual:
                discard_generated_node(self, self.__dict__.get("_proxy_node_text"), self._set_proxy_selected_summary, "待部署节点")
            return
        item = self._proxy_subscription_picker.selected_item()
        if not item:
            if preserve_manual:
                discard_generated_node(self, self.__dict__.get("_proxy_node_text"), self._set_proxy_selected_summary, "待部署节点")
            message = "请先拉取订阅并选择一个节点"
            self._set_proxy_status(message, "warning")
            if show_message:
                show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        node_text = remote_proxy.format_proxy_node(item.node)
        if self._proxy_node_text:
            self._proxy_node_text.delete("1.0", "end")
            self._proxy_node_text.insert("1.0", node_text)
        remember_generated_node(self, node_text, profile_id or self._current_proxy_subscription_profile_id())
        selection_save_error = ""
        if persist_selection:
            target_profile_id = profile_id or self._current_proxy_subscription_profile_id()
            if target_profile_id:
                try:
                    remote_proxy.set_proxy_subscription_selected_node(
                        item.node,
                        profile_id=target_profile_id,
                    )
                except Exception as exc:
                    selection_save_error = str(exc)
            else:
                selection_save_error = "当前页面未绑定订阅分组，选择未写入其他分组"
        node_summary = remote_proxy.describe_proxy_node(item.node)
        severity = "warning" if selection_save_error else "success"
        self._set_proxy_selected_summary(f"待部署节点: {node_summary}", severity)
        message = f"已填入待部署节点: {node_summary}；尚未应用到运行中的代理。"
        if persist_selection and not selection_save_error:
            message += "已记住订阅首选，后续应用或订阅更新可能采用此选择。"
        if selection_save_error:
            message += f"；选择缓存失败: {selection_save_error}"
        self._set_proxy_status(message, severity)
        if show_message:
            show_toast(self.winfo_toplevel(), message, is_error=bool(selection_save_error))

    def _hot_update_selected_proxy_subscription_node(self):
        if getattr(self, "_proxy_periodic_update_running", False):
            message = "SSH 代理定时热更新正在运行，请稍后再试"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        if getattr(self, "_proxy_busy", False):
            message = "AI 代理操作正在进行中，请稍后再试"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        if getattr(self, "_ssh_busy", False):
            message = "SSH 操作正在进行中，请稍后再试"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        if not getattr(self, "_proxy_subscription_picker", None):
            message = "节点列表尚未加载"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        item = self._proxy_subscription_picker.selected_item()
        if not item:
            message = "请先拉取订阅并选择要热更新的节点"
            self._set_proxy_status(message, "warning")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return
        server_names = self._require_selected_servers(status_setter=self._set_proxy_status)
        if not server_names:
            return

        proxy_text = remote_proxy.format_proxy_node(item.node)
        node_summary = remote_proxy.describe_proxy_node(item.node)
        candidate_nodes = tuple(self._proxy_subscription_nodes)
        quality_results = dict(self._proxy_quality_results)
        target_label = self._format_server_target(server_names)
        strict_privacy = self._proxy_strict_privacy_setting()
        lock_owned = False
        try:
            if not remote_proxy.try_acquire_proxy_subscription_hot_update():
                message = "另一个订阅热更新正在进行，请稍后再试"
                self._set_proxy_status(message, "warning")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return
            lock_owned = True

            state = remote_proxy.load_proxy_subscription_state()
            profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
            profile_combo = getattr(self, "_proxy_subscription_profile_combo", None)
            profile_options = getattr(self, "_proxy_subscription_profile_options", {}) or {}
            profile_label = profile_combo.get() if profile_combo else ""
            profile_id = ""
            if profile_combo:
                profile_id = str(
                    profile_options.get(profile_label) or state.get("active_profile_id") or ""
                )
            if profile_combo and (not profile_id or not isinstance(profiles.get(profile_id), dict)):
                raise RuntimeError("当前订阅分组不存在，请重新选择后再试")
            reload_kwargs = {
                "quality_results": quality_results,
                # 多台服务器可能各自回退到不同节点，禁止批量任务争写共享选中项。
                "persist_selection": False,
            }
            if strict_privacy is not None:
                reload_kwargs["strict_privacy"] = strict_privacy
            if profile_id:
                reload_kwargs["profile_id"] = profile_id

            def worker():
                try:
                    return self._run_server_batch(
                        server_names,
                        lambda server_name: remote_proxy.reload_ai_proxy_verified(
                            server_name,
                            proxy_text,
                            candidate_nodes,
                            **reload_kwargs,
                        ),
                    )
                finally:
                    remote_proxy.release_proxy_subscription_hot_update()

            def on_done(payload):
                if not payload["ok"]:
                    message = f"SSH 节点热更新失败: {payload['error']}"
                    self._set_proxy_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                batch = payload.get("result") or {}
                results = list(batch.get("results") or [])
                failures = list(batch.get("failures") or [])
                successful = [result for result in results if self._proxy_hot_update_result_successful(result)]
                incomplete = [result for result in results if result not in successful]
                skipped = [result for result in incomplete if self._proxy_hot_update_result_skipped(result)]
                result_failures = [result for result in incomplete if result not in skipped]
                detail_parts = [*results, *failures]
                detail = " | ".join(detail_parts) if detail_parts else "没有可执行的 SSH 目标"

                if successful and (incomplete or failures):
                    outcome = "部分成功"
                    severity = "warning"
                elif successful:
                    outcome = "完成"
                    severity = "success"
                elif result_failures or failures:
                    outcome = "失败"
                    severity = "error"
                elif skipped:
                    outcome = "未完成"
                    severity = "warning"
                else:
                    outcome = "失败"
                    severity = "error"
                message = f"{target_label} 热更新当前节点 {outcome}（{node_summary}）: {detail}"
                self._set_proxy_status(message, severity)
                show_toast(self.winfo_toplevel(), message, is_error=severity != "success")

            started = self._run_proxy_ssh_task(
                f"正在将 {target_label} 上运行中的代理热更新为 {node_summary}...",
                worker,
                on_done=on_done,
            )
            if started is not False:
                lock_owned = False
            else:
                message = "SSH 节点热更新线程未启动"
                self._set_proxy_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
        except Exception as exc:
            message = f"SSH 节点热更新启动失败: {exc}"
            self._set_proxy_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)
        finally:
            if lock_owned:
                remote_proxy.release_proxy_subscription_hot_update()

    @staticmethod
    def _proxy_hot_update_result_successful(message: str) -> bool:
        text = str(message or "")
        if "已恢复更新前节点" in text or "已恢复原节点" in text:
            return False
        return "验证通过" in text or "已无重启切换到" in text

    @staticmethod
    def _proxy_hot_update_result_skipped(message: str) -> bool:
        text = str(message or "")
        return "跳过" in text or "未运行" in text

    def _proxy_node_input(self) -> str:
        if self._proxy_node_text:
            text = self._proxy_node_text.get("1.0", "end").strip()
            if text:
                return text
        picker = self.__dict__.get("_proxy_subscription_picker")
        item = picker.selected_item() if picker else None
        if not item:
            return ""
        try:
            return remote_proxy.format_proxy_node(item.node)
        except Exception:
            return ""

    def _load_proxy_node_file(self):
        path = filedialog.askopenfilename(
            title="选择 Clash 节点文件",
            filetypes=[
                ("配置文件", "*.yaml *.yml *.txt *.json"),
                ("所有文件", "*.*"),
            ],
        )
        if not path:
            return
        try:
            content = remote_proxy.read_proxy_node_text_file(path)
        except Exception as e:
            show_toast(self.winfo_toplevel(), f"读取代理文件失败: {e}", is_error=True)
            return
        if self._proxy_node_text:
            self._proxy_node_text.delete("1.0", "end")
            self._proxy_node_text.insert("1.0", content.strip())
            forget_generated_node(self)
        try:
            node_summary = remote_proxy.describe_proxy_node(remote_proxy.parse_proxy_node(content))
            self._set_proxy_selected_summary(f"待部署节点: {node_summary}", "success")
            self._set_proxy_status(f"已载入代理文件: {Path(path).name}；将使用节点 {node_summary}", "success")
        except Exception as e:
            self._set_proxy_selected_summary("待部署节点: 文件内容暂未识别", "warning")
            self._set_proxy_status(f"已载入代理文件: {Path(path).name}；暂未识别到可用节点: {e}", "warning")

    def _deploy_ai_proxy(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        proxy_text = self._proxy_node_input()
        try:
            proxy_node = remote_proxy.parse_proxy_node(proxy_text)
            node_summary = remote_proxy.describe_proxy_node(proxy_node)
            self._set_proxy_selected_summary(f"待部署节点: {node_summary}", "success")
        except Exception as e:
            message = f"代理节点格式不正确: {e}"
            self._set_proxy_status(message, "error")
            show_toast(self.winfo_toplevel(), message, is_error=True)
            return

        target_label = self._format_server_target(server_names)
        strict_privacy = self._proxy_strict_privacy_setting()
        if strict_privacy is True:
            privacy_description = (
                "将应用应用层严格隐私：进入 mihomo 的公网流量全部走节点，"
                "代理内 DoH，mihomo IPv6 关闭。"
            )
        elif strict_privacy is False:
            privacy_description = "将应用兼容分流：仅 AI 及命中规则的目标走节点，其余 DIRECT。"
        else:
            privacy_description = (
                "尚未显式选择隐私模式：已有受管配置保留原模式，首次部署默认兼容分流。"
            )
        install_kwargs = {"quality_results": self._proxy_quality_results}
        if strict_privacy is not None:
            install_kwargs["strict_privacy"] = strict_privacy

        def do_deploy():
            def done(payload):
                message, severity = _proxy_deployment_feedback(payload)
                self._set_sync_status(message, severity)
                self._set_proxy_status(message, severity)
                show_toast(self.winfo_toplevel(), message, severity=severity)

            self._run_proxy_ssh_task(
                f"正在部署 AI 代理到 {target_label}，并验证 GPT/Claude/Gemini 连通性...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: remote_proxy.install_ai_proxy_verified(
                        server_name,
                        proxy_text,
                        tuple(self._proxy_subscription_nodes),
                        **install_kwargs,
                    ),
                ),
                on_done=done,
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="部署远端 AI 代理",
            message=(
                f"将把当前 Clash 节点写入 {target_label}，安装/复用 mihomo，"
                "并写入 VS Code Remote/Codex/Claude Code 远端环境入口。\n"
                f"识别到节点: {node_summary}\n"
                f"{privacy_description}\n"
                "部署前会自动清理能确认属于本工具且已经无监听的死代理；正常监听或身份不明的进程不会被终止。\n"
                "注意：这不是 VPN/TUN，只保护进入 mihomo 的流量；不能阻止忽略代理的程序、"
                "系统 DNS/IPv6 或 WebRTC/UDP 绕过。\n"
                "部署后会立即做真实连通验证；如果当前节点不可用，会从订阅节点里按远端测速自动尝试可用节点。确定继续吗？"
            ),
            on_confirm=do_deploy,
        )

    def _open_route_diagnostics(self):
        if self._destroyed:
            return
        if self._proxy_busy or self._ssh_busy:
            self._set_proxy_status("SSH 操作正在进行，请完成后再检查分流。", "warning")
            return
        existing = self.__dict__.get("_proxy_route_diagnostics_dialog")
        opened = existing is not None and existing.winfo_exists()
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            if opened:
                existing.destroy()
            return
        # The dialog is non-modal. Bind it to this exact selection, including
        # endpoint edits and A -> B -> A changes, until the user opens it again.
        state = self.__dict__
        target = (state.get("_proxy_latency_target_generation", 0),
                  self._proxy_latency_source_signature(server_names))
        if opened:
            if state.get("_proxy_route_diagnostics_target") == target:
                existing.lift()
                existing.focus()
                return
            existing.destroy()
        from ui.dialogs.route_diagnostics_dialog import RouteDiagnosticsDialog

        def read_guard(scope):
            # Also called immediately before worker I/O. Use Python state only,
            # never Tk or a profile reload to decide whether a read is allowed.
            selected = state.get("_selected_server_names", ())
            if (state.get("_destroyed") or scope not in selected
                    or target[0] != state.get("_proxy_latency_target_generation", 0)
                    or target[1] != self._proxy_latency_source_signature(selected)):
                return "SSH 目标已变化，请在服务器页重新打开分流检查。"
            if state.get("_proxy_busy") or state.get("_ssh_busy"):
                return "SSH 操作正在进行，请完成后刷新运行状态。"
            return ""

        self._proxy_route_diagnostics_dialog = RouteDiagnosticsDialog(
            self.winfo_toplevel(), scopes={name: name for name in server_names},
            read_guard=read_guard,
            on_read_started=self._begin_proxy_runtime_read, on_loaded=self._accept_proxy_runtime_summary,
        )
        self._proxy_route_diagnostics_target = target

    def _invalidate_proxy_runtime(self, message="已保存分流可能变化，请重新检查运行状态"):
        overview = self.__dict__.get("_proxy_runtime_overview")
        if overview is not None and not self._destroyed:
            overview.invalidate_runtime(message)

    def _begin_proxy_runtime_read(self, scope):
        overview = self.__dict__.get("_proxy_runtime_overview")
        selected = self._selected_sync_server_names()
        if self._destroyed or self._proxy_busy or self._ssh_busy or overview is None or scope not in selected:
            return None
        return (overview.begin_runtime_read(), scope, self._proxy_latency_source_signature(selected))

    def _accept_proxy_runtime_summary(self, scope, summary, context):
        overview = self.__dict__.get("_proxy_runtime_overview")
        if self._destroyed or overview is None or context is None:
            return
        token, requested_scope, signature = context
        if scope != requested_scope:
            return
        if summary is None:
            # Only clear this read's pending indicator. The overview rejects
            # old tokens, including those invalidated by a selection change.
            overview.set_runtime_summary(None, token)
            return
        if self._proxy_busy or self._ssh_busy:
            return
        selected = self._selected_sync_server_names()
        if (scope not in selected
                or signature != self._proxy_latency_source_signature(selected)
                or summary.scope != scope):
            return
        overview.set_runtime_summary(summary, token)

    def _proxy_routes_saved(self):
        self._invalidate_proxy_runtime()
        self._set_proxy_status("SSH 目标分流处理完成，各服务器结果请查看编辑窗口。", "success")

    def _open_proxy_route_preset(self):
        self._open_proxy_service_routes(preset=True)

    def _open_proxy_service_routes(self, *, preset=False):
        if self._proxy_busy or self._ssh_busy:
            self._set_proxy_status("当前 SSH 操作正在进行，请稍后编辑目标分流。", "warning")
            return
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        existing = getattr(self, "_proxy_service_routes_dialog", None)
        if existing and existing.winfo_exists():
            existing.lift()
            existing.focus()
            if set(existing._scopes) != set(server_names):
                message = "分流窗口仍在编辑原来选择的服务器；请先保存或关闭该窗口，再打开新目标。已有草稿已保留。"
                self._set_proxy_status(message, "warning")
                existing._status.configure(text=message, text_color=COLORS["warning"])
                return
            if preset:
                existing.show_preset()
            return
        from core import proxy_routing
        from ui.dialogs.service_routes_dialog import ServiceRoutesDialog

        self._invalidate_proxy_runtime()
        self._proxy_service_routes_dialog = ServiceRoutesDialog(
            self.winfo_toplevel(), scopes=server_names,
            load_preferences=proxy_routing.load_ssh_route_editor_preferences,
            recover_preferences=proxy_routing.recover_ssh_routes,
            apply_preferences=lambda scope, preferences, expected: proxy_routing.apply_ssh_routes(
                scope, preferences, expected=expected,
            ),
            on_saved=self._proxy_routes_saved,
            on_tags_saved=lambda: self._refresh_proxy_subscription_profile_options(preserve_editor=True),
            initial_preset=preset,
        )

    def _inspect_ai_proxy(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def done(payload):
            self._show_server_batch_result(payload, "AI 代理状态检查完成")
            if payload["ok"]:
                result = payload.get("result") or {}
                failures = result.get("failures", [])
                severity = "warning" if failures and result.get("results") else "error" if failures else "success"
                self._set_proxy_status(self._sync_status_label.cget("text"), severity)

        self._run_proxy_ssh_task(
            f"正在并行检查 {target_label} 的 AI 代理状态...",
            lambda: self._run_server_batch_parallel(
                server_names,
                lambda server_name: remote_proxy.inspect_ai_proxy(server_name).summary(),
            ),
            on_done=done,
        )

    def _probe_ai_proxy(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def done(payload):
            message, severity = _proxy_probe_feedback(payload)
            self._set_sync_status(message, severity)
            self._set_proxy_status(message, severity)
            show_toast(self.winfo_toplevel(), message, severity=severity)

        self._run_proxy_ssh_task(
            f"正在通过 {target_label} 的代理预检 AI 服务和 Codex 压缩路径（不使用账号）…",
            lambda: self._run_server_batch_parallel(
                server_names, remote_proxy.check_ai_services, format_results=False,
            ),
            on_done=done,
        )

    def _diagnose_codex(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        from core import codex_diagnostics

        generation = self._proxy_latency_target_generation
        signature = self._proxy_latency_source_signature(server_names)

        def current():
            # Also called by queued workers. Only inspect cached Python state,
            # including the generation so A -> B -> A invalidates the old read.
            return (not self._destroyed and generation == self._proxy_latency_target_generation
                    and signature == self._proxy_latency_source_signature(self._selected_server_names))

        def read(name):
            return codex_diagnostics.diagnose_remote(name) if current() else None

        def worker():
            # Preserve selection order, and keep raw SSH errors out of the UI.
            outcomes = _run_parallel_server_actions(server_names, read)
            return [(name, value if ok and value is not None else codex_diagnostics.unavailable())
                    for name, ok, value in outcomes]

        def done(payload):
            if self._destroyed:
                return
            if not current():
                summary, severity = "SSH 目标已变化，请重新诊断 Codex。", "warning"
            else:
                from ui.dialogs.feedback_detail_dialog import FeedbackDetailDialog

                try:
                    reports = payload.get("result") if payload.get("ok") else None
                    if not reports or [name for name, _ in reports] != server_names:
                        reports = [(name, codex_diagnostics.unavailable()) for name in server_names]
                    summary, details, severity = codex_diagnostics.format_reports(reports)
                    FeedbackDetailDialog(self.winfo_toplevel(), details, severity)
                except Exception:
                    summary, severity = "无法显示 Codex 诊断结果，请重试。", "error"
            self._set_proxy_status(summary, severity)
            self._set_sync_status(summary, severity)

        self._run_proxy_ssh_task(
            f"正在只读诊断 {self._format_server_target(server_names)} 的 Codex 连接…",
            worker,
            on_done=done,
        )

    def _update_remote_proxy_core(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def do_update():
            def done(payload):
                self._show_server_batch_result(payload, "远端代理内核检查完成")
                if payload["ok"]:
                    result = payload.get("result") or {}
                    failures = result.get("failures", [])
                    severity = "warning" if failures and result.get("results") else "error" if failures else "success"
                    self._set_proxy_status(self._sync_status_label.cget("text"), severity)

            self._run_proxy_ssh_task(
                f"正在检查并更新 {target_label} 的受管 mihomo 内核...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: remote_proxy.ensure_remote_mihomo_core(
                        server_name,
                        force_check=True,
                    ),
                ),
                on_done=done,
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="更新远端代理内核",
            message=(
                f"将通过 mihomo 官方 GitHub 发行版检查 {target_label}，"
                "下载项会校验大小、SHA-256（官方提供时）、ELF 平台和内核自检结果。\n"
                "只更新 ~/.local/bin/mihomo，不重启当前代理进程，也不修改节点、"
                "代理环境或 Codex/Claude 登录状态；新内核会在下次代理重启时使用。确定继续吗？"
            ),
            on_confirm=do_update,
        )

    def _cleanup_ai_proxy(self):
        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def do_cleanup():
            def done(payload):
                self._show_server_batch_result(payload, "AI 代理清理完成")
                if payload["ok"]:
                    result = payload.get("result") or {}
                    failures = result.get("failures", [])
                    severity = "warning" if failures and result.get("results") else "error" if failures else "success"
                    self._set_proxy_status(self._sync_status_label.cget("text"), severity)

            self._run_proxy_ssh_task(
                f"正在清理 {target_label} 的 AI 代理配置...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: remote_proxy.cleanup_ai_proxy(server_name),
                ),
                on_done=done,
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="清理远端 AI 代理",
            message=(
                f"将清理 {target_label} 上由本工具写入的远端 AI 代理入口，"
                "仅停止同时匹配本工具配置标记与配置目录的 mihomo/clash 进程，并移除 VS Code Remote 代理设置。\n"
                "检测到的旧 mihomo/clash 配置会先备份到 ~/.config/api-switcher/proxy-cleanup-backup-* 再移走。确定继续吗？"
            ),
            on_confirm=do_cleanup,
        )

    def _cleanup_stale_ai_proxy(self):
        """Clear only confirmed stale proxy residue on selected SSH hosts."""

        server_names = self._require_selected_servers(self._set_proxy_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def done(payload):
            self._show_server_batch_result(payload, "SSH 脏代理检查与清理完成")
            if payload["ok"]:
                result = payload.get("result") or {}
                failures = result.get("failures", [])
                messages = result.get("results", [])
                protected = any(
                    marker in message
                    for message in messages
                    for marker in ("无法再次确认", "为避免误清理", "身份不明")
                )
                severity = (
                    "warning"
                    if protected or (failures and messages)
                    else "error"
                    if failures
                    else "success"
                )
                self._set_proxy_status(self._sync_status_label.cget("text"), severity)

        self._run_proxy_ssh_task(
            f"正在逐台复核并清理 {target_label} 上确认失效的本工具代理残留...",
            lambda: self._run_server_batch(
                server_names,
                lambda server_name: remote_proxy.cleanup_stale_ai_proxy(server_name),
            ),
            on_done=done,
        )

    def _run_proxy_ssh_task(self, busy_message: str, worker, on_done=None):
        if self._proxy_busy:
            show_toast(self.winfo_toplevel(), "AI 代理操作正在进行中，请稍等", is_error=True)
            return False
        if self._ssh_busy:
            show_toast(self.winfo_toplevel(), "SSH 操作正在进行中，请稍等", is_error=True)
            return False
        self._set_proxy_busy(True)
        self._set_proxy_status(busy_message)

        def finish(payload):
            self._set_proxy_busy(False)
            if on_done:
                try:
                    on_done(payload)
                except Exception as e:
                    self._set_proxy_status(f"AI 代理结果处理失败: {e}", "error")
                    raise

        started = self._run_ssh_task(busy_message, worker, on_done=finish)
        if started is False and self._proxy_busy:
            self._set_proxy_busy(False)
        return started

    def _reset_remote_pull_options(self, message: str | None = None):
        self._remote_config_candidates = []
        self._remote_pull_options = {}
        self._remote_pull_server_name = None
        if self._remote_pull_combo:
            value = "请先读取远端配置"
            self._remote_pull_combo.configure(values=[value], state="disabled")
            self._remote_pull_combo.set(value)
        if self._remote_pull_type_combo:
            self._remote_pull_type_combo.configure(state="disabled")
            self._remote_pull_type_combo.set("全部项目")
        if self._remote_pull_button:
            self._remote_pull_button.configure(state="disabled")
        if self._remote_pull_hint:
            self._remote_pull_hint.configure(
                text=safe_feedback_text(
                    message
                    or "需要刚好勾选 1 台目标后读取；读取实际存在的配置，再按 API/账号或 Claude/Codex 过滤。"
                ),
                text_color=COLORS["muted"],
            )

    def _set_remote_pull_candidates(self, candidates, server_name: str):
        self._remote_config_candidates = list(candidates or [])
        self._remote_pull_server_name = server_name
        if self._remote_pull_type_combo:
            self._remote_pull_type_combo.configure(state="normal")
            self._remote_pull_type_combo.set("全部项目")
        self._refresh_remote_pull_combo()

    def _remote_pull_filter(self) -> str:
        if not self._remote_pull_type_combo:
            return "all"
        return self._remote_pull_type_options.get(self._remote_pull_type_combo.get(), "all")

    def _remote_pull_filtered_candidates(self):
        selected_filter = self._remote_pull_filter()
        candidates = [candidate for candidate in self._remote_config_candidates if candidate.importable]
        if selected_filter == "api":
            return [candidate for candidate in candidates if candidate.category == "api"]
        if selected_filter == "account":
            return [candidate for candidate in candidates if candidate.category == "account"]
        if selected_filter in {"claude", "codex"}:
            return [candidate for candidate in candidates if candidate.product == selected_filter]
        return candidates

    def _refresh_remote_pull_combo(self):
        filtered = self._remote_pull_filtered_candidates()
        options = {}
        if len(filtered) > 1:
            label = self._remote_pull_all_label
            selected_filter = self._remote_pull_filter()
            if selected_filter == "api":
                label = "全部可拉取 API"
            elif selected_filter == "account":
                label = "全部可拉取账号"
            elif selected_filter == "claude":
                label = "全部 Claude 可拉取项"
            elif selected_filter == "codex":
                label = "全部 Codex 可拉取项"
            options[label] = tuple(candidate.kind for candidate in filtered)
        for candidate in filtered:
            options[candidate.display_name()] = (candidate.kind,)

        if self._remote_pull_combo:
            values = list(options.keys()) or ["没有可拉取配置"]
            self._remote_pull_combo.configure(values=values, state="normal" if options else "disabled")
            self._remote_pull_combo.set(values[0])
        if self._remote_pull_button:
            self._remote_pull_button.configure(state="normal" if options else "disabled")
        self._remote_pull_options = options
        self._update_remote_pull_hint(filtered)

    def _update_remote_pull_hint(self, filtered=None):
        if not self._remote_pull_hint:
            return
        candidates = self._remote_config_candidates
        if not candidates:
            self._remote_pull_hint.configure(
                text="需要刚好勾选 1 台目标后读取；读取实际存在的配置，再按 API/账号或 Claude/Codex 过滤。",
                text_color=COLORS["muted"],
            )
            return

        importable = [candidate for candidate in candidates if candidate.importable]
        filtered = self._remote_pull_filtered_candidates() if filtered is None else list(filtered)
        api_count = len([candidate for candidate in importable if candidate.category == "api"])
        account_count = len([candidate for candidate in importable if candidate.category == "account"])
        selected_label = self._remote_pull_type_combo.get() if self._remote_pull_type_combo else "全部项目"
        server_text = self._remote_pull_server_name or "-"

        lines = [
            f"已读取 {server_text}: 可拉取 {len(importable)}/{len(candidates)} 项（API {api_count}，账号 {account_count}）。当前范围「{selected_label}」可拉取 {len(filtered)} 项。"
        ]
        detail_lines = []
        for candidate in candidates:
            marker = "可拉取" if candidate.importable else "跳过"
            detail = candidate.reason
            if candidate.provider_label or candidate.model:
                pieces = [piece for piece in [candidate.provider_label, candidate.model] if piece]
                detail = " / ".join(pieces) + (f"；{candidate.reason}" if candidate.reason else "")
            detail_lines.append(f"{candidate.label} [{marker}]: {detail}")
        lines.extend(detail_lines[:4])
        self._remote_pull_hint.configure(
            text=safe_feedback_text("\n".join(lines)),
            text_color=COLORS["muted"] if importable else COLORS["warning"],
        )

    def _run_ssh_task(self, busy_message: str, worker, on_done=None, refresh: bool = False):
        if self._ssh_busy:
            show_toast(self.winfo_toplevel(), "SSH 操作正在进行中，请稍等", is_error=True)
            return False

        self._ssh_busy = True
        self._set_sync_status(busy_message)
        if self._remote_inspect_button:
            self._remote_inspect_button.configure(state="disabled")
        if self._remote_pull_button:
            self._remote_pull_button.configure(state="disabled")

        def run():
            try:
                payload = {"ok": True, "result": worker(), "error": None}
            except Exception as e:
                payload = {"ok": False, "result": None, "error": str(e)}

            def finish():
                if not self.winfo_exists():
                    return
                self._ssh_busy = False
                try:
                    if self._remote_inspect_button:
                        self._remote_inspect_button.configure(state="normal")
                    if on_done:
                        on_done(payload)
                    elif payload["ok"]:
                        message = str(payload["result"] or "操作完成")
                        self._set_sync_status(message, "success")
                        show_toast(self.winfo_toplevel(), message)
                    else:
                        message = f"操作失败: {payload['error']}"
                        self._set_sync_status(message, "error")
                        show_toast(self.winfo_toplevel(), message, is_error=True)
                except Exception as e:
                    message = f"操作结果处理失败: {e}"
                    self._set_sync_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                finally:
                    if self._remote_pull_button and self._remote_pull_options:
                        self._remote_pull_button.configure(state="normal")
                    if refresh:
                        try:
                            self.refresh()
                        except Exception as e:
                            message = f"刷新 SSH 页面失败: {e}"
                            self._set_sync_status(message, "error")
                            show_toast(self.winfo_toplevel(), message, is_error=True)

            self._run_on_ui_thread(finish)

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception as exc:
            self._ssh_busy = False
            if self._remote_inspect_button:
                self._remote_inspect_button.configure(state="normal")
            if self._remote_pull_button and self._remote_pull_options:
                self._remote_pull_button.configure(state="normal")
            payload = {"ok": False, "result": None, "error": f"工作线程启动失败: {exc}"}
            try:
                if on_done:
                    on_done(payload)
                else:
                    message = f"操作失败: {payload['error']}"
                    self._set_sync_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
            except Exception as callback_exc:
                message = f"操作结果处理失败: {callback_exc}"
                self._set_sync_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
            if refresh:
                try:
                    self.refresh()
                except Exception as refresh_exc:
                    message = f"刷新 SSH 页面失败: {refresh_exc}"
                    self._set_sync_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
            return False
        return True

    def _connect(self, name):
        profile = self._server_profile_by_name(name)
        if not profile:
            show_toast(self.winfo_toplevel(), f"未找到服务器: {name}", is_error=True)
            return

        self._run_ssh_task(
            f"正在连接 {profile.host}:{profile.port}...",
            lambda: (ssh_manager.ssh_manager.connect(profile), f"已连接到 {profile.host}")[1],
            refresh=True,
        )

    def _disconnect(self, name):
        ssh_manager.ssh_manager.disconnect(name)
        show_toast(self.winfo_toplevel(), f"已断开连接: {name}")
        self.refresh()

    def _sync_current(self):
        server_names = self._require_selected_servers()
        if not server_names:
            return

        wire_api_mode = self._selected_codex_wire_api_mode()
        target_label = self._format_server_target(server_names)
        self._run_ssh_task(
            f"正在推送当前生效配置到 {target_label}...",
            lambda: self._run_server_batch(
                server_names,
                lambda server_name: sync_manager.sync_all_to_server(
                    server_name,
                    codex_wire_api_mode=wire_api_mode,
                ),
            ),
            on_done=lambda payload: self._show_server_batch_result(payload, "当前生效配置推送完成"),
        )

    def _selected_sync_kind(self) -> str:
        if not self._sync_kind_combo:
            return "claude_api"
        return self._sync_kind_options.get(self._sync_kind_combo.get(), "claude_api")

    def _on_sync_kind_change(self):
        self._refresh_sync_profile_combo()
        self._update_codex_wire_hint()

    def _selected_codex_wire_api_mode(self) -> str:
        if not self._codex_wire_api_combo:
            return "auto"
        return self._codex_wire_api_options.get(self._codex_wire_api_combo.get(), "auto")

    def _selected_clear_api_target(self) -> str:
        if not self._clear_api_combo:
            return "all"
        return self._clear_api_options.get(self._clear_api_combo.get(), "all")

    def _update_remote_auto_feature_label(self):
        if not self._remote_auto_feature_label:
            return
        parts = []
        for provider in self._selected_remote_auto_targets():
            settings = auto_continue_manager.get_settings(provider)
            label = "Claude" if provider == "claude" else "Codex"
            if not settings:
                parts.append(f"{label}: 本机未保存设置")
                continue
            feature_parts = [
                f"Stop续跑 {'ON' if settings.enabled else 'OFF'}",
                f"训练续跑 {'ON' if settings.training_auto_continue_enabled else 'OFF'}",
                f"训练模板 {training_prompt_template_by_key(settings.training_prompt_template_key)['name']}",
                f"Git本地快照 {'ON' if settings.git_auto_snapshot else 'OFF'}",
                f"API错误恢复 {'ON' if settings.error_recovery_enabled else 'OFF'}",
            ]
            feature_parts.append(f"推送已有 Git remote {'ON' if settings.git_auto_push else 'OFF'}")
            if provider == "claude":
                feature_parts.append(f"权限自动确认 {'ON' if settings.auto_approve_permission_requests else 'OFF'}")
                feature_parts.append(f"Subagent {'ON' if settings.apply_to_subagents else 'OFF'}")
            parts.append(f"{label}: " + " / ".join(feature_parts))
        self._remote_auto_feature_label.configure(
            text=(
                "安装/修复会把本机设置和训练 Prompt 模板同步到远端；"
                "Git 快照首次触发时才会在项目目录 git init；"
                "推送只使用项目已有 Git remote/upstream。“关闭全部自动化”会关闭续跑、恢复、Git 和权限自动确认。"
                + (" | " if parts else "")
                + " | ".join(parts)
            )
        )

    def _update_codex_wire_hint(self):
        if not self._codex_wire_api_hint:
            return
        if self._selected_sync_kind() == "codex_api":
            text = "影响“推送所选配置”和“推送当前生效”里的 Codex API；远端自测会在服务器上各跑 3 次并回写最稳选项。"
        else:
            text = "仅影响“推送当前生效”里的 Codex API；推送 Claude 或账号快照时会自动忽略。"
        self._codex_wire_api_hint.configure(text=text)

    def _profile_names_for_kind(self, kind: str) -> list[str]:
        if kind == "claude_api":
            return [p.name for p in profile_manager.list_switchable_claude_profiles()]
        if kind == "claude_account":
            return [p.name for p in profile_manager.list_claude_account_profiles()]
        if kind == "codex_api":
            return [p.name for p in profile_manager.list_switchable_codex_profiles()]
        if kind == "codex_account":
            return [p.name for p in profile_manager.list_codex_account_profiles()]
        return []

    def _refresh_sync_profile_combo(self):
        if not self._profile_combo:
            return
        current_profile = self._profile_combo.get()
        profile_names = self._profile_names_for_kind(self._selected_sync_kind())
        self._profile_combo.configure(values=profile_names if profile_names else ["(无)"])
        if profile_names:
            self._profile_combo.set(current_profile if current_profile in profile_names else profile_names[0])
        else:
            self._profile_combo.set("(无)")
        self._update_codex_wire_hint()

    def _sync_selected(self):
        server_names = self._require_selected_servers()
        if not server_names:
            return

        profile_name = self._profile_combo.get()
        if profile_name == "(无)":
            show_toast(self.winfo_toplevel(), "请先选择要推送的 API 或账号", is_error=True)
            return

        kind = self._selected_sync_kind()
        wire_api_mode = self._selected_codex_wire_api_mode()
        target_label = self._format_server_target(server_names)

        def do_sync():
            self._run_ssh_task(
                f"正在推送 {profile_name} 到 {target_label}...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: sync_manager.sync_selected_to_server(
                        server_name,
                        kind,
                        profile_name,
                        codex_wire_api_mode=wire_api_mode,
                    ),
                ),
                on_done=lambda payload: self._show_server_batch_result(payload, f"{profile_name} 推送完成"),
            )

        if kind in {"claude_account", "codex_account"}:
            ConfirmDialog(
                self.winfo_toplevel(),
                title="确认推送账号",
                message=f"将把 \"{profile_name}\" 的官方登录凭据写入 {target_label}。\n确定继续吗？",
                on_confirm=do_sync,
            )
            return

        do_sync()

    def _clear_remote_api_info(self):
        server_names = self._require_selected_servers()
        if not server_names:
            return

        target = self._selected_clear_api_target()
        target_label = self._clear_api_combo.get() if self._clear_api_combo else "Claude + Codex"
        server_label = self._format_server_target(server_names)

        def do_clear():
            self._run_ssh_task(
                f"正在清除 {server_label} 上的 {target_label} 信息...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: sync_manager.clear_remote_api_info(server_name, target),
                ),
                on_done=lambda payload: self._show_server_batch_result(payload, f"{target_label} 信息已清除"),
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="清除远端 API 信息",
            message=(
                f"将清除 {server_label} 上当前 {target_label} 的 API Key/Token、"
                "Base URL 覆盖和相关远端环境变量。\n"
                "此操作不会删除本机保存的 Profile。确定继续吗？"
            ),
            on_confirm=do_clear,
        )

    def _set_git_login_status(self, message: str, severity: str = "info"):
        if not self._git_login_status_label:
            return
        color = {
            "success": COLORS["success"],
            "warning": COLORS["warning"],
            "error": COLORS["danger"],
        }.get(severity, COLORS["muted"])
        self._git_login_status_label.configure(
            text=safe_feedback_text(message),
            text_color=color,
        )

    def _inspect_git_login(self):
        server_name = self._require_single_selected_server(self._set_git_login_status)
        if not server_name:
            return

        def done(payload):
            if not payload["ok"]:
                message = f"Git 登录检查失败: {payload['error']}"
                self._set_git_login_status(message, "error")
                self._set_sync_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return

            status = payload["result"]
            message = status.summary()
            severity = "success" if status.remote_git_available else "warning"
            self._set_git_login_status(message, severity)
            self._set_sync_status("Git 登录状态已检查", severity)
            show_toast(self.winfo_toplevel(), "Git 登录状态已检查")

        self._run_ssh_task(
            f"正在检查 {server_name} 的 Git 登录状态...",
            lambda: remote_git_login.inspect_git_login(server_name),
            on_done=done,
        )

    def _sync_git_login(self):
        server_names = self._require_selected_servers(self._set_git_login_status)
        if not server_names:
            return
        target_label = self._format_server_target(server_names)

        def do_sync():
            def done(payload):
                if not payload["ok"]:
                    message = f"Git 登录同步失败: {payload['error']}"
                    self._set_git_login_status(message, "error")
                    self._set_sync_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                result = payload.get("result") or {}
                failures = result.get("failures", [])
                results = result.get("results", [])
                if failures and results:
                    message = " | ".join(results) + " | 部分失败: " + "；".join(failures)
                    severity = "warning"
                elif failures:
                    message = "Git 登录同步失败: " + "；".join(failures)
                    severity = "error"
                else:
                    message = " | ".join(results) if results else "Git 登录同步完成"
                    severity = "success"
                self._set_git_login_status(message, severity)
                self._set_sync_status(message, severity)
                show_toast(self.winfo_toplevel(), message, is_error=bool(failures))

            self._run_ssh_task(
                f"正在同步本机 Git 登录到 {target_label}...",
                lambda: self._run_server_batch(
                    server_names,
                    lambda server_name: remote_git_login.sync_git_login_to_server(server_name),
                ),
                on_done=done,
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="同步 Git 登录到 SSH",
            message=(
                f"将把本机 Git 用户名/邮箱写入 {target_label} 的全局 Git 配置。\n"
                "如果本机或远端没有 GitHub CLI，会尝试自动安装 gh；本机安装后仍需要已完成 gh auth login，"
                "才能把 token 通过 SSH 标准输入发送到远端执行 gh auth login。\n\n"
                "不会读取或复制 Windows Git Credential Manager 内部凭据。确定继续吗？"
            ),
            on_confirm=do_sync,
        )

    def _import_git_login(self):
        server_name = self._require_single_selected_server(self._set_git_login_status)
        if not server_name:
            return

        def do_import():
            def done(payload):
                if not payload["ok"]:
                    message = f"Git 登录导入失败: {payload['error']}"
                    self._set_git_login_status(message, "error")
                    self._set_sync_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)
                    return

                message = payload["result"]
                self._set_git_login_status(message, "success")
                self._set_sync_status(message, "success")
                show_toast(self.winfo_toplevel(), message)

            self._run_ssh_task(
                f"正在从 {server_name} 导入 Git 登录到本机...",
                lambda: remote_git_login.sync_git_login_from_server(server_name),
                on_done=done,
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="从 SSH 导入 Git 登录",
            message=(
                f"将读取服务器 \"{server_name}\" 的 Git 用户名/邮箱并写入本机全局 Git 配置。\n"
                "如果远端 gh 已登录，还会读取远端 gh auth token，并在本机执行 gh auth login。"
                "本机没有 gh 时会尝试自动安装；不会读取 Windows Git Credential Manager 内部凭据。\n\n"
                "确定继续吗？"
            ),
            on_confirm=do_import,
        )

    def _selected_remote_auto_targets(self) -> list[str]:
        if not self._remote_auto_provider_combo:
            return ["claude", "codex"]
        selected = self._remote_auto_options.get(self._remote_auto_provider_combo.get(), "all")
        if selected == "all":
            return ["claude", "codex"]
        return [selected]

    def _has_selected_server(self) -> bool:
        selected = self._selected_sync_server_names()
        return len(selected) == 1

    def _on_remote_auto_provider_change(self):
        self._update_remote_auto_feature_label()
        cached = self._cached_remote_auto_statuses_for_selection()
        if cached:
            self._refresh_remote_auto_switches_from_statuses(cached)
        else:
            self._refresh_remote_auto_switch_availability()

    def _single_remote_auto_server_name(self) -> str:
        selected = self._selected_sync_server_names()
        return selected[0] if len(selected) == 1 else ""

    def _cached_remote_auto_statuses_for_selection(self):
        server_names = self._selected_sync_server_names()
        if len(server_names) != 1:
            return []
        server_name = server_names[0]
        targets = self._selected_remote_auto_targets()
        statuses = []
        for provider in targets:
            status = self._remote_auto_last_statuses.get((server_name, provider))
            if not status:
                return []
            statuses.append(status)
        return statuses

    def _refresh_remote_auto_switch_availability(self):
        action_state = "normal" if self._has_selected_server() and not self._remote_auto_busy else "disabled"
        for button in self._remote_auto_buttons:
            try:
                button.configure(state=action_state)
            except Exception:
                pass
        for switch in self._remote_auto_switches:
            try:
                switch.configure(state=action_state)
            except Exception:
                pass
        targets = self._selected_remote_auto_targets()
        permission_state = action_state if "claude" in targets else "disabled"
        if self._remote_permission_auto_approve_switch:
            try:
                self._remote_permission_auto_approve_switch.configure(state=permission_state)
            except Exception:
                pass
        if "claude" not in targets and not self._remote_auto_refreshing:
            self._remote_permission_auto_approve_var.set(False)
        git_trigger_state = action_state if bool(self._remote_git_snapshot_var.get()) else "disabled"
        for switch in (
            self._remote_git_snapshot_on_start_switch,
            self._remote_git_snapshot_on_recovery_switch,
            self._remote_git_auto_push_switch,
        ):
            if switch:
                try:
                    switch.configure(state=git_trigger_state)
                except Exception:
                    pass

    def _remote_auto_statuses_cover_selection(self, statuses) -> bool:
        if not statuses:
            return False
        selected_targets = set(self._selected_remote_auto_targets())
        status_targets = {status.provider_name for status in statuses}
        return selected_targets.issubset(status_targets)

    def _remote_auto_var_for_feature(self, feature: str):
        return {
            "auto_continue": self._remote_auto_continue_var,
            "training_auto_continue": self._remote_training_auto_continue_var,
            "git_snapshot": self._remote_git_snapshot_var,
            "git_snapshot_on_start": self._remote_git_snapshot_on_start_var,
            "git_snapshot_on_recovery": self._remote_git_snapshot_on_recovery_var,
            "git_auto_push": self._remote_git_auto_push_var,
            "error_recovery": self._remote_error_recovery_var,
            "permission_auto_approve": self._remote_permission_auto_approve_var,
        }.get(feature)

    def _set_remote_auto_feature_var(self, feature: str, value: bool):
        var = self._remote_auto_var_for_feature(feature)
        if not var:
            return
        self._remote_auto_refreshing = True
        try:
            var.set(bool(value))
        finally:
            self._remote_auto_refreshing = False

    def _refresh_remote_auto_switches_from_statuses(self, statuses):
        if not statuses:
            self._refresh_remote_auto_switch_availability()
            return

        if not self._remote_auto_statuses_cover_selection(statuses):
            self._refresh_remote_auto_switch_availability()
            return

        claude_statuses = [status for status in statuses if status.provider_name == "claude"]

        def all_enabled(attr: str) -> bool:
            return bool(statuses) and all(bool(getattr(status, attr, False)) for status in statuses)

        self._remote_auto_refreshing = True
        try:
            self._remote_auto_continue_var.set(all_enabled("enabled"))
            self._remote_training_auto_continue_var.set(all_enabled("training_auto_continue_enabled"))
            self._remote_git_snapshot_var.set(all_enabled("git_snapshot_master_enabled"))
            self._remote_git_snapshot_on_start_var.set(all_enabled("git_snapshot_on_start_enabled"))
            self._remote_git_snapshot_on_recovery_var.set(all_enabled("git_snapshot_on_recovery_enabled"))
            self._remote_git_auto_push_var.set(all_enabled("git_auto_push_enabled"))
            self._remote_error_recovery_var.set(all_enabled("error_recovery_enabled"))
            self._remote_permission_auto_approve_var.set(
                bool(claude_statuses)
                and all(bool(status.permission_auto_approve_enabled) for status in claude_statuses)
            )
        finally:
            self._remote_auto_refreshing = False
        self._refresh_remote_auto_switch_availability()

    def _selected_server_name(self) -> str | None:
        return self._require_single_selected_server()

    def _set_remote_auto_status(self, message: str, is_error: bool = False, severity: str | None = None):
        if self._remote_auto_status_label:
            level = severity or ("error" if is_error else "info")
            color = {
                "error": COLORS["danger"],
                "warning": COLORS["warning"],
            }.get(level, COLORS["muted"])
            self._remote_auto_status_label.configure(
                text=safe_feedback_text(message),
                text_color=color,
            )

    def _set_remote_auto_busy(self, busy: bool, message: str | None = None):
        self._remote_auto_busy = busy
        if self._remote_auto_provider_combo:
            try:
                state = "disabled" if busy else "normal"
                self._remote_auto_provider_combo.configure(state=state)
            except Exception:
                pass
        self._refresh_remote_auto_switch_availability()
        if message:
            self._set_remote_auto_status(message)

    def _run_remote_auto_task(self, busy_message: str, worker, on_done):
        if self._remote_auto_busy:
            show_toast(self.winfo_toplevel(), "远端自动续跑操作正在进行中，请稍等", is_error=True)
            return

        self._set_remote_auto_busy(True, busy_message)

        def run():
            try:
                payload = worker()
            except Exception as e:
                payload = {
                    "results": [],
                    "statuses": [],
                    "failures": [str(e)],
                }

            def finish():
                if not self.winfo_exists():
                    return
                self._set_remote_auto_busy(False)
                try:
                    on_done(payload)
                except Exception as e:
                    message = f"远端自动续跑结果处理失败: {e}"
                    self._set_remote_auto_status(message, "error")
                    show_toast(self.winfo_toplevel(), message, is_error=True)

            self._run_on_ui_thread(finish)

        threading.Thread(target=run, daemon=True).start()

    def _summarize_remote_auto_status(self, statuses, failures: list[str] | None = None) -> str:
        parts = [status.summary() for status in statuses]
        if failures:
            parts.append("失败: " + "；".join(failures))
        return "\n".join(parts) if parts else "没有可显示的远端自动续跑状态"

    def _format_remote_auto_diagnostics(self, statuses=None, failures: list[str] | None = None) -> str:
        if statuses is None:
            statuses = self._cached_remote_auto_statuses_for_selection()
        failures = failures or []
        selected = self._selected_sync_server_names()
        server_name = selected[0] if len(selected) == 1 else ""
        targets = ", ".join(self._selected_remote_auto_targets())
        lines = [
            f"SSH: {server_name or '-'}",
            f"Targets: {targets or '-'}",
            "",
        ]
        if failures:
            lines.append("Failures:")
            lines.extend(f"- {failure}" for failure in failures)
            lines.append("")

        if not statuses:
            lines.append("No cached consistency status. Run 一致性检查 first.")
            return "\n".join(lines)

        for status in statuses:
            issues = getattr(status, "issues", []) or []
            lines.extend([
                f"[{getattr(status, 'label', status.provider_name)}]",
                f"ready={status.ready}",
                f"config_dir={status.config_dir}",
                f"script_path={status.script_path}",
                f"settings_path={status.settings_path}",
                f"enabled={status.enabled}",
                f"training_auto_continue={status.training_auto_continue_enabled}",
                f"git_snapshot={status.git_snapshot_enabled}",
                f"git_auto_push={getattr(status, 'git_auto_push_enabled', False)}",
                f"error_recovery={status.error_recovery_enabled}",
                f"permission_auto_approve={status.permission_auto_approve_enabled}",
                f"runtime_ready={status.runtime_ready}",
                f"git_available={status.git_available}",
                f"hook_script_exists={status.hook_script_exists}",
                f"hook_registered={status.hook_registered}",
                f"settings_valid={status.settings_valid}",
                f"hook_script_mode={oct(status.hook_script_mode) if status.hook_script_mode is not None else '-'}",
                f"hook_script_sha256={status.hook_script_sha256 or '-'}",
                f"expected_hook_script_sha256={status.expected_hook_script_sha256 or '-'}",
                f"hook_script_matches_expected={status.hook_script_matches_expected}",
                f"settings_sha256={getattr(status, 'settings_sha256', '') or '-'}",
                f"expected_settings_sha256={getattr(status, 'expected_settings_sha256', '') or '-'}",
                f"settings_matches_expected={getattr(status, 'settings_matches_expected', None)}",
                f"codex_hooks_enabled={status.codex_hooks_enabled}",
                f"permission_mode={status.permission_mode or '-'}",
                "issues=" + ("; ".join(issues) if issues else "-"),
                "",
            ])
        return "\n".join(lines).strip()

    def _copy_remote_auto_diagnostics(self):
        payload = self._remote_auto_last_payload or {}
        statuses = payload.get("statuses") or self._cached_remote_auto_statuses_for_selection()
        failures = payload.get("failures") or []
        text = self._format_remote_auto_diagnostics(statuses, failures)
        self.clipboard_clear()
        self.clipboard_append(text)
        if statuses or failures:
            show_toast(self.winfo_toplevel(), "远端自动续跑诊断已复制")
        else:
            show_toast(self.winfo_toplevel(), "还没有诊断结果，请先点一致性检查", is_error=True)

    def _collect_remote_auto_statuses(self, server_name: str, targets: list[str]) -> tuple[list, list[str]]:
        statuses = []
        failures = []
        for provider in targets:
            try:
                statuses.append(remote_auto_continue.get_remote_auto_continue_status(server_name, provider))
            except Exception as e:
                failures.append(f"{provider}: {e}")
        return statuses, failures

    def _show_remote_auto_result(self, payload, default_message: str, expect_ready: bool = False):
        statuses = payload.get("statuses", [])
        failures = payload.get("failures", [])
        results = payload.get("results", [])
        self._remote_auto_last_payload = payload
        message = self._summarize_remote_auto_status(statuses, failures)
        has_not_ready = expect_ready and any(
            not status.ready and not getattr(status, "automation_disabled", False) for status in statuses
        )
        severity = "error" if failures else "warning" if has_not_ready else "info"
        self._set_remote_auto_status(message, severity=severity)
        server_name = self._single_remote_auto_server_name()
        for status in statuses:
            if server_name:
                self._remote_auto_last_statuses[(server_name, status.provider_name)] = status
        self._refresh_remote_auto_switches_from_statuses(statuses)
        toast_message = " | ".join(results)
        if failures:
            toast_message = (toast_message + " | " if toast_message else "") + "失败: " + "；".join(failures)
        show_toast(self.winfo_toplevel(), toast_message or default_message, is_error=bool(failures))

    def _toggle_remote_auto_feature(self, feature: str):
        if self._remote_auto_refreshing:
            return

        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            self._refresh_remote_auto_switch_availability()
            return

        targets = self._selected_remote_auto_targets()
        value_by_feature = {
            "auto_continue": bool(self._remote_auto_continue_var.get()),
            "training_auto_continue": bool(self._remote_training_auto_continue_var.get()),
            "git_snapshot": bool(self._remote_git_snapshot_var.get()),
            "git_snapshot_on_start": bool(self._remote_git_snapshot_on_start_var.get()),
            "git_snapshot_on_recovery": bool(self._remote_git_snapshot_on_recovery_var.get()),
            "git_auto_push": bool(self._remote_git_auto_push_var.get()),
            "error_recovery": bool(self._remote_error_recovery_var.get()),
            "permission_auto_approve": bool(self._remote_permission_auto_approve_var.get()),
        }
        field_by_feature = {
            "auto_continue": "enabled",
            "training_auto_continue": "training_auto_continue_enabled",
            "git_snapshot": "git_auto_snapshot",
            "git_snapshot_on_start": "git_snapshot_on_start",
            "git_snapshot_on_recovery": "git_snapshot_on_recovery",
            "git_auto_push": "git_auto_push",
            "error_recovery": "error_recovery_enabled",
            "permission_auto_approve": "auto_approve_permission_requests",
        }
        if feature not in field_by_feature:
            return

        update_value = value_by_feature[feature]
        previous_value = not update_value
        update_field = field_by_feature[feature]
        active_targets = [
            provider for provider in targets
            if feature != "permission_auto_approve" or provider == "claude"
        ]
        if not active_targets:
            show_toast(self.winfo_toplevel(), "\u6743\u9650\u81ea\u52a8\u786e\u8ba4\u53ea\u9002\u7528\u4e8e Claude", is_error=True)
            self._refresh_remote_auto_switch_availability()
            return

        def worker():
            results = []
            failures = []
            updates = {update_field: update_value}
            for provider in active_targets:
                try:
                    results.append(
                        remote_auto_continue.update_remote_auto_continue_settings(
                            server_name,
                            provider,
                            updates,
                        )
                    )
                except Exception as e:
                    failures.append(f"{provider}: {e}")
            statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
            failures.extend(status_failures)
            return {"statuses": statuses, "failures": failures, "results": results}

        self._run_remote_auto_task(
            f"正在更新 {server_name} 的远端独立开关...",
            worker,
            lambda payload: self._finish_remote_auto_toggle(
                payload,
                feature,
                previous_value,
            ),
        )

    def _finish_remote_auto_toggle(self, payload, feature: str, previous_value: bool):
        self._show_remote_auto_result(payload, "\u8fdc\u7a0b\u5f00\u5173\u5df2\u66f4\u65b0", expect_ready=False)
        if payload.get("failures") and not self._remote_auto_statuses_cover_selection(payload.get("statuses", [])):
            cached = self._cached_remote_auto_statuses_for_selection()
            if cached:
                self._refresh_remote_auto_switches_from_statuses(cached)
            else:
                self._set_remote_auto_feature_var(feature, previous_value)
                self._refresh_remote_auto_switch_availability()

    def _check_remote_auto_continue(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return

        targets = self._selected_remote_auto_targets()

        def worker():
            statuses, failures = self._collect_remote_auto_statuses(server_name, targets)
            return {"statuses": statuses, "failures": failures, "results": []}

        self._run_remote_auto_task(
            f"正在检查 {server_name} 的远端自动续跑一致性...",
            worker,
            lambda payload: self._show_remote_auto_result(payload, "远端一致性检查完成", expect_ready=True),
        )

    def _install_remote_git_snapshot(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return

        targets = self._selected_remote_auto_targets()

        def worker():
            results = []
            failures = []
            for provider in targets:
                try:
                    results.append(remote_auto_continue.install_remote_git_snapshot(server_name, provider))
                except Exception as e:
                    failures.append(f"{provider}: {e}")
            statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
            failures.extend(status_failures)
            return {"statuses": statuses, "failures": failures, "results": results}

        self._run_remote_auto_task(
            f"正在修复 {server_name} 的远端 Git 快照 Hook...",
            worker,
            lambda payload: self._show_remote_auto_result(payload, "远端 Git 快照 Hook 已修复", expect_ready=False),
        )

    def _install_remote_auto_continue(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return

        targets = self._selected_remote_auto_targets()

        def worker():
            results = []
            failures = []
            for provider in targets:
                try:
                    results.append(remote_auto_continue.install_remote_auto_continue(server_name, provider))
                except Exception as e:
                    failures.append(f"{provider}: {e}")
            statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
            failures.extend(status_failures)
            return {"statuses": statuses, "failures": failures, "results": results}

        self._run_remote_auto_task(
            f"正在一键修复 {server_name} 的远端自动续跑...",
            worker,
            lambda payload: self._show_remote_auto_result(payload, "远端自动续跑修复完成", expect_ready=True),
        )

    def _disable_remote_automation(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return
        targets = self._selected_remote_auto_targets()

        def worker():
            results, failures = [], []
            for provider in targets:
                try:
                    results.append(remote_auto_continue.disable_remote_automation(server_name, provider))
                except Exception as exc:
                    failures.append(f"{provider}: {exc}")
            statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
            failures.extend(status_failures)
            for status in statuses:
                if not status.automation_disabled:
                    failures.append(f"{status.label}: 关闭后复查未确认全部关闭；{status.summary()}")
            return {"statuses": statuses, "failures": failures, "results": results}

        self._run_remote_auto_task(
            f"正在关闭 {server_name} 的全部远端自动化...",
            worker,
            lambda payload: self._show_remote_auto_result(payload, "远端自动化已关闭，设置已保留"),
        )

    def _pause_remote_auto_continue(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return

        targets = self._selected_remote_auto_targets()

        def worker():
            results = []
            failures = []
            for provider in targets:
                try:
                    results.append(remote_auto_continue.pause_remote_auto_continue(server_name, provider))
                except Exception as e:
                    failures.append(f"{provider}: {e}")
            statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
            failures.extend(status_failures)
            return {"statuses": statuses, "failures": failures, "results": results}

        self._run_remote_auto_task(
            f"正在暂停 {server_name} 的远端 Stop 续跑...",
            worker,
            lambda payload: self._show_remote_auto_result(payload, "远端 Stop 续跑已暂停"),
        )

    def _uninstall_remote_auto_continue(self):
        server_name = self._require_single_selected_server(self._set_remote_auto_status)
        if not server_name:
            return

        targets = self._selected_remote_auto_targets()
        target_label = "、".join("Claude" if p == "claude" else "Codex" for p in targets)

        def do_uninstall():
            def worker():
                results = []
                failures = []
                for provider in targets:
                    try:
                        results.append(remote_auto_continue.uninstall_remote_auto_continue(server_name, provider))
                    except Exception as e:
                        failures.append(f"{provider}: {e}")
                statuses, status_failures = self._collect_remote_auto_statuses(server_name, targets)
                failures.extend(status_failures)
                return {"statuses": statuses, "failures": failures, "results": results}

            self._run_remote_auto_task(
                f"正在卸载 {server_name} 的远端自动续跑...",
                worker,
                lambda payload: self._show_remote_auto_result(payload, "远端自动续跑已卸载"),
            )

        ConfirmDialog(
            self.winfo_toplevel(),
            title="卸载远端自动续跑",
            message=f"确定要从服务器 \"{server_name}\" 卸载 {target_label} 自动续跑吗？\n这会移除远端 hook、脚本、设置和指导块。",
            on_confirm=do_uninstall,
        )

    def _inspect_remote_configs(self):
        server_name = self._require_single_selected_server()
        if not server_name:
            return

        def done(payload):
            if not payload["ok"]:
                self._reset_remote_pull_options(f"读取远端配置失败: {payload['error']}")
                self._set_sync_status(f"读取远端配置失败: {payload['error']}", "error")
                show_toast(self.winfo_toplevel(), f"读取远端配置失败: {payload['error']}", is_error=True)
                return
            current = self._selected_sync_server_names()
            if current != [server_name]:
                message = "读取完成，但目标服务器已变化；请重新读取远端配置。"
                self._reset_remote_pull_options(message)
                self._set_sync_status(message, "warning")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return

            candidates = payload["result"]
            self._set_remote_pull_candidates(candidates, server_name)
            importable_count = len([candidate for candidate in candidates if candidate.importable])
            message = f"已读取 {server_name} 的远端配置，可拉取 {importable_count} 项"
            self._set_sync_status(message, "success" if importable_count else "warning")
            show_toast(self.winfo_toplevel(), message, is_error=not bool(importable_count))

        self._run_ssh_task(
            f"正在读取 {server_name} 上的远端配置...",
            lambda: sync_manager.inspect_remote_configs(server_name),
            on_done=done,
        )

    def _pull_from_server(self):
        server_name = self._require_single_selected_server()
        if not server_name:
            return

        selected = self._remote_pull_combo.get() if self._remote_pull_combo else ""
        kinds = self._remote_pull_options.get(selected)
        if not kinds:
            show_toast(self.winfo_toplevel(), "请先读取远端配置，并选择可拉取的项目", is_error=True)
            self._set_sync_status("请先读取远端配置，并选择可拉取的项目", "warning")
            return
        if self._remote_pull_server_name != server_name:
            self._reset_remote_pull_options("目标服务器已变化，请重新读取远端配置。")
            show_toast(self.winfo_toplevel(), "目标服务器已变化，请重新读取远端配置", is_error=True)
            self._set_sync_status("目标服务器已变化，请重新读取远端配置", "warning")
            return

        def worker():
            results = []
            failures = []
            label_by_kind = {
                "claude": "Claude API",
                "claude_api": "Claude API",
                "claude_account": "Claude 账号",
                "codex": "Codex API",
                "codex_api": "Codex API",
                "codex_account": "Codex 账号",
            }
            for kind in kinds:
                try:
                    results.append(sync_manager.pull_remote_config_from_server(server_name, kind))
                except Exception as e:
                    failures.append(f"{label_by_kind.get(kind, kind)}: {e}")
            return results, failures

        def done(payload):
            if not payload["ok"]:
                message = f"拉取失败: {payload['error']}"
                self._set_sync_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
                return

            results, failures = payload["result"]
            if results and failures:
                message = " | ".join(results) + " | 部分失败: " + "；".join(failures)
                self._set_sync_status(message, "warning")
                show_toast(self.winfo_toplevel(), message, is_error=True)
            elif results:
                message = " | ".join(results)
                self._set_sync_status(message, "success")
                show_toast(self.winfo_toplevel(), message)
            else:
                message = "拉取失败: " + "；".join(failures)
                self._set_sync_status(message, "error")
                show_toast(self.winfo_toplevel(), message, is_error=True)
            self.refresh()

        self._run_ssh_task(
            f"正在从 {server_name} 拉取 {selected}...",
            worker,
            on_done=done,
        )
