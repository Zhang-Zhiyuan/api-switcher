"""Bridge a selected third-party API profile to an explicitly confirmed local client."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from core import profile_manager, security
from core.providers import CLAUDE_CODE_MODEL_ALIASES, ProviderRegistry
from core.url_validation import canonicalize_api_base_url


@dataclass(frozen=True)
class ApiSource:
    kind: str
    name: str
    model: str
    base_url: str
    protocol: str
    references: tuple[str, ...] = field(repr=False)


def describe(kind: str, name: str) -> ApiSource:
    """Build a non-secret confirmation; never fall back to ambient login state."""
    if kind == "claude":
        candidates = profile_manager.list_switchable_claude_profiles()
    elif kind == "codex":
        candidates = profile_manager.list_switchable_codex_profiles()
    else:
        raise ValueError("请选择第三方 API 配置。")
    matches = [profile for profile in candidates if profile.name == name]
    if len(matches) != 1:
        raise ValueError("未找到唯一的第三方 API，请检查配置名称。")
    profile = matches[0]
    profile_manager.validate_profile_secret_refs({f"{kind}_profiles": [profile.to_dict()]})
    if kind == "claude":
        url = profile.base_url or ProviderRegistry.get_claude_base_url(profile.provider)
        protocol = "anthropic-messages"
        refs = (profile.auth_token_ref, profile.primary_api_key_ref)
    else:
        if profile.custom_requires_openai_auth:
            raise ValueError("账号登录不能用于其他工具。请选择使用独立密钥的 API。")
        url = profile.custom_base_url or ProviderRegistry.get_codex_base_url(profile.model_provider)
        protocol = "openai-responses"
        refs = (profile.api_key_ref,)
    refs = tuple(ref for ref in refs if ref)
    if not refs:
        raise ValueError("该配置未保存独立的 API 密钥。")
    if not url or "?" in url or "#" in url:
        raise ValueError("请先为该 API 设置不含查询参数的服务地址。")
    return ApiSource(kind, name, profile.model, canonicalize_api_base_url(url), protocol, refs)


def _adapter(client):
    if client == "ZCode":
        from core import zcode_provider as adapter
    elif client == "OpenCode":
        from core import opencode_provider as adapter
    else:
        raise ValueError("请选择支持的客户端。")
    return adapter


def destination(client: str) -> Path:
    return _adapter(client).config_path()


def install(source: ApiSource, client: str, path: Path, *, make_default=False, model=None) -> Path:
    if source != describe(source.kind, source.name) or path != destination(client):
        raise ValueError("API 或目标位置已变化，请重新打开确认。")
    model = (source.model if model is None else model).strip()
    if not model or (source.kind == "claude" and model.casefold() in CLAUDE_CODE_MODEL_ALIASES):
        raise ValueError("请填写服务商实际提供的模型 ID，Claude Code 的模型别名不能直接复用。")
    try:
        for ref in source.references:
            secret = security.get_secret_strict(ref)
            if secret:
                break
        else:
            raise ValueError
    except Exception:
        raise ValueError("无法读取已保存的 API 密钥，请重新保存配置。") from None
    if (not isinstance(secret, str) or secret != secret.strip()
            or secret.lower().startswith(("eyj", "sk-ant-oat", "bearer ", "env:", "$"))):
        raise ValueError("该凭据无法作为独立 API 密钥使用。")
    return _adapter(client).install_provider(
        path=path, name=source.name, protocol=source.protocol, model=model,
        base_url=source.base_url, api_key=secret, make_default=make_default,
    )
