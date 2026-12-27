"""Add one personal API provider using ZCode's schema v1 and lock protocol.

References in zai-org/ZCode: apps/zcode-cli/docs/usage/03-config.md,
packages/provider-node/src/provider-config-file-codec.ts and
packages/shared/src/node/atomicFileLock.ts. Never touch account credentials.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import unicodedata
import uuid

from core.atomic_io import replace_with_retry
from core.url_validation import validate_api_base_url


_PROTOCOLS = ("openai-responses", "openai-chat-completions", "anthropic-messages")
_MAX_BYTES = 8 * 1024 * 1024
_INVALID = "ZCode 个人供应商文件格式异常或版本不兼容，已保留原文件。"


def config_path() -> Path:
    override = os.environ.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", "").strip()
    if override:
        return Path(override).expanduser().absolute()
    base = os.environ.get("ZCODE_DATA_BASE_DIR", "").strip() or Path.home()
    return Path(base).expanduser().absolute() / ".zcode/v2/provider_config.json"


def _name_key(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _provider(name, protocol, base_url, api_key, model):
    if protocol not in _PROTOCOLS:
        raise ValueError("ZCode 暂不支持此 API 协议。")
    if (not isinstance(name, str) or not name.strip() or len(name) > 256 or not name.isprintable()
            or not isinstance(model, str) or not re.fullmatch(r"[\w.][\w./:+@-]{0,511}", model)):
        raise ValueError("请填写有效的供应商名称和具体模型 ID。")
    if (not isinstance(api_key, str) or not re.fullmatch(r"[A-Za-z0-9_./+:~-]+=*", api_key)
            or len(api_key) > 8192
            or api_key.upper() in {"OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
                                   "REPLACE_WITH_API_KEY", "YOUR_API_KEY", "NONE", "NULL", "REDACTED"}
            or api_key.lower().startswith(("env:", "sk-ant-oat"))
            or (api_key.startswith("eyJ") and api_key.count(".") == 2)):
        raise ValueError("需要可用的 API Key，不能使用变量、占位符或账号登录凭据。")
    if not isinstance(base_url, str) or "?" in base_url or "#" in base_url:
        raise ValueError("ZCode API 地址不能包含查询参数或片段。")
    url = validate_api_base_url(base_url, allow_implicit_https=False)
    if len(api_key) >= 8 and any(api_key in value for value in (name, model, url)):
        raise ValueError("请从供应商名称、地址及模型 ID 中移除密钥。")
    identifier = "asx-" + hashlib.sha256(_name_key(name).encode()).hexdigest()[:20]
    return {
        "providerId": identifier, "providerName": name.strip(), "enabled": True,
        "config": {
            "group": "standard-personal",
            "access": {"type": "api-key", "apiKey": api_key},
            "api": {"type": protocol, "baseUrl": url},
            "personalModelIds": [model],
        },
    }


def _unlinked(info):
    return not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _prepare_parent(path):
    if path.suffix.lower() != ".json" or (os.name == "nt" and (
            path.drive.startswith("\\\\") or any(":" in p for p in path.parts[1:]))):
        raise ValueError("请为 ZCode 选择本地 JSON 配置文件。")
    for folder in reversed(path.parents):
        try:
            info = folder.lstat()
        except FileNotFoundError:
            folder.mkdir(mode=0o700, exist_ok=True)
            info = folder.lstat()
        if not _unlinked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("ZCode 配置目录不能包含链接或重解析点。")


@contextmanager
def _writer(path):
    # Coordinate with ZCode itself. Never reclaim an existing writer's lock.
    lock = path.with_name(path.name + ".lock")
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("ZCode 正在更新模型配置，请稍后重试。") from None
    token = uuid.uuid4().hex
    owner = lock / ("owner-" + token + ".json")
    try:
        with owner.open("x", encoding="utf-8") as out:
            json.dump({"token": token, "pid": os.getpid(), "createdAt": int(time.time() * 1000)}, out)
        yield
    finally:
        owner.unlink(missing_ok=True)
        lock.rmdir()


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not _unlinked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("ZCode 配置文件必须为普通文件，不能使用链接。")
    with path.open("rb") as src:
        actual = os.fstat(src.fileno())
        if not os.path.samestat(info, actual):
            raise ValueError("ZCode 文件已被替换，请重试。")
        data = src.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("ZCode 模型配置文件过大，已取消写入。")
    return data


def _unique_fields(fields):
    obj = dict(fields)
    if len(obj) != len(fields):
        raise ValueError(_INVALID)
    return obj


def _check_legacy(path):
    # First launch only migrates the old CLI models if the personal file
    # does not yet exist. Never accidentally bypass that one-time import.
    if path.parts[-3:] != (".zcode", "v2", "provider_config.json"):
        return
    folder = path.parents[1] / "cli"
    try:
        if not _unlinked(folder.lstat()):
            raise ValueError("ZCode 旧版配置目录不能是链接。")
    except FileNotFoundError:
        return
    data = _read(folder / "config.json")
    if data is None:
        return
    try:
        old = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("无法识别旧版配置，请先打开 ZCode 确认模型设置。") from None
    if not isinstance(old, dict) or old.get("provider") or old.get("model"):
        raise ValueError("请先启动 ZCode 完成旧版模型配置迁移，再添加供应商。")


def _document(data):
    if data is None:
        return {"schemaVersion": 1, "config": {
            "providerConfigRules": {"providerRules": []},
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
        }}
    try:
        doc = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        config = doc["config"]
        providers = config["providerConfigRules"]["providerRules"]
        models = config["modelConfigRules"]
        order = config.get("providerOrder", [])
        if (type(doc["schemaVersion"]) is not int or doc["schemaVersion"] != 1
                or not isinstance(providers, list) or not isinstance(order, list)
                or not all(isinstance(i, str) for i in order)
                or not isinstance(models["providerModelRules"], list)
                or not isinstance(models["manualProviderModelRules"], list)
                or not isinstance(config.get("defaultModelSelection", {}), dict)):
            raise ValueError
        ids = set()
        for rule in providers:
            key, label = rule["providerId"], rule.get("providerName")
            if (not isinstance(key, str) or not key.strip() or key in ids
                    or (label is not None and not isinstance(label, str)) or not isinstance(rule["config"], dict)):
                raise ValueError
            ids.add(key)
        return doc
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ValueError(_INVALID) from None


def _merge(config, new, make_default):
    rules = config["providerConfigRules"]["providerRules"]
    key = new["providerId"]
    model = new["config"]["personalModelIds"][0]
    existing = False
    for rule in rules:
        same_id = rule["providerId"] == key
        same_name = _name_key(rule.get("providerName") or "") == _name_key(new["providerName"])
        if not (same_id or same_name):
            continue
        if not (same_id and same_name and rule["config"] == new["config"] and rule.get("enabled", True) is True):
            raise ValueError("ZCode 已存在同名或同 ID 的其他供应商，请更换名称。")
        existing = True
    if not existing:
        rules.append(new)
        if "providerOrder" in config and key not in config["providerOrder"]:
            config["providerOrder"].append(key)
    selected = config.get("defaultModelSelection", {})
    if make_default and (selected.get("providerId"), selected.get("modelId")) != (key, model):
        config["defaultModelSelection"] = {"providerId": key, "modelId": model}
        return True
    return not existing


def _publish(path, original, content):
    if len(content) > _MAX_BYTES:
        raise ValueError("ZCode 模型配置文件过大，已取消写入。")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".zcode-", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as dest:
            dest.write(content)
            dest.flush()
            os.fsync(dest.fileno())
        if _read(path) != original:
            raise ValueError("ZCode 配置已发生变化，请重新操作。")
        if original is None:
            # Publish without overwriting any concurrent first-time setup.
            if os.name == "nt":
                temp.rename(path)
            else:
                os.link(temp, path)
        else:
            replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def install_provider(*, name: str, protocol: str, base_url: str, api_key: str, model: str,
                     make_default: bool = False, path: Path | None = None) -> Path:
    """Atomically append a personal provider. No login, network or runtime config changes."""
    if type(make_default) is not bool:
        raise ValueError("请明确选择是否设为默认模型。")
    rule = _provider(name, protocol, base_url, api_key, model)
    target = config_path() if path is None else Path(path).expanduser().absolute()
    try:
        _prepare_parent(target)
        with _writer(target):
            original = _read(target)
            if original is None:
                _check_legacy(target)
            doc = _document(original)
            if _merge(doc["config"], rule, make_default):
                try:
                    data = (json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                except (ValueError, RecursionError):
                    raise ValueError(_INVALID) from None
                _publish(target, original, data)
    except OSError:
        raise ValueError("ZCode 个人配置文件不可访问，请检查目录权限和文件占用。") from None
    return target
