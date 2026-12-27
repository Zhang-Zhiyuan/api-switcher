"""Add an API provider to OpenCode's global JSON config, never its auth store.

OpenCode 2 accepts the V1 provider map as well as its native providers map.
See https://opencode.ai/docs/migrate-v1/ and https://opencode.ai/docs/providers/
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import threading

from core.atomic_io import replace_with_retry
from core.url_validation import canonicalize_api_base_url


_PACKAGES = {
    "openai-responses": ("@ai-sdk/openai", "@opencode/ai/providers/openai-compatible/responses"),
    "openai-chat-completions": ("@ai-sdk/openai-compatible", "@opencode/ai/providers/openai-compatible"),
    "anthropic-messages": ("@ai-sdk/anthropic", "@opencode/ai/providers/anthropic-compatible"),
}
_LIMIT = 8 * 1024 * 1024
_LOCK = threading.Lock()


def config_path() -> Path:
    """Select user-global config, never a project or an inline config override."""
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
    if not base.is_absolute():
        raise ValueError("OpenCode 全局配置目录必须是绝对路径")
    return base / "opencode" / "opencode.json"


def _check_path(path: Path) -> None:
    if path.suffix.lower() != ".json":
        raise ValueError("仅支持写入 OpenCode 的 .json 配置文件")
    if ".." in path.parts or path.drive.startswith("\\\\"):
        raise ValueError("请使用本机的 OpenCode 配置目录")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("OpenCode 配置路径不能包含链接或重解析点")
        if part == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("OpenCode 配置必须是独立的普通文件")
    try:
        path.with_suffix(".jsonc").lstat()
    except FileNotFoundError:
        return
    raise ValueError("检测到 OpenCode JSONC 配置，请手动合并，避免丢失注释或配置冲突")


def _read(path: Path) -> bytes | None:
    _check_path(path)
    try:
        with path.open("rb") as file:
            raw = file.read(_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(raw) > _LIMIT:
        raise ValueError("OpenCode 配置文件过大，请手动合并")
    return raw


def _unique_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复字段")
    return obj


def _load(raw: bytes | None) -> dict:
    if raw is None:
        return {"$schema": "https://opencode.ai/config.json"}
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        raise ValueError("OpenCode 配置不是有效的纯 JSON，或含重复字段，请手动合并") from None
    if not isinstance(data, dict):
        raise ValueError("OpenCode 配置必须是 JSON 对象")
    return data


def _publish(path: Path, raw: bytes | None, content: bytes) -> None:
    # Create with owner-only permissions from the outset. Do not leave a copy
    # of the plaintext API key in a backup, even when writing fails.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".opencode-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if _read(path) != raw:
            raise ValueError("OpenCode 配置已被其他程序更新，请重新打开后重试")
        if raw is None:
            # Do not overwrite a newly created file between check and publish.
            if os.name == "nt":
                os.rename(temp, path)
            else:
                os.link(temp, path)
        else:
            replace_with_retry(Path(temp), path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _text(value: str, limit: int) -> str:
    # Both OpenCode versions expand {file:...} and {env:...} in config.
    if (not isinstance(value, str) or not 0 < len(value) <= limit or not value.strip()
            or not value.isprintable() or "{" in value or "}" in value):
        raise ValueError("OpenCode 配置包含空值、无效字符或变量引用")
    return value.strip()


def install_provider(
    *, name: str, protocol: str, base_url: str, api_key: str, model: str,
    make_default: bool = False, path: Path | None = None,
) -> Path:
    """Add a named provider after the user agreed to plaintext config storage."""
    if protocol not in _PACKAGES or not isinstance(make_default, bool):
        raise ValueError("OpenCode 不支持该接口协议或默认模型选项")
    name = _text(name, 256)
    model = _text(model, 512)
    api_key = _text(api_key, 16384)
    if (any(ch.isspace() for ch in model + api_key) or "#" in model
            or model in {"__proto__", "prototype", "constructor"}):
        raise ValueError("OpenCode 模型 ID 或 API Key 格式不正确")
    base_url = _text(base_url, 4096)
    if "?" in base_url or "#" in base_url:
        raise ValueError("OpenCode API 地址不能包含查询参数或片段")
    url = canonicalize_api_base_url(base_url, allow_implicit_https=False)
    if protocol == "anthropic-messages" and not url.endswith("/v1"):
        url += "/v1"
    path = Path(path) if path is not None else config_path()
    provider_id = "api-switcher-" + hashlib.sha256(name.casefold().encode()).hexdigest()[:16]
    with _LOCK:
        raw = _read(path)
        data = _load(raw)
        # New files use the shared V1 shape. Keep native V2 configs native.
        native = bool({"providers", "policies", "permissions", "agents", "identities"} & data.keys())
        group, package, settings = ("providers", "package", "settings") if native else ("provider", "npm", "options")
        entry = {
            "name": name,
            package: _PACKAGES[protocol][int(native)],
            settings: {"baseURL": url, "apiKey": api_key},
            "models": {model: {"name": model}},
        }
        for section in ("provider", "providers"):
            existing = data.get(section, {})
            if not isinstance(existing, dict):
                raise ValueError("OpenCode 供应商列表格式错误，请手动合并")
            for label, old in existing.items():
                if section == group and label == provider_id and old == entry:
                    continue
                display = old.get("name") if isinstance(old, dict) else None
                if (label.casefold() in {name.casefold(), provider_id}
                        or isinstance(display, str) and display.strip().casefold() == name.casefold()):
                    raise ValueError("OpenCode 已有同名供应商，请改名后再添加")
        providers = data.setdefault(group, {})
        model_ref = f"{provider_id}/{model}"
        if providers.get(provider_id) == entry and (not make_default or data.get("model") == model_ref):
            return path
        providers[provider_id] = entry
        if make_default:
            data["model"] = model_ref
        try:
            content = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        except (ValueError, RecursionError):
            raise ValueError("无法保留 OpenCode 原配置，请手动合并") from None
        if len(content) > _LIMIT:
            raise ValueError("OpenCode 配置文件过大，请手动合并")
        _publish(path, raw, content)
    return path
