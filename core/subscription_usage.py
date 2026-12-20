"""Sanitize optional subscription counters before caching or displaying them."""

from __future__ import annotations


_MAX_HEADER_CHARS = 4096
_MAX_BYTES = 2**63 - 1
_LIMITS = {
    "upload": _MAX_BYTES,
    "download": _MAX_BYTES,
    "total": _MAX_BYTES,
    "expire": 253_402_300_799,  # 9999-12-31 23:59:59 UTC, in seconds.
}


def normalize_subscription_usage(value: object) -> dict[str, int]:
    """Read only known integer fields from a cache. Missing differs from zero."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for field, limit in _LIMITS.items():
        number = value.get(field)
        if type(number) is int and 0 <= number <= limit:
            result[field] = number
    return result


def parse_subscription_usage(value: object) -> dict[str, int]:
    """Parse a Subscription-Userinfo header without retaining arbitrary text."""
    if not isinstance(value, str) or len(value) > _MAX_HEADER_CHARS or not value.isprintable():
        return {}

    fields: dict[str, int | None] = {}
    for part in value.replace(",", ";").split(";"):
        key, _, raw = part.partition("=")
        key = key.strip(" ").lower()
        if key not in _LIMITS:
            continue
        raw = raw.strip(" ")
        number = int(raw) if len(raw) <= 19 and raw.isascii() and raw.isdecimal() else None
        # Intermediaries can join multiple headers. Never mix conflicting
        # reports or silently let the last value override an earlier one.
        if key in fields and fields[key] != number:
            return {}
        fields[key] = number
    return normalize_subscription_usage(fields)
