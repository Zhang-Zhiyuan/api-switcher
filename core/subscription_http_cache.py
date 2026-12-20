"""Conservative HTTP validators for an already downloaded subscription.

The cache contains the decoded HTTP body, not the gzip/deflate wire bytes.
Never reuse a validator across URLs, client signatures or cache contents.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit


_ETAG = re.compile(r'"[a-zA-Z0-9_.-]{8,128}"')
_DIGEST = re.compile(r"[0-9a-f]{64}")
_DIGEST_KEYS = ("url_sha256", "user_agent_sha256", "payload_sha256")
_VARY_FIELDS = {"accept", "accept-encoding", "user-agent", "clash-version"}


def normalize_validator(value: object) -> dict:
    """Keep only well-formed validators. No raw URLs or extra headers survive."""
    if not isinstance(value, dict):
        return {}
    tag = value.get("etag")
    if not isinstance(tag, str) or not _ETAG.fullmatch(tag):
        return {}
    result = {"etag": tag}
    for key in _DIGEST_KEYS:
        digest = value.get(key)
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            return {}
        result[key] = digest
    return result


def _identity(url, user_agent):
    if not isinstance(url, str) or not isinstance(user_agent, str):
        return None
    if not user_agent.strip() or not user_agent.isprintable() or not url.isprintable() or " " in url:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.port == 0:
            return None
        return hashlib.sha256(url.encode()).hexdigest(), hashlib.sha256(user_agent.encode()).hexdigest()
    except ValueError:
        return None


def response_validator(url: str, user_agent: str, final_url: str, headers, payload: bytes) -> dict:
    """Build a validator only for an unredirected, cacheable HTTPS response."""
    if not isinstance(final_url, str) or final_url != url or not isinstance(payload, bytes) or not payload:
        return {}
    identity = _identity(url, user_agent)
    if not identity:
        return {}
    tag = None
    try:
        # HTTPMessage.items preserves duplicate headers. A second ETag is
        # ambiguous, and every Cache-Control and Vary field must be honored.
        for name, value in headers.items():
            key = name.lower()
            if key not in {"etag", "cache-control", "vary"}:
                continue
            if not isinstance(value, str):
                return {}
            if key == "etag":
                if tag is not None or not _ETAG.fullmatch(value):
                    return {}
                tag = value
            elif key == "cache-control":
                if re.search(r"\bno-store\b", value, re.IGNORECASE):
                    return {}
            elif any(field.strip().lower() not in _VARY_FIELDS for field in value.split(",")):
                return {}
    except (AttributeError, TypeError, ValueError):
        return {}
    if tag is None:
        return {}
    return {"etag": tag, "url_sha256": identity[0], "user_agent_sha256": identity[1],
            "payload_sha256": hashlib.sha256(payload).hexdigest()}


def _open_cache(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def conditional_cache(profile: dict, url: str, user_agent: str, cache_dir: Path, limit: int) -> tuple[str, bytes] | None:
    """Return a conditional GET candidate, or None to fetch without a validator."""
    if not isinstance(profile, dict) or profile.get("url") != url or type(limit) is not int or limit <= 0:
        return None
    validator = normalize_validator(profile.get("http_validator"))
    if not validator or _identity(url, user_agent) != (validator["url_sha256"], validator["user_agent_sha256"]):
        return None
    try:
        directory = Path(cache_dir)
        path = Path(profile.get("saved_path"))
        stem = "subscription-" + validator["url_sha256"][:16]
        if path.parent != directory or path.name not in {stem + ".yaml", stem + ".txt"}:
            return None
        parent = directory.lstat()
        if not stat.S_ISDIR(parent.st_mode) or _reparse_point(parent):
            return None
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or _reparse_point(before)
                or before.st_nlink > 1 or not 0 < before.st_size <= limit):
            return None
        with open(path, "rb", opener=_open_cache) as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(before, opened) or before.st_size != opened.st_size:
                return None
            payload = stream.read(before.st_size + 1)
    except (OSError, TypeError, ValueError, OverflowError):
        return None
    if len(payload) != before.st_size or hashlib.sha256(payload).hexdigest() != validator["payload_sha256"]:
        return None
    return validator["etag"], payload
