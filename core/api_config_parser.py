"""Parse copied Claude Code/Codex API snippets without executing shell code.

The parser intentionally accepts several common export formats because users
often copy a whole setup block rather than one value. It only reads text and
returns normalized fields; it never evaluates, imports, or logs the supplied
secrets.
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from core.env_validation import validate_codex_env_key
from core.parser import CLAUDE_MODEL_ENV_KEYS, claude_model_from_settings
from core.url_validation import normalize_claude_base_url, validate_api_base_url


_MAX_CONFIG_TEXT_CHARS = 2_000_000
_JSON_START_RE = re.compile(r"[{\[]")
_CODE_FENCE_RE = re.compile(r"(?m)^[ \t]*```[^\r\n`]*\r?\n(?P<body>[\s\S]*?)^[ \t]*```[ \t]*(?=\r?$)")
_TOML_PROVIDER_RE = re.compile(
    r"(?im)^[ \t]*(?:\[{1,2}[ \t]*[\"']?(?:model[_-]?providers|providers?)[\"']?(?=[.\]\s])|"
    r"[\"']?(?:model[_-]?providers|providers?)[\"']?[ \t]*(?:\.|=[ \t]*\{))"
)
_COPIED_SHELL_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:(?:export|env|set|setx(?:\.exe)?)[ \t]+(?!=)|\$env:|"
    r"\[(?:System\.)?Environment\]::SetEnvironmentVariable\()[^\r\n]*(?:\r?\n|$)"
)
# Keep command separators on one line. In particular an empty key must
# never consume the next command (often the API endpoint) as its value.
_ASSIGNMENT_RE = re.compile(
    r"(?:^|[\r\n;&])[ \t]*(?:(?:export|set|env)[ \t]+)?"
    r"(?:\$env:)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(?![ \t]+\#)[ \t]*"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`[^`]*`|[^\r\n;&]*?)"
    # In POSIX shells ``#`` only starts a comment when it is separated from
    # the value.  Requiring horizontal whitespace here preserves legitimate
    # unquoted secrets such as ``token#suffix`` while still accepting
    # ``VALUE=token # comment``.
    r"(?=(?:[ \t]+\#.*)?[ \t]*(?:[;&]|$))",
    re.IGNORECASE | re.MULTILINE,
)
_SETX_RE = re.compile(
    r"(?:^|[\r\n;&])[ \t]*setx(?:\.exe)?[ \t]+(?:/m[ \t]+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)[ \t]+(?![ \t=])"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\r\n;&]+)",
    re.IGNORECASE | re.MULTILINE,
)
_SETX_EQUALS_RE = re.compile(
    r"(?:^|[\r\n;&])[ \t]*setx(?:\.exe)?[ \t]+(?:/m[ \t]+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\r\n;&]+)",
    re.IGNORECASE | re.MULTILINE,
)
_CMD_SET_QUOTED_RE = re.compile(
    r"(?:^|[\r\n;&])[ \t]*set[ \t]+\"([A-Za-z_][A-Za-z0-9_]*)[ \t]*=([^\"\r\n]*)\"",
    re.IGNORECASE | re.MULTILINE,
)
_POWERSHELL_SET_RE = re.compile(
    r"(?i)\[(?:System\.)?Environment\]::SetEnvironmentVariable\(\s*"
    r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*,\s*"
    r"['\"]([^'\"]*)['\"]",
)
_LOOPBACK_RE = re.compile(r"(?i)(?:localhost|127\.0\.0\.1|\[::1\])(?=[:/?#]|$)")
_URL_RE = re.compile(
    r"(?i)(?<![\w@])https?://[^\s\"'<>`]+|"
    r"(?<![\w@.-])(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?![\w-]|\.[\w-])"
    r"(?::\d+)?(?:[/?][^\s\"'<>`]*)?|"
    # A dot separates labels. Letting the inner repetition also eat dots
    # made malformed dotted text take exponential time on the UI thread.
    r"(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,63}(?![\w-]|\.[\w-])(?::\d+)?(?:[/?][^\s\"'<>`]*)?"
)
_HEADER_RE = re.compile(
    r"(?i)(?:x-api-key|authorization|api[-_ ]?key|auth[-_ ]?token)[ \t]*:[ \t]*"
    # In curl -H "Authorization: Bearer ...", the quote encloses the
    # entire header. The unquoted token must stop before that closing quote.
    r"(?:bearer[ \t]+)?(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,}\]\"']+)"
)
_CLI_OPTION_RE = re.compile(
    r"(?i)(?:^|\s)--?(base[-_]?url|endpoint|api[-_]?key|auth[-_]?token|model)"
    r"(?![ \t]*(?:=[ \t]*)?--?[a-z])"
    r"(?:[ \t]*=[ \t]*|[ \t]+)(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;&]+)"
)
_INLINE_OPTION_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_?&-])(base[ _-]?url|endpoint|api[ _-]?key|auth[ _-]?token|model)"
    r"[ \t]*[:=](?![ \t]+\#)[ \t]*(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;)}\]\"']+)"
)
_FISH_SET_RE = re.compile(
    r"(?:^|[\r\n;&])[ \t]*set[ \t]+(?:-[A-Za-z]+[ \t]+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)[ \t]+(?![ \t=])"
    r"(\"[^\"]*\"|'[^']*'|[^\r\n;&]+)",
    re.IGNORECASE | re.MULTILINE,
)
_COMMON_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(sk-(?:ant-|proj-)?[A-Za-z0-9_.-]{12,})(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)

_URL_KEYS = {
    "ANTHROPIC_BASE_URL", "CLAUDE_BASE_URL", "CLAUDE_CODE_BASE_URL",
    "OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_BASE_URL", "CODEX_API_BASE",
    "API_BASE_URL", "BASE_URL", "BASEURL", "ENDPOINT", "API_ENDPOINT",
}
_CLAUDE_MODEL_KEYS = ("ANTHROPIC_MODEL", "CLAUDE_CODE_MODEL", "CLAUDE_MODEL")
_CODEX_MODEL_KEYS = ("OPENAI_MODEL", "CODEX_MODEL")
_GENERIC_MODEL_KEYS = ("DEFAULT_MODEL", "MODEL")
# Alias targets and the subagent model are not a generic primary MODEL.
_MODEL_KEYS = (
    *_CLAUDE_MODEL_KEYS, *_CODEX_MODEL_KEYS, *_GENERIC_MODEL_KEYS,
    *CLAUDE_MODEL_ENV_KEYS, "ANTHROPIC_DEFAULT_MODEL",
)
_CLAUDE_TOKEN_KEYS = (
    "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "CLAUDE_API_KEY", "API_KEY", "APIKEY", "API_TOKEN", "AUTH_TOKEN",
    "BEARER_TOKEN", "AUTHORIZATION",
)
_CODEX_TOKEN_KEYS = (
    "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_AUTH_TOKEN", "API_KEY",
    "APIKEY", "API_TOKEN", "AUTH_TOKEN", "BEARER_TOKEN", "AUTHORIZATION",
)
_CLAUDE_URL_KEYS = ("ANTHROPIC_BASE_URL", "CLAUDE_BASE_URL", "CLAUDE_CODE_BASE_URL")
_CODEX_URL_KEYS = ("OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_BASE_URL", "CODEX_API_BASE")

_JSON_PROVIDER_CONTAINER_KEYS = {
    "provider",
    "providers",
    "modelprovider",
    "modelproviders",
}
_JSON_URL_OPTION_KEYS = {"baseurl", "endpoint", "apiurl", "apiendpoint"}
_JSON_TOKEN_OPTION_KEYS = {"apikey", "authtoken", "token", "bearertoken"}
_JSON_ENV_OPTION_KEYS = {"envkey", "keyenv"}
_JSON_MODEL_OPTION_KEYS = {"model", "defaultmodel"}
_PROVIDER_ENV_REF_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", re.IGNORECASE)
_NON_CONNECTION_KEYS = {"model", "models", "metadata", "examples", "profiles", "variants", "documentation"}
_PROVIDER_ENV_KEYS = {
    "deepseek": "DEEPSEEK_API_KEY",
    "kimi": "MOONSHOT_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "qwen": "DASHSCOPE_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "glm": "ZHIPUAI_API_KEY",
    "zai": "ZAI_API_KEY",
}

_PROVIDER_HOST_HINTS = (
    ("deepseek", ("deepseek.com",)),
    ("kimi", ("kimi.com", "moonshot.ai", "moonshot.cn")),
    ("minimax", ("minimax.io", "minimax.chat", "minimaxi.com")),
    ("qwen", ("dashscope.aliyuncs.com",)),
    ("gemini", ("generativelanguage.googleapis.com",)),
    ("glm", ("bigmodel.cn",)),
    ("zai", ("z.ai",)),
)
_FALLBACK_URLS = {
    "claude": {
        "deepseek": "https://api.deepseek.com/anthropic",
        "kimi": "https://api.kimi.com/coding",
        "minimax": "https://api.minimax.io/anthropic",
        "qwen": "https://dashscope.aliyuncs.com/apps/anthropic",
        "glm": "https://open.bigmodel.cn/api/anthropic",
        "zai": "https://api.z.ai/api/anthropic",
    },
    "codex": {
        "deepseek": "https://api.deepseek.com",
        "kimi": "https://api.moonshot.ai/v1",
        "minimax": "https://api.minimax.chat/v1",
        "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
        "glm": "https://open.bigmodel.cn/api/coding/paas/v4",
        "zai": "https://api.z.ai/api/coding/paas/v4",
    },
}
_PROVIDER_KEY_HINTS = (
    ("deepseek", ("DEEPSEEK",)),
    ("kimi", ("KIMI", "MOONSHOT")),
    ("minimax", ("MINIMAX",)),
    ("qwen", ("QWEN", "DASHSCOPE")),
    ("gemini", ("GEMINI", "GOOGLE")),
    ("glm", ("GLM", "ZHIPU", "BIGMODEL")),
    ("zai", ("ZAI",)),
)

_NON_API_URL_HOST_HINTS = (
    "code.claude.com",
    "developers.openai.com",
    "docs.anthropic.com",
    "docs.claude.com",
    "docs.openai.com",
    "github.com",
    "githubusercontent.com",
    "json.schemastore.org",
    "npmjs.com",
    "platform.openai.com",
    "pypi.org",
    "schemastore.org",
    "support.anthropic.com",
    "support.openai.com",
    "opencode.ai",
)


@dataclass(frozen=True)
class ParsedAPIConfig:
    """Normalized values suitable for either profile editor."""

    profile_type: str
    token: str = field(default="", repr=False)
    auth_scheme: str = "auth_token"
    base_url: str = ""
    model: str = ""
    provider_id: str = "custom"
    provider_name: str = ""
    env_key: str = ""
    name: str = ""
    matched_keys: tuple[str, ...] = field(default_factory=tuple)
    url_inferred: bool = False


def _clean_value(value: object) -> str:
    text = str(value or "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        text = text[1:-1].strip()
    if text.endswith(","):
        text = text[:-1].rstrip()
    if len(text) >= 2 and text.startswith("\\\"") and text.endswith("\\\""):
        text = text[1:-1]
    if not (text.startswith(("'", '"', "`"))):
        text = re.split(r"\s+#", text, maxsplit=1)[0].rstrip()
    return text.strip()


def _flatten_json(value: object, prefix: str = "") -> dict[str, str]:
    flattened: dict[str, str] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).strip()
            if not name:
                continue
            flattened.update(_flatten_json(item, f"{prefix}_{name}" if prefix else name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            flattened.update(_flatten_json(item, f"{prefix}_{index}" if prefix else str(index)))
    elif isinstance(value, (str, int, float, bool)):
        flattened[prefix.upper()] = _clean_value(value)
    return flattened


def _compact_name(value: object) -> str:
    """Normalize JSON/TOML-style key spellings without weakening env keys."""

    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _json_scalar(value: object, aliases: set[str]) -> tuple[str, str]:
    """Return the first matching scalar from a provider object, breadth-first."""

    pending = deque([value])
    visited: set[int] = set()
    while pending:
        current = pending.popleft()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, dict):
            for key, item in current.items():
                compact = _compact_name(key)
                if compact in aliases and isinstance(item, (str, int, float, bool)):
                    cleaned = _clean_value(item)
                    if cleaned:
                        return cleaned, compact
                # Per-model overrides and examples do not belong to the
                # provider's connection, even when its own key is missing.
                if compact not in _NON_CONNECTION_KEYS and isinstance(item, (dict, list)):
                    pending.append(item)
        elif isinstance(current, list):
            pending.extend(item for item in current if isinstance(item, (dict, list)))
    return "", ""


def _json_provider_entries(value: object):
    """Yield provider-name/config pairs from OpenCode and Codex-like JSON."""

    if isinstance(value, dict):
        for key, item in value.items():
            if _compact_name(key) in _JSON_PROVIDER_CONTAINER_KEYS and isinstance(item, dict):
                for provider_name, provider_config in item.items():
                    if isinstance(provider_config, dict):
                        yield str(provider_name), provider_config
            yield from _json_provider_entries(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_provider_entries(item)


def _provider_id_from_label(value: object) -> str:
    compact = _compact_name(value)
    aliases = {
        "anthropic": "anthropic",
        "claude": "anthropic",
        "claudecode": "anthropic",
        "openai": "openai",
        "codex": "openai",
        "deepseek": "deepseek",
        "kimi": "kimi",
        "moonshot": "kimi",
        "minimax": "minimax",
        "qwen": "qwen",
        "dashscope": "qwen",
        "gemini": "gemini",
        "google": "gemini",
        "glm": "glm",
        "zhipu": "glm",
        "zhipuai": "glm",
        "bigmodel": "glm",
        "zai": "zai",
    }
    return aliases.get(compact, "custom")


def _add_structured_json_values(values: dict[str, str], parsed: object) -> None:
    """Add unambiguous aliases for nested provider configuration objects."""

    if not isinstance(parsed, (dict, list)):
        return

    if isinstance(parsed, dict):
        schema = _clean_value(parsed.get("$schema"))
        if "claude-code" in schema.casefold():
            values.setdefault("__JSON_CLAUDE_HINT", "1")

        for key, item in parsed.items():
            compact = _compact_name(key)
            if compact in {"profilename", "apiname"} and not isinstance(item, (dict, list)):
                values.setdefault("PROFILE_NAME", _clean_value(item))
            elif compact == "modelprovider" and not isinstance(item, (dict, list)):
                provider_label = _clean_value(item)
                values.setdefault("MODEL_PROVIDER", provider_label)
                values.setdefault("__JSON_CODEX_HINT", "1")

    for provider_label, provider_config in _json_provider_entries(parsed):
        provider_id = _provider_id_from_label(provider_label)
        compact_label = _compact_name(provider_label)
        package, _ = _json_scalar(provider_config, {"npm", "package", "adapter"})
        package_lower = package.casefold()
        if provider_id == "anthropic" or "anthropic" in package_lower:
            profile_hint = "claude"
        elif provider_id == "openai" or "openai" in package_lower:
            profile_hint = "codex"
        else:
            profile_hint = ""

        if profile_hint:
            values.setdefault(f"__JSON_{profile_hint.upper()}_HINT", "1")
        if provider_id != "custom":
            values.setdefault("PROVIDER", provider_id)
        elif compact_label not in {"custom", "default"}:
            values.setdefault("CUSTOM_PROVIDER_NAME", _clean_value(provider_label))

        base_url, _ = _json_scalar(provider_config, _JSON_URL_OPTION_KEYS)
        token, token_option = _json_scalar(provider_config, _JSON_TOKEN_OPTION_KEYS)
        env_key, _ = _json_scalar(provider_config, _JSON_ENV_OPTION_KEYS)
        model, _ = _json_scalar(provider_config, _JSON_MODEL_OPTION_KEYS)
        display_name, _ = _json_scalar(provider_config, {"name", "displayname"})

        if display_name and provider_id == "custom":
            values.setdefault("CUSTOM_PROVIDER_NAME", display_name)
        if env_key:
            values.setdefault("CODEX_ENV_KEY", env_key)
        if model:
            model_key = (
                "ANTHROPIC_MODEL" if profile_hint == "claude"
                else "OPENAI_MODEL" if profile_hint == "codex"
                else "MODEL"
            )
            values.setdefault(model_key, model)
        if base_url:
            url_key = (
                "ANTHROPIC_BASE_URL" if profile_hint == "claude"
                else "OPENAI_BASE_URL" if profile_hint == "codex"
                else "BASEURL"
            )
            values.setdefault(url_key, base_url)
        if token:
            if profile_hint == "claude":
                token_key = (
                    "ANTHROPIC_AUTH_TOKEN"
                    if token_option in {"authtoken", "bearertoken", "token"}
                    else "ANTHROPIC_API_KEY"
                )
            elif profile_hint == "codex":
                token_key = "OPENAI_API_KEY"
            else:
                token_key = _PROVIDER_ENV_KEYS.get(provider_id, "APIKEY")
            values.setdefault(token_key, token)


def _json_candidates(text: str) -> list[str]:
    """Find complete JSON objects in plain text or Markdown code fences."""

    raw = str(text or "").strip().strip("`").strip()
    candidates: list[str] = []
    if raw:
        candidates.append(raw)

    lines = str(text or "").splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    fenced = "\n".join(lines).strip()
    if fenced and fenced not in candidates:
        candidates.append(fenced)

    # A copied config is often surrounded by a label or prose. JSONDecoder
    # can locate a nested object without evaluating any shell content.
    decoder = json.JSONDecoder()
    source = str(text or "")
    seen = set(candidates)
    cursor = 0
    while match := _JSON_START_RE.search(source, cursor):
        index = match.start()
        try:
            _parsed, end = decoder.raw_decode(source, index)
        except (TypeError, ValueError, RecursionError):
            cursor = index + 1
            continue
        candidate = source[index:end]
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)
        # A complete outer object already contains its nested objects. Skip
        # over it to avoid quadratic work and ambiguous aliases from every
        # nested brace in a large copied configuration.
        cursor = end
    return candidates


def _provider_client_hint(label: str, config: dict) -> str:
    provider_id = _provider_id_from_label(label)
    package, _ = _json_scalar(config, {"npm", "package", "adapter"})
    if provider_id == "anthropic" or "anthropic" in package.casefold():
        return "claude"
    if provider_id == "openai" or "openai" in package.casefold():
        return "codex"
    return ""


def _scope_provider_json(value: object, profile_type: str) -> object:
    """Keep one provider's URL/key together before creating flattened aliases."""
    if isinstance(value, list):
        return [_scope_provider_json(item, profile_type) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if _compact_name(key) in _JSON_PROVIDER_CONTAINER_KEYS and isinstance(item, dict):
            entries = {label: config for label, config in item.items() if isinstance(config, dict)}
            if len(entries) != len(item):
                raise ValueError("供应商配置格式无效：每个供应商必须是独立对象，不能使用数组或字符串代替")
            selector = next((
                entry for name, entry in value.items()
                if _compact_name(name) == "modelprovider" and isinstance(entry, str)
            ), None)
            if not isinstance(selector, str):
                model = value.get("model")
                # Only OpenCode's provider containers use provider/model IDs.
                # Codex model_providers may use literal IDs such as org/model.
                selector = (
                    model.split("/", 1)[0]
                    if _compact_name(key) in {"provider", "providers"}
                    and isinstance(model, str) and "/" in model
                    else ""
                )
            if entries and selector:
                if selector not in entries:
                    raise ValueError("指定的 API 供应商不在配置中；请只复制目标供应商的完整配置")
                item = {selector: entries[selector]}
            elif len(entries) > 1:
                hints = {label: _provider_client_hint(label, config) for label, config in entries.items()}
                matches = [label for label, hint in hints.items() if hint == profile_type and hint]
                if len(matches) != 1 or not all(hints.values()):
                    if not profile_type and set(hints.values()) == {"claude", "codex"}:
                        raise ValueError("同时检测到 Claude 和 Codex 配置；请在对应 API 编辑器中粘贴解析")
                    raise ValueError("检测到多个 API 供应商配置；请只复制目标供应商，或明确指定 model_provider")
                selected = matches[0]
                item = {selected: entries[selected]}
        result[key] = _scope_provider_json(item, profile_type)
    return result


def _normalize_toml_provider_text(text: str) -> str:
    """Convert copied provider tables to structured JSON before any sniffing.

    TOML assignments are scoped to their table, not shell-style global values.
    Keep separately copied auth JSON and explicit shell env commands outside
    that document so selected providers can resolve only their named env key.
    No process environment or credential files are consulted.
    """
    if not _TOML_PROVIDER_RE.search(text):
        return text
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    def serialize(document):
        try:
            parsed = tomllib.loads(document)
        except (ValueError, RecursionError):
            raise ValueError("TOML 供应商配置不完整或格式有误；请复制完整配置，密钥变量可单独附在后面") from None
        return json.dumps(parsed, ensure_ascii=False, default=str)

    # A valid whole document may itself contain Markdown in a multiline string.
    # Respect TOML's own string boundaries before looking for pasted code blocks.
    if _TOML_PROVIDER_RE.search(text):
        try:
            return json.dumps(tomllib.loads(text), ensure_ascii=False, default=str)
        except (ValueError, RecursionError):
            pass

    # Parse fenced TOML independently of surrounding instructions or auth.json.
    def convert_fence(match):
        body = match.group("body")
        return serialize(body) if _TOML_PROVIDER_RE.search(body) else match.group(0)

    text = _CODE_FENCE_RE.sub(convert_fence, text)
    if not _TOML_PROVIDER_RE.search(text):
        return text
    try:
        return json.dumps(tomllib.loads(text), ensure_ascii=False, default=str)
    except (ValueError, RecursionError):
        pass

    extras = []

    def blank(fragment):
        return re.sub(r"[^\r\n]", " ", fragment)

    def separate(match):
        extras.append((match.start(), match.group(0)))
        return blank(match.group(0))

    document = _CODE_FENCE_RE.sub(separate, text)
    # Only standalone objects are separate auth/env snippets. Inline tables
    # and JSON-looking strings within valid TOML must retain their boundaries.
    decoder = json.JSONDecoder()
    spans = []
    cursor = 0
    for match in re.finditer(r"(?m)^[ \t]*(?=\{)", document):
        start = match.end()
        if start < cursor:
            continue
        try:
            parsed, end = decoder.raw_decode(document, start)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            cursor = end
            spans.append((match.start(), cursor))
    for start, end in reversed(spans):
        extras.append((start, document[start:end]))
        document = document[:start] + blank(document[start:end]) + document[end:]
    document = _COPIED_SHELL_LINE_RE.sub(separate, document)
    if extras and ('"""' in document or "'''" in document):
        # Avoid guessing whether an apparent external command was inside a
        # multiline TOML string. A fenced document can express this unambiguously.
        raise ValueError("含多行字符串的 TOML 请单独放在 toml 代码块中；不会猜测密钥边界")
    return serialize(document) + "\n" + "\n".join(fragment for _position, fragment in sorted(extras))


def _scope_provider_text(text: str, profile_type: str) -> tuple[str, tuple[str, dict] | None]:
    # Remove inactive provider text, not just its aliases: otherwise the later
    # URL/key sniffing fallback could still borrow inactive credentials.
    text = _normalize_toml_provider_text(text)
    providers: list[tuple[str, dict]] = []
    for candidate in _json_candidates(text):
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError, RecursionError):
            continue
        try:
            scoped = _scope_provider_json(parsed, profile_type)
        except RecursionError:
            raise ValueError("API 配置嵌套过深；请只复制目标供应商的配置片段") from None
        if scoped != parsed:
            text = text.replace(candidate, json.dumps(scoped, ensure_ascii=False))
        for provider in _json_provider_entries(scoped):
            if provider not in providers:
                providers.append(provider)
    if len(providers) > 1:
        raise ValueError("检测到多个 API 供应商配置；请只复制目标供应商的完整配置")
    return text, providers[0] if providers else None


def _provider_pair_values(
    values: dict[str, str], provider: tuple[str, dict], profile_type: str,
    explicit_env_values: dict[str, str],
) -> dict[str, str]:
    """Resolve only the selected provider's inline key or named env reference.

    Unrelated global OPENAI_* or vendor keys must not override either half of
    this pair after provider selection. Never read the real process environment.
    """
    label, config = provider
    endpoint, _ = _json_scalar(config, _JSON_URL_OPTION_KEYS)
    token, token_option = _json_scalar(config, _JSON_TOKEN_OPTION_KEYS)
    env_key, _ = _json_scalar(config, _JSON_ENV_OPTION_KEYS)
    reference = _PROVIDER_ENV_REF_RE.fullmatch(token)
    if reference:
        if env_key and env_key.upper() != reference[1].upper():
            raise ValueError("供应商的密钥引用与 env_key 不一致，请只复制同一份配置")
        env_key = reference[1]
        token = ""
    elif token.casefold().startswith(("{env:", "{file:")):
        raise ValueError("无法解析密钥引用，请同时复制密钥变量及其值")
    referenced_key = ""
    if not token and env_key:
        referenced_key = env_key.upper()
        try:
            validate_codex_env_key(referenced_key)
        except ValueError:
            raise ValueError("供应商引用的变量不是专用密钥变量，请指定 API Key 变量名") from None
        token = _clean_value(explicit_env_values.get(referenced_key))
        if not token or token.casefold().startswith(("{env:", "{file:")):
            raise ValueError("所选供应商指定的密钥环境变量没有值；请同时复制该变量，不会使用其他供应商的密钥")
    if not token:
        raise ValueError("所选供应商缺少 API Key/Auth Token；请复制完整的供应商配置及其密钥环境变量")
    if not endpoint:
        raise ValueError("所选供应商缺少 API 端点；请复制完整的供应商配置，不会使用其他供应商的地址")

    client = profile_type or _provider_client_hint(label, config)
    model_keys = (
        _CLAUDE_MODEL_KEYS if client == "claude" else _CODEX_MODEL_KEYS if client == "codex" else ()
    )
    retained = {"PROFILE_NAME", "API_NAME", "MODEL_PROVIDER", *_GENERIC_MODEL_KEYS, *model_keys}
    scoped_values = {key: value for key, value in values.items() if key in retained}
    _add_structured_json_values(scoped_values, {"provider": {label: config}})
    if reference:
        # Structured aliases may contain the OpenCode placeholder. Replace
        # only credential fields and never query the process environment.
        for key in (*_CODEX_TOKEN_KEYS, *_CLAUDE_TOKEN_KEYS, *_PROVIDER_ENV_KEYS.values()):
            if scoped_values.get(key) == reference[0]:
                scoped_values[key] = token
        if client == "codex":
            scoped_values["CODEX_ENV_KEY"] = referenced_key
    scoped_values["BASEURL"] = endpoint
    scoped_values["APIKEY"] = token
    if not token_option and referenced_key in (*_CODEX_TOKEN_KEYS, *_CLAUDE_TOKEN_KEYS):
        scoped_values[referenced_key] = token
    elif token_option in {"authtoken", "bearertoken", "token"}:
        scoped_values["AUTH_TOKEN"] = token
        # Generic custom providers otherwise expose the token as APIKEY.
        scoped_values.pop("APIKEY", None)
    return scoped_values


def _clean_setx_value(value: object) -> str:
    cleaned = _clean_value(value)
    return re.sub(r"\s+/m\s*$", "", cleaned, flags=re.IGNORECASE).strip()


_CLIENT_CONNECTION_KEYS = frozenset(
    key for key in (*_CLAUDE_URL_KEYS, *_CODEX_URL_KEYS, *_CLAUDE_TOKEN_KEYS, *_CODEX_TOKEN_KEYS)
    if key.startswith(("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_"))
)


def _remember_assignment(values: dict[str, str], key: str, value: str) -> None:
    """Never let a later partial snippet replace half of a credential pair."""
    name = key.upper()
    if name in _CLIENT_CONNECTION_KEYS and name in values and values[name] != value:
        raise ValueError("同一 API 地址或密钥变量出现不同的值，请只粘贴一组完整配置")
    values[name] = value


def _explicit_json_env_values(parsed: object, values: dict[str, str]) -> None:
    pending = [(parsed, True)]
    while pending:
        value, is_env = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if is_env and isinstance(item, (str, int, float, bool)):
                    name = str(key).upper()
                    # Named provider references keep the first explicit value.
                    if name in _CLIENT_CONNECTION_KEYS or name not in values:
                        _remember_assignment(values, name, _clean_value(item))
                if isinstance(item, (dict, list)):
                    pending.append((item, _compact_name(key) == "env"))
        elif isinstance(value, list):
            pending.extend((item, False) for item in value)


def _extract_values(text: str, *, explicit_env_values: dict[str, str] | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    for pattern in (_ASSIGNMENT_RE, _SETX_EQUALS_RE, _SETX_RE, _CMD_SET_QUOTED_RE, _POWERSHELL_SET_RE, _FISH_SET_RE):
        clean = _clean_setx_value if pattern in (_SETX_EQUALS_RE, _SETX_RE) else _clean_value
        for match in pattern.finditer(text):
            _remember_assignment(values, match.group(1), clean(match.group(2)))
    if explicit_env_values is not None:
        explicit_env_values.update(values)
    for pattern in (_CLI_OPTION_RE, _INLINE_OPTION_RE):
        for match in pattern.finditer(text):
            option = _compact_name(match.group(1))
            if pattern is _INLINE_OPTION_RE and option in {"baseurl", "endpoint"}:
                # A URL embedded in Python/JS/YAML-like text is a sniffed
                # candidate. Keeping it out of the explicit-key map lets URL
                # scoring reject documentation links and add /v1 for Codex.
                continue
            key = {
                "baseurl": "BASE_URL",
                "endpoint": "ENDPOINT",
                "apikey": "API_KEY",
                "authtoken": "AUTH_TOKEN",
                "model": "MODEL",
            }.get(option)
            if key:
                values.setdefault(key, _clean_value(match.group(2)))

    # JSON fragments are common in copied config/auth files. Try the complete
    # payload first for pretty-printed JSON, then compact JSON lines embedded
    # in surrounding prose.
    json_candidates = _json_candidates(text)
    json_candidates.extend(line.strip().strip("`;") for line in text.splitlines())
    for candidate in json_candidates:
        is_object = candidate.startswith("{") and candidate.endswith("}")
        is_array = candidate.startswith("[") and candidate.endswith("]")
        if not (is_object or is_array):
            continue
        try:
            parsed = json.loads(candidate)
            flattened = _flatten_json(parsed)
            _add_structured_json_values(values, parsed)
        except (TypeError, ValueError, RecursionError):
            continue
        if explicit_env_values is not None:
            _explicit_json_env_values(parsed, explicit_env_values)
        for key, value in flattened.items():
            values.setdefault(key, value)

    known_suffixes = _URL_KEYS | set(_MODEL_KEYS) | set(_CLAUDE_TOKEN_KEYS) | set(_CODEX_TOKEN_KEYS)
    ordered_suffixes = sorted(known_suffixes, key=lambda suffix: (-len(suffix), suffix))
    for key, value in list(values.items()):
        env_marker = key.rfind("_ENV_")
        env_name = key[env_marker + 5:] if env_marker >= 0 else (key[4:] if key.startswith("ENV_") else "")
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", env_name or ""):
            values.setdefault(env_name, value)
        # A product-qualified field must not also become a generic alias:
        # ANTHROPIC_MODEL -> MODEL would leak Claude's model into Codex.
        if key in known_suffixes:
            continue
        for suffix in ordered_suffixes:
            if key.endswith("_" + suffix):
                values.setdefault(suffix, value)
                break
        # OpenCode/AI SDK uses camelCase option names, which become
        # PROVIDER_ANTHROPIC_OPTIONS_BASEURL/APIKEY after flattening JSON.
        if key.endswith("_BASEURL"):
            values.setdefault("BASEURL", value)
        if key.endswith("_APIKEY"):
            values.setdefault("APIKEY", value)
        compact = _compact_name(key)
        if compact.endswith(("apiurl", "apiendpoint")):
            values.setdefault("API_BASE_URL", value)
        if compact.endswith(("authtoken", "bearertoken")):
            values.setdefault("AUTH_TOKEN", value)
        if compact.endswith("envkey"):
            values.setdefault("CODEX_ENV_KEY", value)
        if compact.endswith("defaultmodel"):
            values.setdefault("MODEL", value)

    for match in _HEADER_RE.finditer(text):
        value = _clean_value(match.group(1))
        if value:
            lowered = match.group(0).partition(":")[0].lower()
            if "x-api-key" in lowered:
                key = "ANTHROPIC_API_KEY"
            elif re.search(r"api[-_ ]?key", lowered):
                key = "API_KEY"
            elif re.search(r"auth[-_ ]?token", lowered):
                key = "AUTH_TOKEN"
            else:
                key = "AUTHORIZATION"
            values.setdefault(key, value)

    has_token = any(
        _clean_value(value)
        and (
            key in set(_CLAUDE_TOKEN_KEYS) | set(_CODEX_TOKEN_KEYS)
            or key.endswith(("_API_KEY", "_AUTH_TOKEN"))
        )
        for key, value in values.items()
    )
    if not has_token:
        secret_match = _COMMON_SECRET_RE.search(text)
        if secret_match:
            values["API_KEY"] = secret_match.group(1)
    return values


def _url_candidates(text: str) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for match in _URL_RE.finditer(text):
        value = match.group(0).rstrip(".,;:\\")
        for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
            while value.endswith(closing) and value.count(closing) > value.count(opening):
                value = value[:-1]
        if value.lower() in {"http://", "https://"}:
            continue
        if "://" not in value:
            local = _LOOPBACK_RE.match(value)
            value = f"{'http' if local else 'https'}://{value}"
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _sniff_endpoint(text: str, values: dict[str, str], explicit: str, profile_type: str) -> str:
    # Dotted tokens and model IDs can look exactly like bare hostnames.
    # Exclude their URL fragments before scoring, including fragments from
    # vendor keys that have not yet been paired with a provider.
    protected_keys = {*_CLAUDE_TOKEN_KEYS, *_CODEX_TOKEN_KEYS, *_MODEL_KEYS}
    excluded = {
        url
        for key, value in values.items()
        if key in protected_keys or key.endswith(("_API_KEY", "_AUTH_TOKEN", "$SCHEMA"))
        or _compact_name(key) in {"documentation", "documentationurl", "docsurl", "helpurl", "schemaurl"}
        for url in _url_candidates(value)
    }
    candidates = [
        url for url in _url_candidates(text)
        if url not in excluded and not (explicit and _url_candidate_is_invalid_explicit_fragment(url, explicit))
    ]
    return _normalize_url_candidates(candidates, profile_type)


def _choose_url_candidate(urls: list[str], profile_type: str) -> str:
    """Prefer an API-looking URL over schema/documentation links."""

    api_urls = []
    for url in urls:
        try:
            host = (urlsplit(url).hostname or "").casefold()
        except (TypeError, ValueError):
            continue
        if not any(host == hint or host.endswith("." + hint) for hint in _NON_API_URL_HOST_HINTS):
            api_urls.append(url)
    if not api_urls:
        return ""
    urls = api_urls

    def score(url: str) -> tuple[int, int]:
        try:
            parsed = urlsplit(url)
        except (TypeError, ValueError):
            return -1000, -len(url)
        host = (parsed.hostname or "").casefold()
        path = parsed.path.casefold()
        value = 0
        if any(host == hint or host.endswith("." + hint) for hint in _NON_API_URL_HOST_HINTS):
            value -= 100
        if path.endswith((".json", ".yaml", ".yml")):
            value -= 20
        if "/v1" in path or "api" in host or "endpoint" in path:
            value += 20
        if profile_type == "claude" and any(marker in host for marker in ("anthropic", "claude")):
            value += 15
        if profile_type == "codex" and any(marker in host for marker in ("openai", "codex")):
            value += 15
        return value, -len(url)

    return max(urls, key=score, default="")


def _normalize_url_candidates(urls: list[str], profile_type: str) -> str:
    """Try sniffed candidates by relevance until one passes URL validation."""

    remaining = list(urls)
    while remaining:
        candidate = _choose_url_candidate(remaining, profile_type)
        if not candidate:
            return ""
        normalized = _normalize_url(candidate, profile_type=profile_type, inferred=True)
        if normalized:
            return normalized
        remaining.remove(candidate)
    return ""


def _url_candidate_is_invalid_explicit_fragment(candidate: str, explicit: str) -> bool:
    """Avoid silently repairing an invalid scheme/port by taking its host substring."""

    raw = _clean_value(explicit).casefold().rstrip("/")
    sniffed = str(candidate or "").casefold().rstrip("/")
    raw_body = raw.split("://", 1)[-1]
    sniffed_body = sniffed.split("://", 1)[-1]
    return raw_body == sniffed_body or raw_body.startswith(sniffed_body + ":")


def _normalize_url(value: str, *, profile_type: str, inferred: bool) -> str:
    raw = _clean_value(value)
    if not raw:
        return ""
    if "://" not in raw:
        local = _LOOPBACK_RE.match(raw)
        raw = f"{'http' if local else 'https'}://{raw}"
    try:
        parsed = urlsplit(raw)
        path = parsed.path.rstrip("/")
        lowered = path.lower()
        if profile_type == "claude":
            # A copied Anthropic request URL may include a provider prefix,
            # for example ``/gateway/anthropic/v1/messages``. Claude Code
            # appends ``/v1/messages`` itself, so remove the complete resource
            # suffix here. Keeping the intermediate ``/v1`` would otherwise
            # produce ``.../v1/v1/messages``. An explicit base ending only in
            # ``/api/v1`` is still preserved by normalize_claude_base_url().
            suffixes = (
                ("/v1/messages", ""), ("/messages", ""),
                ("/v1/models", ""), ("/models", ""),
            )
        else:
            suffixes = (
                ("/v1/chat/completions", "/v1"), ("/chat/completions", ""),
                ("/v1/responses", "/v1"), ("/responses", ""),
                ("/v1/messages", "/v1"), ("/messages", ""),
                ("/v1/models", "/v1"), ("/models", ""),
            )
        for suffix, replacement in suffixes:
            if lowered.endswith(suffix):
                path = path[: -len(suffix)] + replacement
                break
        normalized = urlunsplit(
            (parsed.scheme, parsed.netloc, path, parsed.query, "")
        )
        if profile_type == "claude":
            normalized = normalize_claude_base_url(normalized)
        else:
            normalized = validate_api_base_url(normalized)
    except (TypeError, ValueError):
        return ""

    # OpenAI-compatible gateways conventionally expose /v1 when a bare URL
    # was sniffed from surrounding text. Explicit BASE_URL values are kept
    # exactly as supplied because some gateways intentionally use root paths.
    if profile_type == "codex" and inferred:
        parsed = urlsplit(normalized)
        if not parsed.path or parsed.path == "/":
            normalized = urlunsplit(
                (parsed.scheme, parsed.netloc, "/v1", parsed.query, "")
            )
    # The shared URL validator already removes a trailing slash from the path.
    # Calling ``rstrip('/')`` on the whole URL would corrupt a legitimate query
    # value that happens to end in a slash.
    return normalized


def _provider_for_url(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").casefold() if url else ""
    except (TypeError, ValueError):
        host = ""
    for provider, domains in _PROVIDER_HOST_HINTS:
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return provider
    return "custom"


def _provider_for_keys(keys: set[str]) -> str:
    for provider, hints in _PROVIDER_KEY_HINTS:
        if any(any(hint in key for hint in hints) for key in keys):
            return provider
    return "custom"


def _profile_type_hints(values: dict[str, str]) -> set[str]:
    hints: set[str] = set()
    for key in values:
        if key == "__JSON_CLAUDE_HINT" or key.startswith(("ANTHROPIC_", "CLAUDE_")):
            hints.add("claude")
        if key == "__JSON_CODEX_HINT" or key.startswith(("OPENAI_", "CODEX_")):
            hints.add("codex")
        if key in {"MODEL_PROVIDER", "WIRE_API", "REQUIRES_OPENAI_AUTH"}:
            hints.add("codex")
    return hints


def _codex_env_key(values: dict[str, str], token_key: str, provider_id: str) -> tuple[str, str]:
    """Resolve a safe, credential-shaped env key without leaking JSON aliases."""

    explicit, explicit_key = _pick_value(
        values,
        ("CODEX_ENV_KEY", "OPENAI_ENV_KEY", "ENV_KEY", "ENVKEY"),
    )
    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append((explicit, explicit_key))

    generic_aliases = {
        "APIKEY", "API_KEY", "API_TOKEN", "AUTH_TOKEN", "BEARER_TOKEN", "AUTHORIZATION"
    }
    if token_key and token_key not in generic_aliases:
        candidates.append((token_key, token_key))
    provider_env_key = _PROVIDER_ENV_KEYS.get(provider_id)
    if provider_env_key:
        candidates.append((provider_env_key, ""))
    candidates.append(("OPENAI_API_KEY", ""))

    for candidate, matched_key in candidates:
        try:
            return validate_codex_env_key(candidate), matched_key
        except ValueError:
            continue
    return "OPENAI_API_KEY", ""


def _claude_auth_scheme(token_key: str, provider_id: str) -> str:
    normalized_key = str(token_key or "").upper()
    if normalized_key in {"ANTHROPIC_API_KEY", "CLAUDE_API_KEY"}:
        return "api_key"
    if normalized_key in {
        "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_AUTH_TOKEN", "AUTH_TOKEN",
        "BEARER_TOKEN", "AUTHORIZATION",
    } or normalized_key.endswith("_AUTH_TOKEN"):
        return "auth_token"

    provider_defaults = {
        "anthropic": "api_key",
        "kimi": "api_key",
        "deepseek": "auth_token",
        "minimax": "auth_token",
        "qwen": "auth_token",
        "glm": "auth_token",
        "zai": "auth_token",
    }
    if provider_id in provider_defaults:
        return provider_defaults[provider_id]
    return "api_key" if "API_KEY" in normalized_key or normalized_key.endswith("APIKEY") else "auth_token"


def _vendor_token_keys(values: dict[str, str], generic_keys: set[str]) -> list[str]:
    return [
        key
        for key, value in values.items()
        if key not in generic_keys
        and not re.search(r"(?:^|_)(?:CONFIG|ENV|OPTION|OPTIONS|SETTINGS)(?:_|$)", key)
        and not key.startswith(("PROVIDER_", "PROVIDERS_"))
        and key.endswith(("_API_KEY", "_AUTH_TOKEN"))
        and _clean_value(value)
    ]


def _pick_vendor_token(values: dict[str, str], keys: list[str], endpoint: str) -> tuple[str, str]:
    """Pair vendor credentials with an explicit endpoint/name, never key length."""
    if not keys:
        return "", ""
    provider = _provider_for_url(endpoint)
    if provider == "custom":
        provider = _provider_id_from_label(values.get("PROVIDER") or values.get("MODEL_PROVIDER"))
    if provider != "custom":
        matching = [key for key in keys if _provider_for_keys({key}) == provider]
        if matching:
            keys = matching
        elif any(_provider_for_keys({key}) != "custom" for key in keys):
            raise ValueError("API 端点或供应商与密钥变量不匹配；请只复制当前供应商的完整配置")
    if len({_provider_for_keys({key}) for key in keys}) > 1 or len({_clean_value(values[key]) for key in keys}) > 1:
        raise ValueError("检测到多个供应商密钥，无法确定配对；请指定供应商与端点，或只复制目标配置")
    preferred = _PROVIDER_ENV_KEYS.get(provider)
    key = preferred if preferred in keys else sorted(keys)[0]
    return _clean_value(values[key]), key


def _scope_client_aliases(values: dict[str, str], target: str) -> dict[str, str]:
    """Prefer a complete client-specific pair when its aliases disagree."""
    claude = target == "claude"
    prefixes = ("ANTHROPIC_", "CLAUDE_") if claude else ("OPENAI_", "CODEX_")
    url_keys = _CLAUDE_URL_KEYS if claude else _CODEX_URL_KEYS
    token_keys = _CLAUDE_TOKEN_KEYS if claude else _CODEX_TOKEN_KEYS
    urls = {key: values[key] for key in url_keys if values.get(key)}
    tokens = {key: values[key] for key in token_keys if key.startswith(prefixes) and values.get(key)}
    # A single endpoint plus a single key may use different aliases.
    if len(set(urls.values())) <= 1 and len(set(tokens.values())) <= 1:
        return values
    complete = [
        prefix for prefix in prefixes
        if any(k.startswith(prefix) for k in urls) and any(k.startswith(prefix) for k in tokens)
    ]
    if len(complete) != 1:
        raise ValueError("检测到多组 API 地址或密钥，无法确定配对，请只复制目标配置")
    chosen = complete[0]
    if len({url for key, url in urls.items() if key.startswith(chosen)}) > 1:
        raise ValueError("检测到同一客户端的多个 API 地址，请只复制目标配置")
    if len({_clean_value(value) for key, value in tokens.items() if key.startswith(chosen)}) > 1:
        raise ValueError("同一客户端有多个不同的密钥，请只保留要使用的那一个")
    if any(not _normalize_url(url, profile_type=target, inferred=False)
           for key, url in urls.items() if key.startswith(chosen)):
        raise ValueError("所选配置的 API 地址无效，请只复制目标配置")
    return {key: value for key, value in values.items() if not key.startswith(prefixes) or key.startswith(chosen)}


def _pick_value(values: dict[str, str], keys: tuple[str, ...]) -> tuple[str, str]:
    for key in keys:
        value = _clean_value(values.get(key))
        if value:
            return value, key
    return "", ""


def _provider_name_from_host(host: str) -> str:
    parts = [part for part in str(host or "").split(".") if part]
    if len(parts) < 2:
        return str(host or "")
    common_second_level_suffixes = {"ac", "co", "com", "edu", "gov", "net", "org"}
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2].casefold() in common_second_level_suffixes:
        return parts[-3]
    return parts[-2]


def parse_api_config_text(text: str, profile_type: str | None = None) -> ParsedAPIConfig:
    """Parse copied environment/config text for a Claude or Codex profile."""

    raw = str(text or "").strip()
    if not raw:
        raise ValueError("剪贴板中没有可解析的 API 配置文本")
    if len(raw) > _MAX_CONFIG_TEXT_CHARS:
        raise ValueError("API 配置文本过大；请只复制包含端点、密钥和模型的配置片段")
    requested_type = str(profile_type or "").strip().lower()
    if requested_type and requested_type not in {"claude", "codex"}:
        raise ValueError("API 类型只能是 Claude 或 Codex")
    # Windows clipboard text normally uses CRLF. Normalize before multiline
    # matching so a trailing CR cannot discard all but the last assignment.
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw, selected_provider = _scope_provider_text(raw, requested_type)
    explicit_env_values: dict[str, str] = {}
    values = _extract_values(raw, explicit_env_values=explicit_env_values)
    if selected_provider is not None:
        values = _provider_pair_values(values, selected_provider, requested_type, explicit_env_values)
    type_hints = _profile_type_hints(values)
    if requested_type:
        if len(type_hints) == 1 and requested_type not in type_hints:
            detected = next(iter(type_hints))
            raise ValueError(
                f"检测到 {detected.title()} API 配置，但当前是 {requested_type.title()} 编辑器；"
                "请在对应类型的新建 API 窗口中粘贴"
            )
        target_type = requested_type
    else:
        if len(type_hints) > 1:
            raise ValueError("同时检测到 Claude 和 Codex 配置；请在对应 API 编辑器中粘贴解析")
        target_type = next(iter(type_hints), "claude")

    if selected_provider is None:
        values = _scope_client_aliases(values, target_type)
    url_keys = _CLAUDE_URL_KEYS if target_type == "claude" else _CODEX_URL_KEYS
    if selected_provider is not None and not _normalize_url(
        values["BASEURL"], profile_type=target_type, inferred=False,
    ):
        raise ValueError("所选供应商的 API 端点无效；请修正该地址，不会使用其他供应商的地址")
    explicit_url, explicit_url_key = _pick_value(values, url_keys)
    if len(type_hints) > 1:
        # In mixed-client snippets a missing field is not permission to take
        # the other client's credential or sniff its unrelated endpoint.
        prefixes = ("ANTHROPIC_", "CLAUDE_") if target_type == "claude" else ("OPENAI_", "CODEX_")
        matching_token_keys = _CLAUDE_TOKEN_KEYS if target_type == "claude" else _CODEX_TOKEN_KEYS
        matching_token, _ = _pick_value(values, tuple(key for key in matching_token_keys if key.startswith(prefixes)))
        if not matching_token or not _normalize_url(explicit_url, profile_type=target_type, inferred=False):
            raise ValueError(
                f"同时检测到 Claude 和 Codex 配置，但 {target_type.title()} 缺少独立端点或密钥；"
                "请只复制当前类型的完整配置"
            )
    if not explicit_url:
        explicit_url, explicit_url_key = _pick_value(
            values,
            ("API_BASE_URL", "BASE_URL", "BASEURL", "ENDPOINT", "API_ENDPOINT"),
        )
    normalized_candidate = _normalize_url(explicit_url, profile_type=target_type, inferred=False)
    url_inferred = not normalized_candidate
    if url_inferred:
        normalized_candidate = _sniff_endpoint(raw, values, explicit_url, target_type)

    token_keys = _CLAUDE_TOKEN_KEYS if target_type == "claude" else _CODEX_TOKEN_KEYS
    token, token_key = _pick_value(values, token_keys)
    generic_token_keys = {
        "APIKEY", "API_KEY", "API_TOKEN", "AUTH_TOKEN", "BEARER_TOKEN", "AUTHORIZATION"
    }
    vendor_keys = _vendor_token_keys(values, generic_token_keys)
    # JSON suffix aliases may expose a vendor key as API_KEY. Only inferred
    # aliases need resolving back to their source; an explicitly supplied
    # generic/client credential must not be overridden by unrelated variables.
    generic_is_explicit = bool(token) and (
        _clean_value(explicit_env_values.get(token_key)) == token
        or all(_clean_value(values[key]) != token for key in vendor_keys)
    )
    if not token or (token_key in generic_token_keys and not generic_is_explicit):
        vendor_token, vendor_key = _pick_vendor_token(values, vendor_keys, normalized_candidate)
        if vendor_token:
            token, token_key = vendor_token, vendor_key
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    elif token.casefold() == "bearer":
        token = ""

    model_keys = _CLAUDE_MODEL_KEYS if target_type == "claude" else _CODEX_MODEL_KEYS
    model, model_key = _pick_value(values, model_keys + _GENERIC_MODEL_KEYS)
    if target_type == "claude":
        model = claude_model_from_settings({"model": model, "env": values})
        if model and not model_key:
            model_key = "ANTHROPIC_DEFAULT_MODEL"
    provider_id = _provider_for_url(normalized_candidate)
    if provider_id == "custom":
        provider_id = _provider_for_keys({token_key})
    provider_hint_name = ""
    if provider_id == "custom":
        provider_hint = _clean_value(values.get("PROVIDER") or values.get("MODEL_PROVIDER"))
        if provider_hint:
            hinted_provider = _provider_id_from_label(provider_hint)
            if hinted_provider != "custom":
                provider_id = hinted_provider
            elif _compact_name(provider_hint) not in {"custom", "default"}:
                provider_hint_name = provider_hint
    base_url = normalized_candidate
    fallback_urls = _FALLBACK_URLS[target_type]
    if not base_url and provider_id in fallback_urls:
        base_url = fallback_urls[provider_id]
        url_inferred = True
    if not token:
        raise ValueError("未找到 API Key/Auth Token；请复制完整的密钥环境变量")
    if not base_url:
        raise ValueError("未找到 API 端点；请同时复制 BASE_URL 或包含 http(s):// 的地址")

    host = urlsplit(base_url).hostname or "api"
    provider_name = _clean_value(values.get("PROVIDER_NAME") or values.get("CUSTOM_PROVIDER_NAME"))
    if not provider_name:
        provider_name = provider_hint_name
    if not provider_name and provider_id in {"custom", "anthropic", "openai"}:
        provider_name = _provider_name_from_host(host)
    name = _clean_value(values.get("PROFILE_NAME") or values.get("API_NAME"))
    if not name:
        name = f"{provider_name or host} {'Claude' if target_type == 'claude' else 'Codex'}"
    auth_scheme = _claude_auth_scheme(token_key, provider_id) if target_type == "claude" else "auth_token"
    env_key, env_key_match = (
        _codex_env_key(values, token_key, provider_id)
        if target_type == "codex"
        else ("", "")
    )
    matched = tuple(
        sorted({key for key in (explicit_url_key, token_key, model_key, env_key_match) if key})
    )
    return ParsedAPIConfig(
        profile_type=target_type,
        token=token,
        auth_scheme=auth_scheme,
        base_url=base_url,
        model=model,
        provider_id=provider_id,
        provider_name=provider_name,
        env_key=env_key,
        name=name,
        matched_keys=matched,
        url_inferred=url_inferred,
    )
