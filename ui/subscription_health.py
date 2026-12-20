"""Saved subscription snapshots. No network requests or form submission."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
import threading
import time

from core.subscription_transport import subscription_error_message
from core.subscription_usage import normalize_subscription_usage


def _size(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024 or unit == "EiB":
            return f"{value:.2f}".rstrip("0").rstrip(".") + " " + unit
        value /= 1024


def usage_text(value, *, now=None):
    usage = normalize_subscription_usage(value)
    parts = []
    warning = False
    total = usage.get("total")
    if "upload" in usage and "download" in usage:
        used = usage["upload"] + usage["download"]
        if total:
            remaining = max(0, total - used)
            warning = remaining * 10 <= total
            parts.append(f"剩余 {_size(remaining)} / {_size(total)}" if remaining else "流量已用尽")
        else:
            parts.append(f"已用 {_size(used)}")
    elif total:
        parts.append(f"总量 {_size(total)}")
    if usage.get("expire"):
        try:
            expires = datetime.fromtimestamp(usage["expire"], timezone.utc).astimezone()
            remaining = usage["expire"] - (time.time() if now is None else now)
            warning |= remaining <= 3 * 86400
            parts.append(expires.strftime("%Y-%m-%d %H:%M") + (" 已到期" if remaining <= 0 else " 到期"))
        except (ValueError, OSError, OverflowError):
            pass
    return " · ".join(parts), warning


def _timestamp(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def cache_feedback(message, result, severity="success"):
    """Keep the compact status line in sync with the nodes actually displayed."""
    usage, warning = usage_text(getattr(result, "subscription_usage", None))
    parts = [message]
    if getattr(result, "not_modified", False) and severity == "success":
        parts.append("已核对，内容未变")
    if severity == "warning":
        stamp = _timestamp(getattr(result, "last_fetched_at", ""))
        if stamp:
            parts.append(f"缓存于 {stamp}")
    if usage:
        parts.append(usage)
    return " · ".join(parts), "warning" if warning and severity == "success" else severity


def _previous_url_cache(url, path):
    stem = Path(path or "").stem
    if not url or not stem.startswith("subscription-"):
        return False
    return stem != "subscription-" + hashlib.sha256(url.encode()).hexdigest()[:16]


def saved_cache_feedback(result, *, failed=False, state=None):
    state = state or {}
    url = state.get("url", getattr(result, "url", ""))
    if _previous_url_cache(url, state.get("saved_path", getattr(result, "saved_path", ""))):
        return cache_feedback("本机缓存: 旧链接缓存，请重新拉取", result, "warning")
    if failed:
        return cache_feedback("本机缓存: 定时拉取失败，继续使用已有节点", result, "warning")
    label = "本地 YAML 导入" if not url and state.get("source_path") else "订阅核对"
    stamp = _timestamp(state.get("last_fetched_at") or getattr(result, "last_fetched_at", ""))
    message = f"本机缓存: {len(result.nodes)} 个节点"
    if not getattr(result, "not_modified", False):
        message += f" · {label} {stamp or '时间未知'}"
    return cache_feedback(message, result)


def _retry_text(seconds):
    return f"最快 {math.ceil(seconds / 60)} 分钟后重试" if seconds > 0 else "已到重试时间"


def status_report(profiles, health, *, scope, enabled, interval, server_count, running, deadline, now=None):
    """Show page wakeup and source eligibility separately, never promise a download."""
    label = "Win11" if scope == "local" else "SSH"
    warning = False
    timer = "定时刷新已关闭"
    if enabled:
        if scope == "ssh" and not server_count:
            timer = "未保存定时目标，请勾选服务器后重新开启定时刷新"
            warning = True
        elif running:
            timer = "正在定时检查，完成后安排下一次"
        elif deadline is None:
            timer = "尚未安排下次检查，请确认定时开关"
            warning = True
        else:
            due = time.time() + max(0, deadline - time.monotonic())
            timer = "下次定时检查 " + datetime.fromtimestamp(due).strftime("%m-%d %H:%M:%S")
        timer += f" · 间隔 {interval} 分钟"
        if scope == "ssh" and server_count:
            timer += f" · 已保存 {server_count} 台"
    lines = [f"{label} 订阅状态 · {timer}"]
    if health is None:
        lines.append("未能核对已保存的分流，仅显示缓存信息。")
        warning = True
    if not profiles:
        lines.append("还没有已保存的订阅。")
    for profile in profiles:
        url = profile.get("url", "")
        name = subscription_error_message(profile.get("name") or "未命名订阅", url=url, max_length=80)
        lines.append("\n" + ("【当前】" if profile.get("active") else "【订阅】") + " ".join(name.split()))
        stamp = _timestamp(profile.get("last_fetched_at"))
        if profile.get("saved_path"):
            kind = "缓存核对" if url else "本地导入"
            if _previous_url_cache(url, profile["saved_path"]):
                kind = "旧链接缓存，请重新拉取 ·"
                warning = True
            lines.append(f"{profile.get('node_count', 0)} 个节点 · {kind} {stamp or '时间未知'}")
        else:
            lines.append("尚未缓存")
        if not url:
            continue
        usage, alert = usage_text(profile.get("subscription_usage"), now=now)
        if usage:
            lines.append(usage)
            warning |= alert
        if not enabled or health is None:
            continue
        item = health.get(profile["id"])
        if item is None:
            lines.append("不在本页定时范围内")
            continue
        status = []
        if item.get("fetching"):
            status.append("正在下载")
        elif "fetch_retry_seconds" in item:
            status.append("下载失败 · " + _retry_text(item["fetch_retry_seconds"]))
            warning = True
        if "apply_retry_seconds" in item:
            status.append(f"{item['apply_failures']} 个目标应用失败 · " + _retry_text(item["apply_retry_seconds"]))
            warning = True
        elif item.get("targets"):
            status.append(f"上次任务确认应用 {item['applied_targets']}/{item['targets']}")
        lines.append("，".join(status) or "已纳入定时检查")
    lines += ["", "用量和到期时间由订阅方提供，按本机时间显示。缓存信息不代表当前运行线路。"]
    return "\n".join(lines), "warning" if warning else "info"


def show_subscription_health(tab, scope):
    """Read only persisted metadata on a worker, including SSH timer targets."""
    from core import remote_proxy, subscription_auto_refresh
    from ui.dialogs.feedback_detail_dialog import FeedbackDetailDialog
    from ui.subscription_auto_refresh import _saved_interval_seconds

    if tab.__dict__.get("_reading_subscription_health") or tab._destroyed:
        return
    prefix = "_" if scope == "local" else "_proxy_"
    enabled = bool(getattr(tab, prefix + "periodic_update_var").get())
    interval = _saved_interval_seconds(getattr(tab, prefix + "periodic_update_interval_saved"))
    names = subscription_auto_refresh.saved_server_names(tab._proxy_periodic_update_servers) if scope == "ssh" else ()
    snapshot = dict(scope=scope, enabled=enabled, interval=interval // 60, server_count=len(names),
                    running=getattr(tab, prefix + "periodic_update_running"),
                    deadline=tab.__dict__.get(prefix + "periodic_update_deadline"))
    tab._reading_subscription_health = True

    def finish(message, severity):
        tab._reading_subscription_health = False
        if not tab._destroyed and tab.winfo_exists():
            FeedbackDetailDialog(tab.winfo_toplevel(), message, severity)

    def read():
        try:
            state = remote_proxy.load_proxy_subscription_state()
            profiles = remote_proxy.list_proxy_subscription_profiles(state)
            health = {}
            if enabled:
                try:
                    health = subscription_auto_refresh.saved_refresh_health(
                        state, scope, server_names=names, interval_seconds=interval,
                    )
                except Exception:
                    health = None
            result = status_report(profiles, health, **snapshot)
        except Exception:
            result = "无法读取已保存的订阅状态，请稍后重试。", "error"
        if tab._run_on_ui_thread(lambda: finish(*result)) is False:
            # A closing or detached view may reject the callback. Do not
            # leave the button latched or call Tk from the worker.
            tab._reading_subscription_health = False

    try:
        threading.Thread(target=read, daemon=True).start()
    except RuntimeError:
        finish("订阅状态读取未启动，请稍后重试。", "error")
