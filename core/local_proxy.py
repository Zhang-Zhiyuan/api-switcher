from __future__ import annotations

import atexit
import copy
import errno
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import io
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import quote as url_quote
from urllib.parse import urlparse

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None

from config.paths import STORAGE_DIR
from core import persistent_env, proxy_routing, remote_proxy, vscode_parser, wsl_proxy
from core.atomic_io import atomic_copy_file, atomic_write_bytes, atomic_write_text, replace_with_retry
from core.proxy_health import parse_proxy_health, proxy_health_summary
from core.proxy_update_result import ProxyUpdateResult, update_result, with_update_message
from core.local_proxy_constants import (
    LOCAL_PROXY_AI_SERVICE_IDS,
    LOCAL_PROXY_AI_SERVICES,
    LOCAL_PROXY_BUILTIN_SITE_IDS,
    LOCAL_PROXY_BUILTIN_SITES,
    LOCAL_PROXY_CUSTOM_ROUTE_ID,
)


logger = logging.getLogger(__name__)
DEFAULT_LOCAL_MIXED_PORT = 17897
LOCAL_PORT_CANDIDATES = tuple(range(DEFAULT_LOCAL_MIXED_PORT, DEFAULT_LOCAL_MIXED_PORT + 50))
LOCAL_PROXY_DIR = STORAGE_DIR / "local_ai_proxy"
LOCAL_PROXY_CONFIG_DIR = LOCAL_PROXY_DIR / "mihomo"
LOCAL_PROXY_BIN_DIR = LOCAL_PROXY_DIR / "bin"
LOCAL_PROXY_STATE_PATH = LOCAL_PROXY_DIR / "state.json"
LOCAL_PROXY_PREFS_PATH = LOCAL_PROXY_DIR / "preferences.json"
LOCAL_PROXY_LOG_PATH = LOCAL_PROXY_DIR / "mihomo.log"
LOCAL_PROXY_PID_PATH = LOCAL_PROXY_DIR / "mihomo.pid"
LOCAL_PROXY_APPLIED_CONFIG_STATE_KEYS = (
    "applied_config_sha256",
    "applied_config_pid",
    "applied_config_mixed_port",
    "applied_config_at",
)
LOCAL_PROXY_INSTALL_TRANSACTION_GRACE_SECONDS = 60
LOCAL_PROXY_OPERATION_LOCK_TIMEOUT_SECONDS = 5.0
MIHOMO_DOWNLOAD_RETRIES = 3
MIHOMO_RELEASE_API_URL = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"
MIHOMO_RELEASE_STATE_PATH = LOCAL_PROXY_BIN_DIR / "mihomo-release.json"
MIHOMO_PENDING_BINARY_PATH = LOCAL_PROXY_BIN_DIR / "mihomo.pending.exe"
MIHOMO_RELEASE_CHECK_TTL_SECONDS = 6 * 60 * 60
MIHOMO_RELEASE_FAILURE_RETRY_SECONDS = 15 * 60
MIHOMO_RELEASE_METADATA_MAX_BYTES = 4 * 1024 * 1024
MIHOMO_RELEASE_ASSET_MAX_BYTES = 256 * 1024 * 1024
MIHOMO_BINARY_MAX_BYTES = 256 * 1024 * 1024
WINDOWS_SYSTEM_PROXY_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
WINDOWS_SYSTEM_PROXY_KEYS = ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL", "AutoDetect")
WINDOWS_SYSTEM_PROXY_OVERRIDE = "<local>;127.0.0.1;localhost;::1"
LOCAL_AI_PROBE_TARGETS = (
    ("OpenAI API", "https://api.openai.com/v1/models"),
    ("OpenAI/ChatGPT", "https://chatgpt.com/cdn-cgi/trace"),
    ("Claude/Anthropic", "https://api.anthropic.com/"),
    ("Gemini/Google AI", "https://generativelanguage.googleapis.com/"),
)
LOCAL_DIRECT_COMPATIBILITY_TARGETS = (
    ("YouTube", "youtube", "www.youtube.com", "https://www.youtube.com/generate_204"),
)
LOCAL_DIRECT_COMPATIBILITY_TIMEOUT_SECONDS = 3
LOCAL_PROXY_FAILOVER_WARMUP_SECONDS = 6.5
LOCAL_AI_STABILITY_TARGETS = (
    ("OpenAI API", "https://api.openai.com/v1/models"),
    ("ChatGPT 出口", "https://chatgpt.com/cdn-cgi/trace"),
    ("Claude/Anthropic", "https://api.anthropic.com/v1/models"),
    ("Gemini/Google AI", "https://generativelanguage.googleapis.com/v1beta/models"),
)
LOCAL_AI_STABILITY_ROUNDS = 3
LOCAL_AI_STABILITY_MIN_SERVICE_SUCCESSES = 2
LOCAL_AI_STABILITY_MIN_TOTAL_SUCCESSES = 11
LOCAL_CODEX_COMPACT_PROBE_URL = "https://api.openai.com/v1/responses/compact"
LOCAL_CODEX_COMPACT_PROBE_ATTEMPTS = 1
LOCAL_CODEX_COMPACT_PROBE_PAYLOAD_BYTES = 128 * 1024
LOCAL_PROXY_DEEP_PROBE_MAX_CANDIDATES = 5
LOCAL_PROXY_DEEP_PROBE_ROUNDS = 2
LOCAL_PROXY_DEEP_DOWNLOAD_BYTES = 1024 * 1024
LOCAL_PROXY_DEEP_UPLOAD_BYTES = 512 * 1024
LOCAL_PROXY_DEEP_DOWNLOAD_URL = "https://speed.cloudflare.com/__down?bytes=1048576"
LOCAL_PROXY_DEEP_UPLOAD_URL = "https://speed.cloudflare.com/__up"
LOCAL_PROXY_DEEP_OPERATION_DEADLINE_SECONDS = 25.0
LOCAL_PROXY_DEEP_IO_CHUNK_BYTES = 64 * 1024
LOCAL_PROXY_TCP_PREFILTER_TYPES = frozenset(
    {"http", "https", "socks5", "ss", "ssr", "trojan", "vmess", "vless"}
)
LOCAL_PROXY_DOMAIN_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9][a-z0-9-]{0,62}(\.[a-z0-9][a-z0-9-]{0,62})+$",
    re.IGNORECASE,
)
_LOCAL_PROXY_PREFS_LOCK = threading.RLock()
_LOCAL_PROXY_PREFS_CACHE: dict | None = None
_LOCAL_PROXY_PREFS_CACHE_SIGNATURE: tuple[str, int | None, int | None] | None = None
_LOCAL_PROXY_STATE_LOCK = threading.RLock()
_LOCAL_PROXY_STATE_CACHE: dict | None = None
_LOCAL_PROXY_STATE_CACHE_SIGNATURE: tuple[str, int | None, int | None, str] | None = None
_ISOLATED_MIHOMO_LOCK = threading.RLock()
_ISOLATED_MIHOMO_PROCESSES: dict[object, Path] = {}
_ISOLATED_MIHOMO_DIRECTORIES: set[Path] = set()
_ISOLATED_MIHOMO_SHUTTING_DOWN = threading.Event()
_MIHOMO_BINARY_LOCK = threading.RLock()
_MIHOMO_UPDATE_THREAD_LOCK = threading.Lock()
_MIHOMO_UPDATE_THREAD: threading.Thread | None = None
_LOCAL_PROXY_OPERATION_THREAD_LOCK = threading.RLock()
_LOCAL_PROXY_OPERATION_CONTEXT = threading.local()


def _local_proxy_operation_lock_path() -> Path:
    """Return the persistent, app-owned lock used by every proxy mutator."""

    return LOCAL_PROXY_DIR / "operation.lock"


def _prepare_local_proxy_lock_file(handle) -> None:
    if _msvcrt is None:
        return
    handle.seek(0, os.SEEK_END)
    if handle.tell() < 1:
        handle.write(b"\0")
        handle.flush()
        os.fsync(handle.fileno())


def _acquire_local_proxy_file_lock(handle) -> None:
    if _fcntl is not None:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return
    if _msvcrt is not None:
        handle.seek(0, os.SEEK_SET)
        _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
        return
    raise RuntimeError("当前系统不支持本机代理跨进程操作锁")


def _release_local_proxy_file_lock(handle) -> None:
    try:
        if _fcntl is not None:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        elif _msvcrt is not None:
            handle.seek(0, os.SEEK_SET)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
    except OSError:
        # Closing the handle below is the final lock-release authority.
        pass


def _local_proxy_lock_is_busy(exc: OSError) -> bool:
    return bool(
        getattr(exc, "errno", None)
        in {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}
        or getattr(exc, "winerror", None) in {32, 33, 36, 158}
    )


@contextmanager
def _local_proxy_operation_lock(
    operation: str,
    *,
    timeout: float = LOCAL_PROXY_OPERATION_LOCK_TIMEOUT_SECONDS,
):
    """Serialize live proxy/settings mutations across threads and app instances.

    The lock is re-entrant within one thread because verified start/reload
    transactions deliberately call the lower-level mutation helpers. Other
    threads or API切换器 instances get a bounded wait and then fail without
    touching the currently working proxy.
    """

    label = str(operation or "操作").strip() or "操作"
    try:
        timeout_seconds = max(0.0, float(timeout))
    except (TypeError, ValueError):
        timeout_seconds = LOCAL_PROXY_OPERATION_LOCK_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout_seconds
    thread_acquired = _LOCAL_PROXY_OPERATION_THREAD_LOCK.acquire(timeout=timeout_seconds)
    if not thread_acquired:
        raise RuntimeError(
            f"另一个本机代理任务正在进行，已取消{label}以避免中断当前连接，请稍后重试"
        )

    handle = None
    depth = int(getattr(_LOCAL_PROXY_OPERATION_CONTEXT, "depth", 0) or 0)
    if depth:
        _LOCAL_PROXY_OPERATION_CONTEXT.depth = depth + 1
        try:
            yield
        finally:
            _LOCAL_PROXY_OPERATION_CONTEXT.depth = depth
            _LOCAL_PROXY_OPERATION_THREAD_LOCK.release()
        return

    try:
        lock_path = _local_proxy_operation_lock_path()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = lock_path.open("a+b")
            _prepare_local_proxy_lock_file(handle)
        except OSError as exc:
            raise RuntimeError(f"无法创建本机代理操作锁，已取消{label}: {exc}") from exc

        while True:
            try:
                _acquire_local_proxy_file_lock(handle)
                break
            except OSError as exc:
                if not _local_proxy_lock_is_busy(exc):
                    raise RuntimeError(f"无法获取本机代理操作锁，已取消{label}: {exc}") from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"另一个 API切换器实例正在操作本机代理，"
                        f"已取消{label}以避免中断当前连接，请稍后重试"
                    ) from exc
                time.sleep(min(0.1, remaining))

        _LOCAL_PROXY_OPERATION_CONTEXT.depth = 1
        try:
            yield
        finally:
            _LOCAL_PROXY_OPERATION_CONTEXT.depth = 0
            _release_local_proxy_file_lock(handle)
    finally:
        if handle is not None:
            handle.close()
        _LOCAL_PROXY_OPERATION_THREAD_LOCK.release()


def _serialized_local_proxy_operation(operation: str):
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with _local_proxy_operation_lock(operation):
                return func(*args, **kwargs)

        return wrapped

    return decorate


@dataclass(frozen=True)
class LocalAIProxyStatus:
    installed: bool
    running: bool
    config_path: str
    proxy_url: str
    detail: str = ""
    # Defaults preserve compatibility with callers/tests that construct the
    # status positionally.  ``desired`` comes from preferences, while
    # ``active`` is trusted only after validating the running managed config.
    strict_privacy_active: bool = False
    strict_privacy_desired: bool = False
    network_healthy: bool | None = None
    fallback_candidates: int = 0
    fallback_active: bool = False

    def summary(self) -> str:
        if self.running and self.network_healthy is False:
            state = "进程运行，但上游健康检查失败"
        else:
            state = "运行中" if self.running else "未运行"
        installed = "已配置" if self.installed else "未配置"
        detail = f"；{self.detail}" if self.detail else ""
        return f"本机 AI 代理{installed}，{state}: {self.proxy_url}{detail}"


@dataclass(frozen=True)
class _LocalMihomoFailoverStatus:
    detail: str = ""
    healthy: bool | None = None
    candidates: int = 0
    active_fallback: bool = False


@dataclass(frozen=True)
class LocalAIProxyProbeResult:
    label: str
    ok: bool
    status: int | None = None
    detail: str = ""
    elapsed_ms: int = 0
    exit_country: str = ""

    def summary(self) -> str:
        prefix = "可达" if self.ok else "失败"
        status = f"HTTP {self.status}" if self.status else self.detail
        elapsed = f"{self.elapsed_ms}ms" if self.elapsed_ms else ""
        pieces = [piece for piece in (prefix, status, elapsed) if piece]
        return f"{self.label}: {' / '.join(pieces)}"


@dataclass(frozen=True)
class LocalProxyCompatibilityProbeResult:
    label: str
    checked: bool
    ok: bool
    detail: str = ""

    def summary(self) -> str:
        state = "通过" if self.ok else "失败"
        return f"{self.label}: {state}" + (f" / {self.detail}" if self.detail else "")


@dataclass(frozen=True)
class LocalProxyNodeStabilityResult:
    node_key: str
    stable: bool
    short_stable: bool = False
    service_successes: dict[str, int] = field(default_factory=dict)
    total_successes: int = 0
    total_attempts: int = 0
    openai_successes: int = 0
    exit_country: str = ""
    application_latency_ms: int | None = None
    codex_compact_ok: bool = False
    codex_compact_successes: int = 0
    codex_compact_attempts: int = 0
    codex_compact_median_ms: int | None = None
    codex_compact_jitter_ms: int | None = None
    codex_compact_detail: str = ""
    deep_transport_ok: bool = False
    deep_transport_successes: int = 0
    deep_transport_attempts: int = 0
    deep_download_bytes: int = 0
    deep_upload_bytes: int = 0
    deep_transport_median_ms: int | None = None
    deep_transport_detail: str = ""
    detail: str = ""

    def summary(self) -> str:
        prefix = "稳定验证通过" if self.stable else "稳定验证失败"
        detail = f"；{self.detail}" if self.detail else ""
        return f"{prefix}: {self.total_successes}/{self.total_attempts}{detail}"


@dataclass(frozen=True)
class CodexCompactTransportProbeResult:
    """Unauthenticated large-request transport approximation for Codex compact."""

    ok: bool
    successes: int = 0
    attempts: int = LOCAL_CODEX_COMPACT_PROBE_ATTEMPTS
    median_ms: int | None = None
    jitter_ms: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class LocalProxyTransferRoundResult:
    ok: bool
    downloaded_bytes: int = 0
    uploaded_bytes: int = 0
    elapsed_ms: int = 0
    detail: str = ""


@dataclass(frozen=True)
class LocalProxyDeepTransportProbeResult:
    ok: bool
    transfer_ok: bool = False
    transfer_successes: int = 0
    transfer_attempts: int = LOCAL_PROXY_DEEP_PROBE_ROUNDS
    downloaded_bytes: int = 0
    uploaded_bytes: int = 0
    median_ms: int | None = None
    jitter_ms: int | None = None
    codex_compact_ok: bool = False
    codex_compact_status: int | None = None
    codex_compact_elapsed_ms: int | None = None
    codex_compact_detail: str = ""
    detail: str = ""
    codex_compact_attempts: int = 0
    codex_compact_successes: int = 0


@dataclass(frozen=True)
class _IsolatedMihomoSession:
    proxy_url: str
    config_path: Path
    mixed_port: int
    process: object = field(compare=False, repr=False)
    controller_port: int | None = None
    route_names: tuple[str, ...] = ()

    @property
    def route_count(self) -> int:
        return max(1, len(self.route_names))

    def select_route(self, index: int, timeout_seconds: float = 1.5) -> None:
        route_index = int(index)
        if route_index == 0 and self.controller_port is None:
            return
        if (
            self.controller_port is None
            or not self.route_names
            or route_index < 0
            or route_index >= len(self.route_names)
        ):
            raise RuntimeError("临时 mihomo 没有可切换的订阅兜底节点")
        _select_isolated_mihomo_route(
            self.controller_port,
            self.route_names[route_index],
            timeout_seconds=timeout_seconds,
        )


class _IsolatedMihomoStartupError(RuntimeError):
    """A disposable pool could not load; no request body has run yet."""


def load_local_proxy_preferences() -> dict:
    with _LOCAL_PROXY_PREFS_LOCK:
        signature = _local_proxy_preferences_signature()
        if _LOCAL_PROXY_PREFS_CACHE is not None and _LOCAL_PROXY_PREFS_CACHE_SIGNATURE == signature:
            return copy.deepcopy(_LOCAL_PROXY_PREFS_CACHE)
        try:
            data = json.loads(LOCAL_PROXY_PREFS_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            _quarantine_corrupt_local_json_file(LOCAL_PROXY_PREFS_PATH)
            data = {}
            signature = _local_proxy_preferences_signature()
        except Exception:
            data = {}
        preferences = _normalize_local_proxy_preferences(data)
        _cache_local_proxy_preferences(preferences, signature)
        return copy.deepcopy(preferences)


def _load_local_proxy_routing_preferences_strict() -> dict:
    """Read the on-disk routing authority without a compatibility downgrade.

    A missing preference file is the legacy-compatible first-run state.  Once
    the file exists, however, unreadable, corrupt, or non-object content must
    stop configuration deployment.  In particular, this reader deliberately
    bypasses the permissive UI cache and never quarantines the source file:
    silently replacing an unreadable ``strict_privacy=true`` with defaults
    would turn a requested fail-closed route into ``MATCH,DIRECT``.
    """

    with _LOCAL_PROXY_PREFS_LOCK:
        try:
            content = LOCAL_PROXY_PREFS_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            try:
                quarantined = next(
                    LOCAL_PROXY_PREFS_PATH.parent.glob(
                        f"{LOCAL_PROXY_PREFS_PATH.name}.corrupt-*"
                    ),
                    None,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"无法确认本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 的完整性，已中止配置变更"
                ) from exc
            if quarantined is not None:
                raise RuntimeError(
                    f"检测到已隔离的损坏本机代理路由偏好 {quarantined}，已中止配置变更"
                )
            return _normalize_local_proxy_preferences({})
        except Exception as exc:
            raise RuntimeError(
                f"无法读取本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH}，已中止配置变更"
            ) from exc
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 已损坏，已中止配置变更"
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 必须是 JSON 对象，已中止配置变更"
            )
        strict_privacy = _strict_privacy_authority_value(data)
        share_to_wsl = _boolean_preference_authority_value(
            data,
            "share_to_wsl",
            default=False,
            label="share_to_wsl",
        )
        service_profile_bindings = _service_profile_bindings_authority_value(data)
        preferences = _normalize_local_proxy_preferences(data)
        preferences["strict_privacy"] = strict_privacy
        preferences["share_to_wsl"] = share_to_wsl
        preferences["service_profile_bindings"] = service_profile_bindings
        if set(service_profile_bindings) - proxy_routing.service_ids(preferences):
            raise RuntimeError("订阅绑定指向无效的自定义目标，已中止配置变更")
        preferences["service_node_bindings"] = proxy_routing.node_bindings(data)
        preferences["service_node_pools"] = proxy_routing.node_pools(data)
        preferences["service_route_modes"] = proxy_routing.route_modes(data)
        if set(preferences["service_route_modes"]) - proxy_routing.service_ids(preferences):
            raise RuntimeError("线路模式指向无效的自定义目标，已中止配置变更")
        return preferences


def _strict_privacy_authority_value(preferences: dict) -> bool:
    """Parse the persisted privacy intent without treating bad types as off."""

    return _boolean_preference_authority_value(
        preferences,
        "strict_privacy",
        default=False,
        label="strict_privacy",
    )


def _boolean_preference_authority_value(
    preferences: dict,
    key: str,
    *,
    default: bool,
    label: str,
) -> bool:
    if key not in preferences:
        return default
    value = preferences[key]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    elif isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    raise RuntimeError(
        f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 的 {label} 值无效，"
        "已中止配置变更"
    )


def _service_profile_bindings_authority_value(preferences: dict) -> dict[str, str]:
    """Read service bindings without silently dropping a configured route."""

    if "service_profile_bindings" not in preferences:
        return {}
    raw = preferences.get("service_profile_bindings")
    if not isinstance(raw, dict):
        raise RuntimeError(
            f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 的 service_profile_bindings "
            "必须是对象，已中止配置变更"
        )
    normalized: dict[str, str] = {}
    for raw_service_id, raw_profile_id in raw.items():
        service_id = str(raw_service_id or "").strip()
        if service_id not in proxy_routing.service_ids(preferences):
            continue
        if not isinstance(raw_profile_id, str):
            raise RuntimeError(
                f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 的 {service_id} "
                "订阅绑定值无效，已中止配置变更"
            )
        profile_id = raw_profile_id.strip()
        if not profile_id:
            continue
        if len(profile_id) > 64 or any(ord(char) < 32 for char in profile_id):
            raise RuntimeError(
                f"本机代理路由偏好 {LOCAL_PROXY_PREFS_PATH} 的 {service_id} "
                "订阅绑定标识无效，已中止配置变更"
            )
        normalized[service_id] = profile_id
    return normalized


def local_proxy_strict_privacy_desired_authoritative() -> bool:
    """Return the persisted strict-privacy intent without downgrading errors.

    Browser launch uses this authority before deciding whether a managed
    Chrome/Edge process may start without explicit proxy flags.  A missing
    preference file remains the legacy-compatible ``False`` default, while a
    present but unreadable/corrupt file raises so callers can fail closed.
    """

    preferences = _load_local_proxy_routing_preferences_strict()
    return _coerce_bool(preferences.get("strict_privacy"))


@_serialized_local_proxy_operation("保存代理偏好")
def save_local_proxy_preferences(**updates) -> dict:
    with _LOCAL_PROXY_PREFS_LOCK:
        preferences = load_local_proxy_preferences()
        if "service_route_modes" in updates:
            # Unlike optional legacy fields, an explicit null is invalid
            # authority, not permission to silently forget a manual choice.
            proxy_routing.route_modes({**preferences, **updates})
        if "service_node_pools" in updates:
            proxy_routing.node_pools({**preferences, **updates})
        preferences.update({key: value for key, value in updates.items() if value is not None})
        preferences = _normalize_local_proxy_preferences(preferences)
        if preferences["strict_privacy"] and "direct" in preferences["service_route_modes"].values():
            # Validate even with the kernel stopped, and before writing either
            # setting. Disabled/fully overridden direct choices emit no bypass.
            blueprint = _service_route_blueprint(preferences)
            proxy_routing.validate_outbound_privacy(
                {*blueprint["proxy_domain_routes"].values(), *blueprint["proxy_ip_cidr_routes"].values()},
                strict_privacy=True,
            )
        preferences["updated_at"] = remote_proxy._now_iso()
        _ensure_local_dirs()
        atomic_write_text(
            LOCAL_PROXY_PREFS_PATH,
            json.dumps(preferences, ensure_ascii=False, indent=2),
        )
        _cache_local_proxy_preferences(preferences)
        return copy.deepcopy(preferences)


def clear_local_proxy_preferences_cache() -> None:
    global _LOCAL_PROXY_PREFS_CACHE, _LOCAL_PROXY_PREFS_CACHE_SIGNATURE
    with _LOCAL_PROXY_PREFS_LOCK:
        _LOCAL_PROXY_PREFS_CACHE = None
        _LOCAL_PROXY_PREFS_CACHE_SIGNATURE = None


def clear_local_proxy_state_cache() -> None:
    global _LOCAL_PROXY_STATE_CACHE, _LOCAL_PROXY_STATE_CACHE_SIGNATURE
    with _LOCAL_PROXY_STATE_LOCK:
        _LOCAL_PROXY_STATE_CACHE = None
        _LOCAL_PROXY_STATE_CACHE_SIGNATURE = None


def local_proxy_subscription_direct_fallback_allowed() -> bool:
    """Return the persisted subscription fallback policy, failing closed.

    Subscription downloads run on worker threads after the UI preference
    mirror may have changed.  Read the authoritative file under the same lock
    as preference writes; a present but unreadable/corrupt file must never
    silently downgrade strict privacy to a direct request.
    """

    with _LOCAL_PROXY_PREFS_LOCK:
        try:
            if not LOCAL_PROXY_PREFS_PATH.exists():
                try:
                    quarantined = next(
                        LOCAL_PROXY_PREFS_PATH.parent.glob(
                            f"{LOCAL_PROXY_PREFS_PATH.name}.corrupt-*"
                        ),
                        None,
                    )
                except Exception:
                    return False
                if quarantined is not None:
                    return False
                return True
            raw = json.loads(LOCAL_PROXY_PREFS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(raw, dict):
            return False
        try:
            strict_privacy = _strict_privacy_authority_value(raw)
        except Exception:
            return False
        return not strict_privacy


def _managed_local_subscription_recovery_nodes() -> tuple[dict, ...]:
    """Read independent nodes from every deployed app-owned subscription group."""

    try:
        state = _load_state()
        config_path = _managed_local_config_path(state)
        if config_path.stat().st_size > 8 * 1024 * 1024:
            return ()
        content = config_path.read_text(encoding="utf-8", errors="strict")
        parsed = remote_proxy.yaml.safe_load(content)
    except Exception:
        return ()
    if not isinstance(parsed, dict) or remote_proxy.AI_PROXY_CONFIG_MARKER not in content:
        return ()
    proxy_nodes = parsed.get("proxies")
    groups = parsed.get("proxy-groups")
    if not isinstance(proxy_nodes, list) or not isinstance(groups, list):
        return ()
    by_name = {
        str(node.get("name") or "").strip(): node
        for node in proxy_nodes
        if isinstance(node, dict) and str(node.get("name") or "").strip()
    }
    pools = []
    for group in groups[: remote_proxy.SERVICE_PROXY_MAX_GROUPS + 1]:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "").strip()
        if name != "AI-PROXY" and not remote_proxy.AI_PROXY_ADDITIONAL_GROUP_PATTERN.fullmatch(name):
            continue
        if str(group.get("type") or "").casefold() not in {"select", "fallback"}:
            continue
        members = group.get("proxies")
        if isinstance(members, list):
            pools.append([
                by_name.get(str(member or "").strip())
                for member in members[: remote_proxy.SERVICE_PROXY_FALLBACK_MAX_NODES]
            ])
    return _select_subscription_recovery_nodes(pools)


def _select_subscription_recovery_nodes(pools, scores=None) -> tuple[dict, ...]:
    """Prefer recent successes, but reserve room for different pools/endpoints."""

    scores = scores or {}
    normalized_pools = []
    for pool in pools:
        candidates = []
        seen = set()
        for candidate in pool:
            if not isinstance(candidate, dict):
                continue
            try:
                node = remote_proxy._normalize_proxy_node(candidate)
                key = remote_proxy._proxy_node_connection_key(node)
            except (TypeError, ValueError):
                continue
            if str(node.get("dialer-proxy") or "").strip() or key in seen:
                continue
            candidates.append((node, key))
            seen.add(key)
        candidates.sort(key=lambda item: scores.get(item[1], 1))
        normalized_pools.append(candidates)
    interleaved = [
        pool[index]
        for index in range(max((len(pool) for pool in normalized_pools), default=0))
        for pool in normalized_pools
        if index < len(pool)
    ]
    interleaved.sort(key=lambda item: scores.get(item[1], 1))
    selected = []
    seen = set()
    endpoints = set()
    for allow_shared_endpoint in (False, True):
        for node, key in interleaved:
            endpoint = (str(node.get("server") or "").casefold(), node.get("port"))
            if key in seen or (not allow_shared_endpoint and endpoint in endpoints):
                continue
            selected.append(node)
            seen.add(key)
            endpoints.add(endpoint)
            if len(selected) >= remote_proxy.AI_PROXY_FALLBACK_MAX_NODES:
                return tuple(selected)
    return tuple(selected)


def _cached_local_subscription_recovery_pools(*, deadline: float | None = None):
    """Read a bounded offline snapshot; AI availability is not download availability."""

    try:
        profiles = remote_proxy.list_proxy_subscription_profiles()
    except Exception:
        return [], {}
    pools = []
    scores = {}
    bytes_read = 0
    for profile in profiles[:32]:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            saved_path = str(profile.get("saved_path") or "").strip()
            if not saved_path:
                continue
            size = Path(saved_path).stat().st_size
            if size > remote_proxy.PROXY_SUBSCRIPTION_MAX_BYTES:
                continue
            if bytes_read + size > 32 * 1024 * 1024:
                continue
            bytes_read += size
            cached = remote_proxy.load_cached_proxy_subscription(profile)
            if cached is None:
                continue
            latencies = remote_proxy.load_proxy_subscription_latencies(profile)
            nodes = []
            for item in cached.nodes[:2048]:
                if not isinstance(item.node, dict):
                    continue
                try:
                    node = remote_proxy._normalize_proxy_node(item.node)
                    key = remote_proxy._proxy_node_connection_key(node)
                except (TypeError, ValueError):
                    continue
                if str(node.get("dialer-proxy") or "").strip():
                    continue
                result = latencies.get(remote_proxy.proxy_subscription_node_key(item))
                score = 1
                if remote_proxy.proxy_node_latency_fresh(result):
                    if remote_proxy.proxy_node_latency_ok(result):
                        score = 0
                    elif remote_proxy.proxy_node_latency_explicitly_unreachable(result):
                        score = 2
                scores[key] = min(scores.get(key, score), score)
                nodes.append(node)
            # This is a subscription download, not an AI request. In particular,
            # a Hong Kong node or one rejected by an AI quality gate is usable.
            pools.append(_select_subscription_recovery_nodes((nodes,), scores))
        except Exception:
            # A missing/damaged subscription must not hide the other saved pools.
            continue
    return pools, scores


def _available_local_subscription_recovery_nodes(*, deadline: float | None = None) -> tuple[dict, ...]:
    """Combine deployed and saved pools without changing live routes or settings."""

    selected = list(_managed_local_subscription_recovery_nodes())
    if selected:
        primary = selected[0]
    else:
        try:
            primary = remote_proxy._normalize_proxy_node(_load_last_proxy_node())
        except Exception:
            primary = None
        if isinstance(primary, dict) and not str(primary.get("dialer-proxy") or "").strip():
            selected.append(primary)
        else:
            primary = None

    cached_pools, scores = _cached_local_subscription_recovery_pools(deadline=deadline)
    try:
        cached_fallbacks = (
            _cached_subscription_fallback_nodes(primary)
            if (
                isinstance(primary, dict) and not cached_pools
                and (deadline is None or time.monotonic() < deadline)
            )
            else ()
        )
    except Exception:
        cached_fallbacks = ()
    return _select_subscription_recovery_nodes(
        (selected, *cached_pools, cached_fallbacks), scores,
    )


@contextmanager
def local_proxy_subscription_recovery_session(timeout_seconds: float = 15.0):
    """Yield an isolated proxy pool for one failed subscription refresh.

    Reusing the live mixed port is insufficient in compatibility mode because
    an arbitrary subscription domain may match ``DIRECT``. This session copies
    the deployed app-owned pools plus saved offline subscription nodes into a
    disposable mihomo process whose sole rule is to proxy all traffic. It never
    reloads the live process or changes config, selected node, state,
    environment, VS Code, or WinINET.
    """

    started = time.monotonic()
    budget = max(0.05, float(timeout_seconds or 0.0))
    deadline = started + budget
    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    if not binary_path.is_file():
        raise RuntimeError("没有可用于订阅兜底的已安装 mihomo 内核")
    nodes = _available_local_subscription_recovery_nodes(
        deadline=started + min(2.0, budget / 3),
    )
    if not nodes:
        raise RuntimeError("没有可用于订阅兜底的受管节点池")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("订阅兜底节点池检查超过剩余等待时间")
    acquired = _MIHOMO_BINARY_LOCK.acquire(timeout=max(0.001, remaining))
    if not acquired:
        raise TimeoutError("等待 mihomo 内核完成其他操作时超过订阅兜底剩余时间")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("订阅兜底节点池检查超过剩余等待时间")
        with _isolated_subscription_recovery_pool(binary_path, nodes, deadline=deadline) as session:
            # Yield the scoped object rather than only its URL so the download
            # layer can deterministically rotate existing nodes when one exit
            # IP is blocked by the subscription provider.
            yield session
    finally:
        _MIHOMO_BINARY_LOCK.release()


@contextmanager
def _isolated_subscription_recovery_pool(binary_path: Path, nodes, *, deadline: float):
    """Filter incompatible nodes only after a failed pool startup, within budget."""

    if time.monotonic() >= deadline:
        raise TimeoutError("订阅兜底节点池检查超过剩余等待时间")

    def start(candidates, timeout):
        return _isolated_mihomo_session(
            binary_path, candidates[0], fallback_proxy_nodes=candidates[1:],
            startup_timeout_seconds=timeout,
        )

    with ExitStack() as session_stack:
        try:
            session = session_stack.enter_context(start(nodes, deadline - time.monotonic()))
        except _IsolatedMihomoStartupError:
            if len(nodes) <= 1:
                raise
        else:
            # Do not catch exceptions from the caller's download or teardown.
            yield session
            return

    # Keep at least half the remaining time for the rebuilt pool and download.
    now = time.monotonic()
    validation_deadline = now + max(0.0, deadline - now) / 2
    usable = []
    for index, node in enumerate(nodes):
        remaining = validation_deadline - time.monotonic()
        if remaining <= 0:
            break
        with ExitStack() as validation_stack:
            try:
                validation_stack.enter_context(start((node,), remaining / (len(nodes) - index)))
            except _IsolatedMihomoStartupError:
                continue
            usable.append(node)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("订阅兜底节点兼容性检查超过剩余等待时间")
    if not usable:
        raise _IsolatedMihomoStartupError("订阅兜底节点均未能通过临时内核启动检查")
    with start(tuple(usable), remaining) as session:
        yield session


def local_proxy_start_on_login_enabled() -> bool:
    return bool(load_local_proxy_preferences().get("start_on_login"))


def set_local_proxy_start_on_login(enabled: bool) -> dict:
    return save_local_proxy_preferences(start_on_login=_coerce_bool(enabled))


def local_proxy_keep_running_on_exit_enabled() -> bool:
    return bool(load_local_proxy_preferences().get("keep_running_on_exit", True))


def set_local_proxy_keep_running_on_exit(enabled: bool) -> dict:
    return save_local_proxy_preferences(keep_running_on_exit=_coerce_bool(enabled))


def set_local_proxy_startup_node(proxy_text: str) -> str:
    proxy_node = remote_proxy.parse_proxy_node(proxy_text)
    _save_last_proxy_node_strict(proxy_node)
    return remote_proxy.describe_proxy_node(proxy_node)


def local_proxy_startup_node_summary() -> str:
    node = _load_last_proxy_node()
    return remote_proxy.describe_proxy_node(node) if node else ""


def set_local_proxy_non_cn_mode(enabled: bool) -> dict:
    return save_local_proxy_preferences(proxy_non_cn=_coerce_bool(enabled))


def local_proxy_wsl_sharing_enabled() -> bool:
    return bool(load_local_proxy_preferences().get("share_to_wsl"))


def set_local_proxy_wsl_sharing(enabled: bool) -> dict:
    return save_local_proxy_preferences(share_to_wsl=_coerce_bool(enabled))


def _managed_wsl_state(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    if str(value.get("owner") or "").casefold() != "api-switcher":
        raise RuntimeError("WSL 代理记录不属于本工具，已拒绝自动覆盖")
    return value


def _wsl_state_matches_target(
    value,
    target: wsl_proxy.WSLProxyTarget,
    mixed_port: int,
) -> bool:
    try:
        state = _managed_wsl_state(value)
    except RuntimeError:
        return False
    if state is None:
        return False
    configured = wsl_proxy._parse_relative_path_list(state.get("configured_profiles"))
    try:
        version = int(state.get("version"))
        port = remote_proxy._normalize_port(state.get("mixed_port"), "WSL 代理端口")
    except (TypeError, ValueError):
        return False
    return bool(
        state.get("enabled") is True
        and configured
        and str(state.get("distro") or "").strip() == target.distro
        and version == target.version
        and str(state.get("network_mode") or "").strip().casefold() == target.network_mode
        and str(state.get("gateway") or "").strip() == target.gateway
        and str(state.get("guest_cidr") or "").strip() == target.guest_cidr
        and port == mixed_port
    )


def _merged_wsl_integration_state(
    previous,
    result: wsl_proxy.WSLProxyIntegrationResult,
) -> dict:
    merged = result.state()
    old = _managed_wsl_state(previous)
    if old is None or str(old.get("distro") or "").strip() != result.target.distro:
        return merged
    created = list(wsl_proxy._parse_relative_path_list(old.get("created_profiles")))
    for item in wsl_proxy._parse_relative_path_list(merged.get("created_profiles")):
        if item not in created:
            created.append(item)
    merged["created_profiles"] = created
    return merged


def _reconcile_wsl_integration_state(
    state: dict,
    target: wsl_proxy.WSLProxyTarget,
    mixed_port: int,
    *,
    force: bool,
    binary_path: Path | None = None,
) -> tuple[str, wsl_proxy.WSLProxyIntegrationResult | None]:
    previous = _managed_wsl_state(state.get("managed_wsl_proxy"))
    if not force and _wsl_state_matches_target(previous, target, mixed_port):
        return "", None

    different_distro = bool(
        previous is not None
        and str(previous.get("distro") or "").strip() != target.distro
    )

    firewall_binary = binary_path or _running_managed_mihomo_binary_path(state)
    result = wsl_proxy.install_proxy_integration(
        target,
        mixed_port,
        firewall_binary,
        previous_state=previous,
    )
    state["managed_wsl_proxy"] = _merged_wsl_integration_state(previous, result)
    if different_distro:
        # Keep the old distro functional until the new one has passed its TCP
        # verification. Cleanup is best-effort after the new ownership record
        # is already ready to persist, so a transient old-home permission issue
        # cannot roll back a healthy new default distro.
        old_profiles = dict(previous)
        old_profiles["firewall_rule"] = ""
        wsl_proxy.remove_proxy_integration(old_profiles, strict=False)
    return result.summary(), result


def _remove_managed_wsl_integration_state(state: dict) -> str:
    previous = _managed_wsl_state(state.get("managed_wsl_proxy"))
    if previous is None:
        return ""
    detail = wsl_proxy.remove_proxy_integration(previous)
    state.pop("managed_wsl_proxy", None)
    return detail


def _running_managed_mihomo_binary_path(state: dict) -> Path:
    pid = _read_pid()
    if not pid or not _is_managed_mihomo_pid(pid, state=state):
        raise RuntimeError("无法确认当前 mihomo 进程所有权，未修改 WSL 防火墙规则")
    image_path = _windows_process_image_path(pid)
    binary = Path(image_path) if image_path else Path()
    if binary.name.casefold() not in {"mihomo.exe", "clash.exe"} or not binary.is_file():
        raise RuntimeError("无法确认当前 mihomo 程序路径，未修改 WSL 防火墙规则")
    return binary


@_serialized_local_proxy_operation("优化 WSL 网络")
def optimize_wsl_networking() -> str:
    return wsl_proxy.optimize_wsl_networking(shutdown=True)


@_serialized_local_proxy_operation("切换 WSL 代理共享")
def set_local_proxy_wsl_sharing_and_apply(enabled: bool) -> str:
    """Persist WSL sharing and transactionally update a running proxy."""

    desired = _coerce_bool(enabled)
    previous_preferences = _load_local_proxy_routing_preferences_strict()
    previous_desired = _coerce_bool(previous_preferences.get("share_to_wsl"))
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    running = _managed_local_proxy_is_running(state) and _is_port_listening(mixed_port)
    save_local_proxy_preferences(share_to_wsl=desired)
    if not running:
        action = "开启" if desired else "关闭"
        return f"WSL 代理共享偏好已{action}；本机代理未运行，将在下次启动时生效"

    try:
        if desired:
            return repair_wsl_proxy_integration(full_probe=True)
        apply_message = apply_local_proxy_routing_to_running()
        current_state = _load_state()
        cleanup = _remove_managed_wsl_integration_state(current_state)
        _save_state(current_state)
        return "；".join(
            item
            for item in (
                "已关闭 WSL 代理共享",
                apply_message,
                cleanup,
                "已打开的 WSL 终端需重开",
            )
            if item
        )
    except Exception as exc:
        rollback_errors = []
        try:
            save_local_proxy_preferences(share_to_wsl=previous_desired)
            if previous_desired:
                repair_wsl_proxy_integration(full_probe=False)
            else:
                apply_local_proxy_routing_to_running()
        except Exception as rollback_exc:
            rollback_errors.append(f"原代理监听配置恢复失败: {rollback_exc}")
        suffix = f"；{'；'.join(rollback_errors)}" if rollback_errors else "；已恢复原偏好"
        raise RuntimeError(f"切换 WSL 代理共享失败: {exc}{suffix}") from exc


@_serialized_local_proxy_operation("修复 WSL 代理共享")
def repair_wsl_proxy_integration(*, full_probe: bool = True) -> str:
    """Rebuild the WSL listener/hooks and verify credential-free API paths."""

    preferences = _load_local_proxy_routing_preferences_strict()
    if not _coerce_bool(preferences.get("share_to_wsl")):
        return "WSL 代理共享未开启；请先勾选“共享到 WSL”"
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    if not _managed_local_proxy_is_running(state) or not _is_port_listening(mixed_port):
        return "WSL 代理共享偏好已保存；Windows 本机代理未运行，请先启动本机代理"

    target = wsl_proxy.discover_default_wsl_target()
    state_was_current = _wsl_state_matches_target(
        state.get("managed_wsl_proxy"),
        target,
        mixed_port,
    )
    apply_message = apply_local_proxy_routing_to_running()
    current_state = _load_state()
    integration_message, _result = _reconcile_wsl_integration_state(
        current_state,
        target,
        mixed_port,
        # A stale/missing state is reconciled by the routing reload itself.  If
        # state was already current, force a rewrite so this explicit repair
        # also restores hooks that the user may have removed manually.
        force=state_was_current,
    )
    _save_state(current_state)
    inspection = wsl_proxy.inspect_proxy_integration(
        mixed_port,
        full_probe=full_probe,
    )
    return "；".join(
        item
        for item in (
            integration_message,
            apply_message,
            inspection.summary(),
        )
        if item
    )


def set_local_proxy_strict_privacy(enabled: bool) -> dict:
    """Fail closed for public traffic that enters the managed mihomo proxy.

    This preference intentionally does not claim system-wide/TUN coverage.
    Applications that ignore the Windows/application proxy remain outside the
    managed proxy boundary.
    """

    return save_local_proxy_preferences(strict_privacy=_coerce_bool(enabled))


@_serialized_local_proxy_operation("应用严格隐私设置")
def set_local_proxy_strict_privacy_and_apply(enabled: bool) -> str:
    """Persist strict privacy and transactionally apply it when running.

    ``reload_local_ai_proxy`` already restores the previous config when its
    controller update fails.  This wrapper restores the matching preference as
    well, so a failed hot update cannot leave the UI claiming a mode that is
    not active.  When the managed proxy is stopped, the preference is simply
    kept for the next start.
    """

    desired = _coerce_bool(enabled)
    previous_preferences = _load_local_proxy_routing_preferences_strict()
    previous_desired = _coerce_bool(previous_preferences.get("strict_privacy"))
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    was_running = _managed_local_proxy_is_running(state) and _is_port_listening(mixed_port)
    config_path = _managed_local_config_path(state)
    previous_config = ""
    if was_running:
        try:
            previous_config = config_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            previous_config = ""

    save_local_proxy_preferences(strict_privacy=desired)
    if not was_running:
        mode = "开启" if desired else "关闭"
        return f"严格隐私偏好已{mode}；本机代理未运行，将在下次启动时生效"

    try:
        apply_message = apply_local_proxy_routing_to_running()
        status = inspect_local_ai_proxy(mixed_port)
        if not status.running:
            raise RuntimeError("热更新后受管代理已停止或端口失去监听")
        if status.strict_privacy_active != desired:
            actual = "严格" if status.strict_privacy_active else "兼容分流"
            expected = "严格" if desired else "兼容分流"
            raise RuntimeError(
                f"热更新后配置校验不一致（期望 {expected}，实际 {actual}）"
            )
    except Exception as exc:
        rollback_errors = []
        rollback_notes = []
        try:
            save_local_proxy_preferences(strict_privacy=previous_desired)
        except Exception as rollback_exc:
            rollback_errors.append(f"偏好回滚失败: {rollback_exc}")
        else:
            rollback_notes.append("已恢复原偏好")

        config_changed = False
        if previous_config:
            try:
                current_config = (
                    config_path.read_text(encoding="utf-8", errors="replace")
                    if config_path.exists()
                    else ""
                )
                config_changed = current_config != previous_config
                if config_changed:
                    atomic_write_text(config_path, previous_config)
            except Exception as rollback_exc:
                rollback_errors.append(f"原配置文件回滚失败: {rollback_exc}")

        current_state = _load_state()
        still_running = _managed_local_proxy_is_running(current_state) and _is_port_listening(
            mixed_port
        )
        current_pid = _read_pid()
        if previous_config and still_running:
            try:
                already_confirmed = _applied_local_config_matches(
                    current_state,
                    config_path,
                    mixed_port,
                    pid=current_pid,
                )
                if config_changed or not already_confirmed:
                    _reload_local_mihomo_config(config_path, mixed_port)
                    _stamp_applied_local_config(
                        current_state,
                        config_path,
                        mixed_port,
                        pid=current_pid,
                    )
                    _save_state(current_state)
                rollback_notes.append("已恢复原运行配置")
            except Exception as rollback_exc:
                rollback_errors.append(f"原运行配置重载失败: {rollback_exc}")
                try:
                    _clear_applied_local_config(current_state)
                    _save_state(current_state)
                except Exception as state_exc:
                    rollback_errors.append(f"清除未确认配置指纹失败: {state_exc}")
        elif previous_config:
            rollback_notes.append("已恢复原配置文件，但代理已停止，需重新启动")
            try:
                _clear_applied_local_config(current_state)
                _save_state(current_state)
            except Exception as state_exc:
                rollback_errors.append(f"清除已停止进程的配置指纹失败: {state_exc}")
        else:
            rollback_notes.append("未读取到可回滚的原配置快照")
            try:
                _clear_applied_local_config(current_state)
                _save_state(current_state)
            except Exception as state_exc:
                rollback_errors.append(f"清除未确认配置指纹失败: {state_exc}")

        rollback_detail = "；".join((*rollback_notes, *rollback_errors))
        suffix = f"；{rollback_detail}" if rollback_detail else ""
        raise RuntimeError(f"应用严格隐私失败: {exc}{suffix}") from exc

    mode = "开启" if desired else "关闭"
    return f"已{mode}严格隐私（应用层）；{apply_message}"


@_serialized_local_proxy_operation("保存内置代理站点")
def set_builtin_proxy_site_enabled(site_id: str, enabled: bool) -> dict:
    site_key = str(site_id or "").strip()
    if site_key not in LOCAL_PROXY_BUILTIN_SITE_IDS:
        raise ValueError(f"未知内置站点: {site_id}")
    preferences = load_local_proxy_preferences()
    builtin_sites = dict(preferences.get("builtin_sites") or {})
    builtin_sites[site_key] = _coerce_bool(enabled)
    return save_local_proxy_preferences(builtin_sites=builtin_sites)


def _local_proxy_service_label(service_id: str) -> str:
    key = str(service_id or "").strip()
    for item in (*LOCAL_PROXY_AI_SERVICES, *LOCAL_PROXY_BUILTIN_SITES):
        if str(item.get("id") or "") == key:
            return str(item.get("label") or key)
    if key == LOCAL_PROXY_CUSTOM_ROUTE_ID:
        return "自定义目标"
    return key or "服务"


def _proxy_subscription_profile_for_route(profile_id: str) -> dict:
    clean_id = str(profile_id or "").strip()
    state = remote_proxy.load_proxy_subscription_state()
    profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
    profile = profiles.get(clean_id)
    if not isinstance(profile, dict):
        raise ValueError("选择的订阅配置不存在，请重新选择")
    cached = remote_proxy.load_cached_proxy_subscription(profile)
    if cached is None or not cached.nodes:
        name = str(profile.get("name") or "该订阅").strip() or "该订阅"
        raise ValueError(f"订阅“{name}”还没有可用缓存，请先切换到它并拉取一次")
    return profile


def local_proxy_service_bindings_for_profile(profile_id: str) -> tuple[str, ...]:
    clean_id = str(profile_id or "").strip()
    if not clean_id:
        return ()
    # Subscription deletion and refresh decisions are authority-sensitive: a
    # malformed preference file must not be normalized to an empty mapping and
    # accidentally orphan a live route.
    bindings = (
        _load_local_proxy_routing_preferences_strict().get("service_profile_bindings")
        or {}
    )
    return tuple(
        service_id
        for service_id, bound_profile_id in bindings.items()
        if isinstance(bound_profile_id, str)
        and hmac.compare_digest(bound_profile_id, clean_id)
    )


@proxy_routing.serialized_binding_change
@_serialized_local_proxy_operation("应用服务订阅分流")
def set_local_proxy_service_profile_binding_and_apply(
    service_id: str,
    profile_id: str = "",
) -> str:
    service_key = str(service_id or "").strip()
    if service_key not in proxy_routing.service_ids(_load_local_proxy_routing_preferences_strict()):
        raise ValueError(f"未知代理服务: {service_id}")
    target_profile_id = str(profile_id or "").strip()
    target_profile = (
        _proxy_subscription_profile_for_route(target_profile_id)
        if target_profile_id
        else {}
    )
    if target_profile:
        _selected_subscription_route_pool(
            target_profile,
            ai_sensitive=service_key in LOCAL_PROXY_AI_SERVICE_IDS,
        )
    previous = _load_local_proxy_routing_preferences_strict()
    previous_bindings = dict(previous.get("service_profile_bindings") or {})
    previous_nodes = dict(previous.get("service_node_bindings") or {})
    previous_pools = dict(previous.get("service_node_pools") or {})
    previous_builtin_sites = dict(previous.get("builtin_sites") or {})
    previous_modes = dict(previous.get("service_route_modes") or {})
    updated_bindings = dict(previous_bindings)
    updated_builtin_sites = dict(previous_builtin_sites)
    updated_modes = dict(previous_modes)
    if target_profile_id:
        updated_bindings[service_key] = target_profile_id
        updated_modes.pop(service_key, None)
        if service_key in LOCAL_PROXY_BUILTIN_SITE_IDS:
            updated_builtin_sites[service_key] = True
    else:
        updated_bindings.pop(service_key, None)
        updated_modes[service_key] = "default"
    if (
        updated_bindings == previous_bindings
        and updated_builtin_sites == previous_builtin_sites
        and updated_modes == previous_modes
    ):
        return f"{_local_proxy_service_label(service_key)} 的订阅线路未变化"

    save_local_proxy_preferences(
        service_profile_bindings=updated_bindings,
        builtin_sites=updated_builtin_sites,
        service_node_bindings={key: value for key, value in previous_nodes.items()
                               if key != service_key or previous_bindings.get(service_key) == target_profile_id},
        service_node_pools={key: value for key, value in previous_pools.items()
                           if key != service_key or previous_bindings.get(service_key) == target_profile_id},
        service_route_modes=updated_modes,
    )
    try:
        apply_message = apply_local_proxy_routing_to_running()
    except Exception as exc:
        rollback_error = None
        try:
            save_local_proxy_preferences(
                service_profile_bindings=previous_bindings,
                builtin_sites=previous_builtin_sites,
                service_node_bindings=previous_nodes,
                service_node_pools=previous_pools,
                service_route_modes=previous_modes,
            )
        except Exception as rollback_exc:
            rollback_error = rollback_exc
        suffix = (
            f"；原绑定回滚失败: {rollback_error}"
            if rollback_error is not None
            else "；已恢复原绑定"
        )
        raise RuntimeError(f"服务订阅分流应用失败: {exc}{suffix}") from exc

    service_label = _local_proxy_service_label(service_key)
    if target_profile_id:
        profile_name = str(target_profile.get("name") or "未命名订阅").strip()
        binding_message = f"{service_label} 已绑定订阅“{profile_name}”"
    else:
        binding_message = f"{service_label} 已恢复跟随当前节点"
    return f"{binding_message}；{apply_message}"


@proxy_routing.serialized_binding_change
@_serialized_local_proxy_operation("应用目标分流")
def set_local_proxy_service_routes_and_apply(preferences: dict, *, expected=None) -> str:
    previous = proxy_routing.route_snapshot(_load_local_proxy_routing_preferences_strict())
    if expected is not None and previous != proxy_routing.route_snapshot(expected):
        raise RuntimeError("线路已被其他操作修改，请重新打开编辑器后再应用")
    updated = proxy_routing.validate_routes(preferences)
    save_local_proxy_preferences(**updated)
    try:
        message = apply_local_proxy_routing_to_running()
    except Exception as exc:
        try:
            save_local_proxy_preferences(**previous)
        except Exception as rollback:
            raise RuntimeError(f"目标分流应用失败，原绑定回滚失败: {rollback}") from exc
        raise RuntimeError(f"目标分流应用失败，已恢复原绑定: {exc}") from exc
    return f"目标分流已保存；{message}"


@proxy_routing.serialized_binding_change
@_serialized_local_proxy_operation("清理订阅服务绑定")
def clear_local_proxy_service_profile_bindings_and_apply(profile_id: str) -> str:
    clean_id = str(profile_id or "").strip()
    if not clean_id:
        return "没有需要清理的服务订阅绑定"
    previous = _load_local_proxy_routing_preferences_strict()
    previous_bindings = dict(previous.get("service_profile_bindings") or {})
    affected = [
        service_id
        for service_id, bound_id in previous_bindings.items()
        if hmac.compare_digest(str(bound_id), clean_id)
    ]
    if not affected:
        return "该订阅没有被服务分流使用"
    previous_nodes = dict(previous.get("service_node_bindings") or {})
    previous_pools = dict(previous.get("service_node_pools") or {})
    updated_bindings = {
        service_id: bound_id
        for service_id, bound_id in previous_bindings.items()
        if service_id not in affected
    }
    save_local_proxy_preferences(
        service_profile_bindings=updated_bindings,
        service_node_bindings={key: value for key, value in previous_nodes.items() if key not in affected},
        service_node_pools={key: value for key, value in previous_pools.items() if key not in affected},
    )
    try:
        apply_message = apply_local_proxy_routing_to_running()
    except Exception as exc:
        rollback_error = None
        try:
            save_local_proxy_preferences(service_profile_bindings=previous_bindings, service_node_bindings=previous_nodes,
                                         service_node_pools=previous_pools)
        except Exception as rollback_exc:
            rollback_error = rollback_exc
        suffix = (
            f"；原绑定回滚失败: {rollback_error}"
            if rollback_error is not None
            else "；已恢复原绑定"
        )
        raise RuntimeError(f"解除订阅服务绑定失败: {exc}{suffix}") from exc
    labels = "、".join(_local_proxy_service_label(service_id) for service_id in affected)
    return f"已将 {labels} 恢复为跟随当前节点；{apply_message}"


@_serialized_local_proxy_operation("添加自定义代理目标")
def add_custom_proxy_target(target: str, enabled: bool = True) -> dict:
    normalized = normalize_proxy_target(target)
    preferences = load_local_proxy_preferences()
    entries = list(preferences.get("custom_targets") or [])
    for entry in entries:
        if (
            str(entry.get("kind") or "") == normalized["kind"]
            and str(entry.get("value") or "").casefold() == normalized["value"].casefold()
        ):
            entry["enabled"] = _coerce_bool(enabled, True)
            entry["target"] = normalized["target"]
            save_local_proxy_preferences(custom_targets=entries)
            return entry
    entry = {
        "id": uuid.uuid4().hex,
        "target": normalized["target"],
        "kind": normalized["kind"],
        "value": normalized["value"],
        "enabled": _coerce_bool(enabled, True),
        "created_at": remote_proxy._now_iso(),
    }
    entries.append(entry)
    save_local_proxy_preferences(custom_targets=entries)
    return entry


@_serialized_local_proxy_operation("删除自定义代理目标")
def remove_custom_proxy_target(target_id: str) -> bool:
    target_key = str(target_id or "").strip()
    if not target_key:
        return False
    preferences = load_local_proxy_preferences()
    entries = [entry for entry in preferences.get("custom_targets") or [] if str(entry.get("id") or "") != target_key]
    removed = len(entries) != len(preferences.get("custom_targets") or [])
    if removed:
        save_local_proxy_preferences(custom_targets=entries)
    return removed


@_serialized_local_proxy_operation("修改自定义代理目标")
def set_custom_proxy_target_enabled(target_id: str, enabled: bool) -> dict:
    target_key = str(target_id or "").strip()
    preferences = load_local_proxy_preferences()
    entries = list(preferences.get("custom_targets") or [])
    for entry in entries:
        if str(entry.get("id") or "") == target_key:
            entry["enabled"] = _coerce_bool(enabled, True)
            save_local_proxy_preferences(custom_targets=entries)
            return entry
    raise ValueError("没有找到要修改的自定义代理目标")


def normalize_proxy_target(target: str) -> dict:
    raw = str(target or "").strip().strip("\"'")
    if not raw:
        raise ValueError("请先输入要代理的网址或 IP")
    if any(marker in raw for marker in ("\n", "\r", ",")):
        raise ValueError("每次只能添加一个网址或 IP")

    try:
        network = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        network = None
    if network is not None:
        return {
            "target": str(network.network_address) if network.prefixlen == network.max_prefixlen else str(network),
            "kind": "ip-cidr",
            "value": str(network),
        }

    host = _extract_host_from_target(raw)
    try:
        network = ipaddress.ip_network(host, strict=False)
    except ValueError:
        network = None
    if network is not None:
        return {
            "target": str(network.network_address) if network.prefixlen == network.max_prefixlen else str(network),
            "kind": "ip-cidr",
            "value": str(network),
        }
    domain = _normalize_domain_target(host)
    return {
        "target": domain,
        "kind": "domain",
        "value": domain,
    }


@_serialized_local_proxy_operation("应用本机代理规则")
def apply_local_proxy_routing_to_running() -> str:
    # Validate the persisted routing authority before entering the reload path.
    # ``reload_local_ai_proxy`` reads it again immediately before building the
    # config, closing the window where a corrupt file could otherwise downgrade
    # strict privacy through the permissive UI reader.
    preferences = _load_local_proxy_routing_preferences_strict()
    warnings = proxy_routing.node_pool_warnings(preferences, active_only=True)
    suffix = "；" + "；".join(warnings) if warnings else ""
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    if not _managed_local_proxy_is_running(state) or not _is_port_listening(mixed_port):
        return update_result("代理范围已保存；本机代理未运行，下次启动时生效" + suffix, "skipped", warning=True)
    node = _read_local_managed_proxy_node() or _load_last_proxy_node()
    if not node:
        raise RuntimeError("未读取到当前运行节点，无法热更新代理范围")
    # This is a routing-only rebuild.  Persisting ``node`` as the selected node
    # of whichever subscription happens to be active would cross-contaminate
    # otherwise independent A/B subscriptions.
    result = reload_local_ai_proxy(
        remote_proxy.format_proxy_node(node),
        persist_subscription_selection=False,
    )
    result = with_update_message(result, result + suffix)
    return update_result(result, result.outcome, retryable=result.retryable,
                         warning=result.warning or bool(warnings))


_PROXY_ENDPOINT_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def _automatic_vscode_proxy_conflict(settings: dict, mixed_port: int, *, owned: bool) -> str:
    """VS Code can use a separate proxy even when WinINET is disabled."""
    expected = _proxy_url(mixed_port)
    if str(settings.get("http.proxySupport") or "").casefold() == "off":
        return "VS Code 已明确禁用代理"
    proxy = settings.get("http.proxy")
    if str(proxy or "").strip() and (not owned or proxy != expected):
        return "VS Code 正在使用其他代理"
    terminal = settings.get("terminal.integrated.env.windows")
    if isinstance(terminal, dict):
        for name, value in terminal.items():
            if str(name).upper() in _PROXY_ENDPOINT_KEYS and str(value or "").strip():
                if not owned or value != expected:
                    return "VS Code 终端正在使用其他代理"
    return ""


def _automatic_proxy_conflict(state: dict, mixed_port: int, *, starting: bool) -> str:
    """An automatic action must not take over an existing Windows proxy.

    Never include registry or environment values in the result: PAC URLs and
    proxy URLs may contain credentials. No traffic is sent to external proxies.
    """
    try:
        values = _read_windows_system_proxy_values()
        owned = _state_owns_local_proxy_settings(state, mixed_port)
        if str(values.get("AutoConfigURL") or "").strip():
            return "检测到其他代理的自动配置脚本 (PAC)"
        if int(values.get("ProxyEnable") or 0):
            if not owned or not _windows_system_proxy_matches_values(values, mixed_port):
                return "Windows 正在使用其他代理设置"
        if starting:
            # An explicit install can take over by user request. Unattended
            # startup must also respect proxies configured only via env.
            for name in _PROXY_ENDPOINT_KEYS:
                for value in (os.environ.get(name), persistent_env._local_user_env_value_strict(name)):
                    if str(value or "").strip() and (not owned or value != _proxy_url(mixed_port)):
                        return f"检测到其他代理环境变量 {name}"
        # The post-write check also runs on first install, when startup_state
        # has no ownership yet but we just wrote this exact editor endpoint.
        return _automatic_vscode_proxy_conflict(
            vscode_parser.read_vscode_settings(), mixed_port, owned=owned or not starting,
        )
    except (OSError, ValueError, TypeError, OverflowError, ImportError) as exc:
        return f"无法确认 Windows 代理设置归属 ({type(exc).__name__})"


@_serialized_local_proxy_operation("自动启动本机代理")
def auto_start_local_ai_proxy_if_enabled() -> str:
    preferences = _load_local_proxy_routing_preferences_strict()
    if not _coerce_bool(preferences.get("start_on_login")):
        return "Win11 本机代理自启未开启"
    if os.name != "nt":
        return "本机 AI 代理目前只支持 Windows，已跳过自启"
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    if _is_port_listening(mixed_port):
        if _managed_local_proxy_is_running(state):
            return f"Win11 本机代理已在运行: {_proxy_url(mixed_port)}"
        if _state_owns_local_proxy_settings(state, mixed_port):
            return "本机代理端口已由其他进程使用，已跳过自启"
    node = preferences.get("last_node") or _read_local_managed_proxy_node()
    if not node:
        return "Win11 本机代理自启已开启，但还没有保存过可启动节点"
    conflict = _automatic_proxy_conflict(state, mixed_port, starting=True)
    if conflict:
        return f"{conflict}，已跳过自启。如需接管，请手动启动本机代理"
    # Rebuilding from only ``last_node`` used to silently collapse a verified
    # multi-node fallback group to one Selector after reboot.  Reuse only nodes
    # from our marked, bounded local config; the helper validates and
    # de-duplicates every connection before it is handed to the config builder.
    fallback_nodes = _existing_local_proxy_fallback_nodes(node)
    if not fallback_nodes:
        # Older versions may already have collapsed that config to one node.
        # Rebuild from the managed offline subscription cache only when its
        # selected-node fingerprint exactly matches ``last_node``. This strong
        # linkage prevents a manually entered node from being mixed with an
        # unrelated active subscription and requires no startup network call.
        fallback_nodes = _cached_subscription_fallback_nodes(node)
    install_message = install_local_ai_proxy(
        remote_proxy.format_proxy_node(node),
        fallback_nodes=fallback_nodes,
        _automatic=True,
    )
    return _verify_new_local_proxy_start(
        install_message,
        fallback_nodes=fallback_nodes,
        action_label="Win11 本机代理自启",
    )


@_serialized_local_proxy_operation("更新 mihomo 内核")
def update_local_mihomo_core(*, restart_running: bool = False) -> str:
    """Check the managed core and optionally restart only to apply a staged update.

    This deliberately does not rewrite proxy environment, Windows system proxy,
    VS Code settings, node selection, or login credentials.
    """

    if os.name != "nt":
        raise RuntimeError("本机 mihomo 内核更新目前只支持 Windows")
    binary_path = _ensure_latest_mihomo_binary(force_check=True)
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    running = _managed_local_proxy_is_running(state) and _is_port_listening(mixed_port)
    pending = MIHOMO_PENDING_BINARY_PATH.exists()
    if pending and running and not restart_running:
        return _local_mihomo_core_status_detail()

    if pending and running:
        config_path = _managed_local_config_path(state)
        try:
            config_text = config_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RuntimeError(f"无法读取当前受管配置，未重启代理: {exc}") from exc
        if remote_proxy.AI_PROXY_CONFIG_MARKER not in config_text:
            raise RuntimeError("当前配置缺少本工具标记，未为内核更新重启代理")
        _backup_local_proxy_state_before_core_update()
        _repair_local_runtime_state_for_core_restart(
            state,
            config_path=config_path,
            binary_path=binary_path,
            mixed_port=mixed_port,
        )
        _save_state(state)
        _start_local_mihomo(binary_path, mixed_port)
        applied_pid = _read_pid()
        _repair_local_runtime_state_for_core_restart(
            state,
            config_path=config_path,
            binary_path=binary_path,
            mixed_port=mixed_port,
        )
        state["pid"] = applied_pid
        _stamp_applied_local_config(state, config_path, mixed_port, pid=applied_pid)
        _save_state(state)
        return f"{_local_mihomo_core_status_detail()}；运行中的本机代理已安全重启，其他代理设置未改动"

    return _local_mihomo_core_status_detail() or f"mihomo 内核可用: {binary_path}"


def _backup_local_proxy_state_before_core_update() -> None:
    try:
        if LOCAL_PROXY_STATE_PATH.is_file():
            atomic_copy_file(
                LOCAL_PROXY_STATE_PATH,
                LOCAL_PROXY_STATE_PATH.with_name("state.pre-core-update.backup.json"),
            )
    except OSError:
        return


def _repair_local_runtime_state_for_core_restart(
    state: dict,
    *,
    config_path: Path,
    binary_path: Path,
    mixed_port: int,
) -> None:
    proxy_url = _proxy_url(mixed_port)
    state.update(
        {
            "mixed_port": mixed_port,
            "proxy_url": proxy_url,
            "managed_proxy_env": {
                "owner": "api-switcher",
                "proxy_url": proxy_url,
                "variables": list(remote_proxy.PROXY_ENV_KEYS),
            },
            "config_path": str(config_path),
            "binary_path": str(binary_path),
            "controller_port": remote_proxy.mihomo_controller_port(mixed_port),
            "installing": False,
            "updated_at": remote_proxy._now_iso(),
        }
    )
    node = _read_local_proxy_node_from_config(config_path)
    if node:
        state["node_display"] = remote_proxy.describe_proxy_node(node)
        state["node_key"] = remote_proxy.proxy_node_key(node)
        state["node_name"] = str(node.get("name") or "")
    if not isinstance(state.get("previous_env"), dict):
        state["previous_env"] = {
            key: {"exists": False, "value": ""}
            for key in remote_proxy.PROXY_ENV_KEYS
        }
    if not isinstance(state.get("previous_vscode"), dict):
        state["previous_vscode"] = {
            "http.proxy": {"exists": False, "value": None},
            "http.proxySupport": {"exists": False, "value": None},
            "terminal.integrated.env.windows": {
                key: {"exists": False, "value": None}
                for key in remote_proxy.PROXY_ENV_KEYS
            },
        }
    if not isinstance(state.get("previous_system_proxy"), dict):
        state["previous_system_proxy"] = {
            key: {"exists": False, "value": "", "type": None}
            for key in WINDOWS_SYSTEM_PROXY_KEYS
        }


@_serialized_local_proxy_operation("启动本机代理")
def install_local_ai_proxy(
    proxy_text: str,
    mixed_port: int = DEFAULT_LOCAL_MIXED_PORT,
    *,
    fallback_nodes: tuple[dict, ...] | list[dict] | None = None,
    _automatic: bool = False,
) -> str:
    if os.name != "nt":
        raise RuntimeError("本机 AI 代理目前只支持 Windows")
    # This preflight must precede directory/binary/state/config/process/env
    # mutations.  A corrupt strict-privacy authority is a hard stop.
    routing_preferences = _load_local_proxy_routing_preferences_strict()
    wsl_target = (
        wsl_proxy.discover_default_wsl_target()
        if _coerce_bool(routing_preferences.get("share_to_wsl"))
        else None
    )
    mixed_port = _select_local_mixed_port(mixed_port)
    proxy_node = remote_proxy.parse_proxy_node(proxy_text)
    _ensure_local_dirs()
    config_path = LOCAL_PROXY_CONFIG_DIR / "config.yaml"
    binary_path = _ensure_mihomo_binary()
    proxy_url = _proxy_url(mixed_port)
    config_content = _build_local_mihomo_config(
        proxy_node,
        mixed_port,
        preferences=routing_preferences,
        fallback_nodes=fallback_nodes,
        wsl_target=wsl_target,
    )
    fallback_candidates = _managed_proxy_pool_size(config_content)
    service_route_groups = _managed_service_route_count(config_content)

    state = _load_state()
    # Capture the old ownership, not the record we are about to create.
    startup_state = dict(state) if _automatic else None
    if not isinstance(state.get("previous_env"), dict):
        state["previous_env"] = _capture_previous_env()
    if not isinstance(state.get("previous_vscode"), dict):
        state["previous_vscode"] = _capture_vscode_proxy_state(vscode_parser.read_vscode_settings())
    if not isinstance(state.get("previous_system_proxy"), dict):
        state["previous_system_proxy"] = _capture_windows_system_proxy_state()
    previous_wsl_state = _managed_wsl_state(state.get("managed_wsl_proxy"))
    if wsl_target is None and previous_wsl_state is not None:
        _remove_managed_wsl_integration_state(state)
    elif wsl_target is not None:
        if (
            previous_wsl_state is not None
            and str(previous_wsl_state.get("distro") or "").strip() != wsl_target.distro
        ):
            old_profiles = dict(previous_wsl_state)
            old_profiles["firewall_rule"] = ""
            wsl_proxy.remove_proxy_integration(old_profiles)
        pending_rule = (
            str(previous_wsl_state.get("firewall_rule") or "").strip()
            if previous_wsl_state is not None
            else ""
        )
        if not wsl_proxy._owned_firewall_rule_name(pending_rule):
            pending_rule = (
                wsl_proxy._scoped_firewall_rule_name(wsl_target, mixed_port)
                if wsl_target.requires_lan_listener
                else ""
            )
        same_distro = bool(
            previous_wsl_state is not None
            and str(previous_wsl_state.get("distro") or "").strip() == wsl_target.distro
        )
        state["managed_wsl_proxy"] = {
            "owner": "api-switcher",
            "enabled": True,
            "distro": wsl_target.distro,
            "version": wsl_target.version,
            "network_mode": wsl_target.network_mode,
            "gateway": wsl_target.gateway,
            "guest_cidr": wsl_target.guest_cidr,
            "mixed_port": mixed_port,
            "configured_profiles": (
                list(
                    wsl_proxy._parse_relative_path_list(
                        previous_wsl_state.get("configured_profiles")
                    )
                )
                if same_distro
                else []
            ),
            "created_profiles": (
                list(
                    wsl_proxy._parse_relative_path_list(
                        previous_wsl_state.get("created_profiles")
                    )
                )
                if same_distro
                else []
            ),
            "firewall_rule": pending_rule,
        }
    state.update(
        {
            "mixed_port": mixed_port,
            "proxy_url": proxy_url,
            "managed_proxy_env": {
                "owner": "api-switcher",
                "proxy_url": proxy_url,
                "variables": list(remote_proxy.PROXY_ENV_KEYS),
            },
            "config_path": str(config_path),
            "binary_path": str(binary_path),
            "controller_port": remote_proxy.mihomo_controller_port(mixed_port),
            "fallback_candidates": fallback_candidates,
            "service_route_groups": service_route_groups,
            "installing": True,
            "updated_at": remote_proxy._now_iso(),
        }
    )
    _save_state(state)

    wsl_result = None
    settings_started = False
    editor_started = False
    wininet_started = False
    try:
        atomic_write_text(config_path, config_content)
        _start_local_mihomo(binary_path, mixed_port)
        applied_pid = _read_pid()
        applied_config_sha256 = _local_config_sha256(config_path)
        if not applied_pid or not applied_config_sha256:
            raise RuntimeError("本机代理已启动，但无法记录已应用配置指纹")
        if startup_state is not None:
            # A different client can finish starting while we prepare mihomo.
            conflict = _automatic_proxy_conflict(startup_state, mixed_port, starting=True)
            if conflict:
                raise RuntimeError(f"{conflict}，已中止本机代理自启")
        settings_started = True
        _apply_local_env(mixed_port)
        if startup_state is None:
            _apply_local_vscode_proxy(mixed_port)
        else:
            # Broadcasting the Windows env can block. Recheck the very
            # editor snapshot that will be modified after the broadcast.
            settings = vscode_parser.read_vscode_settings()
            conflict = _automatic_vscode_proxy_conflict(
                settings, mixed_port, owned=_state_owns_local_proxy_settings(startup_state, mixed_port),
            )
            if conflict:
                raise RuntimeError(f"{conflict}，已中止本机代理自启")
            editor_started = True
            _apply_local_vscode_proxy(mixed_port, settings=settings)
        if startup_state is not None:
            # Broadcasting env changes and updating the editor can both block.
            # Recheck immediately before taking over WinINET. If another
            # client won, undo only our env/editor writes, never its settings.
            conflict = _automatic_proxy_conflict(startup_state, mixed_port, starting=False)
            if conflict:
                raise RuntimeError(f"{conflict}，已中止本机代理自启")
        wininet_started = True
        _apply_windows_system_proxy(mixed_port)
        if wsl_target is not None:
            wsl_result = wsl_proxy.install_proxy_integration(
                wsl_target,
                mixed_port,
                binary_path,
                previous_state=previous_wsl_state,
            )
            state["managed_wsl_proxy"] = _merged_wsl_integration_state(
                previous_wsl_state,
                wsl_result,
            )
            # Persist immediately: a later process interruption must still
            # know which WSL hooks/firewall rule it owns and can remove.
            _save_state(state)
    except Exception as exc:
        if wsl_result is None and isinstance(state.get("managed_wsl_proxy"), dict):
            # A normal (non-crash) failure from the WSL installer rolls back any
            # rule it created before raising.  Avoid asking a standard user to
            # delete a merely pending rule that never existed.  The persisted
            # preflight state still protects the abrupt-process-crash window.
            previous_rule = (
                str(previous_wsl_state.get("firewall_rule") or "").strip()
                if previous_wsl_state is not None
                else ""
            )
            state["managed_wsl_proxy"]["firewall_rule"] = (
                previous_rule
                if wsl_proxy._owned_firewall_rule_name(previous_rule)
                else ""
            )
        if startup_state is not None and not settings_started:
            # Do not "restore" untouched WinINET/env/editor settings if a
            # different proxy has just claimed them during automatic startup.
            _cleanup_managed_process(binary_path, state)
            _save_state(startup_state)
            raise
        if startup_state is not None:
            if not editor_started:
                state.pop("previous_vscode", None)
            if not wininet_started:
                state.pop("previous_system_proxy", None)
        restore_errors = _restore_managed_settings(state, mixed_port)
        _cleanup_managed_process(binary_path, state)
        _save_restore_retry_state(state, mixed_port, restore_errors)
        message = str(exc)
        if restore_errors:
            message = f"{message}；恢复启动前设置时也遇到问题: {'; '.join(restore_errors)}"
        raise RuntimeError(message) from exc

    state.update(
        {
            "mixed_port": mixed_port,
            "proxy_url": proxy_url,
            "managed_proxy_env": {
                "owner": "api-switcher",
                "proxy_url": proxy_url,
                "variables": list(remote_proxy.PROXY_ENV_KEYS),
            },
            "config_path": str(config_path),
            "binary_path": str(binary_path),
            "pid": applied_pid,
            "node_display": remote_proxy.describe_proxy_node(proxy_node),
            "node_key": remote_proxy.proxy_node_key(proxy_node),
            "node_name": str(proxy_node.get("name") or ""),
            "controller_port": remote_proxy.mihomo_controller_port(mixed_port),
            "fallback_candidates": fallback_candidates,
            "service_route_groups": service_route_groups,
            "installing": False,
            "updated_at": remote_proxy._now_iso(),
        }
    )
    _stamp_applied_local_config(
        state,
        config_path,
        mixed_port,
        pid=applied_pid,
        config_sha256=applied_config_sha256,
    )
    _save_state(state)
    _save_last_proxy_node(proxy_node)
    core_detail = _local_mihomo_core_status_detail()
    update_scheduled = _schedule_mihomo_update_check()
    return (
        f"本机 AI 代理已启动: {proxy_url}；"
        + (f"{core_detail}；" if core_detail else "")
        + ("内核更新检查已转入后台，不阻塞代理启动；" if update_scheduled else "")
        + f"内核故障切换池 {fallback_candidates} 个节点；"
        + (
            f"服务订阅分流 {service_route_groups} 条独立线路；"
            if service_route_groups
            else ""
        )
        + "已写入 Windows 用户环境变量、VS Code 本机设置和当前用户系统代理，"
        + "并临时关闭系统 PAC/自动检测代理；"
        + (f"{wsl_result.summary()}；" if wsl_result is not None else "")
        + "新终端或重开的 VS Code 窗口生效"
    )


def _select_stable_automatic_local_candidate(
    nodes,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
    *,
    max_candidates: int = 10,
    exclude_keys=(),
) -> tuple[
    remote_proxy.ProxySubscriptionNode | None,
    LocalProxyNodeStabilityResult | None,
    dict[str, LocalProxyNodeStabilityResult],
    dict[str, remote_proxy.ProxyNodeLatencyResult | dict],
]:
    """Deep-validate an automatic candidate without changing the managed proxy."""

    excluded = {str(key or "") for key in (exclude_keys or ()) if str(key or "")}
    candidates = tuple(
        item
        for item in remote_proxy.automatic_proxy_subscription_nodes(nodes, quality_results)
        if remote_proxy.proxy_subscription_node_key(item) not in excluded
    )
    if not candidates:
        return None, None, {}, {}

    tcp_candidates = tuple(
        item for item in candidates if _proxy_node_uses_known_tcp_transport(item.node)
    )
    latencies: dict[str, remote_proxy.ProxyNodeLatencyResult | dict] = {}
    if tcp_candidates:
        latencies = remote_proxy.measure_proxy_node_latencies(
            tcp_candidates,
            timeout=3.0,
            attempts=3,
            max_workers=remote_proxy.PROXY_LATENCY_DEFAULT_MAX_WORKERS,
            require_all=True,
        )
    selected, results = select_stable_local_proxy_node(
        candidates,
        latencies,
        quality_results,
        rounds=LOCAL_AI_STABILITY_ROUNDS,
        max_candidates=max_candidates,
    )
    selected_result = (
        results.get(remote_proxy.proxy_subscription_node_key(selected))
        if selected is not None
        else None
    )
    return selected, selected_result, results, latencies


def _prevalidated_local_candidate_matches(
    proxy_node: dict,
    result: LocalProxyNodeStabilityResult | None,
) -> bool:
    if not isinstance(result, LocalProxyNodeStabilityResult):
        return False
    attempts = int(result.deep_transport_attempts or 0)
    return bool(
        result.node_key == remote_proxy.proxy_node_key(proxy_node)
        and result.stable
        and result.short_stable
        and result.deep_transport_ok
        and attempts >= LOCAL_PROXY_DEEP_PROBE_ROUNDS
        and int(result.deep_transport_successes or 0) == attempts
        and result.codex_compact_ok
    )


def _rollback_new_local_proxy_start() -> str:
    """Stop a newly deployed but unusable proxy and restore its checkpoint."""

    try:
        rollback = stop_local_ai_proxy(restore_settings=True)
    except Exception as exc:
        return (
            "；自动回滚执行失败，可能仍有本机代理设置残留: "
            f"{type(exc).__name__}: {exc}；请点“停止并恢复设置”"
        )
    if "恢复设置失败" in rollback or "未停止" in rollback:
        return f"；自动回滚未完全完成: {rollback}；请点“检查状态”"
    return f"；{rollback}，已恢复启动前设置，未保留不可用代理"


def _verify_new_local_proxy_start(
    install_message: str,
    *,
    fallback_nodes: tuple[dict, ...] | list[dict] | None = None,
    action_label: str = "启动",
) -> str:
    """Bounded verification shared by manual and login-time fresh starts."""

    probe_error = None
    compatibility_error = None
    probe_message = ""
    failover_retried = False
    compatibility = None
    # The compatibility comparison is independent from the AI probes.  Run it
    # in parallel so a blocked direct baseline does not lengthen startup beyond
    # the existing bounded AI/failover verification window.
    with ThreadPoolExecutor(max_workers=2) as executor:
        ai_future = executor.submit(_probe_local_ai_proxy_after_failover_warmup)
        compatibility_future = executor.submit(_probe_local_direct_compatibility)
        try:
            probe_message, failover_retried = ai_future.result()
        except Exception as exc:
            probe_error = exc
        try:
            compatibility = compatibility_future.result()
        except Exception as exc:
            compatibility_error = exc

    if probe_error is not None:
        return (
            f"{install_message}；{action_label}验证执行失败: "
            f"{type(probe_error).__name__}: {probe_error}"
            f"{_rollback_new_local_proxy_start()}"
        )
    if compatibility is not None and compatibility.checked and not compatibility.ok:
        return (
            f"{install_message}；{action_label}后普通网站兼容性验证失败: "
            f"{compatibility.summary()}"
            f"{_rollback_new_local_proxy_start()}"
        )
    retry_detail = "；已等待内核故障切换初始化并复检" if failover_retried else ""
    compatibility_detail = ""
    if compatibility is not None and compatibility.checked:
        compatibility_detail = f"；{compatibility.summary()}"
    elif compatibility_error is not None:
        compatibility_detail = (
            "；普通网站兼容性检查未完成: "
            f"{type(compatibility_error).__name__}: {_network_error_summary(compatibility_error)}"
        )
    if remote_proxy._probe_summary_all_ok(probe_message):
        return (
            f"{install_message}{retry_detail}{compatibility_detail}；验证通过: "
            f"{remote_proxy._compact_probe_summary(probe_message)}"
        )
    if _local_probe_summary_codex_ready(probe_message):
        return (
            f"{install_message}{retry_detail}{compatibility_detail}；Codex 核心链路已通过；"
            f"其他 AI 服务未完全可达: {remote_proxy._compact_probe_summary(probe_message)}"
        )

    reachable_codex_routes = _local_probe_summary_reachable_codex_routes(probe_message)
    if reachable_codex_routes:
        route_detail = "、".join(reachable_codex_routes)
        return (
            f"{install_message}{retry_detail}{compatibility_detail}；Codex 至少一个入口已通过"
            f"（{route_detail}）；另一个入口或其他 AI 服务未完全可达: "
            f"{remote_proxy._compact_probe_summary(probe_message)}"
        )

    pool_size = 1 + len(fallback_nodes or ())
    pool_detail = f"（已快速复检 {pool_size} 节点故障切换池）" if pool_size > 1 else ""
    return (
        f"{install_message}{retry_detail}{compatibility_detail}；"
        f"{action_label}验证失败{pool_detail}: "
        f"{remote_proxy._compact_probe_summary(probe_message)}"
        f"{_rollback_new_local_proxy_start()}"
    )


@_serialized_local_proxy_operation("验证并启动本机代理")
def install_local_ai_proxy_verified(
    proxy_text: str,
    candidate_nodes=None,
    max_candidates: int = 10,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
) -> str:
    state = _load_state()
    running_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    if _managed_local_proxy_is_running(state) and _is_port_listening(running_port):
        # The Start action is also safe when a managed proxy already exists:
        # keep the user's manual-node semantics, but use the transactional hot
        # update path instead of terminating and redeploying the working proxy.
        return reload_local_ai_proxy_verified(
            proxy_text,
            candidate_nodes,
            max_candidates=max_candidates,
            quality_results=quality_results,
            automatic_update=False,
        )
    requested_node = remote_proxy.parse_proxy_node(proxy_text)
    fallback_nodes = _local_proxy_fallback_nodes(
        requested_node,
        candidate_nodes,
        quality_results,
    )
    install_message = install_local_ai_proxy(proxy_text, fallback_nodes=fallback_nodes)
    return _verify_new_local_proxy_start(
        install_message,
        fallback_nodes=fallback_nodes,
        action_label="启动",
    )


@_serialized_local_proxy_operation("热更新本机代理")
def reload_local_ai_proxy(
    proxy_text: str,
    mixed_port: int = DEFAULT_LOCAL_MIXED_PORT,
    *,
    profile_id: str = "",
    fallback_nodes: tuple[dict, ...] | list[dict] | None = None,
    persist_subscription_selection: bool = True,
) -> str:
    if os.name != "nt":
        raise RuntimeError("本机 AI 代理目前只支持 Windows")
    # Fail before touching the active YAML/controller/state when the persisted
    # routing authority cannot be trusted.
    routing_preferences = _load_local_proxy_routing_preferences_strict()
    wsl_target = (
        wsl_proxy.discover_default_wsl_target()
        if _coerce_bool(routing_preferences.get("share_to_wsl"))
        else None
    )
    state = _load_state()
    managed_wsl = _managed_wsl_state(state.get("managed_wsl_proxy"))
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or mixed_port,
        "本机代理端口",
    )
    if not _managed_local_proxy_is_running(state) or not _is_port_listening(mixed_port):
        return update_result("本机 AI 代理未运行或不是本工具受管进程，已跳过热更新", "skipped", warning=True)
    status = inspect_local_ai_proxy(mixed_port)
    if not status.running:
        return update_result("本机 AI 代理未运行，已跳过热更新", "skipped", warning=True)
    proxy_node = remote_proxy.parse_proxy_node(proxy_text)
    if fallback_nodes is None:
        fallback_nodes = _existing_local_proxy_fallback_nodes(proxy_node)
    config_path = Path(status.config_path)
    old_config = config_path.read_text(encoding="utf-8", errors="replace") if config_path.exists() else ""
    if not old_config.strip():
        raise RuntimeError("未读取到当前受管代理配置，无法保证失败回滚，已跳过热更新")
    new_config = _build_local_mihomo_config(
        proxy_node,
        mixed_port,
        preferences=routing_preferences,
        fallback_nodes=fallback_nodes,
        wsl_target=wsl_target,
    )
    current_pid = _read_pid()
    service_route_groups = _managed_service_route_count(new_config)
    same_config = old_config.strip() == new_config.strip()
    applied_matches = _applied_local_config_matches(
        state,
        config_path,
        mixed_port,
        pid=current_pid,
    )
    wsl_reconcile_needed = bool(
        (wsl_target is not None and not _wsl_state_matches_target(managed_wsl, wsl_target, mixed_port))
        or (wsl_target is None and managed_wsl is not None)
    )
    if same_config and applied_matches and not wsl_reconcile_needed:
        if persist_subscription_selection:
            _remember_selected_subscription_node(proxy_node, profile_id=profile_id)
        return update_result("本机 AI 代理运行节点已是最新配置，无需热更新", "unchanged")
    if same_config and applied_matches:
        if wsl_target is not None:
            wsl_detail, _result = _reconcile_wsl_integration_state(
                state,
                wsl_target,
                mixed_port,
                force=False,
            )
        else:
            wsl_detail = _remove_managed_wsl_integration_state(state)
        state["updated_at"] = remote_proxy._now_iso()
        _save_state(state)
        if persist_subscription_selection:
            _remember_selected_subscription_node(proxy_node, profile_id=profile_id)
        return update_result("；".join(
            item
            for item in ("本机 AI 代理配置已是最新", wsl_detail)
            if item
        ), "unchanged")

    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not same_config:
        atomic_write_text(config_path, new_config)
    wsl_detail = ""
    try:
        _reload_local_mihomo_config(config_path, mixed_port)
        if wsl_target is not None:
            wsl_detail, _result = _reconcile_wsl_integration_state(
                state,
                wsl_target,
                mixed_port,
                force=False,
            )
        elif managed_wsl is not None:
            wsl_detail = _remove_managed_wsl_integration_state(state)
    except Exception as exc:
        restore_error = None
        state_error = None
        restored = False
        if old_config:
            try:
                atomic_write_text(config_path, old_config)
                _reload_local_mihomo_config(config_path, mixed_port)
                restored = True
            except Exception as restore_exc:
                restore_error = restore_exc
        try:
            if restored:
                _stamp_applied_local_config(
                    state,
                    config_path,
                    mixed_port,
                    pid=_read_pid(),
                )
            else:
                _clear_applied_local_config(state)
            _save_state(state)
        except Exception as state_exc:
            state_error = state_exc
        suffix = f"；旧配置强制恢复也失败: {restore_error}" if restore_error else "；已强制恢复旧配置"
        if state_error:
            suffix += f"；已应用配置指纹状态更新失败: {state_error}"
        raise RuntimeError(f"当前本机代理不支持无感热更新或控制口不可用: {exc}{suffix}") from exc

    state.update(
        {
            "mixed_port": mixed_port,
            "proxy_url": _proxy_url(mixed_port),
            "config_path": str(config_path),
            "node_display": remote_proxy.describe_proxy_node(proxy_node),
            "node_key": remote_proxy.proxy_node_key(proxy_node),
            "node_name": str(proxy_node.get("name") or ""),
            "controller_port": remote_proxy.mihomo_controller_port(mixed_port),
            "fallback_candidates": _managed_proxy_pool_size(new_config),
            "service_route_groups": service_route_groups,
            "updated_at": remote_proxy._now_iso(),
        }
    )
    _stamp_applied_local_config(
        state,
        config_path,
        mixed_port,
        pid=_read_pid(),
    )
    _save_state(state)
    _save_last_proxy_node(proxy_node)
    if persist_subscription_selection:
        _remember_selected_subscription_node(proxy_node, profile_id=profile_id)
    fallback_candidates = _managed_proxy_pool_size(new_config)
    return update_result(
        f"本机 AI 代理已热更新节点为 {remote_proxy.describe_proxy_node(proxy_node)}；"
        f"内核故障切换池 {fallback_candidates} 个节点"
        + (
            f"；服务订阅分流 {service_route_groups} 条独立线路"
            if service_route_groups
            else ""
        )
        + (f"；{wsl_detail}" if wsl_detail else ""), "applied",
    )


@_serialized_local_proxy_operation("验证并热更新本机代理")
def reload_local_ai_proxy_verified(
    proxy_text: str,
    candidate_nodes=None,
    max_candidates: int = 10,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
    profile_id: str = "",
    *,
    automatic_update: bool = False,
    _prevalidated_result: LocalProxyNodeStabilityResult | None = None,
    _expected_original_node: dict | None = None,
    _expected_current_key: str | None = None,
    _expected_source: tuple | None = None,
) -> str:
    requested_node = remote_proxy.parse_proxy_node(proxy_text)
    original_node = _read_local_managed_proxy_node()
    if _expected_current_key is not None and not _subscription_refresh_origin_matches(
        original_node, _expected_current_key, profile_id, _expected_source,
    ):
        return update_result("订阅已刷新，但默认节点或订阅分组已变化，已保留当前运行节点", "skipped", warning=True)
    fallback_nodes = _local_proxy_fallback_nodes(
        requested_node,
        candidate_nodes,
        quality_results,
    )
    if automatic_update and not _prevalidated_local_candidate_matches(
        requested_node,
        _prevalidated_result,
    ):
        return update_result("本机 AI 代理自动更新候选未通过精确匹配的 Codex 长会话网络深测，已保留当前运行节点",
                             "retained", retryable=True, warning=True)
    if automatic_update:
        try:
            expected_key = remote_proxy.proxy_node_key(_expected_original_node or {})
            original_key = remote_proxy.proxy_node_key(original_node or {})
        except Exception:
            expected_key = original_key = ""
        if not expected_key or original_key != expected_key:
            return update_result("本机 AI 代理当前运行节点在深测期间已变化，已放弃自动更新且未切换节点", "skipped", warning=True)
    try:
        if profile_id:
            reload_message = reload_local_ai_proxy(
                proxy_text,
                profile_id=profile_id,
                fallback_nodes=fallback_nodes,
            )
        else:
            reload_message = reload_local_ai_proxy(
                proxy_text,
                fallback_nodes=fallback_nodes,
            )
    except Exception as exc:
        return update_result(f"本机 AI 代理自动更新跳过，{exc}", "failed", warning=True)
    if (isinstance(reload_message, ProxyUpdateResult) and not reload_message.applied
            or not isinstance(reload_message, ProxyUpdateResult) and "跳过" in reload_message):
        return reload_message

    try:
        probe_message, failover_retried = _probe_local_ai_proxy_after_failover_warmup()
    except Exception as exc:
        restore_suffix = _restore_local_proxy_node_after_failed_update(
            original_node,
            requested_node,
            profile_id=profile_id,
        )
        return update_result(f"{reload_message}；热更新后验证执行失败: {exc}{restore_suffix}", "failed", warning=True)
    retry_detail = "；已等待内核故障切换初始化并复检" if failover_retried else ""
    if remote_proxy._probe_summary_all_ok(probe_message):
        prevalidated = "；隔离环境 Codex 长会话网络深测通过" if automatic_update else ""
        return update_result(
            f"{reload_message}{prevalidated}{retry_detail}；"
            f"验证通过: {remote_proxy._compact_probe_summary(probe_message)}", "applied",
        )
    if _local_probe_summary_codex_ready(probe_message):
        prevalidated = "；隔离环境 Codex 长会话网络深测通过" if automatic_update else ""
        return update_result(
            f"{reload_message}{prevalidated}{retry_detail}；Codex 核心链路已通过；"
            f"其他 AI 服务未完全可达: {remote_proxy._compact_probe_summary(probe_message)}", "applied", warning=True,
        )

    if automatic_update:
        restore_suffix = _restore_local_proxy_node_after_failed_update(
            original_node,
            requested_node,
            profile_id=profile_id,
        )
        return update_result(
            f"{reload_message}{retry_detail}；隔离深测候选应用后验证未完全通过: "
            f"{remote_proxy._compact_probe_summary(probe_message)}{restore_suffix}", "failed", warning=True,
        )

    restore_suffix = _restore_local_proxy_node_after_failed_update(
        original_node,
        requested_node,
        profile_id=profile_id,
    )
    return update_result(
        f"{reload_message}{retry_detail}；验证未完全通过: "
        f"{remote_proxy._compact_probe_summary(probe_message)}；"
        f"为避免启动阶段长时间中断 Codex，已跳过阻塞式逐节点深测{restore_suffix}", "failed", warning=True,
    )


def _subscription_refresh_origin_matches(node: dict | None, expected_key: str, profile_id: str,
                                         expected_source: tuple | None = None) -> bool:
    """Saved timer provenance, rechecked inside the existing commit lock."""
    try:
        if not expected_key or remote_proxy.proxy_node_key(node or {}) != expected_key:
            return False
        if profile_id:
            state = remote_proxy.load_proxy_subscription_state()
            if state.get("active_profile_id") != profile_id:
                return False
            if expected_source is not None:
                profile = (state.get("profiles") or {}).get(profile_id)
                if not isinstance(profile, dict) or tuple(profile.get(key, "") for key in (
                    "url", "source_path", "source_revision",
                )) != expected_source:
                    return False
            routes = _load_local_proxy_routing_preferences_strict()
            if profile_id in (routes.get("service_profile_bindings") or {}).values():
                return False
    except Exception:
        return False
    return True


def refresh_running_local_ai_proxy_from_subscription(
    nodes,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
    profile_id: str = "",
    *,
    expected_current_key: str | None = None,
    expected_source: tuple | None = None,
) -> str:
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    if not _managed_local_proxy_is_running(state) or not _is_port_listening(mixed_port):
        return update_result("本机 AI 代理未运行，已跳过订阅热更新", "skipped", warning=True)
    candidates = tuple(item for item in (nodes or []) if isinstance(item, remote_proxy.ProxySubscriptionNode))
    if not candidates:
        return update_result("订阅里没有可用节点，已跳过本机热更新", "retained", warning=True)
    current_node = _read_local_managed_proxy_node()
    if current_node is None:
        return update_result("订阅已刷新，但无法读取当前运行节点，无法保证失败回滚，已保留当前运行节点",
                             "retained", retryable=True, warning=True)
    if expected_current_key is not None and not _subscription_refresh_origin_matches(
        current_node, expected_current_key, profile_id, expected_source,
    ):
        return update_result("订阅已刷新，但默认节点或订阅分组已变化，已保留当前运行节点", "skipped", warning=True)
    current_key = ""
    if current_node:
        try:
            current_key = remote_proxy.proxy_node_key(current_node)
        except Exception:
            current_key = ""
    exact_current = next(
        (
            item
            for item in candidates
            if current_key and remote_proxy.proxy_subscription_node_key(item) == current_key
        ),
        None,
    )
    if exact_current is not None:
        return reload_local_ai_proxy_verified(
            remote_proxy.format_proxy_node(exact_current.node),
            candidates,
            quality_results=quality_results,
            profile_id=profile_id,
            **({"_expected_current_key": expected_current_key} if expected_current_key is not None else {}),
            **({"_expected_source": expected_source} if expected_source is not None else {}),
        )

    automatic_candidates = remote_proxy.automatic_proxy_subscription_nodes(
        candidates,
        quality_results,
    )
    if not automatic_candidates:
        return update_result("订阅已刷新，但仅有香港节点可候选；香港仅允许手动选择，已保留当前运行节点", "retained", warning=True)
    try:
        chosen, selected_result, _results, _latencies = _select_stable_automatic_local_candidate(
            automatic_candidates,
            quality_results,
            max_candidates=10,
            exclude_keys=(current_key,),
        )
    except Exception as exc:
        return update_result(f"订阅已刷新，但候选节点隔离深测失败，已保留当前运行节点: {exc}",
                             "retained", retryable=True, warning=True)
    if chosen is None or not _prevalidated_local_candidate_matches(
        chosen.node,
        selected_result,
    ):
        return update_result("订阅已刷新，但没有候选通过 Codex 长会话网络深测，已保留当前运行节点",
                             "retained", retryable=True, warning=True)
    latest_node = _read_local_managed_proxy_node()
    try:
        latest_key = remote_proxy.proxy_node_key(latest_node) if latest_node else ""
    except Exception:
        latest_key = ""
    if not latest_key or latest_key != current_key:
        return update_result("订阅已刷新，但深测期间当前运行节点已变化，已放弃后台结果且未切换节点", "skipped", warning=True)
    return reload_local_ai_proxy_verified(
        remote_proxy.format_proxy_node(chosen.node),
        candidates,
        quality_results=quality_results,
        profile_id=profile_id,
        automatic_update=True,
        _prevalidated_result=selected_result,
        _expected_original_node=current_node,
        **({"_expected_current_key": expected_current_key} if expected_current_key is not None else {}),
        **({"_expected_source": expected_source} if expected_source is not None else {}),
    )


def refresh_running_local_service_routes_from_subscription(nodes, *, profile_id: str) -> str:
    """Commit under the operation lock, then observe without blocking edits."""
    from core import service_route_verification as verification

    snapshot = {}
    result = _reload_bound_local_service_routes(nodes, profile_id=profile_id, _snapshot=snapshot)
    targets = verification.bound_route_targets(snapshot.get("preferences", {}))
    if not targets or getattr(result, "outcome", "unknown") == "unknown":
        return result
    if getattr(result, "outcome", "unknown") != "applied":
        return verification.attach_verification(result, verification.unverified(targets, "本轮配置未变或未加载，未重复探测", warning=False))

    def still_current():
        try:
            state = _load_state()
            return (not _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set()
                    and _managed_local_proxy_is_running(state)
                    and (state.get("pid"), state.get("mixed_port")) == snapshot["identity"]
                    and _load_local_proxy_routing_preferences_strict() == snapshot["preferences"]
                    and _local_config_sha256(_managed_local_config_path(state)) == snapshot["fingerprint"])
        except Exception:
            return False

    if not snapshot.get("fingerprint") or not still_current():
        records = verification.unverified(targets, "运行配置已变化、已退出或归属未确认")
    else:
        records = verification.verify_targets(
            targets, lambda target, timeout: verification.probe_target(target, snapshot["port"], timeout),
            cancelled=_ISOLATED_MIHOMO_SHUTTING_DOWN.is_set,
        )
        if not still_current():
            records = verification.unverified(targets, "探测期间运行配置已变化，结果已作废")
    return verification.attach_verification(result, records)


def _snapshot_local_bound_routes(result, preferences, snapshot):
    if snapshot is not None:
        snapshot["preferences"] = copy.deepcopy(preferences)
        if getattr(result, "outcome", "unknown") == "applied":
            try:
                state = _load_state()
                snapshot.update(identity=(state.get("pid"), state.get("mixed_port")),
                                port=int(state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT),
                                fingerprint=_local_config_sha256(_managed_local_config_path(state)))
            except Exception:
                snapshot["fingerprint"] = ""
    return result


@_serialized_local_proxy_operation("刷新服务订阅线路")
def _reload_bound_local_service_routes(
    nodes,
    *,
    profile_id: str,
    _snapshot: dict | None = None,
) -> str:
    """Refresh a bound profile without promoting it to the global main node."""

    clean_id = str(profile_id or "").strip()
    bound_services = local_proxy_service_bindings_for_profile(clean_id)
    if not bound_services:
        return update_result("该订阅未绑定独立服务线路，已仅更新缓存", "skipped")
    candidates = tuple(
        item
        for item in (nodes or ())
        if isinstance(item, remote_proxy.ProxySubscriptionNode)
    )
    if not candidates:
        raise RuntimeError("订阅里没有可用于服务分流的节点")
    preferences = _load_local_proxy_routing_preferences_strict()
    pools = proxy_routing.node_pools(preferences)
    # Check explicit authority before changing even the subscription's default
    # selection. A vanished custom pool must leave the original live config
    # and saved primary alone; an unrelated cached node is not a substitute.
    proxy_routing.node_pool_warnings(preferences, profile_id=clean_id, active_only=True)
    pinned = proxy_routing.node_bindings(preferences)
    if all(service in pools or service in pinned for service in bound_services):
        apply_message = apply_local_proxy_routing_to_running()
        labels = "、".join(_local_proxy_service_label(item) for item in bound_services)
        return _snapshot_local_bound_routes(
            with_update_message(apply_message, f"已刷新 {labels} 的独立订阅节点池；{apply_message}"), preferences, _snapshot)
    state = remote_proxy.load_proxy_subscription_state()
    profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
    profile = profiles.get(clean_id)
    if not isinstance(profile, dict):
        raise RuntimeError("服务分流订阅在刷新期间已被删除")
    selected_key = str(profile.get("selected_node_key") or "").strip()
    selected = next(
        (
            item
            for item in candidates
            if selected_key
            and hmac.compare_digest(
                remote_proxy.proxy_subscription_node_key(item),
                selected_key,
            )
            and not str(item.node.get("dialer-proxy") or "").strip()
        ),
        None,
    )
    selection_changed = selected is None
    if selected is None:
        selected = next(
            (
                item
                for item in candidates
                if not str(item.node.get("dialer-proxy") or "").strip()
            ),
            None,
        )
    if selected is None:
        raise RuntimeError("订阅节点都依赖订阅内其他出站，无法建立独立服务线路")
    if selection_changed:
        remote_proxy.set_proxy_subscription_selected_node(
            selected.node,
            profile_id=clean_id,
        )
    try:
        apply_message = apply_local_proxy_routing_to_running()
    except Exception as exc:
        if not selection_changed:
            raise
        try:
            restored = remote_proxy.restore_proxy_subscription_selected_node(
                clean_id,
                expected_node_key=remote_proxy.proxy_node_key(selected.node),
                previous_node_key=selected_key,
                previous_node_display=str(profile.get("selected_node_display") or ""),
            )
        except Exception as rollback:
            raise RuntimeError(f"独立订阅线路更新失败: {exc}；原订阅首选回滚失败: {rollback}") from exc
        suffix = "已恢复原订阅首选" if restored else "订阅首选已被其他操作修改，未覆盖新选择"
        raise RuntimeError(f"独立订阅线路更新失败: {exc}；{suffix}") from exc
    labels = "、".join(_local_proxy_service_label(item) for item in bound_services)
    selection_note = "；原选择已失效，已改用订阅中的首个独立节点" if selection_changed else ""
    return _snapshot_local_bound_routes(
        with_update_message(apply_message, f"已刷新 {labels} 的独立订阅节点池{selection_note}；{apply_message}"), preferences, _snapshot)


def current_local_ai_proxy_node_key() -> str:
    state = _load_state()
    key = str(state.get("node_key") or "")
    if key:
        return key
    node = _read_local_managed_proxy_node()
    if not node:
        return ""
    try:
        return remote_proxy.proxy_node_key(node)
    except Exception:
        return ""


def _local_mihomo_failover_status(
    config_path: Path,
    mixed_port: int,
) -> _LocalMihomoFailoverStatus:
    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
        parsed = remote_proxy.yaml.safe_load(content)
    except Exception:
        return _LocalMihomoFailoverStatus()
    if not isinstance(parsed, dict) or remote_proxy.AI_PROXY_CONFIG_MARKER not in content:
        return _LocalMihomoFailoverStatus()
    groups = parsed.get("proxy-groups")
    group = next(
        (
            item
            for item in groups or ()
            if isinstance(item, dict) and str(item.get("name") or "").strip() == "AI-PROXY"
        ),
        None,
    )
    if not isinstance(group, dict):
        return _LocalMihomoFailoverStatus()
    raw_names = group.get("proxies")
    names = (
        [str(name or "").strip() for name in raw_names]
        if isinstance(raw_names, list)
        else []
    )
    if not names or any(not name for name in names):
        return _LocalMihomoFailoverStatus()
    candidates = len(names)
    group_type = str(group.get("type") or "").strip().casefold()
    if group_type != "fallback":
        detail = (
            f"内核自动故障切换未启用（当前仅 {candidates or 1} 个静态候选）"
            if candidates <= 1
            else f"内核自动故障切换未启用（{candidates} 个静态候选）"
        )
        return _LocalMihomoFailoverStatus(detail=detail, candidates=candidates)

    controller_port = remote_proxy.mihomo_controller_port(mixed_port)
    try:
        group_state = _read_local_mihomo_controller_json(
            controller_port,
            "/proxies/AI-PROXY",
        )
        active_name = str(group_state.get("now") or "").strip()
        active_state = (
            _read_local_mihomo_controller_json(
                controller_port,
                "/proxies/" + url_quote(active_name, safe=""),
            )
            if active_name
            else {}
        )
    except Exception:
        return _LocalMihomoFailoverStatus(
            detail=f"内核自动故障切换已配置（{candidates} 个候选），控制器健康状态暂不可读",
            candidates=candidates,
        )

    active_index = names.index(active_name) + 1 if active_name in names else 0
    active_fallback = active_index > 1
    active_label = f"当前第 {active_index} 个" if active_index else "当前候选未知"
    if not active_index:
        return _LocalMihomoFailoverStatus(
            detail=f"内核自动故障切换已配置（{candidates} 个候选），当前节点未确定，请刷新检查",
            candidates=candidates,
        )
    # Older controllers can omit testUrl. The saved group's URL can select its
    # exact extra record, but a generic record remains unknown, never False.
    health_group = {**group_state, "testUrl": group_state.get("testUrl") or group.get("url")}
    health = parse_proxy_health(health_group, active_state)
    healthy = health.target_healthy
    summary = proxy_health_summary(health)
    if healthy is True:
        suffix = f"，已切到备用节点，健康延迟 {health.delay_ms}ms" if active_fallback else f"，健康延迟 {health.delay_ms}ms"
        detail = f"内核自动故障切换已启用（{candidates} 个候选，{active_label}）{suffix}"
    elif healthy is False:
        detail = f"内核自动故障切换池健康检查失败（{candidates} 个候选，{active_label}）；{summary}"
    else:
        detail = f"内核自动故障切换已配置（{candidates} 个候选，{active_label}）；{summary}；目标健康状态未确认"
    return _LocalMihomoFailoverStatus(
        detail=detail,
        healthy=healthy,
        candidates=candidates,
        active_fallback=active_fallback,
    )


def _read_local_mihomo_controller_json(
    controller_port: int,
    path: str,
    *,
    timeout_seconds: float = 1.5,
) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(controller_port)}{path}",
        headers={"Accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(
        request,
        timeout=max(0.05, min(3.0, float(timeout_seconds or 0.0))),
    ) as response:
        status = int(getattr(response, "status", getattr(response, "code", 0)) or 0)
        if status < 200 or status >= 300:
            raise RuntimeError(f"mihomo controller HTTP {status}")
        payload = _read_bounded_response(response, max_bytes=1024 * 1024, label="mihomo 控制器")
    parsed = json.loads(payload.decode("utf-8", errors="strict"))
    if not isinstance(parsed, dict):
        raise RuntimeError("mihomo 控制器响应不是对象")
    return parsed


def _select_isolated_mihomo_route(
    controller_port: int,
    route_name: str,
    *,
    timeout_seconds: float = 1.5,
) -> None:
    """Select and verify one internal route without inheriting any proxy env."""

    timeout = max(0.1, min(3.0, float(timeout_seconds or 0.0)))
    deadline = time.monotonic() + timeout
    group_name = "API-SWITCHER-PROBE-GROUP"
    clean_route = str(route_name or "").strip()
    if not clean_route:
        raise ValueError("临时 mihomo 订阅兜底节点名称为空")
    payload = json.dumps({"name": clean_route}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        "http://127.0.0.1:"
        f"{int(controller_port)}/proxies/{url_quote(group_name, safe='')}",
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="PUT",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        status = int(getattr(response, "status", getattr(response, "code", 0)) or 0)
        if status < 200 or status >= 300:
            raise RuntimeError(f"mihomo controller route switch HTTP {status}")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("临时 mihomo 节点切换超过等待时间")
    state = _read_local_mihomo_controller_json(
        controller_port,
        f"/proxies/{url_quote(group_name, safe='')}",
        timeout_seconds=remaining,
    )
    if str(state.get("now") or "").strip() != clean_route:
        raise RuntimeError("临时 mihomo 未确认切换到指定订阅兜底节点")


def inspect_local_ai_proxy(mixed_port: int = DEFAULT_LOCAL_MIXED_PORT) -> LocalAIProxyStatus:
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or mixed_port,
        "本机代理端口",
    )
    config_path = _managed_local_config_path(state)
    pid = _read_pid()
    pid_running = _is_pid_running(pid) if pid else False
    managed_pid_running = bool(pid and pid_running and _is_managed_mihomo_pid(pid, state=state))
    port_listening = _is_port_listening(mixed_port)
    installed = config_path.exists()
    running = managed_pid_running and port_listening
    preferences = load_local_proxy_preferences()
    strict_privacy_desired = _coerce_bool(preferences.get("strict_privacy"))
    wsl_sharing_desired = _coerce_bool(preferences.get("share_to_wsl"))
    strict_config_contract = running and _managed_local_config_has_strict_privacy(config_path)
    applied_config_matches = running and _applied_local_config_matches(
        state,
        config_path,
        mixed_port,
        pid=pid,
    )
    strict_privacy_active = strict_config_contract and applied_config_matches
    failover_status = (
        _local_mihomo_failover_status(config_path, mixed_port)
        if running
        else _LocalMihomoFailoverStatus()
    )
    details = [
        _local_proxy_privacy_posture_detail(
            desired=strict_privacy_desired,
            active=strict_privacy_active,
            running=running,
            strict_config_unverified=bool(strict_config_contract and not applied_config_matches),
        )
    ]
    core_detail = _local_mihomo_core_status_detail()
    if core_detail:
        details.append(core_detail)
    if failover_status.detail:
        details.append(failover_status.detail)
    configured_service_bindings = len(preferences.get("service_profile_bindings") or {})
    active_service_routes = 0
    if installed:
        try:
            active_service_routes = _managed_service_route_count(
                config_path.read_text(encoding="utf-8", errors="replace")
            )
        except Exception:
            active_service_routes = 0
    if running and configured_service_bindings and applied_config_matches:
        if active_service_routes:
            details.append(
                f"服务订阅分流已生效: {configured_service_bindings} 项绑定，"
                f"{active_service_routes} 条独立订阅线路"
            )
        else:
            details.append(
                f"已保存 {configured_service_bindings} 项服务订阅绑定；"
                "对应内置站点或自定义目标当前未启用，因此未生成独立线路"
            )
    elif configured_service_bindings:
        details.append(
            f"已保存 {configured_service_bindings} 项服务订阅绑定；"
            + ("当前运行配置尚未应用" if running else "将在下次启动时应用")
        )
    managed_wsl = state.get("managed_wsl_proxy") if isinstance(state, dict) else None
    if wsl_sharing_desired:
        if isinstance(managed_wsl, dict) and managed_wsl.get("enabled"):
            distro = str(managed_wsl.get("distro") or "默认发行版").strip()
            mode = str(managed_wsl.get("network_mode") or "未知网络模式").strip()
            details.append(f"WSL 共享已配置: {distro}（{mode}）；完整连通性请点“测试 WSL”")
        elif running:
            details.append("WSL 共享已开启但环境入口尚未完成，请点“测试/修复 WSL”")
        else:
            details.append("WSL 共享偏好已开启，将在下次启动本机代理时配置")
    elif isinstance(managed_wsl, dict):
        details.append("检测到待回收的旧 WSL 代理入口，请停止并恢复或执行脏代理清理")
    else:
        details.append("WSL 共享未开启")
    system_proxy_endpoint = _windows_enabled_simple_loopback_proxy_endpoint()
    if system_proxy_endpoint is not None and system_proxy_endpoint[1] != mixed_port:
        external_host, external_port = system_proxy_endpoint
        availability = "端口正在监听" if _is_port_listening(external_port) else "端口连接被拒绝"
        details.append(
            f"Windows 当前用户系统代理另指向 {external_host}:{external_port}"
            f"（{availability}）；该设置不属于当前受管端口，本工具未自动修改"
        )
    stored_config_path = str(state.get("config_path") or "").strip()
    if stored_config_path and _normalize_existing_path(stored_config_path) != _normalize_existing_path(config_path):
        details.append("状态文件中的非受管配置路径已忽略")
    if pid_running and not managed_pid_running:
        details.append("pid 文件指向非本工具代理进程")
    if managed_pid_running and not port_listening:
        details.append("受管进程存在，但端口未监听")
    elif installed and port_listening and not managed_pid_running:
        details.append("端口已监听，但 pid 文件未更新或不是本工具进程")
    elif not installed and port_listening:
        details.append("默认端口被其他程序占用，本工具启动时会自动选择空闲端口")
    if managed_pid_running or port_listening:
        details.append("Windows 环境变量已指向本机代理" if _local_env_matches(mixed_port) else "Windows 环境变量未完全指向本机代理")
        details.append("Windows 系统代理已指向本机代理" if _windows_system_proxy_matches(mixed_port) else "Windows 系统代理未指向本机代理")
        vscode_status = _local_vscode_proxy_match_detail(mixed_port)
        if vscode_status:
            details.append(vscode_status)
    elif installed:
        if _local_env_matches(mixed_port):
            details.append("代理未运行，但 Windows 环境变量仍指向本机代理")
        if _windows_system_proxy_matches(mixed_port):
            details.append("代理未运行，但 Windows 系统代理仍指向本机代理")
        vscode_status = _local_vscode_proxy_match_detail(mixed_port)
        if vscode_status.startswith("VS Code 本机设置已"):
            details.append("代理未运行，但 VS Code 本机设置仍指向本机代理")
    return LocalAIProxyStatus(
        installed=installed,
        running=running,
        config_path=str(config_path),
        proxy_url=_proxy_url(mixed_port),
        detail="；".join(details),
        strict_privacy_active=strict_privacy_active,
        strict_privacy_desired=strict_privacy_desired,
        network_healthy=failover_status.healthy,
        fallback_candidates=failover_status.candidates,
        fallback_active=failover_status.active_fallback,
    )


def _managed_local_config_has_strict_privacy(config_path: Path) -> bool:
    """Validate local YAML with the shared managed strict-privacy contract."""

    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    return remote_proxy._managed_config_strict_privacy_enabled(content)


def _local_proxy_privacy_posture_detail(
    *,
    desired: bool,
    active: bool,
    running: bool,
    strict_config_unverified: bool = False,
) -> str:
    if not running:
        if desired:
            return "隐私边界: 严格隐私偏好已保存，代理未运行，待下次启动生效（非 VPN/TUN）"
        return "隐私边界: 代理未运行；兼容分流偏好已保存（非 VPN/TUN）"
    if strict_config_unverified:
        return (
            "隐私边界未确认: 磁盘配置符合严格契约，但当前受管进程缺少匹配的"
            "已应用 SHA-256/PID/端口指纹；不能确认该进程已加载此配置，请重新应用规则或重启本机代理"
        )
    if desired != active:
        if desired:
            return (
                "隐私边界漂移: 偏好要求严格隐私，但当前运行配置未通过 "
                "fail-closed/DNS/IPv6 契约校验，可能仍有 DIRECT；请重新应用规则"
            )
        return (
            "隐私边界漂移: 当前运行配置实际为严格隐私，但偏好要求兼容分流；"
            "请重新应用规则"
        )
    if active:
        return "隐私边界: 当前运行配置已验证应用层严格模式（公网 fail-closed、代理内 DoH、IPv6 已关闭；非 VPN/TUN）"
    return "隐私边界: 当前运行配置允许兼容分流/DIRECT；无法防止系统 DNS、WebRTC/UDP 或忽略代理的程序泄露"


@_serialized_local_proxy_operation("停止本机代理")
def stop_local_ai_proxy(restore_settings: bool = True) -> str:
    state = _load_state()
    mixed_port = remote_proxy._normalize_port(
        state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
        "本机代理端口",
    )
    pid = _read_pid()
    stopped = False
    skipped_unmanaged = False
    if pid and _is_pid_running(pid):
        if _is_managed_mihomo_pid(pid, state=state):
            stopped = _terminate_pid(pid)
            if not stopped:
                raise RuntimeError("本机代理进程仍在运行，已保留进程记录和代理设置，请稍后重试")
        else:
            skipped_unmanaged = True
    if restore_settings and state and not stopped and _is_port_listening(mixed_port):
        return "本机代理端口由其他进程监听，已保留代理设置和恢复记录"
    LOCAL_PROXY_PID_PATH.unlink(missing_ok=True)
    restore_errors = []
    if restore_settings:
        restore_errors = _restore_managed_settings(state, mixed_port)
    if restore_settings:
        _save_restore_retry_state(state, mixed_port, restore_errors)
    else:
        _save_state({})
    restore_suffix = f"；但恢复设置失败: {'; '.join(restore_errors)}" if restore_errors else ""
    if stopped:
        return f"本机 AI 代理已停止{restore_suffix}"
    if skipped_unmanaged:
        return f"本机 AI 代理未停止：pid 文件指向的进程不是本工具启动的代理，已跳过{restore_suffix}"
    return f"本机 AI 代理未发现运行中的受管进程{restore_suffix}"


def _local_proxy_host_is_expected_direct(
    preferences: dict,
    site_id: str,
    host: str,
) -> bool:
    """Return whether compatibility routing intends ``host`` to use DIRECT."""

    if _coerce_bool(preferences.get("strict_privacy")) or _coerce_bool(
        preferences.get("proxy_non_cn")
    ):
        return False
    builtin_sites = (
        preferences.get("builtin_sites")
        if isinstance(preferences.get("builtin_sites"), dict)
        else {}
    )
    if _coerce_bool(builtin_sites.get(site_id)):
        return False
    normalized_host = str(host or "").strip().strip(".").casefold()
    routing = _routing_options_from_preferences(preferences)
    for value in routing.get("extra_proxy_domains") or ():
        domain = str(value or "").strip().strip(".").casefold()
        while domain.startswith(("*.", "+.")):
            domain = domain[2:]
        if domain and (
            normalized_host == domain or normalized_host.endswith("." + domain)
        ):
            return False
    return True


def _probe_https_reachability(
    label: str,
    url: str,
    *,
    timeout: int = LOCAL_DIRECT_COMPATIBILITY_TIMEOUT_SECONDS,
    proxy_url: str = "",
) -> LocalAIProxyProbeResult:
    """Probe HTTPS directly or through one explicit local CONNECT proxy."""

    started = time.monotonic()
    connection = None
    try:
        target = urlparse(url)
        if (
            target.scheme.casefold() != "https"
            or not target.hostname
            or target.username is not None
            or target.password is not None
        ):
            raise ValueError("兼容性探测目标必须是无凭据的 HTTPS 地址")
        target_port = int(target.port or 443)
        request_path = target.path or "/"
        if target.query:
            request_path += "?" + target.query
        bounded_timeout = max(1, min(15, int(timeout or LOCAL_DIRECT_COMPATIBILITY_TIMEOUT_SECONDS)))
        context = ssl.create_default_context()

        if proxy_url:
            proxy = urlparse(proxy_url)
            if proxy.scheme.casefold() != "http" or not proxy.hostname or not proxy.port:
                raise ValueError("本机兼容性探测代理必须是带端口的 HTTP 地址")
            connection = http.client.HTTPSConnection(
                proxy.hostname,
                int(proxy.port),
                timeout=bounded_timeout,
                context=context,
            )
            connection.set_tunnel(target.hostname, target_port)
        else:
            connection = http.client.HTTPSConnection(
                target.hostname,
                target_port,
                timeout=bounded_timeout,
                context=context,
            )

        host_header = target.hostname if target_port == 443 else f"{target.hostname}:{target_port}"
        connection.request(
            "GET",
            request_path,
            headers={
                "Host": host_header,
                "Accept": "text/plain,*/*",
                "User-Agent": "API-Switcher/compatibility-probe",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        status = int(response.status or 0)
        response.read(1)
        return LocalAIProxyProbeResult(
            label=label,
            ok=100 <= status <= 599,
            status=status,
            elapsed_ms=_elapsed_ms(started),
        )
    except Exception as exc:
        return LocalAIProxyProbeResult(
            label=label,
            ok=False,
            detail=_network_error_summary(exc).splitlines()[0][:160],
            elapsed_ms=_elapsed_ms(started),
        )
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _probe_local_direct_compatibility(
    timeout: int = LOCAL_DIRECT_COMPATIBILITY_TIMEOUT_SECONDS,
) -> LocalProxyCompatibilityProbeResult:
    """Detect a definite regression for a site that is directly reachable.

    A failed host-direct baseline is inconclusive (normal on many mainland
    networks) and never blocks startup.  Only the stronger result -- direct
    succeeds while the same request through a route intended as DIRECT fails --
    triggers rollback.
    """

    status = inspect_local_ai_proxy()
    if not status.running:
        return LocalProxyCompatibilityProbeResult(
            "普通网站兼容性",
            checked=False,
            ok=True,
            detail="本机代理未运行，已跳过",
        )
    preferences = _load_local_proxy_routing_preferences_strict()
    direct_baseline_seen = False
    for label, site_id, host, url in LOCAL_DIRECT_COMPATIBILITY_TARGETS:
        if not _local_proxy_host_is_expected_direct(preferences, site_id, host):
            continue
        direct = _probe_https_reachability(label, url, timeout=timeout)
        if not direct.ok:
            continue
        direct_baseline_seen = True
        proxied = _probe_https_reachability(
            label,
            url,
            timeout=timeout,
            proxy_url=status.proxy_url,
        )
        if not proxied.ok:
            failure = proxied.detail or "未收到 HTTPS 响应"
            return LocalProxyCompatibilityProbeResult(
                "普通网站兼容性",
                checked=True,
                ok=False,
                detail=f"{label} 原生直连可达，但经本机代理失败（{failure}）",
            )

    if direct_baseline_seen:
        return LocalProxyCompatibilityProbeResult(
            "普通网站兼容性",
            checked=True,
            ok=True,
            detail="原生直连可达的网站经本机代理后仍可达",
        )
    return LocalProxyCompatibilityProbeResult(
        "普通网站兼容性",
        checked=False,
        ok=True,
        detail="没有可用的原生直连基线，未纳入回滚判定",
    )


def probe_local_ai_proxy(timeout: int = 8) -> str:
    status = inspect_local_ai_proxy()
    if not status.running:
        return f"{status.summary()}；代理未运行，跳过 AI 连通性探测"

    # The targets are independent.  Running them serially made one broken
    # mainland route consume ``target_count * timeout`` before fallback even
    # began.  Preserve deterministic display order while bounding the wall
    # time to roughly one target timeout.
    ordered_results: list[LocalAIProxyProbeResult | None] = [
        None for _item in LOCAL_AI_PROBE_TARGETS
    ]
    with ThreadPoolExecutor(max_workers=len(LOCAL_AI_PROBE_TARGETS)) as executor:
        futures = {
            executor.submit(
                _probe_url_through_proxy,
                status.proxy_url,
                label,
                url,
                timeout=timeout,
            ): (index, label)
            for index, (label, url) in enumerate(LOCAL_AI_PROBE_TARGETS)
        }
        for future in as_completed(futures):
            index, label = futures[future]
            try:
                ordered_results[index] = future.result()
            except Exception as exc:
                ordered_results[index] = LocalAIProxyProbeResult(
                    label=label,
                    ok=False,
                    detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:160],
                )
    results = [
        item
        if isinstance(item, LocalAIProxyProbeResult)
        else LocalAIProxyProbeResult(
            label=LOCAL_AI_PROBE_TARGETS[index][0],
            ok=False,
            detail="探测结果缺失",
        )
        for index, item in enumerate(ordered_results)
    ]
    ok_count = sum(1 for item in results if item.ok)
    details = "；".join(item.summary() for item in results)
    return f"{status.summary()}；AI 连通性 {ok_count}/{len(results)} 可达；{details}"


def _local_probe_summary_codex_ready(summary: str) -> bool:
    """Return whether both official Codex network entry paths are reachable."""

    return len(_local_probe_summary_reachable_codex_routes(summary)) == 2


def _local_probe_summary_reachable_codex_routes(summary: str) -> tuple[str, ...]:
    """Return the reachable API-key and ChatGPT Codex entry labels."""

    text = str(summary or "")
    return tuple(
        label
        for label in ("OpenAI API", "OpenAI/ChatGPT")
        if re.search(rf"(?:^|；){re.escape(label)}:\s*可达(?:\s*/|；|$)", text)
    )


def _probe_local_ai_proxy_after_failover_warmup(
    *,
    timeout: int = 6,
    warmup_seconds: float = LOCAL_PROXY_FAILOVER_WARMUP_SECONDS,
) -> tuple[str, bool]:
    """Probe once, then give an initializing fallback pool one bounded retry."""

    first = probe_local_ai_proxy(timeout=timeout)
    if remote_proxy._probe_summary_all_ok(first) or _local_probe_summary_codex_ready(first):
        return first, False

    status = inspect_local_ai_proxy()
    if not status.running or int(status.fallback_candidates or 0) <= 1:
        return first, False
    try:
        parsed_proxy = urlparse(status.proxy_url)
        mixed_port = int(parsed_proxy.port or DEFAULT_LOCAL_MIXED_PORT)
        config_path = Path(status.config_path)
    except (TypeError, ValueError):
        return first, False

    deadline = time.monotonic() + max(0.0, min(10.0, float(warmup_seconds or 0.0)))
    while time.monotonic() < deadline:
        health = _local_mihomo_failover_status(config_path, mixed_port)
        if health.healthy is not None:
            break
        time.sleep(min(0.15, max(0.001, deadline - time.monotonic())))
    return probe_local_ai_proxy(timeout=timeout), True


def measure_proxy_node_data_plane_latencies(
    nodes,
    *,
    timeout: int = 5,
    attempts: int = 2,
    max_workers: int = 4,
    progress_callback=None,
    quick: bool = False,
    cancel_event=None,
) -> dict[str, remote_proxy.ProxyNodeLatencyResult]:
    """Measure every requested node through its own disposable proxy.

    Unlike automatic AI selection, connectivity measurement never excludes a
    region or truncates to the first few candidates. In particular UDP-based
    protocols cannot be measured with a TCP connect to the server port.
    quick=True explicitly opts into independent controller URL tests in one
    bounded temporary core; the default keeps the original per-node probes.
    """
    items = {
        remote_proxy.proxy_subscription_node_key(item): item
        for item in nodes or ()
    }
    if not items:
        return {}
    attempts = max(1, min(3, int(attempts)))
    timeout = max(1, min(15, int(timeout)))
    if quick:
        return _measure_proxy_node_data_plane_batch_latencies(
            items, timeout=timeout, attempts=attempts, max_workers=max_workers,
            progress_callback=progress_callback, cancel_event=cancel_event,
        )
    results = {}

    def publish(key, result):
        results[key] = result
        if progress_callback is not None:
            try:
                progress_callback(len(results), len(items), result)
            except Exception:
                pass  # UI failures must not erase a probe's terminal result.

    def failure(key, error):
        detail = str(error).strip() or type(error).__name__
        was_cancelled = detail in {"检测已取消", "应用正在退出，检测已停止", "应用正在退出，已取消节点稳定验证"}
        if not isinstance(error, IsolatedMihomoCleanupError) and (
            _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set() or (cancel_event is not None and cancel_event.is_set())
        ):
            was_cancelled, detail = True, "检测已取消"
        return remote_proxy.ProxyNodeLatencyResult(
            key, False, detail=f"实际转发检测失败: {detail.splitlines()[0][:140]}",
            attempts=0, cancelled=was_cancelled, incomplete=not was_cancelled,
            config_rejected=not was_cancelled and isinstance(error, _IsolatedMihomoNodeConfigError),
        )

    try:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("检测已取消")
        _ensure_local_dirs()
        binary_path = _ensure_mihomo_binary()
    except Exception as exc:
        for key in items:
            publish(key, failure(key, exc))
        return results

    def measure(key, item):
        delays = []
        detail = ""
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("检测已取消")
        with _isolated_mihomo_session(binary_path, item.node) as session:
            for _attempt in range(attempts):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("检测已取消")
                if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
                    raise RuntimeError("应用正在退出，检测已停止")
                result = _probe_ai_url_through_explicit_http_proxy(
                    session.proxy_url, "HTTPS 连通性",
                    "https://www.gstatic.com/generate_204", timeout,
                )
                if result.ok:
                    delays.append(max(1, result.elapsed_ms))
                else:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("检测已取消")
                    detail = result.detail or f"HTTP {result.status}"
        ok = len(delays) == attempts
        return remote_proxy.ProxyNodeLatencyResult(
            key, ok,
            latency_ms=sorted(delays)[len(delays) // 2] if ok else None,
            detail=(
                f"HTTPS 实际转发 {len(delays)}/{attempts}；非 TCP 握手延迟"
                + (f"；{detail}" if detail else "")
            ),
            attempts=attempts,
        )

    cleanup_errors = []
    stop_launches = threading.Event()

    def guarded_measure(key, item):
        if stop_launches.is_set():
            raise RuntimeError("临时内核清理失败，已停止后续检测")
        try:
            return measure(key, item)
        except IsolatedMihomoCleanupError as exc:
            # Stop here, before this worker can take the next queued node.
            # Waiting for the main thread to collect the future is too late.
            stop_launches.set()
            cleanup_errors.append(exc)
            raise

    futures = {}
    try:
        with ThreadPoolExecutor(max_workers=min(len(items), max(1, min(4, int(max_workers))))) as executor:
            for key, item in items.items():
                try:
                    futures[executor.submit(guarded_measure, key, item)] = key
                except Exception as exc:
                    publish(key, failure(key, exc))
            for future in as_completed(futures):
                key = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = failure(key, exc)
                publish(key, result)
    except Exception as exc:
        # Executor construction/shutdown and iteration may fail independently
        # of individual probes. Preserve already completed measurements.
        for future, key in futures.items():
            if key in results or not future.done():
                continue
            try:
                result = future.result()
            except Exception as worker_exc:
                result = failure(key, worker_exc)
            publish(key, result)
        for key in items:
            if key not in results:
                publish(key, failure(key, exc))
    if cleanup_errors:
        # Progress already delivered the other nodes. Do not launch the next
        # fallback batch or AI verification after a failed teardown.
        raise cleanup_errors[0]
    return results


@dataclass(frozen=True)
class _IsolatedMihomoBatchSession:
    controller_port: int
    secret: str = field(repr=False)
    route_names: tuple[str, ...]


class IsolatedMihomoCleanupError(RuntimeError):
    """A temporary core or its private working directory could not be reclaimed."""


class _IsolatedMihomoProbeFailed(RuntimeError):
    """The controller returned current evidence of an actual failed probe."""


class _IsolatedMihomoNodeConfigError(_IsolatedMihomoStartupError):
    """Never carry the core's raw diagnostic or subscription values."""

    def __init__(self, index: int, *, unsupported_type: bool = False):
        super().__init__("当前内核不支持该节点协议，请更新内核或更换订阅格式" if unsupported_type
                         else "临时内核拒绝该节点配置，请检查协议和参数")
        self.index = index
        self.unsupported_type = unsupported_type


def _drain_mihomo_startup_output(stream, rejected, node_types):
    """Drain even verbose cores without retaining logs or blocking the child on a full pipe."""
    try:
        with stream:
            # mihomo's startup diagnostic uses a zero-based proxy index. Require
            # its exact fatal prefix; arbitrary text can include subscription data.
            matches = re.findall(
                rb'(?m)^time="[^"\r\n]{1,80}" level=fatal msg="Parse config error: proxy (0|[1-9][0-9]?): '
                rb'(?:unsupport proxy type: ([a-zA-Z0-9_-]{1,48})"\r?\n)?',
                stream.read(8192),
            )
            if len(matches) == 1:
                raw_index, protocol = matches[0]
                index = int(raw_index)
                if index < len(node_types):
                    # A bad cipher, UUID, etc. is specific to this connection.
                    # Only an exact type-level rejection can apply to its peers.
                    rejected.append(_IsolatedMihomoNodeConfigError(
                        index, unsupported_type=bool(protocol) and protocol.decode("ascii") == node_types[index],
                    ))
            del matches
            while stream.read(8192):
                pass
    except (OSError, ValueError):
        pass  # No reliable diagnostic. Use the existing individual probes.


@contextmanager
def _monitor_isolated_mihomo(process, nodes):
    """Keep the pipe drained and only attribute an error before readiness."""
    rejected = []
    reader = None

    def check_config_error(exit_code):
        if exit_code == 1 and reader is not None:
            reader.join(timeout=0.25)
            if not reader.is_alive() and rejected:
                raise rejected[0]

    try:
        output = getattr(process, "stdout", None)
        if output is not None:
            types = tuple(node.get("type") for node in nodes)
            reader = threading.Thread(
                target=_drain_mihomo_startup_output, args=(output, rejected, types),
                name="mihomo-probe-output", daemon=True,
            )
            try:
                reader.start()
            except RuntimeError:
                output.close()
                reader = None
                raise
        yield check_config_error
    finally:
        if not _terminate_isolated_mihomo_process(process):
            raise IsolatedMihomoCleanupError("临时 mihomo 无法确认已退出，凭据目录暂未删除")
        if reader is not None:
            reader.join(timeout=0.25)


def _isolated_batch_controller_request(session, path: str, *, timeout: float = 1.0):
    # http.client never inherits HTTP_PROXY, never follows redirects, and the
    # random secret also verifies that this is our disposable controller.
    connection = http.client.HTTPConnection("127.0.0.1", session.controller_port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Authorization": "Bearer " + session.secret})
        response = connection.getresponse()
        if response.status != 200:
            if response.status == 503 and "/delay?" in path:
                raise _IsolatedMihomoProbeFailed("临时内核实际转发探针失败 (HTTP 503)")
            raise RuntimeError(f"临时内核检测 HTTP {response.status}")
        body = _read_bounded_response(response, max_bytes=4096, label="临时内核检测")
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError("临时内核检测响应格式无效")
        return payload
    finally:
        connection.close()


def _probe_isolated_mihomo_batch_delay(session, route_name: str, timeout: int, *,
                                      probe_url: str = "https://www.gstatic.com/generate_204") -> int:
    if route_name not in session.route_names:
        raise ValueError("检测节点不属于本次临时内核")
    path = ("/proxies/" + url_quote(route_name, safe="") + "/delay?timeout=" + str(timeout * 1000)
            + "&expected=204&url=" + url_quote(probe_url, safe=""))
    started_at = datetime.now(timezone.utc)
    payload = _isolated_batch_controller_request(session, path, timeout=timeout + 1.0)
    delay = payload.get("delay")
    if isinstance(delay, bool) or not isinstance(delay, int) or not 0 < delay <= 65535:
        raise RuntimeError("临时内核返回无效延迟")
    # URLTest can return a positive delay even when expected=204 did not match:
    # mihomo records that failure in extra[url], not in the delay API status.
    # Verify this alias's new observation, never its generic alive/history or
    # an older successful attempt (including one from another target).
    state = _isolated_batch_controller_request(
        session, "/proxies/" + url_quote(route_name, safe=""), timeout=1.0,
    )
    extra = state.get("extra")
    specific = extra.get(probe_url) if isinstance(extra, dict) else None
    if state.get("name") != route_name or not isinstance(specific, dict):
        raise RuntimeError("临时内核缺少本节点的目标专用记录，无法确认预期 HTTP 204")
    observed_at = datetime.now(timezone.utc)
    health = parse_proxy_health({"testUrl": probe_url}, state, observed_at)
    if health.checked_at is None or not started_at <= health.checked_at <= observed_at:
        raise RuntimeError("临时内核探针记录不是本次检测结果，请重试")
    if specific.get("alive") is not True or health.target_healthy is not True:
        error_type = _IsolatedMihomoProbeFailed if specific.get("alive") is False else RuntimeError
        raise error_type("目标专用探针未通过预期 HTTP 204 验证：" + proxy_health_summary(health))
    if health.delay_ms != delay:
        raise RuntimeError("临时内核延迟与目标专用记录不一致，请重试")
    return delay


@contextmanager
def _isolated_mihomo_batch_session(binary_path: Path, proxy_nodes, *, cancel_event=None):
    """One bounded core; independent alias tests never mutate a selector or live state."""
    if not 1 <= len(proxy_nodes) <= 64:
        raise ValueError("批量临时内核仅接受 1 至 64 个独立节点")
    process = None
    probe_dir = Path(tempfile.mkdtemp(prefix="api-switcher-batch-probe-"))
    with _ISOLATED_MIHOMO_LOCK:
        _ISOLATED_MIHOMO_DIRECTORIES.add(probe_dir)
    try:
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set() or (cancel_event is not None and cancel_event.is_set()):
            raise RuntimeError("检测已取消")
        mixed_port, controller_port = _select_isolated_mihomo_ports(with_controller=True)
        nodes = []
        for index, candidate in enumerate(proxy_nodes):
            node = remote_proxy._normalize_proxy_node(candidate)
            if str(node.get("dialer-proxy") or "").strip():
                raise ValueError("依赖其他节点的代理不能单独检测")
            node["name"] = f"API-SWITCHER-BATCH-{index}"
            nodes.append(node)
        session = _IsolatedMihomoBatchSession(controller_port, uuid.uuid4().hex,
                                              tuple(node["name"] for node in nodes))
        config = {"mixed-port": mixed_port, "allow-lan": False, "bind-address": "127.0.0.1",
                  "external-controller": f"127.0.0.1:{controller_port}", "secret": session.secret,
                  "mode": "rule", "log-level": "silent", "ipv6": True,
                  "dns": {"enable": False}, "profile": {"store-selected": False},
                  "proxies": nodes, "proxy-groups": [], "rules": ["MATCH,REJECT"]}
        atomic_write_text(probe_dir / "config.yaml", remote_proxy.AI_PROXY_CONFIG_MARKER
                          + " isolated batch\n" + remote_proxy._dump_yaml(config))
        with _ISOLATED_MIHOMO_LOCK:
            if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set() or (cancel_event is not None and cancel_event.is_set()):
                raise RuntimeError("检测已取消")
            process = subprocess.Popen(
                [str(binary_path), "-d", str(probe_dir)], cwd=str(probe_dir),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _ISOLATED_MIHOMO_PROCESSES[process] = probe_dir
        with _monitor_isolated_mihomo(process, nodes) as check_config_error:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set() or (cancel_event is not None and cancel_event.is_set()):
                    raise RuntimeError("检测已取消")
                exit_code = process.poll()
                if exit_code is not None:
                    check_config_error(exit_code)
                    raise RuntimeError("批量临时 mihomo 启动失败")
                try:
                    if _is_port_listening(mixed_port):
                        _isolated_batch_controller_request(session, "/version", timeout=0.3)
                        break
                except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                    pass
                time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))
            else:
                raise RuntimeError("批量临时 mihomo 未就绪")
            yield session
    finally:
        _release_isolated_mihomo_directory(process, probe_dir)


def _measure_proxy_node_data_plane_batch_latencies(items, *, timeout, attempts, max_workers,
                                                   progress_callback, cancel_event):
    results = {}

    def cancelled():
        return _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set() or (cancel_event is not None and cancel_event.is_set())

    class FallbackCancellation:
        def is_set(self):
            # The legacy queue must also stop before opening a per-node
            # session when only the application's shutdown flag was set.
            return cancelled()

    fallback_cancel = FallbackCancellation()

    def failure(key, error, *, failed_attempt=0, config_rejected=False):
        # No controller response bodies, credentials or subscription URLs are
        # included. Connection details from normalizers are not needed here.
        detail = str(error).strip() or type(error).__name__
        was_cancelled = detail == "检测已取消"
        return remote_proxy.ProxyNodeLatencyResult(key, False, attempts=0 if was_cancelled else failed_attempt,
                                                   cancelled=was_cancelled,
                                                   incomplete=not failed_attempt and not was_cancelled,
                                                   config_rejected=config_rejected,
                                                   detail="HTTPS 快测失败: " + detail.splitlines()[0][:140])

    def publish(key, result):
        if key in results:
            return
        results[key] = replace(result, node_key=key)
        if progress_callback is not None:
            try:
                progress_callback(len(results), len(items), results[key])
            except Exception:
                pass

    def report_stopped():
        for key in items:
            if key not in results:
                publish(key, failure(key, "临时内核清理失败，已停止后续检测"))

    connections = {}
    for key, item in items.items():
        try:
            node = remote_proxy._normalize_proxy_node(item.node)
            if str(node.get("dialer-proxy") or "").strip():
                raise ValueError("依赖其他节点的代理不能单独检测")
            fingerprint = remote_proxy._proxy_node_connection_key(node)
            connections.setdefault(fingerprint, {"node": node, "keys": []})["keys"].append(key)
        except (TypeError, ValueError):
            publish(key, failure(key, "节点格式无效或依赖其他节点，无法独立检测"))
    try:
        if cancelled():
            raise RuntimeError("检测已取消")
        if not connections:
            return results
        _ensure_local_dirs()
        binary = _ensure_mihomo_binary()
    except Exception as exc:
        for key in items:
            publish(key, failure(key, exc))
        return results

    def measure(session, name, key):
        delays = []
        for _attempt in range(attempts):
            if cancelled():
                return failure(key, "检测已取消")
            try:
                delays.append(_probe_isolated_mihomo_batch_delay(session, name, timeout))
            except Exception as exc:
                return failure(
                    key, "检测已取消" if cancelled() else exc,
                    failed_attempt=_attempt + 1 if isinstance(exc, _IsolatedMihomoProbeFailed) else 0,
                )
        return remote_proxy.ProxyNodeLatencyResult(
            key, True, latency_ms=sorted(delays)[len(delays) // 2], attempts=attempts,
            detail=f"内核 HTTPS 快测 {attempts}/{attempts}；非 TCP 握手延迟，不代表 AI 服务稳定性",
        )

    # Scoped to one measurement and binary. A later run must be able to
    # recheck every protocol after the user updates their core or subscription.
    unsupported_types = {}

    def reject_connection(entry, detail):
        result = failure(entry["keys"][0], detail, config_rejected=True)
        for key in entry["keys"]:
            publish(key, result)

    def remove_unsupported(batch):
        if not unsupported_types:
            return
        remaining = []
        for entry in batch:
            detail = unsupported_types.get(entry["node"]["type"])
            if detail and not cancelled():
                reject_connection(entry, detail)
            else:
                remaining.append(entry)
        batch[:] = remaining

    @contextmanager
    def open_batch(batch):
        # Rebuild indices for the reduced list with at most three retries.
        with ExitStack() as stack:
            for retry in range(4):
                if cancelled():
                    raise RuntimeError("检测已取消")
                try:
                    session = stack.enter_context(_isolated_mihomo_batch_session(
                        binary, [entry["node"] for entry in batch], cancel_event=cancel_event,
                    ))
                except _IsolatedMihomoNodeConfigError as exc:
                    if cancelled() or type(exc.index) is not int or not 0 <= exc.index < len(batch):
                        raise
                    rejected = batch.pop(exc.index)
                    reject_connection(rejected, exc)
                    if exc.unsupported_type:
                        unsupported_types[rejected["node"]["type"]] = str(exc)
                        remove_unsupported(batch)
                    if not batch:
                        yield None
                        return
                    if retry == 3:
                        raise  # Use individual probes only for the remaining connections.
                else:
                    break
            yield session

    unique = list(connections.values())
    batch_startup_available = True
    for start in range(0, len(unique), 64):
        batch = unique[start:start + 64]
        remove_unsupported(batch)
        if not batch:
            continue
        if cancelled():
            for entry in batch:
                result = failure(entry["keys"][0], "检测已取消")
                for key in entry["keys"]:
                    publish(key, result)
            continue
        started = False
        futures = {}
        try:
            if not batch_startup_available:
                raise RuntimeError("批量临时内核存在共享启动故障，回退逐节点检测")
            with open_batch(batch) as session:
                if session is None:
                    continue
                started = True
                with ThreadPoolExecutor(max_workers=min(len(batch), max(1, min(16, int(max_workers))))) as executor:
                    for entry, name in zip(batch, session.route_names):
                        try:
                            futures[executor.submit(measure, session, name, entry["keys"][0])] = entry
                        except Exception as exc:
                            for key in entry["keys"]:
                                publish(key, failure(key, exc))
                    for future in as_completed(futures):
                        entry = futures[future]
                        try:
                            result = future.result()
                        except Exception as exc:
                            result = failure(entry["keys"][0], exc)
                        for key in entry["keys"]:
                            publish(key, result)
        except Exception as exc:
            if isinstance(exc, IsolatedMihomoCleanupError):
                # A cleanup failure must remain visible, even when probes
                # already published their results before teardown.
                report_stopped()
                raise
            if not started and not cancelled():
                # One unsupported/bad node must not prevent every valid node
                # in this batch from being tested, nor disable quick probes
                # for later independent batches. Unattributed startup and port
                # failures get one attempt per <=64-node batch, never a retry
                # loop. Suppress further batch launches only when OS evidence
                # identifies a shared executable, storage, or resource fault.
                if isinstance(exc, (FileNotFoundError, PermissionError)) or (
                    isinstance(exc, OSError) and (
                        exc.errno in {
                            errno.ENOENT, errno.EACCES, errno.EPERM, errno.ENOEXEC,
                            errno.ENOSPC, errno.EROFS, errno.EMFILE, errno.ENFILE,
                            errno.ENOMEM, errno.ENOBUFS, 10024, 10055,
                        }
                        or getattr(exc, "winerror", None) in {2, 3, 5, 8, 14, 112, 193, 1450, 10024, 10055}
                    )
                ):
                    batch_startup_available = False
                pending = [items[entry["keys"][0]] for entry in batch]
                aliases = {entry["keys"][0]: entry["keys"] for entry in batch}

                def fallback_progress(_done, _total, result):
                    for key in aliases.get(result.node_key, ()):
                        publish(key, result)

                try:
                    fallback = measure_proxy_node_data_plane_latencies(
                        pending, timeout=timeout, attempts=attempts, max_workers=min(4, max_workers),
                        cancel_event=fallback_cancel, progress_callback=fallback_progress,
                    )
                except IsolatedMihomoCleanupError:
                    report_stopped()
                    raise
                for entry in batch:
                    first = entry["keys"][0]
                    for key in entry["keys"]:
                        publish(key, fallback.get(first) or failure(key, exc))
                continue
            for future, entry in futures.items():
                if future.done():
                    try:
                        result = future.result()
                    except Exception as worker_exc:
                        result = failure(entry["keys"][0], worker_exc)
                    for key in entry["keys"]:
                        publish(key, result)
            for entry in batch:
                for key in entry["keys"]:
                    publish(key, failure(key, "检测已取消" if cancelled() else exc))
    for key in items:
        if key not in results:
            publish(key, failure(key, "临时内核未返回此节点结果"))
    return results


def select_stable_local_proxy_node(
    nodes,
    latency_results: dict[str, remote_proxy.ProxyNodeLatencyResult | dict] | None,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
    *,
    rounds: int = LOCAL_AI_STABILITY_ROUNDS,
    timeout: int = 8,
    max_candidates: int = 10,
) -> tuple[remote_proxy.ProxySubscriptionNode | None, dict[str, LocalProxyNodeStabilityResult]]:
    """Return the first TCP-reachable node that passes isolated AI stability checks.

    The probe process owns a temporary mihomo directory and loopback ports. It
    never calls the managed proxy install/reload/start paths and therefore does
    not change the user's proxy, environment, VS Code settings, state, or PID.
    """

    rounds = max(3, int(rounds or LOCAL_AI_STABILITY_ROUNDS))
    timeout = max(1, min(60, int(timeout or 8)))
    attempts = max(1, min(50, int(max_candidates or 10)))
    tcp_candidates = []
    data_plane_candidates = []
    for source_index, item in enumerate(
        remote_proxy.automatic_proxy_subscription_nodes(nodes, quality_results)
    ):
        key = remote_proxy.proxy_subscription_node_key(item)
        latency = (latency_results or {}).get(key)
        tcp_prefilter_applies = _proxy_node_uses_known_tcp_transport(item.node)
        if tcp_prefilter_applies and not remote_proxy.proxy_node_latency_ok(latency):
            continue
        quality = (quality_results or {}).get(key)
        if (
            remote_proxy.proxy_node_quality_decisive_for_ai_proxy(quality)
            and not remote_proxy.proxy_node_quality_for_ai_proxy_ok(quality)
        ):
            continue
        latency_ms = remote_proxy.proxy_node_latency_ms(latency)
        if tcp_prefilter_applies and latency_ms is not None:
            tcp_candidates.append((latency_ms, key, item))
        elif not tcp_prefilter_applies:
            data_plane_candidates.append((
                latency_ms if latency_ms is not None else 10**9 + source_index,
                key,
                item,
            ))

    tcp_candidates.sort(key=lambda value: (value[0], value[1]))
    data_plane_candidates.sort(key=lambda value: (value[0], value[1]))
    tcp_quota = attempts if not data_plane_candidates else max(1, attempts // 2)
    data_plane_quota = attempts if not tcp_candidates else max(1, attempts - tcp_quota)
    selected_tcp = tcp_candidates[:tcp_quota]
    selected_data_plane = data_plane_candidates[:data_plane_quota]
    remaining_slots = attempts - len(selected_tcp) - len(selected_data_plane)
    if remaining_slots > 0:
        selected_tcp.extend(tcp_candidates[len(selected_tcp):][:remaining_slots])
        remaining_slots = attempts - len(selected_tcp) - len(selected_data_plane)
    if remaining_slots > 0:
        selected_data_plane.extend(
            data_plane_candidates[len(selected_data_plane):][:remaining_slots]
        )
    candidates = [item for _latency, _key, item in selected_tcp]
    candidates.extend(item for _index, _key, item in selected_data_plane)

    results: dict[str, LocalProxyNodeStabilityResult] = {}
    if not candidates:
        return None, results

    _ensure_local_dirs()
    binary_path = _ensure_mihomo_binary()
    for item in candidates:
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
            break
        key = remote_proxy.proxy_subscription_node_key(item)
        try:
            with _isolated_mihomo_session(binary_path, item.node) as session:
                result = _probe_local_proxy_node_stability(
                    session.proxy_url,
                    key,
                    rounds=rounds,
                    timeout=timeout,
                )
        except IsolatedMihomoCleanupError:
            raise
        except Exception as exc:
            result = LocalProxyNodeStabilityResult(
                node_key=key,
                stable=False,
                total_attempts=rounds * len(LOCAL_AI_STABILITY_TARGETS),
                detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:240],
            )
        results[key] = result
    def passed_short_probe(result: LocalProxyNodeStabilityResult | None) -> bool:
        # ``stable`` was the short-probe flag before the deep gate existed.
        # Accept that shape as input for compatibility, but always replace it
        # with the final short + deep verdict below before returning a node.
        return bool(result and (result.short_stable or result.stable))

    short_stable_candidates = [
        item
        for item in candidates
        if passed_short_probe(results.get(remote_proxy.proxy_subscription_node_key(item)))
    ]
    if not short_stable_candidates:
        return None, results

    def short_stable_sort_key(item):
        key = remote_proxy.proxy_subscription_node_key(item)
        result = results[key]
        tcp_latency = remote_proxy.proxy_node_latency_ms((latency_results or {}).get(key))
        application_latency = result.application_latency_ms
        return (
            application_latency if application_latency is not None else 10**9,
            tcp_latency if tcp_latency is not None else 10**9,
            key,
        )

    ranked_short_stable = sorted(short_stable_candidates, key=short_stable_sort_key)
    for item in ranked_short_stable[:LOCAL_PROXY_DEEP_PROBE_MAX_CANDIDATES]:
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
            break
        key = remote_proxy.proxy_subscription_node_key(item)
        try:
            with _isolated_mihomo_session(binary_path, item.node) as session:
                deep = _probe_local_proxy_node_deep_transport(
                    session.proxy_url,
                    timeout=timeout,
                )
        except IsolatedMihomoCleanupError:
            raise
        except Exception as exc:
            deep = LocalProxyDeepTransportProbeResult(
                ok=False,
                transfer_attempts=0,
                detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:240],
            )
        previous = results[key]
        deep_detail = deep.detail or "Codex 长会话网络近似未通过"
        short_probe_ok = passed_short_probe(previous)
        results[key] = replace(
            previous,
            stable=bool(short_probe_ok and deep.ok),
            short_stable=short_probe_ok,
            codex_compact_ok=deep.codex_compact_ok,
            codex_compact_successes=deep.codex_compact_successes,
            codex_compact_attempts=deep.codex_compact_attempts,
            codex_compact_median_ms=deep.codex_compact_elapsed_ms,
            codex_compact_jitter_ms=None,
            codex_compact_detail=deep.codex_compact_detail,
            deep_transport_ok=deep.transfer_ok,
            deep_transport_successes=deep.transfer_successes,
            deep_transport_attempts=deep.transfer_attempts,
            deep_download_bytes=deep.downloaded_bytes,
            deep_upload_bytes=deep.uploaded_bytes,
            deep_transport_median_ms=deep.median_ms,
            deep_transport_detail=deep.detail,
            detail=(
                f"{previous.detail}；{deep_detail}"
                if previous.detail
                else deep_detail
            )[:900],
        )
        if results[key].stable:
            return item, results
    return None, results


def _proxy_node_uses_known_tcp_transport(node: dict) -> bool:
    try:
        node_type = str(remote_proxy._normalize_proxy_node(node).get("type") or "").casefold()
    except Exception:
        return False
    return node_type in LOCAL_PROXY_TCP_PREFILTER_TYPES


def _probe_local_proxy_node_stability(
    proxy_url: str,
    node_key: str,
    *,
    rounds: int = LOCAL_AI_STABILITY_ROUNDS,
    timeout: int = 8,
) -> LocalProxyNodeStabilityResult:
    rounds = max(3, int(rounds or LOCAL_AI_STABILITY_ROUNDS))
    service_successes = {label: 0 for label, _url in LOCAL_AI_STABILITY_TARGETS}
    exit_countries: list[str] = []
    openai_elapsed_ms: list[int] = []
    failure_details: list[str] = []

    for _round in range(rounds):
        with ThreadPoolExecutor(max_workers=len(LOCAL_AI_STABILITY_TARGETS)) as executor:
            futures = {
                executor.submit(
                    _probe_ai_url_through_explicit_http_proxy,
                    proxy_url,
                    label,
                    url,
                    timeout,
                ): label
                for label, url in LOCAL_AI_STABILITY_TARGETS
            }
            for future in as_completed(futures):
                label = futures[future]
                try:
                    probe = future.result()
                except Exception as exc:
                    probe = LocalAIProxyProbeResult(label, False, detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:120])
                if probe.ok:
                    service_successes[label] += 1
                    if label == "OpenAI API":
                        openai_elapsed_ms.append(max(0, int(probe.elapsed_ms or 0)))
                elif len(failure_details) < 4:
                    failure_details.append(probe.summary())
                if probe.exit_country:
                    exit_countries.append(probe.exit_country)

    total_successes = sum(service_successes.values())
    total_attempts = rounds * len(LOCAL_AI_STABILITY_TARGETS)
    openai_successes = service_successes.get("OpenAI API", 0)
    hong_kong_country = next(
        (country for country in exit_countries if remote_proxy.proxy_region_is_hong_kong(country)),
        "",
    )
    exit_country = hong_kong_country or next((country for country in exit_countries if country), "")
    hong_kong_exit = bool(hong_kong_country)
    ordered_openai_elapsed = sorted(openai_elapsed_ms)
    application_latency_ms = (
        ordered_openai_elapsed[len(ordered_openai_elapsed) // 2]
        if ordered_openai_elapsed
        else None
    )
    min_total = max(
        LOCAL_AI_STABILITY_MIN_TOTAL_SUCCESSES,
        total_attempts - 1,
    )
    min_per_service = max(
        LOCAL_AI_STABILITY_MIN_SERVICE_SUCCESSES,
        rounds - 1,
    )
    ai_stable = (
        openai_successes == rounds
        and all(count >= min_per_service for count in service_successes.values())
        and total_successes >= min_total
        and not hong_kong_exit
    )
    stable = False
    if hong_kong_exit:
        detail = f"ChatGPT 实际出口为香港（loc={exit_country}），禁止自动选择"
    elif ai_stable:
        detail = "OpenAI API 全轮通过，各 AI 服务达到短探针稳定阈值"
    else:
        counts = "，".join(f"{label} {count}/{rounds}" for label, count in service_successes.items())
        detail = f"{counts}；总计 {total_successes}/{total_attempts}"
        if failure_details:
            detail += "；" + "；".join(failure_details)
    return LocalProxyNodeStabilityResult(
        node_key=node_key,
        stable=stable,
        short_stable=ai_stable,
        service_successes=service_successes,
        total_successes=total_successes,
        total_attempts=total_attempts,
        openai_successes=openai_successes,
        exit_country=exit_country,
        application_latency_ms=application_latency_ms,
        detail=detail[:900],
    )


def _probe_codex_compact_transport_quality(
    proxy_url: str,
    *,
    timeout: int = 8,
    attempts: int = LOCAL_CODEX_COMPACT_PROBE_ATTEMPTS,
    payload_bytes: int = LOCAL_CODEX_COMPACT_PROBE_PAYLOAD_BYTES,
) -> CodexCompactTransportProbeResult:
    """Preflight the official compact path with fixed unauthenticated JSON.

    The request carries fixed filler only and deliberately omits Authorization,
    so it cannot run a real account compact operation or incur model usage.
    """

    attempts = max(1, min(3, int(attempts or LOCAL_CODEX_COMPACT_PROBE_ATTEMPTS)))
    payload_bytes = max(64 * 1024, min(1024 * 1024, int(payload_bytes or 0)))
    prefix = (
        b'{"model":"api-switcher-network-probe-no-model",'
        b'"input":[{"role":"user","content":"'
    )
    suffix = b'"}]}'
    if payload_bytes <= len(prefix) + len(suffix):
        raise ValueError("Codex 路径预检请求体过小")
    payload = prefix + (b"x" * (payload_bytes - len(prefix) - len(suffix))) + suffix
    elapsed_values = []
    failure_details = []
    started_attempts = 0
    for _attempt in range(attempts):
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
            failure_details.append("应用正在退出，已取消 compact 路径预检")
            break
        started_attempts += 1
        probe = _post_unauthenticated_json_through_explicit_http_proxy(
            proxy_url,
            LOCAL_CODEX_COMPACT_PROBE_URL,
            payload,
            timeout=timeout,
        )
        if probe.ok:
            elapsed_values.append(max(0, int(probe.elapsed_ms or 0)))
        elif len(failure_details) < 3:
            failure_details.append(probe.detail or f"HTTP {probe.status or '无状态'}")

    ordered = sorted(elapsed_values)
    median_ms = ordered[len(ordered) // 2] if ordered else None
    jitter_ms = ordered[-1] - ordered[0] if len(ordered) > 1 else None
    ok = len(ordered) == attempts
    size_kib = payload_bytes // 1024
    if ok:
        detail = (
            f"官方 compact 路径无认证 {size_kib}KiB 预检 "
            f"{attempts}/{attempts} 收到完整结构化 401，中位 {median_ms}ms；"
            "未使用账号或执行真实 compact"
        )
    elif not started_attempts:
        detail = "应用正在退出，未执行 compact 路径预检"
    else:
        detail = f"官方 compact 路径无认证预检仅 {len(ordered)}/{attempts} 完整返回"
        if failure_details:
            detail += "；" + "；".join(failure_details)
    return CodexCompactTransportProbeResult(
        ok=ok,
        successes=len(ordered),
        attempts=started_attempts,
        median_ms=median_ms,
        jitter_ms=jitter_ms,
        detail=detail[:700],
    )


def _probe_local_proxy_node_deep_transport(
    proxy_url: str,
    *,
    timeout: int = 8,
    rounds: int = LOCAL_PROXY_DEEP_PROBE_ROUNDS,
    transfer_probe=None,
    compact_probe=None,
) -> LocalProxyDeepTransportProbeResult:
    """Run bounded public transfer checks plus an unauthenticated compact preflight."""

    rounds = max(2, min(3, int(rounds or LOCAL_PROXY_DEEP_PROBE_ROUNDS)))
    transfer_probe = transfer_probe or _probe_cloudflare_transfer_round
    compact_probe = compact_probe or _probe_codex_compact_transport_quality
    transfer_results = []
    for _round in range(rounds):
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
            break
        try:
            result = transfer_probe(proxy_url, timeout=timeout)
        except Exception as exc:
            result = LocalProxyTransferRoundResult(
                ok=False,
                detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:200],
            )
        transfer_results.append(result)

    successes = sum(1 for result in transfer_results if result.ok)
    downloaded_bytes = sum(max(0, int(result.downloaded_bytes or 0)) for result in transfer_results)
    uploaded_bytes = sum(max(0, int(result.uploaded_bytes or 0)) for result in transfer_results)
    elapsed_values = sorted(
        max(0, int(result.elapsed_ms or 0))
        for result in transfer_results
        if result.ok
    )
    median_ms = elapsed_values[len(elapsed_values) // 2] if elapsed_values else None
    jitter_ms = elapsed_values[-1] - elapsed_values[0] if len(elapsed_values) > 1 else None
    transfer_ok = (
        successes == rounds
        and downloaded_bytes == rounds * LOCAL_PROXY_DEEP_DOWNLOAD_BYTES
        and uploaded_bytes == rounds * LOCAL_PROXY_DEEP_UPLOAD_BYTES
    )
    compact = CodexCompactTransportProbeResult(
        ok=False,
        successes=0,
        attempts=0,
        detail=("应用正在退出，未执行 compact 路径预检" if transfer_ok
                else "大文件传输不完整，未执行 compact 路径预检"),
    )
    if transfer_ok and not _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
        try:
            compact = compact_probe(
                proxy_url,
                timeout=timeout,
                attempts=LOCAL_CODEX_COMPACT_PROBE_ATTEMPTS,
                payload_bytes=LOCAL_CODEX_COMPACT_PROBE_PAYLOAD_BYTES,
            )
        except Exception as exc:
            compact = CodexCompactTransportProbeResult(
                ok=False,
                successes=0,
                attempts=1,
                detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:200],
            )

    failed_details = [result.detail for result in transfer_results if not result.ok and result.detail]
    if len(transfer_results) < rounds:
        failed_details.insert(0, "应用正在退出，已取消深度传输验证")
    if transfer_ok and compact.ok:
        detail = (
            f"Codex 长会话网络近似通过：{rounds}/{rounds} 轮 "
            f"1MiB 下载 + 512KiB 上传完整，传输中位 {median_ms}ms；"
            f"{compact.detail}"
        )
    elif not transfer_ok:
        detail = (
            f"Codex 长会话网络近似失败：完整传输 {successes}/{rounds} 轮，"
            f"下载 {downloaded_bytes}/{rounds * LOCAL_PROXY_DEEP_DOWNLOAD_BYTES} 字节，"
            f"上传 {uploaded_bytes}/{rounds * LOCAL_PROXY_DEEP_UPLOAD_BYTES} 字节"
        )
        if failed_details:
            detail += "；" + "；".join(failed_details[:2])
    elif not compact.attempts:
        detail = f"{rounds}/{rounds} 轮大文件传输完整，{compact.detail}"
    else:
        detail = (
            f"{rounds}/{rounds} 轮大文件传输完整，但官方 compact 路径预检失败；"
            f"{compact.detail}"
        )
    return LocalProxyDeepTransportProbeResult(
        ok=bool(transfer_ok and compact.ok),
        transfer_ok=transfer_ok,
        transfer_successes=successes,
        transfer_attempts=len(transfer_results),
        downloaded_bytes=downloaded_bytes,
        uploaded_bytes=uploaded_bytes,
        median_ms=median_ms,
        jitter_ms=jitter_ms,
        codex_compact_ok=compact.ok,
        codex_compact_attempts=compact.attempts,
        codex_compact_successes=compact.successes,
        codex_compact_elapsed_ms=compact.median_ms,
        codex_compact_detail=compact.detail,
        detail=detail[:900],
    )


def _probe_cloudflare_transfer_round(
    proxy_url: str,
    *,
    timeout: int = 8,
) -> LocalProxyTransferRoundResult:
    started = time.monotonic()
    if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
        return LocalProxyTransferRoundResult(
            ok=False,
            detail="应用正在退出，已取消深度传输验证",
        )
    download_ok, downloaded, download_detail = _download_exact_bytes_through_explicit_http_proxy(
        proxy_url,
        LOCAL_PROXY_DEEP_DOWNLOAD_URL,
        LOCAL_PROXY_DEEP_DOWNLOAD_BYTES,
        timeout=timeout,
    )
    if not download_ok:
        return LocalProxyTransferRoundResult(
            ok=False,
            downloaded_bytes=downloaded,
            elapsed_ms=_elapsed_ms(started),
            detail=f"下载不完整: {download_detail}",
        )
    upload_ok, uploaded, upload_detail = _upload_exact_bytes_through_explicit_http_proxy(
        proxy_url,
        LOCAL_PROXY_DEEP_UPLOAD_URL,
        LOCAL_PROXY_DEEP_UPLOAD_BYTES,
        timeout=timeout,
    )
    return LocalProxyTransferRoundResult(
        ok=bool(download_ok and upload_ok),
        downloaded_bytes=downloaded,
        uploaded_bytes=uploaded,
        elapsed_ms=_elapsed_ms(started),
        detail=(
            f"下载 {downloaded} 字节；{upload_detail}"
            if upload_ok
            else f"上传不完整: {upload_detail}"
        ),
    )


@contextmanager
def _reserve_local_mihomo_ports(
    mixed_port: int = 0, controller_port: int | None = None, *, mixed_host: str = "127.0.0.1",
):
    """Temporarily reserve every listener needed by a local mihomo instance.

    The mixed listener needs both TCP and UDP on the same port. On Windows an
    ordinary UDP bind can share an occupied port, so probe exclusive ownership.
    Each socket is tracked before setup/bind so failed acquisition cannot leak.
    """
    with ExitStack() as sockets:
        def reserve(kind, port, host):
            sock = socket.socket(socket.AF_INET, kind)
            sockets.callback(sock.close)
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, int(port)))
            return int(sock.getsockname()[1])

        mixed = reserve(socket.SOCK_STREAM, mixed_port, mixed_host)
        reserve(socket.SOCK_DGRAM, mixed, mixed_host)
        controller = reserve(socket.SOCK_STREAM, controller_port, "127.0.0.1") if controller_port is not None else None
        yield mixed, controller


def _select_isolated_mihomo_ports(*, with_controller: bool = False) -> tuple[int, int | None]:
    last_error = None
    for _attempt in range(30):
        try:
            with _reserve_local_mihomo_ports(controller_port=0 if with_controller else None) as ports:
                return ports
        except OSError as exc:
            last_error = exc
    raise RuntimeError("无法为临时 mihomo 找到空闲的 TCP/UDP 端口，请稍后重试") from last_error


@contextmanager
def _isolated_mihomo_session(
    binary_path: Path,
    proxy_node: dict,
    *,
    fallback_proxy_nodes: tuple[dict, ...] | list[dict] | None = None,
    startup_timeout_seconds: float = 3.0,
):
    """Run a bounded node pool in a disposable mihomo instance without managed state."""

    process = None
    startup_deadline = time.monotonic() + max(0.05, min(3.0, float(startup_timeout_seconds or 0.0)))
    subscription_recovery = fallback_proxy_nodes is not None
    probe_dir = Path(tempfile.mkdtemp(prefix="api-switcher-node-probe-"))
    with _ISOLATED_MIHOMO_LOCK:
        _ISOLATED_MIHOMO_DIRECTORIES.add(probe_dir)
    try:
        if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
            raise RuntimeError("应用正在退出，已取消节点稳定验证")
        mixed_port, controller_port = _select_isolated_mihomo_ports(with_controller=subscription_recovery)

        try:
            config = _build_isolated_mihomo_probe_config(
                proxy_node,
                mixed_port,
                fallback_proxy_nodes=fallback_proxy_nodes,
                controller_port=controller_port,
            )
        except (TypeError, ValueError) as exc:
            raise _IsolatedMihomoStartupError("临时 mihomo 节点配置无效") from exc
        parsed_config = remote_proxy.yaml.safe_load(config)
        groups = parsed_config.get("proxy-groups") if isinstance(parsed_config, dict) else None
        group = groups[0] if isinstance(groups, list) and groups else {}
        raw_route_names = group.get("proxies") if isinstance(group, dict) else None
        route_names = tuple(
            str(name or "").strip()
            for name in (raw_route_names if isinstance(raw_route_names, list) else ())
            if str(name or "").strip()
        )
        if not route_names:
            raise _IsolatedMihomoStartupError("临时 mihomo 配置没有可用节点")
        config_path = probe_dir / "config.yaml"
        atomic_write_text(config_path, config)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with _ISOLATED_MIHOMO_LOCK:
            if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
                raise RuntimeError("应用正在退出，已取消节点稳定验证")
            if time.monotonic() >= startup_deadline:
                raise _IsolatedMihomoStartupError("临时 mihomo 配置准备超过等待时间")
            process = subprocess.Popen(
                [str(binary_path), "-d", str(probe_dir)],
                cwd=str(probe_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if subscription_recovery else subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            _ISOLATED_MIHOMO_PROCESSES[process] = probe_dir
        with _monitor_isolated_mihomo(process, parsed_config.get("proxies", ())) as check_config_error:
            while time.monotonic() < startup_deadline:
                exit_code = process.poll()
                if exit_code is not None:
                    check_config_error(exit_code)
                    raise _IsolatedMihomoStartupError("临时 mihomo 启动失败")
                listening_ports = (
                    (mixed_port, controller_port)
                    if controller_port is not None
                    else (mixed_port,)
                )
                if all(_is_port_listening(port) for port in listening_ports):
                    break
                time.sleep(min(0.1, max(0.001, startup_deadline - time.monotonic())))
            else:
                raise _IsolatedMihomoStartupError("临时 mihomo 启动后未监听")
            yield _IsolatedMihomoSession(
                proxy_url=_proxy_url(mixed_port),
                config_path=config_path,
                mixed_port=mixed_port,
                process=process,
                controller_port=controller_port,
                route_names=route_names,
            )
    finally:
        _release_isolated_mihomo_directory(process, probe_dir)


def _build_isolated_mihomo_probe_config(
    proxy_node: dict,
    mixed_port: int,
    *,
    fallback_proxy_nodes: tuple[dict, ...] | list[dict] | None = None,
    controller_port: int | None = None,
) -> str:
    subscription_recovery = fallback_proxy_nodes is not None
    candidates = [proxy_node, *(fallback_proxy_nodes or ())]
    # Subscription display names share mihomo's outbound namespace with
    # built-ins such as DIRECT/REJECT/PASS.  A node carrying one of those
    # names must never make the isolated quality gate test the built-in
    # outbound instead of the candidate itself.
    nodes = []
    names = []
    seen = set()
    for candidate in candidates[: remote_proxy.AI_PROXY_FALLBACK_MAX_NODES]:
        try:
            node = remote_proxy._normalize_proxy_node(candidate)
            connection_key = remote_proxy._proxy_node_connection_key(node)
        except (TypeError, ValueError):
            continue
        if str(node.get("dialer-proxy") or "").strip() or connection_key in seen:
            continue
        proxy_name = (
            "API-SWITCHER-PROBE-NODE"
            if not nodes
            else f"API-SWITCHER-PROBE-NODE-{len(nodes) + 1}"
        )
        node["name"] = proxy_name
        nodes.append(node)
        names.append(proxy_name)
        seen.add(connection_key)
    if not nodes:
        raise ValueError("隔离代理至少需要一个独立节点")
    group_name = "API-SWITCHER-PROBE-GROUP"
    group = {
        "name": group_name,
        "type": "select",
        "proxies": names,
    }
    config = {
        "mixed-port": int(mixed_port),
        "allow-lan": False,
        "bind-address": "127.0.0.1",
        "mode": "rule",
        "log-level": "silent",
        "ipv6": not subscription_recovery,
        "proxies": nodes,
        "proxy-groups": [group],
        "rules": [f"MATCH,{group_name}"],
    }
    if subscription_recovery:
        resolved_controller_port = (
            int(controller_port)
            if controller_port is not None
            else remote_proxy.mihomo_controller_port(mixed_port)
        )
        config["external-controller"] = f"127.0.0.1:{resolved_controller_port}"
        # Subscription recovery must not fall back to plaintext/system DNS in
        # strict privacy mode. The encrypted resolver requests themselves are
        # covered by the MATCH rule and therefore use the selected isolated
        # node. A deterministic select group lets the caller try every bounded
        # existing route instead of trusting an unrelated health-check URL to
        # predict access to this particular subscription provider.
        config["dns"] = remote_proxy._strict_privacy_dns_config(group_name)
    return remote_proxy.AI_PROXY_CONFIG_MARKER + " isolated\n" + remote_proxy._dump_yaml(config)


def _terminate_isolated_mihomo_process(process, *, timeout_seconds: float = 2.0) -> bool:
    if process is None or process.poll() is not None:
        return True
    try:
        process.terminate()
        process.wait(timeout=max(0.1, float(timeout_seconds)))
    except Exception:
        try:
            process.kill()
            process.wait(timeout=max(0.1, min(1.0, float(timeout_seconds))))
        except Exception:
            return False
    return process.poll() is not None


def _remove_isolated_mihomo_directory(directory: Path, *, attempts: int = 3) -> bool:
    """Remove a credential-bearing temp directory without hiding failures."""

    try:
        attempt_count = max(1, int(attempts or 1))
    except (TypeError, ValueError):
        attempt_count = 3
    for attempt in range(attempt_count):
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < attempt_count:
                time.sleep(0.05)
                continue
        if not directory.exists():
            return True
    return not directory.exists()


def _release_isolated_mihomo_directory(process, directory: Path) -> None:
    with _ISOLATED_MIHOMO_LOCK:
        if process is not None:
            if process.poll() is None:
                return  # Shutdown will retry termination before touching this directory.
            _ISOLATED_MIHOMO_PROCESSES.pop(process, None)
    if not _remove_isolated_mihomo_directory(directory):
        raise IsolatedMihomoCleanupError("临时 mihomo 已退出，但凭据目录清理失败；应用退出时会再次清理")
    with _ISOLATED_MIHOMO_LOCK:
        _ISOLATED_MIHOMO_DIRECTORIES.discard(directory)


def cleanup_isolated_mihomo_sessions_for_shutdown() -> None:
    """Cancel future probe candidates and synchronously reap disposable mihomo."""

    with _ISOLATED_MIHOMO_LOCK:
        _ISOLATED_MIHOMO_SHUTTING_DOWN.set()
        processes = dict(_ISOLATED_MIHOMO_PROCESSES)
        directories = tuple(_ISOLATED_MIHOMO_DIRECTORIES)
    for process in processes:
        _terminate_isolated_mihomo_process(process, timeout_seconds=1.5)
    # One stuck process must not retain other sessions' credential files.
    active_dirs = {directory for process, directory in processes.items() if process.poll() is None}
    removed_directories = {
        directory
        for directory in directories
        if directory not in active_dirs and _remove_isolated_mihomo_directory(directory)
    }
    with _ISOLATED_MIHOMO_LOCK:
        for process in processes:
            if process.poll() is not None:
                _ISOLATED_MIHOMO_PROCESSES.pop(process, None)
        _ISOLATED_MIHOMO_DIRECTORIES.difference_update(removed_directories)
        missing_directories = {
            directory
            for directory in _ISOLATED_MIHOMO_DIRECTORIES
            if not directory.exists()
        }
        _ISOLATED_MIHOMO_DIRECTORIES.difference_update(missing_directories)


atexit.register(cleanup_isolated_mihomo_sessions_for_shutdown)


def _ensure_local_dirs() -> None:
    LOCAL_PROXY_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_PROXY_BIN_DIR.mkdir(parents=True, exist_ok=True)


def _local_proxy_preferences_signature() -> tuple[str, int | None, int | None]:
    path_key = str(LOCAL_PROXY_PREFS_PATH.resolve(strict=False))
    try:
        stat = LOCAL_PROXY_PREFS_PATH.stat()
        return (path_key, int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return (path_key, None, None)


def _cache_local_proxy_preferences(
    preferences: dict,
    signature: tuple[str, int | None, int | None] | None = None,
) -> None:
    global _LOCAL_PROXY_PREFS_CACHE, _LOCAL_PROXY_PREFS_CACHE_SIGNATURE
    _LOCAL_PROXY_PREFS_CACHE = copy.deepcopy(preferences)
    _LOCAL_PROXY_PREFS_CACHE_SIGNATURE = signature or _local_proxy_preferences_signature()


def _local_proxy_state_signature() -> tuple[str, int | None, int | None, str]:
    path_key = str(LOCAL_PROXY_STATE_PATH.resolve(strict=False))
    try:
        stat = LOCAL_PROXY_STATE_PATH.stat()
        digest = hashlib.sha256(LOCAL_PROXY_STATE_PATH.read_bytes()).hexdigest()
        return (path_key, int(stat.st_mtime_ns), int(stat.st_size), digest)
    except OSError:
        return (path_key, None, None, "")


def _cache_local_proxy_state(
    state: dict,
    signature: tuple[str, int | None, int | None, str] | None = None,
) -> None:
    global _LOCAL_PROXY_STATE_CACHE, _LOCAL_PROXY_STATE_CACHE_SIGNATURE
    _LOCAL_PROXY_STATE_CACHE = copy.deepcopy(state)
    _LOCAL_PROXY_STATE_CACHE_SIGNATURE = signature or _local_proxy_state_signature()


def _normalize_local_proxy_preferences(data: dict | None) -> dict:
    raw = data if isinstance(data, dict) else {}
    builtin_sites = {}
    raw_sites = raw.get("builtin_sites")
    if isinstance(raw_sites, dict):
        for site_id, enabled in raw_sites.items():
            site_key = str(site_id or "").strip()
            if site_key in LOCAL_PROXY_BUILTIN_SITE_IDS:
                builtin_sites[site_key] = _coerce_bool(enabled)

    custom_targets = []
    seen_custom = set()
    raw_targets = raw.get("custom_targets")
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if not isinstance(item, dict):
                continue
            try:
                normalized = normalize_proxy_target(str(item.get("value") or item.get("target") or ""))
            except ValueError:
                continue
            key = (normalized["kind"], normalized["value"].casefold())
            if key in seen_custom:
                continue
            seen_custom.add(key)
            custom_targets.append({
                "id": str(item.get("id") or uuid.uuid4().hex),
                "target": normalized["target"],
                "kind": normalized["kind"],
                "value": normalized["value"],
                "enabled": _coerce_bool(item.get("enabled"), True),
                "created_at": str(item.get("created_at") or remote_proxy._now_iso()),
            })

    last_node = raw.get("last_node") if isinstance(raw.get("last_node"), dict) else None
    if last_node:
        try:
            last_node = remote_proxy._normalize_proxy_node(last_node)
        except Exception:
            last_node = None

    service_profile_bindings = {}
    raw_bindings = raw.get("service_profile_bindings")
    if isinstance(raw_bindings, dict):
        for raw_service_id, raw_profile_id in raw_bindings.items():
            service_id = str(raw_service_id or "").strip()
            profile_id = (
                str(raw_profile_id or "").strip()
                if isinstance(raw_profile_id, str)
                else ""
            )
            if (
                service_id in proxy_routing.service_ids(raw)
                and profile_id
                and len(profile_id) <= 64
                and not any(ord(char) < 32 for char in profile_id)
            ):
                service_profile_bindings[service_id] = profile_id

    return {
        "start_on_login": _coerce_bool(raw.get("start_on_login")),
        "keep_running_on_exit": _coerce_bool(raw.get("keep_running_on_exit"), True),
        "share_to_wsl": _coerce_bool(raw.get("share_to_wsl")),
        "proxy_non_cn": _coerce_bool(raw.get("proxy_non_cn")),
        "strict_privacy": _coerce_bool(raw.get("strict_privacy")),
        "builtin_sites": builtin_sites,
        "custom_targets": custom_targets,
        "service_profile_bindings": service_profile_bindings,
        "service_node_bindings": proxy_routing.node_bindings(raw, strict=False),
        "service_node_pools": proxy_routing.node_pools(raw),
        "service_route_modes": proxy_routing.route_modes(raw),
        "last_node": last_node,
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _coerce_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        return default
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _extract_host_from_target(raw: str) -> str:
    text = raw.strip()
    parsed = urlparse(text if "://" in text else f"//{text}", scheme="https")
    host = parsed.hostname
    if host:
        return host
    host_part = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if host_part.count(":") == 1:
        host_part = host_part.rsplit(":", 1)[0]
    return host_part.strip("[]")


def _normalize_domain_target(host: str) -> str:
    domain = str(host or "").strip().strip(".").lower()
    if domain.startswith("*."):
        domain = domain[2:]
    if not domain:
        raise ValueError("没有识别到有效网址")
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("网址包含无法识别的字符") from exc
    if not LOCAL_PROXY_DOMAIN_PATTERN.match(domain):
        raise ValueError("网址格式不正确，请输入类似 youtube.com 或 https://youtube.com")
    return domain


def _routing_options_from_preferences(preferences: dict | None = None) -> dict:
    if preferences is None:
        preferences = _load_local_proxy_routing_preferences_strict()
    domains = []
    ip_cidrs = []
    builtin_sites = preferences.get("builtin_sites") if isinstance(preferences.get("builtin_sites"), dict) else {}
    for site in LOCAL_PROXY_BUILTIN_SITES:
        if builtin_sites.get(str(site["id"])):
            domains.extend(str(target) for target in site.get("targets") or ())
    for entry in preferences.get("custom_targets") or []:
        if not isinstance(entry, dict) or not _coerce_bool(entry.get("enabled"), True):
            continue
        if entry.get("kind") == "ip-cidr":
            ip_cidrs.append(str(entry.get("value") or ""))
        elif entry.get("kind") == "domain":
            domains.append(str(entry.get("value") or ""))
    return {
        "extra_proxy_domains": tuple(domains),
        "extra_proxy_ip_cidrs": tuple(ip_cidrs),
        "proxy_non_cn": _coerce_bool(preferences.get("proxy_non_cn")),
        "strict_privacy": _coerce_bool(preferences.get("strict_privacy")),
    }


def _subscription_route_group_name(profile_id: str, service_id: str = "openai", node_key: str = "", node_keys=()) -> str:
    values = [profile_id, node_key, *_service_route_health_contract((service_id,))]
    if node_keys:
        values.append(list(node_keys))
    identity = json.dumps(values)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12].upper()
    return f"SUB-{digest}-PROXY"


def _service_route_health_contract(service_ids) -> tuple[str, str]:
    requested = {str(service_id or "").strip() for service_id in service_ids or ()}
    for service in (*LOCAL_PROXY_AI_SERVICES, *LOCAL_PROXY_BUILTIN_SITES):
        if str(service.get("id") or "") in requested:
            return (
                str(service.get("health_check_url") or ""),
                str(service.get("health_check_expected_status") or ""),
            )
    return "https://www.gstatic.com/generate_204", "204"


def _explicit_subscription_fallback_nodes(
    primary_node: dict,
    candidate_nodes,
    latency_results: dict | None = None,
) -> tuple[dict, ...]:
    """Keep a website's automatic failover inside its own bounded node pool.

    Fresh connectivity results only prioritize candidates; a TCP success is not
    evidence that the service works. Unknown/failed nodes remain eligible for
    the kernel's live HTTPS checks, and stale observations have no preference.
    """

    try:
        primary_connection_key = remote_proxy._proxy_node_connection_key(primary_node)
    except (TypeError, ValueError):
        return ()
    latencies = latency_results if isinstance(latency_results, dict) else {}

    def candidate_priority(item):
        try:
            result = latencies.get(remote_proxy.proxy_subscription_node_key(item))
            if (not remote_proxy.proxy_node_latency_fresh(result)
                    or remote_proxy.proxy_node_latency_cancelled(result)
                    or remote_proxy.proxy_node_latency_incomplete(result)
                    or remote_proxy.proxy_node_latency_invalid(result)):
                return (1, 0)
            if remote_proxy.proxy_node_latency_ok(result):
                latency = remote_proxy.proxy_node_latency_ms(result)
                return (0, latency) if latency is not None and latency >= 0 else (1, 0)
            return (2, 0)
        except (TypeError, ValueError, OverflowError):
            return (1, 0)

    candidates = sorted(
        (item for item in candidate_nodes or () if isinstance(item, remote_proxy.ProxySubscriptionNode)),
        key=candidate_priority,
    )
    selected = []
    seen = {primary_connection_key}
    for item in candidates:
        if len(selected) >= remote_proxy.SERVICE_PROXY_FALLBACK_MAX_NODES - 1:
            break
        try:
            normalized = remote_proxy._normalize_proxy_node(item.node)
            connection_key = remote_proxy._proxy_node_connection_key(normalized)
        except (TypeError, ValueError):
            continue
        if str(normalized.get("dialer-proxy") or "").strip() or connection_key in seen:
            continue
        selected.append(normalized)
        seen.add(connection_key)
    return tuple(selected)


_UNLOADED_SUBSCRIPTION_ROUTE_CACHE = object()


def _selected_subscription_route_pool(
    profile: dict,
    *,
    ai_sensitive: bool,
    node_key: str = "",
    node_keys=(),
    cached=_UNLOADED_SUBSCRIPTION_ROUTE_CACHE,
    warnings: list[str] | None = None,
) -> tuple[dict, tuple[dict, ...]]:
    # None is an observed missing cache, not permission to load a newer version
    # halfway through a multi-service configuration build.
    if cached is _UNLOADED_SUBSCRIPTION_ROUTE_CACHE:
        cached = remote_proxy.load_cached_proxy_subscription(profile)
    if cached is None or not cached.nodes:
        name = str(profile.get("name") or "该订阅").strip() or "该订阅"
        raise RuntimeError(f"服务分流订阅“{name}”没有可用缓存，请先拉取或导入")
    if node_keys:
        # Explicit candidates have their own authority and priority order. Do
        # not widen or re-rank this pool using the subscription's global pick,
        # IP quality cache, or any unselected node when a candidate disappears.
        validated = proxy_routing.node_pools({
            "service_profile_bindings": {"openai": "validation"},
            "service_node_bindings": {"openai": node_key} if node_key else {},
            "service_node_pools": {"openai": list(node_keys)},
        })["openai"]
        by_key = {remote_proxy.proxy_subscription_node_key(item): item for item in cached.nodes}
        selected, seen = [], set()
        unavailable = aliases = 0
        for key in validated:
            item = by_key.get(key)
            if item is None:
                unavailable += 1
                continue
            try:
                node = remote_proxy._normalize_proxy_node(item.node)
                connection_key = remote_proxy._proxy_node_connection_key(node)
            except (TypeError, ValueError):
                unavailable += 1
                continue
            if str(node.get("dialer-proxy") or "").strip():
                unavailable += 1
                continue
            if connection_key not in seen:
                selected.append(node)
                seen.add(connection_key)
            else:
                aliases += 1
        if not selected:
            raise RuntimeError("自选候选节点已全部缺失或无法独立运行，已停止更新；请重新选择候选节点，不会扩大到整个订阅")
        if unavailable and warnings is not None:
            warnings.append(f"{unavailable} 个自选候选节点缺失或无法独立运行，当前仅使用剩余 {len(selected)} 个；不会加入未选节点")
        if aliases and warnings is not None:
            warnings.append(f"{aliases} 个自选候选节点实际为重复连接，已合并；实际可切换连接数 {len(selected)} 个")
        return selected[0], tuple(selected[1:])
    candidate_nodes = cached.nodes
    qualities = {}
    if ai_sensitive and not node_key:
        # The subscription-wide pick is not an explicit per-service pin. Apply
        # the same policy to automatic primary and standby nodes; otherwise a
        # selected/first Hong Kong node bypasses the standby safety filter.
        qualities = remote_proxy.load_proxy_subscription_qualities(profile)
        automatic_candidates = []
        for item in cached.nodes:
            try:
                key = remote_proxy.proxy_subscription_node_key(item)
            except (AttributeError, TypeError, ValueError):
                continue
            if remote_proxy.proxy_subscription_node_ai_auto_selectable(item, qualities.get(key)):
                automatic_candidates.append(item)
        candidate_nodes = tuple(automatic_candidates)
        if not candidate_nodes:
            raise RuntimeError(
                "该订阅没有符合 AI 自动选择策略的可用节点（香港、已明确拒绝的质量或无法独立运行节点被排除）；"
                "已停止更新，请检查订阅或显式手动选择节点"
            )
    selected_key = node_key or str(profile.get("selected_node_key") or "").strip()
    selected_item = next(
        (
            item
            for item in candidate_nodes
            if selected_key
            and hmac.compare_digest(
                remote_proxy.proxy_subscription_node_key(item),
                selected_key,
            )
        ),
        None,
    )
    if selected_item is None:
        if node_key:
            raise RuntimeError(f"订阅“{profile.get('name') or '未命名订阅'}”中的固定节点已失效，请重新选择节点")
        selected_item = candidate_nodes[0]
    primary_node = remote_proxy._normalize_proxy_node(selected_item.node)
    if str(primary_node.get("dialer-proxy") or "").strip():
        name = str(profile.get("name") or "该订阅").strip() or "该订阅"
        raise RuntimeError(
            f"服务分流订阅“{name}”当前节点依赖订阅内其他出站，"
            "请在该订阅中选择一个可独立运行的节点"
        )
    if node_key:
        # An explicit node is pinned; never silently switch it to another exit.
        return primary_node, ()
    if ai_sensitive:
        fallback_nodes = _local_proxy_fallback_nodes(
            primary_node,
            candidate_nodes,
            qualities,
        )
    else:
        fallback_nodes = _explicit_subscription_fallback_nodes(
            primary_node,
            cached.nodes,
            profile.get("node_latencies"),
        )
    return primary_node, fallback_nodes


def _active_service_route_targets(preferences: dict) -> dict[str, dict[str, tuple[str, ...]]]:
    targets: dict[str, dict[str, tuple[str, ...]]] = {}
    for service in LOCAL_PROXY_AI_SERVICES:
        service_id = str(service.get("id") or "")
        targets[service_id] = {
            "domains": tuple(str(value) for value in service.get("targets") or ()),
            "ip_cidrs": (),
        }
    builtin_sites = (
        preferences.get("builtin_sites")
        if isinstance(preferences.get("builtin_sites"), dict)
        else {}
    )
    for site in LOCAL_PROXY_BUILTIN_SITES:
        site_id = str(site.get("id") or "")
        if _coerce_bool(builtin_sites.get(site_id)):
            targets[site_id] = {
                "domains": tuple(str(value) for value in site.get("targets") or ()),
                "ip_cidrs": (),
            }
    custom_domains = []
    custom_ip_cidrs = []
    for entry in preferences.get("custom_targets") or ():
        if not isinstance(entry, dict) or not _coerce_bool(entry.get("enabled"), True):
            continue
        entry_service_id = f"custom:{entry.get('id') or ''}"
        if ((preferences.get("service_profile_bindings") or {}).get(entry_service_id)
                or (preferences.get("service_route_modes") or {}).get(entry_service_id) in ("default", "direct")):
            # Explicit default/direct choices do not inherit the shared
            # custom route. Keep their rules separate so
            # it also overrides an overlapping built-in subscription route.
            targets[entry_service_id] = {
                "domains": (str(entry.get("value") or ""),) if entry.get("kind") == "domain" else (),
                "ip_cidrs": (str(entry.get("value") or ""),) if entry.get("kind") == "ip-cidr" else (),
            }
        elif entry.get("kind") == "domain":
            custom_domains.append(str(entry.get("value") or ""))
        elif entry.get("kind") == "ip-cidr":
            custom_ip_cidrs.append(str(entry.get("value") or ""))
    if custom_domains or custom_ip_cidrs:
        targets[LOCAL_PROXY_CUSTOM_ROUTE_ID] = {
            "domains": tuple(custom_domains),
            "ip_cidrs": tuple(custom_ip_cidrs),
        }
    return targets


def _service_route_blueprint(
    preferences: dict,
) -> dict:
    """Resolve rule ownership without reading subscriptions or changing state."""
    bindings = (
        preferences.get("service_profile_bindings")
        if isinstance(preferences.get("service_profile_bindings"), dict)
        else {}
    )
    active_targets = _active_service_route_targets(preferences)
    modes = proxy_routing.route_modes(preferences)
    pinned_nodes = proxy_routing.node_bindings(preferences)
    selected_pools = proxy_routing.node_pools(preferences)
    requested: dict[str, dict] = {}
    service_routes: dict[str, str] = {}
    for service_id in active_targets:
        if modes.get(service_id) == "direct":
            service_routes[service_id] = "DIRECT"
            continue
        profile_id = str(bindings.get(service_id) or "").strip()
        if not profile_id:
            continue
        node_key = pinned_nodes.get(service_id, "")
        node_keys = selected_pools.get(service_id, [])
        health_url, expected_status = _service_route_health_contract((service_id,))
        pool_id = json.dumps([profile_id, node_key, health_url, expected_status, node_keys])
        entry = requested.setdefault(
            pool_id,
            {"profile_id": profile_id, "node_key": node_key, "node_keys": node_keys, "service_ids": []},
        )
        entry["service_ids"].append(service_id)
        service_routes[service_id] = _subscription_route_group_name(profile_id, service_id, node_key, node_keys)
    # Resolve target ownership before deduplicating pools. Pool insertion order
    # must not let an earlier shared pool lose a later explicit custom override.
    # Exact custom targets win over built-ins, including "follow default";
    # different (parent/child) targets keep the builder's most-specific rule order.
    domain_routes: dict[str, str] = {}
    ip_cidr_routes: dict[str, str] = {}
    domain_owners, ip_owners, overridden = {}, {}, []
    for service_id in sorted(active_targets, key=lambda service: (
        2 if service.startswith("custom:") else 1 if service == LOCAL_PROXY_CUSTOM_ROUTE_ID else 0
    )):
        target = active_targets[service_id]
        route = service_routes.get(service_id, "AI-PROXY")
        for values, routes, owners in ((target.get("domains"), domain_routes, domain_owners),
                                       (target.get("ip_cidrs"), ip_cidr_routes, ip_owners)):
            for value in values or ():
                value = str(value)
                if value in routes and routes[value] != route:
                    overridden.append({"target": value, "shadowed": owners[value], "winner": service_id,
                                       "kind": "override"})
                routes[value], owners[value] = route, service_id
    return {"requested": requested, "service_routes": service_routes,
            "proxy_domain_routes": domain_routes, "proxy_ip_cidr_routes": ip_cidr_routes,
            "domain_owners": domain_owners, "ip_owners": ip_owners, "overridden_targets": overridden}


def _resolve_service_subscription_routes(preferences: dict) -> dict:
    blueprint = _service_route_blueprint(preferences)
    requested, service_routes = blueprint["requested"], blueprint["service_routes"]
    if not requested:
        # A direct-only configuration has no subscription pools but still
        # needs its explicit rules (including overrides of broad proxy scope).
        return {"additional_proxy_groups": (),
                "proxy_domain_routes": blueprint["proxy_domain_routes"],
                "proxy_ip_cidr_routes": blueprint["proxy_ip_cidr_routes"]}
    domain_routes = blueprint["proxy_domain_routes"]
    ip_cidr_routes = blueprint["proxy_ip_cidr_routes"]
    used_groups = set(domain_routes.values()) | set(ip_cidr_routes.values())
    state = remote_proxy.load_proxy_subscription_state()
    profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
    additional_groups = []
    seen_group_names: dict[str, str] = {}
    resolved_pools = {}
    subscription_caches = {}
    for pool_id, request in requested.items():
        group_name = service_routes[request["service_ids"][0]]
        if group_name not in used_groups:
            # Every target of this group was explicitly overridden. Do not emit
            # unused outbounds or start unnecessary health checks for them.
            continue
        profile_id = request["profile_id"]
        profile = profiles.get(profile_id)
        if not isinstance(profile, dict):
            services = "、".join(
                _local_proxy_service_label(service_id)
                for service_id in request["service_ids"]
            )
            raise RuntimeError(f"{services} 绑定的订阅已被删除，请重新选择")
        ai_sensitive = bool(set(request["service_ids"]) & LOCAL_PROXY_AI_SERVICE_IDS)
        cache_key = (profile_id, request["node_key"], ai_sensitive, tuple(request["node_keys"]))
        if cache_key not in resolved_pools:
            if profile_id not in subscription_caches:
                # URL imports overwrite the same cache path. Read once per
                # subscription so AI, website and pinned groups cannot combine
                # old/new subscription versions during a concurrent refresh.
                subscription_caches[profile_id] = remote_proxy.load_cached_proxy_subscription(profile)
            resolved_pools[cache_key] = _selected_subscription_route_pool(
                profile, ai_sensitive=ai_sensitive, node_key=request["node_key"],
                node_keys=request["node_keys"],
                cached=subscription_caches[profile_id],
            )
        route_node, route_fallbacks = resolved_pools[cache_key]
        # An explicit binding always owns an isolated group, even when its
        # selected node currently matches AI-PROXY.  This keeps subsequent
        # subscription refreshes and fallback changes independent from the
        # global main-node lifecycle.
        collision_profile = seen_group_names.get(group_name)
        if collision_profile and collision_profile != pool_id:
            raise RuntimeError("服务订阅分流标识发生冲突，请重新保存其中一个订阅")
        seen_group_names[group_name] = pool_id
        health_url, expected_status = _service_route_health_contract(
            request["service_ids"]
        )
        additional_groups.append(
            {
                "name": group_name,
                "proxy_node": route_node,
                "fallback_proxy_nodes": route_fallbacks,
                "health_checked": True,
                "health_check_url": health_url,
                "health_check_expected_status": expected_status,
                **({"selected_pool": True} if request["node_keys"] else {}),
            }
        )
    return {
        "additional_proxy_groups": tuple(additional_groups),
        "proxy_domain_routes": domain_routes,
        "proxy_ip_cidr_routes": ip_cidr_routes,
    }


def _build_local_mihomo_config(
    proxy_node: dict,
    mixed_port: int,
    *,
    preferences: dict | None = None,
    fallback_nodes: tuple[dict, ...] | list[dict] | None = None,
    wsl_target: wsl_proxy.WSLProxyTarget | None = None,
) -> str:
    if preferences is None:
        preferences = _load_local_proxy_routing_preferences_strict()
    if _coerce_bool(preferences.get("share_to_wsl")) and wsl_target is None:
        if os.name != "nt":
            raise RuntimeError("WSL 代理共享只支持 Windows")
        wsl_target = wsl_proxy.discover_default_wsl_target()
    lan_allowed_ips = wsl_target.lan_allowed_ips if wsl_target is not None else ()
    routing_options = _routing_options_from_preferences(preferences)
    service_routes = _resolve_service_subscription_routes(preferences)
    return remote_proxy.build_mihomo_config(
        proxy_node,
        mixed_port,
        fallback_proxy_nodes=fallback_nodes,
        health_checked_group=True,
        resilient_transport=True,
        mainland_dns=True,
        # A long-running detached process cannot safely rotate an inherited
        # Windows stdout handle while it is open.  Controller health state and
        # explicit probes provide bounded diagnostics without an unbounded log
        # containing destination metadata.
        log_level="silent",
        **routing_options,
        **service_routes,
        lan_allowed_ips=lan_allowed_ips,
    )


def _managed_proxy_pool_size(config_content: str) -> int:
    try:
        parsed = remote_proxy.yaml.safe_load(str(config_content or ""))
    except Exception:
        return 0
    groups = parsed.get("proxy-groups") if isinstance(parsed, dict) else None
    if not isinstance(groups, list):
        return 0
    ai_group = next(
        (
            group
            for group in groups
            if isinstance(group, dict)
            and str(group.get("name") or "").strip() == "AI-PROXY"
        ),
        None,
    )
    members = ai_group.get("proxies") if isinstance(ai_group, dict) else None
    return len(members) if isinstance(members, list) else 0


def _managed_service_route_count(config_content: str) -> int:
    try:
        parsed = remote_proxy.yaml.safe_load(str(config_content or ""))
    except Exception:
        return 0
    groups = parsed.get("proxy-groups") if isinstance(parsed, dict) else None
    if not isinstance(groups, list):
        return 0
    return sum(
        1
        for group in groups
        if isinstance(group, dict)
        and remote_proxy.AI_PROXY_ADDITIONAL_GROUP_PATTERN.fullmatch(
            str(group.get("name") or "").strip()
        )
    )


def _local_proxy_fallback_nodes(
    primary_node: dict,
    candidate_nodes,
    quality_results: dict[str, remote_proxy.ProxyNodeQualityResult | dict] | None = None,
) -> tuple[dict, ...]:
    """Build a bounded, policy-safe pool; mihomo performs live health checks."""

    try:
        primary_connection_key = remote_proxy._proxy_node_connection_key(primary_node)
    except (TypeError, ValueError):
        return ()
    qualities = quality_results or {}
    candidates = remote_proxy.ranked_proxy_subscription_nodes_for_ai_probe(
        remote_proxy.automatic_proxy_subscription_nodes(candidate_nodes, qualities),
        qualities,
    )
    selected = []
    seen = {primary_connection_key}
    limit = max(0, remote_proxy.AI_PROXY_FALLBACK_MAX_NODES - 1)
    for item in candidates:
        if len(selected) >= limit:
            break
        item_key = remote_proxy.proxy_subscription_node_key(item)
        quality = qualities.get(item_key)
        if not remote_proxy.proxy_subscription_node_ai_auto_selectable(item, quality):
            continue
        try:
            normalized = remote_proxy._normalize_proxy_node(item.node)
            connection_key = remote_proxy._proxy_node_connection_key(normalized)
        except (TypeError, ValueError):
            continue
        if str(normalized.get("dialer-proxy") or "").strip():
            continue
        if connection_key in seen:
            continue
        selected.append(normalized)
        seen.add(connection_key)
    return tuple(selected)


def _existing_local_proxy_fallback_nodes(primary_node: dict) -> tuple[dict, ...]:
    """Preserve the current bounded pool across routing-only hot reloads."""

    state = _load_state()
    config_path = _managed_local_config_path(state)
    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
        parsed = remote_proxy.yaml.safe_load(content)
        proxy_nodes = parsed.get("proxies") if isinstance(parsed, dict) else None
        proxy_groups = parsed.get("proxy-groups") if isinstance(parsed, dict) else None
        primary_key = remote_proxy._proxy_node_connection_key(primary_node)
    except Exception:
        return ()
    if (
        remote_proxy.AI_PROXY_CONFIG_MARKER not in content
        or not isinstance(proxy_nodes, list)
        or not isinstance(proxy_groups, list)
    ):
        return ()

    ai_group = next(
        (
            group
            for group in proxy_groups
            if isinstance(group, dict)
            and str(group.get("name") or "").strip() == "AI-PROXY"
        ),
        None,
    )
    member_names = ai_group.get("proxies") if isinstance(ai_group, dict) else None
    if not isinstance(member_names, list):
        return ()
    nodes_by_name = {
        str(node.get("name") or "").strip(): node
        for node in proxy_nodes
        if isinstance(node, dict) and str(node.get("name") or "").strip()
    }

    selected = []
    seen = {primary_key}
    for member_name in member_names:
        if len(selected) >= remote_proxy.AI_PROXY_FALLBACK_MAX_NODES - 1:
            break
        node = nodes_by_name.get(str(member_name or "").strip())
        if not isinstance(node, dict):
            continue
        try:
            normalized = remote_proxy._normalize_proxy_node(node)
            connection_key = remote_proxy._proxy_node_connection_key(normalized)
        except (TypeError, ValueError):
            continue
        if str(normalized.get("dialer-proxy") or "").strip() or connection_key in seen:
            continue
        selected.append(normalized)
        seen.add(connection_key)
    return tuple(selected)


def _cached_subscription_fallback_nodes(primary_node: dict) -> tuple[dict, ...]:
    """Recover an older collapsed pool from its linked managed cache."""

    try:
        primary_key = remote_proxy.proxy_node_key(primary_node)
        subscription_state = remote_proxy.load_proxy_subscription_state()
        selected_key = str(subscription_state.get("selected_node_key") or "").strip()
        if not selected_key or not hmac.compare_digest(primary_key, selected_key):
            return ()
        cached = remote_proxy.load_cached_proxy_subscription(subscription_state)
        if cached is None:
            return ()
        qualities = remote_proxy.load_proxy_subscription_qualities(subscription_state)
        return _local_proxy_fallback_nodes(primary_node, cached.nodes, qualities)
    except Exception as exc:
        # Cached subscription recovery is optional. Starting the explicitly
        # saved primary node is safer than turning a damaged cache into an
        # auto-start failure.
        logger.warning(
            "Unable to rebuild local proxy fallback pool from managed cache: %s",
            type(exc).__name__,
        )
        return ()


def _save_last_proxy_node(proxy_node: dict) -> None:
    try:
        _save_last_proxy_node_strict(proxy_node)
    except Exception:
        return


def _save_last_proxy_node_strict(proxy_node: dict) -> None:
    normalized = remote_proxy._normalize_proxy_node(proxy_node)
    save_local_proxy_preferences(last_node=normalized)


def _load_last_proxy_node() -> dict | None:
    node = load_local_proxy_preferences().get("last_node")
    if not isinstance(node, dict):
        return None
    try:
        return remote_proxy._normalize_proxy_node(node)
    except Exception:
        return None


def _remember_selected_subscription_node(proxy_node: dict, *, profile_id: str = "") -> None:
    try:
        if profile_id:
            remote_proxy.set_proxy_subscription_selected_node(proxy_node, profile_id=profile_id)
        else:
            remote_proxy.set_proxy_subscription_selected_node(proxy_node)
    except Exception:
        return


def _local_config_sha256(config_path: Path) -> str:
    try:
        return hashlib.sha256(config_path.read_bytes()).hexdigest()
    except Exception:
        return ""


def _clear_applied_local_config(state: dict) -> None:
    for key in LOCAL_PROXY_APPLIED_CONFIG_STATE_KEYS:
        state.pop(key, None)


def _stamp_applied_local_config(
    state: dict,
    config_path: Path,
    mixed_port: int,
    *,
    pid: int | None,
    config_sha256: str = "",
) -> None:
    """Mark a config as successfully loaded by this exact managed process."""

    try:
        normalized_pid = int(pid or 0)
    except (TypeError, ValueError):
        normalized_pid = 0
    normalized_port = remote_proxy._normalize_port(mixed_port, "本机代理端口")
    fingerprint = str(config_sha256 or _local_config_sha256(config_path)).strip().lower()
    if normalized_pid <= 0:
        raise RuntimeError("未读取到已加载配置的受管代理 PID")
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise RuntimeError("无法计算已加载配置的 SHA-256 指纹")
    state.update(
        {
            "applied_config_sha256": fingerprint,
            "applied_config_pid": normalized_pid,
            "applied_config_mixed_port": normalized_port,
            "applied_config_at": remote_proxy._now_iso(),
        }
    )


def _applied_local_config_matches(
    state: dict,
    config_path: Path,
    mixed_port: int,
    *,
    pid: int | None,
) -> bool:
    """Trust only a fingerprint recorded after start/controller success."""

    fingerprint = str(state.get("applied_config_sha256") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        return False
    try:
        applied_pid = int(state.get("applied_config_pid") or 0)
        applied_port = int(state.get("applied_config_mixed_port") or 0)
        current_pid = int(pid or 0)
        current_port = int(mixed_port)
    except (TypeError, ValueError):
        return False
    if applied_pid <= 0 or applied_pid != current_pid or applied_port != current_port:
        return False
    current_fingerprint = _local_config_sha256(config_path)
    return bool(current_fingerprint and current_fingerprint == fingerprint)


def _load_state() -> dict:
    with _LOCAL_PROXY_STATE_LOCK:
        signature = _local_proxy_state_signature()
        if _LOCAL_PROXY_STATE_CACHE is not None and _LOCAL_PROXY_STATE_CACHE_SIGNATURE == signature:
            return copy.deepcopy(_LOCAL_PROXY_STATE_CACHE)
        try:
            data = json.loads(LOCAL_PROXY_STATE_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            _quarantine_corrupt_local_json_file(LOCAL_PROXY_STATE_PATH)
            data = {}
            signature = _local_proxy_state_signature()
        except Exception:
            data = {}
        state = data if isinstance(data, dict) else {}
        _cache_local_proxy_state(state, signature)
        return copy.deepcopy(state)


def _save_state(state: dict) -> None:
    with _LOCAL_PROXY_STATE_LOCK:
        _ensure_local_dirs()
        atomic_write_text(
            LOCAL_PROXY_STATE_PATH,
            json.dumps(state, ensure_ascii=False, indent=2),
        )
        _cache_local_proxy_state(state if isinstance(state, dict) else {})


def _quarantine_corrupt_local_json_file(path: Path) -> Path | None:
    try:
        if not path.exists():
            return None
        timestamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        target = path.with_name(f"{path.name}.corrupt-{timestamp}-{uuid.uuid4().hex[:8]}")
        path.replace(target)
        return target
    except OSError:
        return None


def _proxy_url(mixed_port: int) -> str:
    return f"http://127.0.0.1:{mixed_port}"


def _managed_local_config_path(state: dict | None = None) -> Path:
    """Return the only config path that a locally managed process may own.

    The path in state is diagnostic data, not filesystem authority.  Ignoring
    a stale or tampered path prevents reload/rollback operations from reading
    or overwriting an unrelated YAML file.
    """

    expected = LOCAL_PROXY_CONFIG_DIR / "config.yaml"
    stored = (state or {}).get("config_path") if isinstance(state, dict) else None
    if stored and _normalize_existing_path(stored) == _normalize_existing_path(expected):
        return Path(stored)
    return expected


def _select_local_mixed_port(preferred_port: int = DEFAULT_LOCAL_MIXED_PORT) -> int:
    state = _load_state()
    pid = _read_pid()
    preferred = remote_proxy._normalize_port(
        state.get("mixed_port") or preferred_port,
        "本机代理端口",
    )
    if pid and _is_pid_running(pid) and _is_managed_mihomo_pid(pid, state=state):
        return preferred

    def ports_available(port: int) -> bool:
        controller_port = remote_proxy.mihomo_controller_port(port)
        try:
            # Keep listener checks for fast rejection, but no TCP listener does
            # not establish that a port is bindable (UDP/exclusions/reservations).
            if _is_port_listening(port) or _is_port_listening(controller_port):
                return False
            # WSL sharing uses a wildcard listener. A loopback-only reservation
            # could miss another interface's UDP socket on the same port.
            with _reserve_local_mihomo_ports(port, controller_port, mixed_host="0.0.0.0"):
                return True
        except OSError:
            return False

    if ports_available(preferred):
        return preferred
    for port in LOCAL_PORT_CANDIDATES:
        if ports_available(port):
            return port
    raise RuntimeError(
        f"本机 AI 代理候选端口 {LOCAL_PORT_CANDIDATES[0]}-{LOCAL_PORT_CANDIDATES[-1]} "
        "的 TCP/UDP 或对应控制端口均不可用"
    )


def _local_proxy_env_values(mixed_port: int) -> dict[str, str]:
    return remote_proxy._proxy_env_values(mixed_port)


def _apply_local_env(mixed_port: int) -> None:
    persistent_env.set_local_user_env(_local_proxy_env_values(mixed_port))


def _state_owns_local_proxy_settings(state: dict, mixed_port: int) -> bool:
    ownership = state.get("managed_proxy_env") if isinstance(state, dict) else None
    if not isinstance(ownership, dict):
        return False
    owned_names = {
        str(name or "").strip()
        for name in ownership.get("variables") or ()
        if str(name or "").strip()
    }
    return bool(
        str(ownership.get("owner") or "").strip().casefold() == "api-switcher"
        and str(ownership.get("proxy_url") or "").strip() == _proxy_url(mixed_port)
        and set(remote_proxy.PROXY_ENV_KEYS).issubset(owned_names)
    )


@_serialized_local_proxy_operation("修复运行中的本机代理设置")
def reconcile_running_local_ai_proxy_settings() -> str:
    """Repair only missing environment values owned by a verified live proxy.

    A non-empty different value is treated as an intentional external change
    and is never overwritten by startup reconciliation.
    """

    if os.name != "nt":
        return ""
    state = _load_state()
    try:
        mixed_port = remote_proxy._normalize_port(
            state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
            "本机代理端口",
        )
    except (TypeError, ValueError):
        return ""
    if not _managed_local_proxy_is_running(state) or not _is_port_listening(mixed_port):
        return ""
    if not _state_owns_local_proxy_settings(state, mixed_port):
        return "本机代理正在运行，但环境变量所有权记录不完整，未自动修复"
    conflict = _automatic_proxy_conflict(state, mixed_port, starting=False)
    if conflict:
        return f"{conflict}，未自动补写代理环境变量"

    expected = _local_proxy_env_values(mixed_port)
    updates = {}
    missing_values = {}
    conflicts = []
    process_updates = {}
    try:
        for key in remote_proxy.PROXY_ENV_KEYS:
            inherited = os.environ.get(key)
            if str(inherited or "").strip() and inherited != expected[key]:
                conflicts.append(key)
                continue
            current = persistent_env._local_user_env_value_strict(key)
            if current is None or not str(current).strip():
                updates[key] = expected[key]
                missing_values[key] = current
            elif current == expected[key]:
                process_updates[key] = expected[key]
            else:
                conflicts.append(key)
    except Exception as exc:
        return f"Windows 用户环境变量核对失败，未自动修复: {type(exc).__name__}"
    # HTTP(S)_PROXY can take precedence over ALL_PROXY. Filling even an
    # empty sibling can silently redirect requests away from another client.
    if any(key.upper() in _PROXY_ENDPOINT_KEYS for key in conflicts):
        return "检测到用户另行修改的代理变量，未覆盖且未自动补写: " + "、".join(conflicts)
    written_names = []
    if updates:
        written_names = persistent_env.set_local_user_env(updates, expected_values=missing_values).variable_names
    # Broadcasting registry changes can take long enough for another client
    # to take over. Don't copy the earlier snapshot back into this process.
    try:
        for key in (*process_updates, *missing_values):
            current = persistent_env._local_user_env_value_strict(key)
            inherited = os.environ.get(key)
            if current != expected[key] or (str(inherited or "").strip() and inherited != expected[key]):
                conflicts.append(key)
    except Exception as exc:
        return f"Windows 用户环境变量复核失败，已停止更新进程环境: {type(exc).__name__}"
    if not any(key.upper() in _PROXY_ENDPOINT_KEYS for key in conflicts):
        for key, value in process_updates.items():
            if key not in conflicts and not str(os.environ.get(key) or "").strip():
                os.environ[key] = value

    pieces = []
    repaired = [key for key in written_names if key not in conflicts]
    if repaired:
        pieces.append("已补齐本工具缺失的 Windows 用户环境变量: " + "、".join(repaired))
    if conflicts:
        pieces.append("检测到用户另行修改的代理变量，未覆盖: " + "、".join(conflicts))
    return "；".join(pieces)


@_serialized_local_proxy_operation("核对本机代理启动设置")
def reconcile_local_ai_proxy_startup_settings() -> str:
    """Repair a live proxy or restore settings left by a dead owned proxy."""

    if os.name != "nt":
        return ""
    state = _load_state()
    try:
        mixed_port = remote_proxy._normalize_port(
            state.get("mixed_port") or DEFAULT_LOCAL_MIXED_PORT,
            "本机代理端口",
        )
    except (TypeError, ValueError):
        return ""
    managed_running = _managed_local_proxy_is_running(state)
    port_listening = _is_port_listening(mixed_port)
    if managed_running and port_listening:
        repaired = reconcile_running_local_ai_proxy_settings()
        update_scheduled = _schedule_mihomo_update_check()
        update_detail = (
            "mihomo 内核更新检查已通过当前可用代理转入后台"
            if update_scheduled
            else ""
        )
        return "；".join(item for item in (repaired, update_detail) if item)
    if not _state_owns_local_proxy_settings(state, mixed_port):
        return ""
    if state.get("installing") and _local_proxy_state_update_is_recent(state):
        return "本机代理仍处于启动交易中，未自动改动代理设置"
    if managed_running:
        return "本机代理进程存在但端口暂未监听，未自动改动代理设置"
    if port_listening:
        return "本机代理端口由其他进程监听，未自动改动代理设置"

    restore_errors = _restore_managed_settings(state, mixed_port)
    try:
        if restore_errors:
            _save_restore_retry_state(state, mixed_port, restore_errors)
        else:
            LOCAL_PROXY_PID_PATH.unlink(missing_ok=True)
            _save_state({})
    except Exception as exc:
        restore_errors.append(f"状态记录: {exc}")
        try:
            _save_restore_retry_state(state, mixed_port, restore_errors)
        except Exception:
            pass
    if restore_errors:
        return "检测到本工具上次代理已退出，自动恢复本机设置未完成: " + "；".join(
            restore_errors
        )
    return (
        "检测到本工具上次代理已退出，已自动恢复它写入的 Windows 环境变量、"
        "VS Code 和系统代理设置；已打开的终端需重开"
    )


def _local_proxy_state_update_is_recent(state: dict) -> bool:
    raw = str(state.get("updated_at") or "").strip()
    if not raw:
        return False
    try:
        updated_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - updated_at.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return False
    return -5 <= age_seconds <= LOCAL_PROXY_INSTALL_TRANSACTION_GRACE_SECONDS


def _capture_previous_env() -> dict:
    previous = {}
    for key in remote_proxy.PROXY_ENV_KEYS:
        value = persistent_env._local_user_env_value_strict(key)
        previous[key] = {"exists": value is not None, "value": value or ""}
    return previous


def _restore_local_env(state: dict, mixed_port: int) -> None:
    previous = state.get("previous_env")
    if not isinstance(previous, dict):
        return
    expected = _local_proxy_env_values(mixed_port)
    updates = {}
    deletes = []
    for key in remote_proxy.PROXY_ENV_KEYS:
        current = persistent_env._local_user_env_value_strict(key)
        if current != expected.get(key):
            continue
        item = previous.get(key)
        if isinstance(item, dict) and item.get("exists") and item.get("value"):
            updates[key] = str(item.get("value") or "")
        else:
            deletes.append(key)
    if updates:
        persistent_env.set_local_user_env(updates, expected_values=expected)
    if deletes:
        persistent_env.delete_local_user_env(deletes, expected_values=expected)
    # A user change can also happen during the environment broadcast. Adopt
    # it only if this process still points at the old managed endpoint.
    for key, value in expected.items():
        if os.environ.get(key) != value:
            continue
        current = persistent_env._local_user_env_value_strict(key)
        if os.environ.get(key) != value or current == value:
            continue
        if current is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = current


def _restore_managed_settings(state: dict, mixed_port: int) -> list[str]:
    errors = []
    managed_wsl = state.get("managed_wsl_proxy") if isinstance(state, dict) else None
    if isinstance(managed_wsl, dict):
        try:
            wsl_proxy.remove_proxy_integration(managed_wsl)
        except Exception as exc:
            errors.append(f"WSL 代理入口: {exc}")
    try:
        _restore_local_env(state, mixed_port)
    except Exception as exc:
        errors.append(f"Windows 环境变量: {exc}")
    try:
        _restore_local_vscode_proxy(state, mixed_port)
    except Exception as exc:
        errors.append(f"VS Code 设置: {exc}")
    try:
        _restore_windows_system_proxy(state, mixed_port)
    except Exception as exc:
        errors.append(f"Windows 系统代理: {exc}")
    return errors


def _save_restore_retry_state(state: dict, mixed_port: int, restore_errors: list[str]) -> None:
    if not restore_errors:
        _save_state({})
        return
    retry_state = dict(state or {})
    retry_state.pop("pid", None)
    retry_state["mixed_port"] = mixed_port
    retry_state["installing"] = False
    retry_state["last_restore_error"] = "; ".join(str(item) for item in restore_errors)
    retry_state["updated_at"] = remote_proxy._now_iso()
    _save_state(retry_state)


def _local_env_matches(mixed_port: int) -> bool:
    if os.name != "nt":
        return False
    expected = _local_proxy_env_values(mixed_port)
    for key in remote_proxy.PROXY_ENV_KEYS:
        if persistent_env._local_user_env_value(key) != expected.get(key):
            return False
    return True


def _windows_system_proxy_expected_values(mixed_port: int) -> dict[str, object]:
    mixed_port = remote_proxy._normalize_port(mixed_port, "本机代理端口")
    return {
        "ProxyEnable": 1,
        "ProxyServer": f"127.0.0.1:{mixed_port}",
        "ProxyOverride": WINDOWS_SYSTEM_PROXY_OVERRIDE,
        "AutoConfigURL": "",
        "AutoDetect": 0,
    }


def _windows_system_proxy_matches_values(values: dict, mixed_port: int) -> bool:
    expected = _windows_system_proxy_expected_values(mixed_port)
    try:
        proxy_enabled = int(values.get("ProxyEnable") or 0)
        auto_detect = int(values.get("AutoDetect") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        proxy_enabled == expected["ProxyEnable"]
        and str(values.get("ProxyServer") or "") == expected["ProxyServer"]
        and str(values.get("ProxyOverride") or "") == expected["ProxyOverride"]
        and str(values.get("AutoConfigURL") or "") == expected["AutoConfigURL"]
        and auto_detect == expected["AutoDetect"]
    )


def _windows_enabled_simple_loopback_proxy_endpoint() -> tuple[str, int] | None:
    """Return a credential-free enabled WinINET endpoint for status feedback."""

    if os.name != "nt":
        return None
    try:
        values = _read_windows_system_proxy_values()
        if int(values.get("ProxyEnable") or 0) != 1:
            return None
        raw = str(values.get("ProxyServer") or "").strip()
        # Per-protocol shapes may contain several unrelated endpoints; do not
        # guess which one Windows will select in this read-only status helper.
        if not raw or ";" in raw or "=" in raw:
            return None
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = str(parsed.hostname or "").strip().casefold()
        port = parsed.port
    except (OSError, TypeError, ValueError, OverflowError):
        return None
    if host not in {"127.0.0.1", "localhost", "::1"} or port is None:
        return None
    return host, int(port)


def _windows_system_proxy_matches(mixed_port: int) -> bool:
    if os.name != "nt":
        return False
    return _windows_system_proxy_matches_values(_read_windows_system_proxy_values(), mixed_port)


def _capture_windows_system_proxy_state() -> dict:
    if os.name != "nt":
        return {}
    previous = {}
    for name in WINDOWS_SYSTEM_PROXY_KEYS:
        exists, value, value_type = _read_windows_system_proxy_value(name)
        previous[name] = {"exists": exists, "value": value, "type": value_type}
    return previous


def _read_windows_system_proxy_value(name: str) -> tuple[bool, object, int | None]:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_SYSTEM_PROXY_REG_PATH, 0, winreg.KEY_READ) as key:
            value, value_type = winreg.QueryValueEx(key, name)
            return True, value, value_type
    except FileNotFoundError:
        return False, "", None


def _read_windows_system_proxy_values() -> dict[str, object]:
    values = {}
    for name in WINDOWS_SYSTEM_PROXY_KEYS:
        exists, value, _value_type = _read_windows_system_proxy_value(name)
        if exists:
            values[name] = value
    return values


def _apply_windows_system_proxy(mixed_port: int) -> None:
    if os.name != "nt":
        return
    import winreg

    expected = _windows_system_proxy_expected_values(mixed_port)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, WINDOWS_SYSTEM_PROXY_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(expected["ProxyEnable"]))
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, str(expected["ProxyServer"]))
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, str(expected["ProxyOverride"]))
        winreg.SetValueEx(key, "AutoDetect", 0, winreg.REG_DWORD, int(expected["AutoDetect"]))
        try:
            winreg.DeleteValue(key, "AutoConfigURL")
        except FileNotFoundError:
            pass
    _notify_windows_proxy_change()


def _restore_windows_system_proxy(state: dict, mixed_port: int) -> None:
    if os.name != "nt":
        return
    previous = state.get("previous_system_proxy")
    if not isinstance(previous, dict):
        return

    expected = _windows_system_proxy_expected_values(mixed_port)
    # ProxyEnable and the remaining WinINET fields are coupled.  The exact
    # app endpoint is the ownership anchor; if another program changed
    # ProxyServer, do not disable or rewrite its new proxy.  When the endpoint
    # is still ours, restore each remaining field only while it retains the
    # value written by this application.  This tolerates harmless drift in one
    # field without abandoning the refused ProxyServer and discarding the
    # restore checkpoint as if everything had succeeded.
    proxy_server = _read_windows_system_proxy_value("ProxyServer")
    if not proxy_server[0] or str(proxy_server[1] or "") != str(expected["ProxyServer"]):
        return

    import winreg

    changed = False
    # Keep the ownership anchor until the last write. A separate proxy
    # application does not participate in our lifecycle lock.
    restore_order = [name for name in WINDOWS_SYSTEM_PROXY_KEYS if name != "ProxyServer"]
    restore_order.append("ProxyServer")
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, WINDOWS_SYSTEM_PROXY_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        for name in restore_order:
            exists, current_value, _current_type = _read_windows_system_proxy_value(name)
            expected_value = expected[name]
            if name in {"ProxyEnable", "AutoDetect"}:
                try:
                    current_matches = int(current_value or 0) == int(expected_value)
                except (TypeError, ValueError, OverflowError):
                    current_matches = False
            elif name == "AutoConfigURL":
                current_matches = not exists or str(current_value or "") == ""
            else:
                current_matches = exists and str(current_value or "") == str(expected_value)
            if not current_matches:
                continue
            if _read_windows_system_proxy_value("ProxyServer") != proxy_server:
                break
            item = previous.get(name)
            if isinstance(item, dict) and item.get("exists"):
                value = item.get("value")
                value_type = item.get("type") or (winreg.REG_DWORD if name in {"ProxyEnable", "AutoDetect"} else winreg.REG_SZ)
                if name in {"ProxyEnable", "AutoDetect"}:
                    value = int(value or 0)
                else:
                    value = str(value or "")
                winreg.SetValueEx(key, name, 0, value_type, value)
                changed = True
            else:
                try:
                    winreg.DeleteValue(key, name)
                    changed = True
                except FileNotFoundError:
                    pass
    if changed:
        _notify_windows_proxy_change()


def _notify_windows_proxy_change() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        internet_option_refresh = 37
        internet_option_settings_changed = 39
        ctypes.windll.Wininet.InternetSetOptionW(0, internet_option_settings_changed, 0, 0)
        ctypes.windll.Wininet.InternetSetOptionW(0, internet_option_refresh, 0, 0)
    except Exception:
        return


def _reload_local_mihomo_config(config_path: Path, mixed_port: int) -> None:
    controller_port = remote_proxy.mihomo_controller_port(mixed_port)
    payload = json.dumps({"path": str(config_path)}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{controller_port}/configs?force=true",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    # Controller traffic is loopback control-plane traffic, not a proxy data
    # request.  Ignore inherited HTTP_PROXY/NO_PROXY values so an external or
    # stale proxy cannot intercept or break the reload transaction.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=8) as response:
        status = int(getattr(response, "status", getattr(response, "code", 0)) or 0)
        if status < 200 or status >= 300:
            raise RuntimeError(f"mihomo reload HTTP {status}")


def _restore_local_proxy_node_after_failed_update(
    original_node: dict | None,
    attempted_node: dict | None,
    *,
    profile_id: str = "",
) -> str:
    if not original_node:
        return "；未读取到更新前节点，已保留最后一次热更新状态"
    try:
        original = remote_proxy._normalize_proxy_node(original_node)
    except Exception:
        return "；更新前节点格式不可恢复，已保留最后一次热更新状态"
    restore_message = ""
    try:
        if profile_id:
            restore_message = reload_local_ai_proxy(
                remote_proxy.format_proxy_node(original),
                profile_id=profile_id,
            )
        else:
            restore_message = reload_local_ai_proxy(remote_proxy.format_proxy_node(original))
    except Exception as exc:
        attempted = remote_proxy.describe_proxy_node(attempted_node or {}) if attempted_node else "当前节点"
        return f"；尝试从 {attempted} 恢复更新前节点失败: {exc}"
    if any(marker in restore_message for marker in ("跳过", "未运行", "不是本工具受管")):
        return f"；恢复更新前节点未执行成功: {restore_message}"
    try:
        restore_probe = probe_local_ai_proxy()
    except Exception as exc:
        return f"；已恢复更新前节点 {remote_proxy.describe_proxy_node(original)}，但恢复后验证失败: {exc}"
    if remote_proxy._probe_summary_all_ok(restore_probe):
        return f"；已恢复更新前节点 {remote_proxy.describe_proxy_node(original)}，验证通过: {remote_proxy._compact_probe_summary(restore_probe)}"
    return (
        f"；已恢复更新前节点 {remote_proxy.describe_proxy_node(original)}，"
        f"但验证仍未完全通过: {remote_proxy._compact_probe_summary(restore_probe)}"
    )


def _read_local_managed_proxy_node() -> dict | None:
    state = _load_state()
    config_path = _managed_local_config_path(state)
    return _read_local_proxy_node_from_config(config_path)


def _read_local_proxy_node_from_config(config_path: Path) -> dict | None:
    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    if remote_proxy.AI_PROXY_CONFIG_MARKER not in content:
        return None
    try:
        parsed = remote_proxy.yaml.safe_load(content)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    proxies = parsed.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        return None
    node = proxies[0]
    if not isinstance(node, dict):
        return None
    try:
        normalized = remote_proxy._normalize_proxy_node(node)
    except Exception:
        return None
    display_name = remote_proxy._managed_proxy_display_name(content)
    if display_name:
        normalized["name"] = display_name
    return normalized


def _capture_vscode_proxy_state(settings: dict) -> dict:
    terminal_env = settings.get("terminal.integrated.env.windows")
    if not isinstance(terminal_env, dict):
        terminal_env = {}
    return {
        "http.proxy": {"exists": "http.proxy" in settings, "value": settings.get("http.proxy")},
        "http.proxySupport": {
            "exists": "http.proxySupport" in settings,
            "value": settings.get("http.proxySupport"),
        },
        "terminal.integrated.env.windows": {
            key: {"exists": key in terminal_env, "value": terminal_env.get(key)}
            for key in remote_proxy.PROXY_ENV_KEYS
        },
    }


def _apply_local_vscode_proxy_settings(settings: dict, mixed_port: int) -> tuple[dict, bool]:
    env = _local_proxy_env_values(mixed_port)
    updated = dict(settings or {})
    changed = False
    proxy_url = env["API_SWITCHER_AI_PROXY_URL"]

    if updated.get("http.proxy") != proxy_url:
        updated["http.proxy"] = proxy_url
        changed = True
    if updated.get("http.proxySupport") != "override":
        updated["http.proxySupport"] = "override"
        changed = True

    terminal_env = updated.get("terminal.integrated.env.windows")
    if not isinstance(terminal_env, dict):
        terminal_env = {}
    else:
        terminal_env = dict(terminal_env)
    for key in remote_proxy.PROXY_ENV_KEYS:
        if terminal_env.get(key) != env[key]:
            terminal_env[key] = env[key]
            changed = True
    if updated.get("terminal.integrated.env.windows") != terminal_env:
        updated["terminal.integrated.env.windows"] = terminal_env
        changed = True
    return updated, changed


def _apply_local_vscode_proxy(mixed_port: int, *, settings: dict | None = None) -> None:
    if settings is None:
        settings = vscode_parser.read_vscode_settings()
    updated, changed = _apply_local_vscode_proxy_settings(settings, mixed_port)
    if changed:
        vscode_parser.write_vscode_settings(updated)


def _restore_vscode_key(settings: dict, key: str, previous: dict, expected_value) -> bool:
    item = previous.get(key)
    if not isinstance(item, dict) or settings.get(key) != expected_value:
        return False
    if item.get("exists"):
        settings[key] = item.get("value")
    else:
        settings.pop(key, None)
    return True


def _restore_vscode_proxy_settings(settings: dict, previous: dict, mixed_port: int) -> tuple[dict, bool]:
    env = _local_proxy_env_values(mixed_port)
    updated = dict(settings or {})
    changed = False
    # Restoring a previous "off" would disable a different client's new
    # proxy. Treat the current editor endpoint as the ownership anchor.
    if _restore_vscode_key(updated, "http.proxy", previous, env["API_SWITCHER_AI_PROXY_URL"]):
        _restore_vscode_key(updated, "http.proxySupport", previous, "override")
        changed = True

    terminal_key = "terminal.integrated.env.windows"
    terminal_env = updated.get(terminal_key)
    if not isinstance(terminal_env, dict):
        terminal_env = {}
    else:
        terminal_env = dict(terminal_env)
    previous_terminal = previous.get(terminal_key)
    if isinstance(previous_terminal, dict):
        for key in remote_proxy.PROXY_ENV_KEYS:
            if terminal_env.get(key) != env[key]:
                continue
            item = previous_terminal.get(key)
            if isinstance(item, dict) and item.get("exists"):
                terminal_env[key] = item.get("value")
            else:
                terminal_env.pop(key, None)
            changed = True
    if changed:
        if terminal_env:
            updated[terminal_key] = terminal_env
        else:
            updated.pop(terminal_key, None)
    return updated, changed


def _restore_local_vscode_proxy(state: dict, mixed_port: int) -> None:
    previous = state.get("previous_vscode")
    if not isinstance(previous, dict):
        return
    settings = vscode_parser.read_vscode_settings()
    updated, changed = _restore_vscode_proxy_settings(settings, previous, mixed_port)
    if changed:
        vscode_parser.write_vscode_settings(updated)


def _local_vscode_proxy_matches(settings: dict, mixed_port: int) -> bool:
    _updated, changed = _apply_local_vscode_proxy_settings(settings, mixed_port)
    return not changed


def _local_vscode_proxy_match_detail(mixed_port: int) -> str:
    try:
        settings = vscode_parser.read_vscode_settings()
    except Exception as exc:
        return f"VS Code 设置读取失败: {exc}"
    return "VS Code 本机设置已指向本机代理" if _local_vscode_proxy_matches(settings, mixed_port) else "VS Code 本机设置未完全指向本机代理"


def _ensure_mihomo_binary() -> Path:
    """Return a usable mihomo binary without blocking startup on GitHub.

    Startup is the wrong place for a release-network dependency: on mainland
    Windows a valid installed core used to wait through every GitHub timeout
    before the proxy that could reach GitHub was even available.  Explicit and
    manual downloads use ``_ensure_latest_mihomo_binary``; background work
    refreshes metadata only.
    """

    # An explicit update owns this lock while it fetches and validates the
    # candidate. Starting/reloading the already usable core must not queue
    # behind that operation. If no usable fallback exists we still wait for
    # the owner, because it may be producing the first core binary.
    if _MIHOMO_BINARY_LOCK.acquire(blocking=False):
        try:
            return _ensure_mihomo_binary_locked(check_updates=False)
        finally:
            _MIHOMO_BINARY_LOCK.release()

    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    if binary_path.is_file() and _try_mihomo_binary_info(binary_path):
        return binary_path
    existing = _find_existing_mihomo_binary()
    if existing and _try_mihomo_binary_info(existing):
        return existing
    with _MIHOMO_BINARY_LOCK:
        return _ensure_mihomo_binary_locked(check_updates=False)


def _ensure_latest_mihomo_binary(*, force_check: bool = False) -> Path:
    """Return a usable core after one bounded official release check."""

    with _MIHOMO_BINARY_LOCK:
        return _ensure_mihomo_binary_locked(
            check_updates=True,
            force_update_check=bool(force_check),
        )


def _check_mihomo_update_availability() -> Path:
    """Refresh official version metadata without downloading a release asset."""

    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    current_info = _try_mihomo_binary_info(binary_path) if binary_path.is_file() else None
    if not current_info:
        raise RuntimeError("现有 mihomo 内核不可用，已跳过后台版本检查")
    metadata = _load_mihomo_release_state()
    if not _mihomo_release_check_due(metadata):
        return binary_path

    check_started_at = time.time()
    try:
        release = _fetch_mihomo_release()
        latest_tag = str(release.get("tag_name") or "").strip()
        latest_version = _mihomo_version_from_text(latest_tag)
        if not latest_version:
            raise RuntimeError("mihomo 最新发行版标签无效")
    except Exception as exc:
        with _MIHOMO_BINARY_LOCK:
            latest_state = _load_mihomo_release_state()
            try:
                newer_check_finished = (
                    float(latest_state.get("checked_at_epoch") or 0) > check_started_at
                )
            except (TypeError, ValueError):
                newer_check_finished = False
            current_info = (
                _try_mihomo_binary_info(binary_path)
                if binary_path.is_file()
                else None
            )
            if not newer_check_finished:
                _record_mihomo_release_failure(
                    latest_state,
                    exc,
                    current_info=current_info,
                )
        if current_info:
            return binary_path
        raise RuntimeError(
            f"mihomo 后台版本检查失败: {_network_error_summary(exc)}"
        ) from exc

    # The metadata request deliberately runs without the binary lock.  This
    # lets an immediate subscription-recovery session use the installed core
    # instead of spending its entire deadline behind a slow GitHub request.
    with _MIHOMO_BINARY_LOCK:
        current_info = (
            _try_mihomo_binary_info(binary_path)
            if binary_path.is_file()
            else None
        )
        if not current_info:
            raise RuntimeError("mihomo 内核在版本检查期间变为不可用")
        metadata = _load_mihomo_release_state()
        try:
            newer_check_finished = (
                float(metadata.get("checked_at_epoch") or 0) > check_started_at
            )
        except (TypeError, ValueError):
            newer_check_finished = False
        if newer_check_finished:
            # A foreground update completed while the metadata request was in
            # flight. Keep its newer release/pending state instead of letting
            # this older background response overwrite it.
            return binary_path
        _save_mihomo_release_state(
            {
                **metadata,
                "checked_at_epoch": time.time(),
                "last_check_success": True,
                "latest_tag": latest_tag,
                "latest_version": latest_version,
                "installed_version": current_info[0],
                "installed_detail": current_info[1],
                "last_error": "",
            }
        )
    return binary_path


def _schedule_mihomo_update_check() -> bool:
    """Check official metadata in the background after the proxy is live."""

    global _MIHOMO_UPDATE_THREAD
    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    if not binary_path.is_file() or not _mihomo_release_check_due(
        _load_mihomo_release_state()
    ):
        return False
    with _MIHOMO_UPDATE_THREAD_LOCK:
        if _MIHOMO_UPDATE_THREAD is not None and _MIHOMO_UPDATE_THREAD.is_alive():
            return False

        def run() -> None:
            global _MIHOMO_UPDATE_THREAD
            try:
                # Do not download a 15-25 MB release package on the same route
                # while Codex and the startup probes are establishing their
                # first connections.  The explicit UI action performs the
                # verified/staged download without restarting a live proxy.
                _check_mihomo_update_availability()
            except Exception as exc:
                # A release check must never degrade the already-live proxy.
                logger.warning("Background mihomo update check failed: %s", _network_error_summary(exc))
            finally:
                with _MIHOMO_UPDATE_THREAD_LOCK:
                    if _MIHOMO_UPDATE_THREAD is threading.current_thread():
                        _MIHOMO_UPDATE_THREAD = None

        _MIHOMO_UPDATE_THREAD = threading.Thread(
            target=run,
            name="api-switcher-mihomo-update",
            daemon=True,
        )
        _MIHOMO_UPDATE_THREAD.start()
        return True


def _ensure_mihomo_binary_locked(
    *,
    check_updates: bool,
    force_update_check: bool = False,
) -> Path:
    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    metadata = _load_mihomo_release_state()
    _apply_pending_mihomo_update(binary_path, metadata=metadata)
    metadata = _load_mihomo_release_state()

    current_info = _try_mihomo_binary_info(binary_path) if binary_path.exists() else None
    if current_info and not check_updates:
        return binary_path
    if not current_info and not check_updates:
        existing = _find_existing_mihomo_binary()
        if existing and _try_mihomo_binary_info(existing):
            return existing
    if (
        current_info
        and not force_update_check
        and not _mihomo_release_check_due(metadata)
    ):
        cached_latest = _mihomo_version_from_text(metadata.get("latest_version"))
        cached_update_missing = (
            metadata.get("last_check_success") is True
            and cached_latest
            and _mihomo_version_key(current_info[0]) < _mihomo_version_key(cached_latest)
            and not MIHOMO_PENDING_BINARY_PATH.exists()
        )
        if not cached_update_missing:
            return binary_path

    try:
        release = _fetch_mihomo_release()
    except Exception as exc:
        _record_mihomo_release_failure(metadata, exc, current_info=current_info)
        if current_info:
            return binary_path
        existing = _find_existing_mihomo_binary()
        if existing:
            return existing
        raise RuntimeError(f"无法取得可用的 mihomo 内核: {_network_error_summary(exc)}") from exc

    latest_tag = str(release.get("tag_name") or "").strip()
    latest_version = _mihomo_version_from_text(latest_tag)
    if not latest_version:
        error = RuntimeError("mihomo 最新发行版标签无效")
        _record_mihomo_release_failure(metadata, error, current_info=current_info)
        if current_info:
            return binary_path
        raise error

    pending_info = (
        _try_mihomo_binary_info(MIHOMO_PENDING_BINARY_PATH)
        if MIHOMO_PENDING_BINARY_PATH.is_file()
        else None
    )
    if MIHOMO_PENDING_BINARY_PATH.exists() and not pending_info:
        MIHOMO_PENDING_BINARY_PATH.unlink(missing_ok=True)
        metadata = _without_mihomo_pending_metadata(metadata)
    if (
        current_info
        and pending_info
        and _mihomo_version_key(pending_info[0]) >= _mihomo_version_key(latest_version)
    ):
        # Repeated clicks while the proxy is running must not download the
        # same 15-25 MB asset again. Preserve the already verified staged core.
        _save_mihomo_release_state(
            {
                **metadata,
                "checked_at_epoch": time.time(),
                "last_check_success": True,
                "latest_tag": latest_tag,
                "latest_version": latest_version,
                "installed_version": current_info[0],
                "installed_detail": current_info[1],
                "pending_tag": latest_tag,
                "pending_version": pending_info[0],
                "pending_detail": pending_info[1],
                "last_error": "",
            }
        )
        return binary_path

    if current_info and _mihomo_version_key(current_info[0]) >= _mihomo_version_key(latest_version):
        _save_mihomo_release_state(
            {
                **metadata,
                "checked_at_epoch": time.time(),
                "last_check_success": True,
                "latest_tag": latest_tag,
                "latest_version": latest_version,
                "installed_version": current_info[0],
                "installed_detail": current_info[1],
                "last_error": "",
            }
        )
        return binary_path

    try:
        download_info = _download_mihomo_binary(MIHOMO_PENDING_BINARY_PATH, release=release)
        pending_state = {
            **metadata,
            "checked_at_epoch": time.time(),
            "last_check_success": True,
            "latest_tag": latest_tag,
            "latest_version": latest_version,
            "pending_tag": latest_tag,
            "pending_version": download_info[0],
            "pending_detail": download_info[1],
            "pending_asset": download_info[2],
            "last_error": "",
        }
        if current_info:
            pending_state["installed_version"] = current_info[0]
            pending_state["installed_detail"] = current_info[1]
        _save_mihomo_release_state(pending_state)
        if _apply_pending_mihomo_update(binary_path, metadata=pending_state):
            return binary_path
        if current_info:
            # The managed process still owns mihomo.exe.  The pending file is
            # applied immediately after that process is stopped for restart.
            return binary_path
        raise RuntimeError("mihomo 新内核已下载，但 Windows 暂时无法替换旧文件")
    except Exception as exc:
        metadata = _load_mihomo_release_state()
        _record_mihomo_release_failure(metadata, exc, current_info=current_info)
        if current_info:
            return binary_path
        existing = _find_existing_mihomo_binary()
        if existing:
            return existing
        raise RuntimeError(f"mihomo 内核下载或校验失败: {_network_error_summary(exc)}") from exc


def _find_existing_mihomo_binary() -> Path | None:
    existing = (
        shutil.which("mihomo")
        or shutil.which("mihomo.exe")
        or shutil.which("clash-meta")
        or shutil.which("clash-meta.exe")
        or shutil.which("clash")
        or shutil.which("clash.exe")
    )
    return Path(existing) if existing else None


def _load_mihomo_release_state() -> dict:
    try:
        if MIHOMO_RELEASE_STATE_PATH.stat().st_size > 1024 * 1024:
            return {}
        data = json.loads(MIHOMO_RELEASE_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_mihomo_release_state(state: dict) -> None:
    payload = dict(state) if isinstance(state, dict) else {}
    payload["schema"] = 1
    payload["updated_at"] = remote_proxy._now_iso()
    atomic_write_text(
        MIHOMO_RELEASE_STATE_PATH,
        json.dumps(payload, ensure_ascii=False, indent=2),
    )


def _local_mihomo_core_status_detail() -> str:
    binary_path = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    metadata = _load_mihomo_release_state()
    installed_version = _mihomo_version_from_text(metadata.get("installed_version"))
    if not installed_version and binary_path.exists():
        current_info = _try_mihomo_binary_info(binary_path)
        installed_version = current_info[0] if current_info else ""
    pending_version = (
        _mihomo_version_from_text(metadata.get("pending_version"))
        if MIHOMO_PENDING_BINARY_PATH.is_file()
        else ""
    )
    latest_version = _mihomo_version_from_text(metadata.get("latest_version"))

    if pending_version:
        current = f"v{installed_version}" if installed_version else "当前版本"
        return f"mihomo 内核 {current}（v{pending_version} 已校验，待代理重启时应用）"
    if installed_version and latest_version and metadata.get("last_check_success") is True:
        if _mihomo_version_key(installed_version) >= _mihomo_version_key(latest_version):
            return f"mihomo 内核 v{installed_version}（最近检查为最新）"
        return (
            f"mihomo 内核 v{installed_version}（发现最新 v{latest_version}，"
            "可在 Win11 代理页手动下载，不影响当前连接）"
        )
    if installed_version and metadata.get("last_check_success") is False:
        return f"mihomo 内核 v{installed_version}（更新检查失败，已安全保留现有内核）"
    if installed_version:
        return f"mihomo 内核 v{installed_version}（尚未检查更新）"
    if binary_path.exists():
        return "mihomo 内核文件存在，但版本自检未通过"
    return ""


def _mihomo_release_check_due(metadata: dict, *, now: float | None = None) -> bool:
    try:
        checked_at = float(metadata.get("checked_at_epoch") or 0)
    except (TypeError, ValueError):
        checked_at = 0
    if checked_at <= 0:
        return True
    ttl = (
        MIHOMO_RELEASE_CHECK_TTL_SECONDS
        if metadata.get("last_check_success") is True
        else MIHOMO_RELEASE_FAILURE_RETRY_SECONDS
    )
    age = (time.time() if now is None else float(now)) - checked_at
    return age < 0 or age >= ttl


def _record_mihomo_release_failure(
    metadata: dict,
    error: Exception,
    *,
    current_info: tuple[str, str] | None,
) -> None:
    updated = {
        **(metadata if isinstance(metadata, dict) else {}),
        "checked_at_epoch": time.time(),
        "last_check_success": False,
        "last_error": _network_error_summary(error),
    }
    if current_info:
        updated["installed_version"] = current_info[0]
        updated["installed_detail"] = current_info[1]
    try:
        _save_mihomo_release_state(updated)
    except OSError:
        return


def _mihomo_version_from_text(value: object) -> str:
    match = re.search(r"(?<!\d)v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", str(value or ""))
    return match.group(1) if match else ""


def _mihomo_version_key(value: object) -> tuple[int, int, int]:
    version = _mihomo_version_from_text(value)
    if not version:
        return (-1, -1, -1)
    return tuple(int(part) for part in version.split("-", 1)[0].split(".")[:3])


def _mihomo_binary_info(binary_path: Path) -> tuple[str, str]:
    completed = subprocess.run(
        [str(binary_path), "-v"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=10,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    detail = next((line.strip() for line in completed.stdout.splitlines() if line.strip()), "")
    version = _mihomo_version_from_text(detail)
    if completed.returncode != 0 or not version or "mihomo" not in detail.casefold():
        raise RuntimeError(f"mihomo 内核自检失败: {detail or completed.returncode}")
    return version, detail[:300]


def _try_mihomo_binary_info(binary_path: Path) -> tuple[str, str] | None:
    try:
        return _mihomo_binary_info(binary_path)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None


def _apply_pending_mihomo_update(binary_path: Path, *, metadata: dict | None = None) -> bool:
    if binary_path != LOCAL_PROXY_BIN_DIR / "mihomo.exe":
        return False
    state = dict(metadata or _load_mihomo_release_state())
    if not MIHOMO_PENDING_BINARY_PATH.exists():
        _clear_mihomo_pending_metadata(state)
        return False
    if _managed_local_proxy_is_running():
        return False
    pending_info = _try_mihomo_binary_info(MIHOMO_PENDING_BINARY_PATH)
    if not pending_info:
        MIHOMO_PENDING_BINARY_PATH.unlink(missing_ok=True)
        _clear_mihomo_pending_metadata(state)
        return False
    current_info = _try_mihomo_binary_info(binary_path) if binary_path.exists() else None
    if current_info and _mihomo_version_key(pending_info[0]) <= _mihomo_version_key(current_info[0]):
        MIHOMO_PENDING_BINARY_PATH.unlink(missing_ok=True)
        state = _without_mihomo_pending_metadata(state)
        state["installed_version"] = current_info[0]
        state["installed_detail"] = current_info[1]
        _save_mihomo_release_state(state)
        return False
    try:
        binary_path.parent.mkdir(parents=True, exist_ok=True)
        replace_with_retry(MIHOMO_PENDING_BINARY_PATH, binary_path)
    except OSError:
        return False
    state = dict(metadata or _load_mihomo_release_state())
    state.pop("pending_tag", None)
    state.pop("pending_version", None)
    state.pop("pending_detail", None)
    state.pop("pending_asset", None)
    state["installed_version"] = pending_info[0]
    state["installed_detail"] = pending_info[1]
    state["installed_tag"] = state.get("latest_tag") or f"v{pending_info[0]}"
    state["installed_at"] = remote_proxy._now_iso()
    _save_mihomo_release_state(state)
    return True


def _without_mihomo_pending_metadata(metadata: dict) -> dict:
    state = dict(metadata or {})
    for key in ("pending_tag", "pending_version", "pending_detail", "pending_asset"):
        state.pop(key, None)
    return state


def _clear_mihomo_pending_metadata(metadata: dict) -> None:
    state = dict(metadata or {})
    cleaned = _without_mihomo_pending_metadata(state)
    if cleaned == state:
        return
    try:
        _save_mihomo_release_state(cleaned)
    except OSError:
        # Stale status metadata must never prevent use of the working core.
        return


def _windows_asset_pattern() -> str:
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "windows-arm64"
    if machine in {"amd64", "x86_64", "x64"}:
        return "windows-amd64"
    raise RuntimeError(f"不支持的 Windows 架构: {platform.machine()}")


def _pick_mihomo_asset(assets: list[dict], pattern: str, tag_name: str = "") -> dict:
    def usable(asset: dict) -> bool:
        name = str(asset.get("name") or "").lower()
        if pattern not in name:
            return False
        if not name.endswith((".zip", ".gz", ".exe")):
            return False
        return not any(token in name for token in ("sha256", "checksums"))

    candidates = [asset for asset in assets if usable(asset)]
    if not candidates:
        raise RuntimeError(f"没有找到匹配 {pattern} 的 mihomo Windows 发行包")

    normalized_tag = str(tag_name or "").strip().lower()
    canonical_names = {
        f"mihomo-{pattern}-{normalized_tag}{extension}"
        for extension in (".zip", ".gz", ".exe")
        if normalized_tag
    }
    canonical_names.update(f"mihomo-{pattern}{extension}" for extension in (".zip", ".gz", ".exe"))

    def rank(asset: dict) -> tuple[int, int, str]:
        name = str(asset.get("name") or "").lower()
        if name in canonical_names:
            variant_rank = 0
        elif "compatible" in name:
            variant_rank = 30
        elif re.search(r"-(?:go\d+|v[1-3])(?:-|\.)", name):
            variant_rank = 20
        else:
            variant_rank = 10
        extension_rank = 0 if name.endswith(".zip") else 1 if name.endswith(".gz") else 2
        return variant_rank, extension_rank, name

    return min(candidates, key=rank)


def _fetch_mihomo_release() -> dict:
    release_request = urllib.request.Request(
        MIHOMO_RELEASE_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "API-Switcher/1.0",
        },
    )
    payload = _read_url_with_retries(
        release_request,
        timeout=45,
        label="读取 mihomo 最新版本",
        max_bytes=MIHOMO_RELEASE_METADATA_MAX_BYTES,
    )
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("mihomo 最新发行版响应不是有效 JSON") from exc
    if not isinstance(data, dict) or not _mihomo_version_from_text(data.get("tag_name")):
        raise RuntimeError("mihomo 最新发行版响应缺少有效版本")
    if not isinstance(data.get("assets"), list):
        raise RuntimeError("mihomo 最新发行版响应缺少资源列表")
    return data


def _download_mihomo_binary(target: Path, *, release: dict | None = None) -> tuple[str, str, str]:
    pattern = _windows_asset_pattern()
    data = release or _fetch_mihomo_release()
    tag_name = str(data.get("tag_name") or "").strip()
    expected_version = _mihomo_version_from_text(tag_name)
    asset = _pick_mihomo_asset(data.get("assets") or [], pattern, tag_name)
    url = str(asset.get("browser_download_url") or "")
    if not url:
        raise RuntimeError("mihomo 发行包缺少下载地址")
    asset_request = urllib.request.Request(url, headers={"User-Agent": "API-Switcher/1.0"})
    payload = _read_url_with_retries(
        asset_request,
        timeout=180,
        label="下载 mihomo Windows 发行包",
        max_bytes=MIHOMO_RELEASE_ASSET_MAX_BYTES,
    )
    _verify_mihomo_release_asset(asset, payload)
    candidate = target.with_name(f"{target.stem}.{uuid.uuid4().hex}.candidate{target.suffix or '.exe'}")
    try:
        _write_mihomo_payload(candidate, url, payload)
        version, detail = _mihomo_binary_info(candidate)
        if expected_version and _mihomo_version_key(version) != _mihomo_version_key(expected_version):
            raise RuntimeError(f"mihomo 内核版本校验失败: 期望 {expected_version}，实际 {version}")
        lowered = detail.casefold()
        expected_arch = "arm64" if pattern.endswith("arm64") else "amd64"
        if "windows" not in lowered or expected_arch not in lowered:
            raise RuntimeError(f"mihomo 内核平台校验失败: {detail}")
        replace_with_retry(candidate, target)
        return version, detail, str(asset.get("name") or "")
    finally:
        candidate.unlink(missing_ok=True)


def _verify_mihomo_release_asset(asset: dict, payload: bytes) -> None:
    try:
        expected_size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        expected_size = 0
    if expected_size > 0 and len(payload) != expected_size:
        raise RuntimeError(f"mihomo 发行包大小校验失败: 期望 {expected_size}，实际 {len(payload)}")
    digest = str(asset.get("digest") or "").strip().lower()
    if not digest:
        return
    algorithm, separator, expected = digest.partition(":")
    if separator != ":" or algorithm != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError("mihomo 发行包提供了无法识别的摘要")
    actual = hashlib.sha256(payload).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise RuntimeError("mihomo 发行包 SHA-256 校验失败")


def _read_url_with_retries(
    request: urllib.request.Request,
    *,
    timeout: int,
    label: str,
    retries: int = MIHOMO_DOWNLOAD_RETRIES,
    max_bytes: int | None = None,
) -> bytes:
    try:
        attempts = max(1, int(retries))
    except (TypeError, ValueError):
        attempts = MIHOMO_DOWNLOAD_RETRIES
    total_timeout = max(1.0, float(timeout or 1))
    deadline = time.monotonic() + total_timeout
    last_error: Exception | None = None
    proxy_diagnostic = remote_proxy._subscription_proxy_environment_diagnostic(
        request.full_url
    )
    for attempt in range(1, attempts + 1):
        if proxy_diagnostic.has_invalid_proxy:
            # Core metadata/assets are public downloads. A refused loopback
            # proxy cannot help, so skip it immediately instead of spending a
            # large first-attempt slice before reaching the safe direct route.
            openers = [
                (
                    "失效本机代理直连回退",
                    urllib.request.build_opener(urllib.request.ProxyHandler({})),
                )
            ]
        else:
            openers = [("当前网络配置", None)]
        if not proxy_diagnostic.has_invalid_proxy and _environment_has_http_proxy():
            openers.append(("直连回退", urllib.request.build_opener(urllib.request.ProxyHandler({}))))
        errors = []
        for mode_index, (_mode, opener) in enumerate(openers):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = TimeoutError(f"{label}超过总等待时间")
                break
            remaining_slots = max(
                1,
                (attempts - attempt) * len(openers) + len(openers) - mode_index,
            )
            request_timeout = max(0.5, min(total_timeout, remaining / remaining_slots))
            try:
                response_context = (
                    urllib.request.urlopen(request, timeout=request_timeout)
                    if opener is None
                    else opener.open(request, timeout=request_timeout)
                )
                with response_context as response:
                    return _read_bounded_response(response, max_bytes=max_bytes, label=label)
            except Exception as exc:
                last_error = exc
                errors.append(_network_error_summary(exc))
        if errors:
            last_error = RuntimeError("；".join(dict.fromkeys(errors)))
        if attempt < attempts:
            delay = remote_proxy._retry_delay_seconds(1.0, attempt)
            remaining = deadline - time.monotonic()
            if delay > 0 and remaining > 0:
                time.sleep(min(delay, remaining))
    suffix = f"（已重试 {attempts} 次）" if attempts > 1 else ""
    raise RuntimeError(f"{label}失败{suffix}: {_network_error_summary(last_error)}") from last_error


def _environment_has_http_proxy() -> bool:
    proxies = urllib.request.getproxies()
    return any(str(proxies.get(key) or "").strip() for key in ("http", "https", "all"))


def _read_bounded_response(response, *, max_bytes: int | None, label: str) -> bytes:
    if max_bytes is None:
        return response.read()
    limit = max(1, int(max_bytes))
    headers = getattr(response, "headers", None)
    content_length = headers.get("Content-Length") if headers is not None else None
    try:
        declared = int(content_length) if content_length is not None else 0
    except (TypeError, ValueError):
        declared = 0
    if declared > limit:
        raise RuntimeError(f"{label}响应过大: {declared} 字节")
    payload = response.read(limit + 1)
    if len(payload) > limit:
        raise RuntimeError(f"{label}响应超过 {limit} 字节限制")
    return payload


def _network_error_summary(error: object) -> str:
    text = str(error or "未知错误").strip() or "未知错误"
    # Do not echo credentials embedded in a proxy URL or a signed download URL.
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1***@", text)
    text = re.sub(r"(?i)([?&](?:token|sig|signature|key|auth)=)[^&\s]+", r"\1***", text)
    return text[:600]


def _probe_url_through_proxy(proxy_url: str, label: str, url: str, timeout: int = 8) -> LocalAIProxyProbeResult:
    # urllib's ProxyHandler still consults NO_PROXY.  The managed proxy probe
    # must never turn into a direct request merely because the parent process
    # carries NO_PROXY='*' or an AI hostname override.
    return _probe_ai_url_through_explicit_http_proxy(proxy_url, label, url, timeout)


def _probe_ai_url_through_explicit_http_proxy(
    proxy_url: str,
    label: str,
    url: str,
    timeout: int = 8,
) -> LocalAIProxyProbeResult:
    """Probe an HTTPS target through an explicit CONNECT tunnel.

    This deliberately avoids urllib's environment-aware proxy bypass logic, so
    HTTP(S)_PROXY and NO_PROXY cannot silently turn a node test into a direct
    request from the host.
    """

    started = time.monotonic()
    connection = None
    try:
        proxy = urlparse(proxy_url)
        target = urlparse(url)
        if proxy.scheme.lower() != "http" or not proxy.hostname or not proxy.port:
            raise ValueError("临时代理地址必须是带端口的 HTTP 地址")
        if target.scheme.lower() != "https" or not target.hostname:
            raise ValueError("AI 探测目标必须是 HTTPS 地址")
        target_port = int(target.port or 443)
        target_path = target.path or "/"
        if target.query:
            target_path += "?" + target.query

        connection = http.client.HTTPSConnection(
            proxy.hostname,
            int(proxy.port),
            timeout=max(1, min(60, int(timeout or 8))),
            context=ssl.create_default_context(),
        )
        connection.set_tunnel(target.hostname, target_port)
        host_header = target.hostname if target_port == 443 else f"{target.hostname}:{target_port}"
        connection.request(
            "GET",
            target_path,
            headers={
                "Host": host_header,
                "Accept": "application/json,text/plain,*/*",
                "User-Agent": "API-Switcher/1.0",
            },
        )
        response = connection.getresponse()
        status = int(response.status or 0)
        payload = response.read(64 * 1024 + 1)
        headers = {str(key).lower(): str(value) for key, value in response.getheaders()}
        if len(payload) > 64 * 1024:
            raise ValueError("服务响应超过大小限制")
        length = headers.get("content-length", "").strip()
        if length and (not length.isdecimal() or int(length) != len(payload)):
            raise ValueError("服务响应不完整或 Content-Length 无效")
        body = payload.decode("utf-8", errors="replace")
        ok, exit_country, detail = _classify_ai_probe_response(label, status, body, headers)
        return LocalAIProxyProbeResult(
            label=label,
            ok=ok,
            status=status,
            detail=detail,
            elapsed_ms=_elapsed_ms(started),
            exit_country=exit_country,
        )
    except Exception as exc:
        return LocalAIProxyProbeResult(
            label=label,
            ok=False,
            detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:160],
            elapsed_ms=_elapsed_ms(started),
        )
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _post_unauthenticated_json_through_explicit_http_proxy(
    proxy_url: str,
    url: str,
    payload: bytes,
    *,
    timeout: int = 8,
) -> LocalAIProxyProbeResult:
    """POST fixed JSON through the isolated proxy without credentials."""

    started = time.monotonic()
    deadline = started + LOCAL_PROXY_DEEP_OPERATION_DEADLINE_SECONDS
    connection = None
    try:
        initial_timeout = _prepare_deep_probe_io(
            None,
            deadline,
            timeout,
            "compact 路径连接",
        )
        connection, _target, target_path, host_header = _open_explicit_https_proxy_connection(
            proxy_url,
            url,
            initial_timeout,
        )
        _prepare_deep_probe_io(connection, deadline, timeout, "compact 请求头")
        connection.putrequest(
            "POST",
            target_path,
            skip_host=True,
            skip_accept_encoding=True,
        )
        connection.putheader("Host", host_header)
        connection.putheader("Accept", "application/json")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(payload)))
        connection.putheader("User-Agent", "API-Switcher/1.0")
        connection.endheaders()
        for offset in range(0, len(payload), LOCAL_PROXY_DEEP_IO_CHUNK_BYTES):
            _prepare_deep_probe_io(connection, deadline, timeout, "compact 请求体")
            connection.send(payload[offset : offset + LOCAL_PROXY_DEEP_IO_CHUNK_BYTES])
            _ensure_deep_probe_active(deadline, "compact 请求体")
        _prepare_deep_probe_io(connection, deadline, timeout, "compact 响应头")
        response = connection.getresponse()
        _ensure_deep_probe_active(deadline, "compact 响应头")
        status = int(response.status or 0)
        body = _read_bounded_probe_response(
            response,
            connection,
            deadline,
            timeout,
            max_bytes=64 * 1024,
            phase="compact 响应体",
        ).decode("utf-8", errors="replace")
        ok, detail = _classify_codex_compact_probe_response(status, body)
        return LocalAIProxyProbeResult(
            label="Codex 大请求网络近似",
            ok=ok,
            status=status,
            detail=detail,
            elapsed_ms=_elapsed_ms(started),
        )
    except Exception as exc:
        return LocalAIProxyProbeResult(
            label="Codex 大请求网络近似",
            ok=False,
            detail=(str(exc).strip() or type(exc).__name__).splitlines()[0][:180],
            elapsed_ms=_elapsed_ms(started),
        )
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _download_exact_bytes_through_explicit_http_proxy(
    proxy_url: str,
    url: str,
    expected_bytes: int,
    *,
    timeout: int = 8,
) -> tuple[bool, int, str]:
    started = time.monotonic()
    deadline = started + LOCAL_PROXY_DEEP_OPERATION_DEADLINE_SECONDS
    connection = None
    received = 0
    try:
        initial_timeout = _prepare_deep_probe_io(
            None,
            deadline,
            timeout,
            "下载连接",
        )
        connection, target, target_path, host_header = _open_explicit_https_proxy_connection(
            proxy_url,
            url,
            initial_timeout,
        )
        _prepare_deep_probe_io(connection, deadline, timeout, "下载请求")
        connection.request(
            "GET",
            target_path,
            headers={
                "Host": host_header,
                "Accept": "application/octet-stream",
                "User-Agent": "API-Switcher/1.0",
            },
        )
        _prepare_deep_probe_io(connection, deadline, timeout, "下载响应头")
        response = connection.getresponse()
        _ensure_deep_probe_active(deadline, "下载响应头")
        status = int(response.status or 0)
        if status < 200 or status >= 300:
            return False, 0, f"HTTP {status or '无状态'}"
        while received <= expected_bytes:
            _prepare_deep_probe_io(connection, deadline, timeout, "下载响应体")
            chunk = response.read(
                min(LOCAL_PROXY_DEEP_IO_CHUNK_BYTES, expected_bytes + 1 - received)
            )
            _ensure_deep_probe_active(deadline, "下载响应体")
            if not chunk:
                break
            received += len(chunk)
        if received != expected_bytes:
            return False, received, f"期望 {expected_bytes} 字节，实收 {received} 字节"
        content_length = str(response.getheader("Content-Length") or "").strip()
        if content_length:
            try:
                if int(content_length) != expected_bytes:
                    return False, received, f"Content-Length={content_length} 与实收不一致"
            except ValueError:
                return False, received, f"Content-Length 非整数: {content_length}"
        return True, received, f"精确收到 {received} 字节"
    except Exception as exc:
        return False, received, (str(exc).strip() or type(exc).__name__).splitlines()[0][:200]
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _upload_exact_bytes_through_explicit_http_proxy(
    proxy_url: str,
    url: str,
    expected_bytes: int,
    *,
    timeout: int = 8,
) -> tuple[bool, int, str]:
    started = time.monotonic()
    deadline = started + LOCAL_PROXY_DEEP_OPERATION_DEADLINE_SECONDS
    connection = None
    try:
        initial_timeout = _prepare_deep_probe_io(
            None,
            deadline,
            timeout,
            "上传连接",
        )
        connection, _target, target_path, host_header = _open_explicit_https_proxy_connection(
            proxy_url,
            url,
            initial_timeout,
        )
        separator = "&" if "?" in target_path else "?"
        upload_path = f"{target_path}{separator}bytes={expected_bytes}"
        _prepare_deep_probe_io(connection, deadline, timeout, "上传请求头")
        connection.putrequest(
            "POST",
            upload_path,
            skip_host=True,
            skip_accept_encoding=True,
        )
        connection.putheader("Host", host_header)
        connection.putheader("Accept", "application/json,text/plain,*/*")
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(expected_bytes))
        connection.putheader("User-Agent", "API-Switcher/1.0")
        connection.endheaders()
        chunk = b"0" * min(LOCAL_PROXY_DEEP_IO_CHUNK_BYTES, expected_bytes)
        sent = 0
        while sent < expected_bytes:
            _prepare_deep_probe_io(connection, deadline, timeout, "上传请求体")
            send_size = min(len(chunk), expected_bytes - sent)
            connection.send(chunk[:send_size])
            sent += send_size
            _ensure_deep_probe_active(deadline, "上传请求体")
        _prepare_deep_probe_io(connection, deadline, timeout, "上传响应头")
        response = connection.getresponse()
        _ensure_deep_probe_active(deadline, "上传响应头")
        status = int(response.status or 0)
        if status < 200 or status >= 300:
            return False, 0, f"HTTP {status or '无状态'}"
        acknowledged = _cloudflare_upload_acknowledged_bytes(response)
        if acknowledged != expected_bytes:
            return False, 0, f"服务端回传 {acknowledged} 字节，期望 {expected_bytes}"
        return True, expected_bytes, f"上传 {expected_bytes} 字节，服务端已核对"
    except Exception as exc:
        return False, 0, (str(exc).strip() or type(exc).__name__).splitlines()[0][:200]
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _open_explicit_https_proxy_connection(
    proxy_url: str,
    url: str,
    timeout: float,
):
    proxy = urlparse(proxy_url)
    target = urlparse(url)
    if proxy.scheme.lower() != "http" or not proxy.hostname or not proxy.port:
        raise ValueError("临时代理地址必须是带端口的 HTTP 地址")
    if target.scheme.lower() != "https" or not target.hostname:
        raise ValueError("深度传输目标必须是 HTTPS 地址")
    target_port = int(target.port or 443)
    target_path = target.path or "/"
    if target.query:
        target_path += "?" + target.query
    connection = http.client.HTTPSConnection(
        proxy.hostname,
        int(proxy.port),
        timeout=max(0.05, min(60.0, float(timeout or 8))),
        context=ssl.create_default_context(),
    )
    connection.set_tunnel(target.hostname, target_port)
    host_header = target.hostname if target_port == 443 else f"{target.hostname}:{target_port}"
    return connection, target, target_path, host_header


def _ensure_deep_probe_active(deadline: float, phase: str) -> float:
    if _ISOLATED_MIHOMO_SHUTTING_DOWN.is_set():
        raise RuntimeError(f"应用正在退出，已取消{phase}")
    remaining = float(deadline) - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{phase}超过总截止时间")
    return remaining


def _prepare_deep_probe_io(
    connection,
    deadline: float,
    timeout: int | float,
    phase: str,
) -> float:
    """Check cancellation/deadline and tighten the next blocking socket operation."""

    remaining = _ensure_deep_probe_active(deadline, phase)
    try:
        base_timeout = float(timeout or 8)
    except (TypeError, ValueError):
        base_timeout = 8.0
    io_timeout = max(0.001, min(60.0, base_timeout, remaining))
    if connection is not None:
        connection.timeout = io_timeout
        sock = getattr(connection, "sock", None)
        settimeout = getattr(sock, "settimeout", None)
        if callable(settimeout):
            settimeout(io_timeout)
    return io_timeout


def _read_bounded_probe_response(
    response,
    connection,
    deadline: float,
    timeout: int | float,
    *,
    max_bytes: int,
    phase: str,
) -> bytes:
    content_length = str(response.getheader("Content-Length") or "").strip()
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise ValueError(f"{phase} Content-Length 非整数") from exc
        if declared_length < 0 or declared_length > max_bytes:
            raise ValueError(f"{phase} Content-Length 超出限制")
    else:
        declared_length = None

    payload = bytearray()
    while len(payload) <= max_bytes:
        _prepare_deep_probe_io(connection, deadline, timeout, phase)
        chunk = response.read(
            min(16 * 1024, max_bytes + 1 - len(payload))
        )
        _ensure_deep_probe_active(deadline, phase)
        if not chunk:
            break
        payload.extend(chunk)
    if len(payload) > max_bytes:
        raise ValueError(f"{phase}超过 {max_bytes} 字节限制")
    if declared_length is not None and len(payload) != declared_length:
        raise ValueError(
            f"{phase}不完整：Content-Length={declared_length}，实收 {len(payload)}"
        )
    return bytes(payload)


def _cloudflare_upload_acknowledged_bytes(response, body: bytes = b"") -> int:
    """Return Cloudflare's exact byte receipt; all ambiguity fails closed."""

    del body  # Compatibility with older internal callers; body is never trusted as a receipt.
    values = []
    getheaders = getattr(response, "getheaders", None)
    if callable(getheaders):
        values = [
            str(value).strip()
            for key, value in getheaders()
            if str(key).strip().casefold() == "cf-meta-upload-bytes"
        ]
    else:
        getheader = getattr(response, "getheader", None)
        if callable(getheader):
            value = getheader("cf-meta-upload-bytes")
            if value is not None:
                values = [str(value).strip()]
    if not values:
        raise ValueError("上传响应缺少 cf-meta-upload-bytes 回执")
    if len(values) != 1:
        raise ValueError("上传响应包含重复的 cf-meta-upload-bytes 回执")
    if re.fullmatch(r"[0-9]+", values[0]) is None:
        raise ValueError("cf-meta-upload-bytes 回执不是合法非负整数")
    return int(values[0])


def _classify_codex_compact_probe_response(status: int, body: str) -> tuple[bool, str]:
    """Accept only a complete OpenAI-shaped unauthenticated response."""

    if status != 401:
        return False, f"HTTP {status or '无状态'}，未收到预期的无认证响应"
    try:
        parsed = json.loads(str(body or ""))
    except (json.JSONDecodeError, TypeError, ValueError):
        return False, "HTTP 401，但结构化响应不完整"
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(error, dict):
        return False, "HTTP 401，但缺少 OpenAI error 结构"
    message = str(error.get("message") or "").casefold()
    error_type = str(error.get("type") or "").casefold()
    auth_challenge = any(
        token in f"{message} {error_type}"
        for token in ("api key", "authentication", "unauthorized", "invalid_api_key")
    )
    if not auth_challenge:
        return False, "HTTP 401，但未确认 OpenAI 无认证错误"
    return True, "HTTP 401 OpenAI 无认证结构完整（未调用真实 compact）"


def _classify_ai_probe_response(
    label: str,
    status: int,
    body: str,
    headers: dict[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Validate that a response is recognizably from the intended AI service."""

    if status == 429:
        return False, "", "HTTP 429 限流"
    if status <= 0 or status >= 500:
        return False, "", f"HTTP {status or '无状态'}"
    text = str(body or "")[: 64 * 1024]
    lowered = text.lower()
    headers = headers or {}
    if label == "HTTPS 连通性":
        identified = status == 204 and not text.strip()
        return identified, "", f"HTTP {status}，" + (
            "HTTPS 实际转发已确认" if identified else "连通性目标响应不符合预期"
        )
    if label in {"ChatGPT 出口", "OpenAI/ChatGPT"}:
        trace = {}
        for line in text.splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip():
                trace[key.strip().lower()] = value.strip()
        exit_country = trace.get("loc", "")
        identified = status == 200 and bool(exit_country) and bool(trace.get("ip") or trace.get("colo"))
        if not identified:
            return False, exit_country, f"HTTP {status}，响应不是有效 ChatGPT trace"
        if remote_proxy.proxy_region_is_hong_kong(exit_country):
            return False, exit_country, f"HTTP 200，ChatGPT 出口 loc={exit_country}（香港）"
        return True, exit_country, f"HTTP 200，ChatGPT 出口 loc={exit_country}"

    json_error_shape = '"error"' in lowered or '"type"' in lowered
    if label == "OpenAI API":
        try:
            parsed_error = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed_error = {}
        error = parsed_error.get("error") if isinstance(parsed_error, dict) else None
        error = error if isinstance(error, dict) else {}
        challenge = (str(error.get("message") or "") + " " + str(error.get("type") or "")).casefold()
        identified = status == 401 and any(
            token in challenge for token in ("api key", "authentication", "unauthorized", "invalid_api_key")
        )
        return identified, "", f"HTTP {status}" + (
            "，OpenAI API 身份已确认" if identified else "，未确认 OpenAI API 身份"
        )

    if label == "Claude/Anthropic":
        try:
            parsed_error = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed_error = {}
        error = parsed_error.get("error") if isinstance(parsed_error, dict) else None
        error = error if isinstance(error, dict) else {}
        error_text = (str(error.get("type") or "") + " " + str(error.get("message") or "")).casefold()
        identified = (
            status in {400, 401}
            and any(
                token in error_text
                for token in (
                    "api key", "authentication", "unauthorized",
                    "x-api-key", "anthropic-version",
                )
            )
            and not any(token in error_text for token in (
                "region", "country", "location", "not supported", "disabled", "quota", "policy", "blocked",
            ))
        )
        return identified, "", f"HTTP {status}" + ("，Anthropic 身份已确认" if identified else "，未确认 Anthropic 身份")

    if label == "Gemini/Google AI":
        identified = False
        if status in {400, 401, 403} and json_error_shape:
            try:
                parsed_error = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed_error = {}
            error = parsed_error.get("error") if isinstance(parsed_error, dict) else None
            error = error if isinstance(error, dict) else {}
            message = str(error.get("message") or "").casefold()
            error_status = str(error.get("status") or "").casefold()
            credential_challenge = any(
                token in message
                for token in ("api key", "unregistered caller", "credential")
            )
            policy_rejection = any(
                token in message
                for token in ("region", "country", "location", "not supported", "disabled", "quota", "policy", "blocked")
            )
            identified = (
                credential_challenge
                and not policy_rejection
                and error_status in {"", "permission_denied", "unauthenticated", "invalid_argument"}
            )
        return identified, "", f"HTTP {status}" + ("，Google AI 身份已确认" if identified else "，未确认 Google AI 身份")
    return False, "", "未知 AI 探测目标"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _write_mihomo_payload(target: Path, url: str, payload: bytes) -> None:
    lower_url = url.lower()
    if lower_url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            exe_entries = [
                entry
                for entry in archive.infolist()
                if not entry.is_dir()
                and entry.filename.lower().endswith(".exe")
                and ("mihomo" in entry.filename.lower() or "clash" in entry.filename.lower())
            ]
            if not exe_entries:
                raise RuntimeError("mihomo zip 里没有找到可执行文件")
            exe_entries.sort(
                key=lambda entry: (
                    0 if Path(entry.filename).name.casefold() == "mihomo.exe" else 1,
                    len(Path(entry.filename).parts),
                    entry.filename.casefold(),
                )
            )
            selected = exe_entries[0]
            if selected.file_size > MIHOMO_BINARY_MAX_BYTES:
                raise RuntimeError("mihomo zip 中的可执行文件过大")
            with archive.open(selected) as handle:
                content = handle.read(MIHOMO_BINARY_MAX_BYTES + 1)
    elif lower_url.endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as handle:
            content = handle.read(MIHOMO_BINARY_MAX_BYTES + 1)
    else:
        content = payload
    if not content or len(content) > MIHOMO_BINARY_MAX_BYTES:
        raise RuntimeError("mihomo 可执行文件为空或超过大小限制")
    if target.suffix.casefold() == ".exe" and not content.startswith(b"MZ"):
        raise RuntimeError("mihomo Windows 可执行文件头校验失败")
    atomic_write_bytes(target, content)


def _read_pid() -> int | None:
    try:
        return int(LOCAL_PROXY_PID_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _managed_local_proxy_is_running(state: dict | None = None) -> bool:
    pid = _read_pid()
    return bool(pid and _is_pid_running(pid) and _is_managed_mihomo_pid(pid, state=state or _load_state()))


def _is_pid_running(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        return _is_windows_pid_running(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_windows_pid_running(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _windows_process_image_path(pid: int) -> str:
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return buffer.value
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _normalize_existing_path(path: str | Path | None) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(str(Path(path).resolve(strict=False)))
    except Exception:
        return os.path.normcase(str(path))


def _is_managed_mihomo_pid(
    pid: int,
    state: dict | None = None,
    binary_path: str | Path | None = None,
) -> bool:
    if not pid or not _is_pid_running(pid):
        return False
    if os.name != "nt":
        return True

    image_path = _windows_process_image_path(pid)
    if not image_path:
        return False
    image_name = Path(image_path).name.lower()
    if image_name not in {"mihomo.exe", "clash.exe"}:
        return False

    expected_paths = []
    if binary_path:
        expected_paths.append(binary_path)
    stored_binary = (state or {}).get("binary_path") if isinstance(state, dict) else None
    if stored_binary:
        expected_paths.append(stored_binary)
    expected_paths.append(LOCAL_PROXY_BIN_DIR / "mihomo.exe")

    image_normalized = _normalize_existing_path(image_path)
    for expected in expected_paths:
        if image_normalized and image_normalized == _normalize_existing_path(expected):
            return True
    return False


def _cleanup_managed_process(binary_path: Path, state: dict | None = None) -> None:
    pid = _read_pid()
    if pid and _is_managed_mihomo_pid(pid, state=state, binary_path=binary_path):
        _terminate_pid(pid)
    LOCAL_PROXY_PID_PATH.unlink(missing_ok=True)


def _terminate_pid(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return not _is_pid_running(pid)
    for _ in range(20):
        if not _is_pid_running(pid):
            return True
        time.sleep(0.2)
    _force_terminate_pid(pid)
    for _ in range(10):
        if not _is_pid_running(pid):
            return True
        time.sleep(0.2)
    return False


def _force_terminate_pid(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=10,
                check=False,
            )
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception:
        return


def _is_port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", int(port))) == 0


def _next_local_mihomo_start_binary(binary_path: Path) -> Path:
    """Return the binary that the next managed start will actually attempt."""

    managed_binary = LOCAL_PROXY_BIN_DIR / "mihomo.exe"
    if binary_path != managed_binary or not MIHOMO_PENDING_BINARY_PATH.exists():
        return binary_path
    pending_info = _try_mihomo_binary_info(MIHOMO_PENDING_BINARY_PATH)
    if not pending_info:
        return binary_path
    current_info = _try_mihomo_binary_info(binary_path) if binary_path.exists() else None
    if current_info and _mihomo_version_key(pending_info[0]) <= _mihomo_version_key(
        current_info[0]
    ):
        return binary_path
    return MIHOMO_PENDING_BINARY_PATH


def _validate_local_mihomo_config(binary_path: Path, config_dir: Path) -> None:
    """Validate the exact binary/config pair before touching a live process."""

    try:
        completed = subprocess.run(
            [str(binary_path), "-t", "-d", str(config_dir)],
            cwd=str(LOCAL_PROXY_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"mihomo 启动前配置预检无法完成，未改动当前进程: {type(exc).__name__}"
        ) from exc
    if completed.returncode != 0:
        raise RuntimeError(
            f"mihomo 启动前配置预检失败（退出码 {completed.returncode}），"
            "未启动或停止任何 mihomo 进程"
        )


def _start_local_mihomo(binary_path: Path, mixed_port: int) -> None:
    start_binary = _next_local_mihomo_start_binary(binary_path)
    _validate_local_mihomo_config(start_binary, LOCAL_PROXY_CONFIG_DIR)

    pid = _read_pid()
    if pid and _is_pid_running(pid):
        state = _load_state()
        if _is_managed_mihomo_pid(pid, state=state, binary_path=binary_path):
            if not _terminate_pid(pid):
                raise RuntimeError(f"无法停止已有本机 AI 代理进程 PID {pid}")
            if _is_port_listening(mixed_port):
                raise RuntimeError(f"本机端口 127.0.0.1:{mixed_port} 仍被占用，请稍后重试")
        else:
            LOCAL_PROXY_PID_PATH.unlink(missing_ok=True)
            if _is_port_listening(mixed_port):
                raise RuntimeError(f"本机端口 127.0.0.1:{mixed_port} 已被其他程序占用")
    elif _is_port_listening(mixed_port):
        raise RuntimeError(f"本机端口 127.0.0.1:{mixed_port} 已被占用，请先关闭占用该端口的程序")

    if binary_path == LOCAL_PROXY_BIN_DIR / "mihomo.exe":
        with _MIHOMO_BINARY_LOCK:
            _apply_pending_mihomo_update(binary_path)

    LOCAL_PROXY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _rotate_local_mihomo_log()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    run_log_offset = 0
    with LOCAL_PROXY_LOG_PATH.open("ab") as log_handle:
        log_handle.write(f"\n--- API切换器 start {remote_proxy._now_iso()} port={mixed_port} ---\n".encode("utf-8"))
        log_handle.flush()
        run_log_offset = log_handle.tell()
        process = subprocess.Popen(
            [str(binary_path), "-d", str(LOCAL_PROXY_CONFIG_DIR)],
            cwd=str(LOCAL_PROXY_DIR),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
    try:
        atomic_write_text(LOCAL_PROXY_PID_PATH, str(process.pid))
        time.sleep(1.5)
        if process.poll() is not None:
            raise RuntimeError(
                _mihomo_failure_message("mihomo 启动失败", start_offset=run_log_offset)
            )
        for _ in range(10):
            if _is_port_listening(mixed_port):
                return
            time.sleep(0.5)
        raise RuntimeError(
            _mihomo_failure_message(
                f"mihomo 已启动但端口 {mixed_port} 未监听",
                start_offset=run_log_offset,
            )
        )
    except Exception as exc:
        stopped = True
        try:
            if process.poll() is None:
                stopped = _terminate_pid(process.pid)
        except Exception:
            stopped = False
        try:
            if _read_pid() == process.pid:
                LOCAL_PROXY_PID_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        if not stopped:
            raise RuntimeError(f"{exc}；新启动的 mihomo 进程也未能安全停止") from exc
        raise


def _rotate_local_mihomo_log(max_bytes: int = 8 * 1024 * 1024) -> None:
    """Keep one genuinely bounded previous mihomo log.

    Renaming an oversized log used to leave the complete (potentially very
    large) file as ``mihomo.log.1`` forever once silent logging was enabled.
    Copy only the newest bounded tail before the next detached process opens a
    fresh log. This also avoids reading a multi-gigabyte historical log into
    memory.
    """

    try:
        limit = max(1024, int(max_bytes))
        size = LOCAL_PROXY_LOG_PATH.stat().st_size
        if size <= limit:
            return
        rotated = LOCAL_PROXY_LOG_PATH.with_suffix(LOCAL_PROXY_LOG_PATH.suffix + ".1")
        with LOCAL_PROXY_LOG_PATH.open("rb") as source:
            source.seek(max(0, size - limit))
            tail = source.read(limit)
        atomic_write_bytes(rotated, tail)
        LOCAL_PROXY_LOG_PATH.unlink()
    except (OSError, TypeError, ValueError):
        # Logging must never prevent the proxy from starting.
        return


def _mihomo_failure_message(prefix: str, *, start_offset: int = 0) -> str:
    tail = _read_log_tail(start_offset=start_offset)
    if not tail:
        suffix = "；本次启动未输出额外诊断" if start_offset else ""
        return f"{prefix}，详见日志: {LOCAL_PROXY_LOG_PATH}{suffix}"
    label = "本次启动日志" if start_offset else "最近日志"
    return f"{prefix}，详见日志: {LOCAL_PROXY_LOG_PATH}；{label}: {tail}"


def _read_log_tail(
    max_lines: int = 8,
    max_chars: int = 1000,
    *,
    start_offset: int = 0,
    max_scan_bytes: int = 64 * 1024,
) -> str:
    try:
        with LOCAL_PROXY_LOG_PATH.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            normalized_start = max(0, min(int(start_offset or 0), size))
            scan_start = max(normalized_start, size - max(1024, int(max_scan_bytes)))
            handle.seek(scan_start)
            payload = handle.read(max(1024, int(max_scan_bytes)))
    except Exception:
        return ""
    text = payload.decode("utf-8", errors="replace")
    # A bounded seek may start in the middle of a UTF-8/log line.  It is only a
    # context line, so discard it instead of displaying a misleading fragment.
    if scan_start > normalized_start and "\n" in text:
        text = text.split("\n", 1)[1]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    tail = "\n".join(lines[-max(1, max_lines):])
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail
