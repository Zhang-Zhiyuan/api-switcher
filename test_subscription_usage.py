"""Offline checks for untrusted usage headers and cached metadata."""

import pytest

from core.subscription_usage import normalize_subscription_usage, parse_subscription_usage


def test_mixed_separators_and_unknown_fields():
    header = ("  UPload = 0001 ; download=2 , ExPiRe = 1700000000 ; Total=5 ; "
              "note=合成数据; extra=https://example.invalid/?token=fixture; ")
    assert parse_subscription_usage(header) == {
        "upload": 1, "download": 2, "total": 5, "expire": 1_700_000_000,
    }


def test_zero_is_not_an_absent_field_and_matching_duplicates_are_allowed():
    assert parse_subscription_usage("EXPIRE=0,expire=000;total=0;") == {"expire": 0, "total": 0}
    assert parse_subscription_usage("download=21;download=021") == {"download": 21}


@pytest.mark.parametrize("header", [
    None, 42, True, {}, ["total=123"], b"total=123", "", " ; , ", "extra=34",
    "total=9;TOTAL=8;expire=1", "upload=3,upload=-3", "download=5,Download=6",
    "total=5;extra=" + "x" * 4096,
])
def test_unusable_or_conflicting_header(header):
    assert parse_subscription_usage(header) == {}


@pytest.mark.parametrize("character", ["\r", "\n", "\t", "\0", "\x1f", "\x7f", "\x85", "\u202e"])
def test_controls_reject_even_otherwise_valid_metadata(character):
    assert parse_subscription_usage(f"upload=12;extra=x{character}y") == {}


@pytest.mark.parametrize("invalid", [
    "", "-1", "+1", "1.0", "1e10", "0x10", "1_000", "42MB", "1 2", "１２", "٣", "9" * 100,
    "9223372036854775808",
])
def test_invalid_numbers_do_not_discard_independent_counters(invalid):
    assert parse_subscription_usage(f"upload={invalid};download=42") == {"download": 42}


def test_byte_and_timestamp_limits_apply_to_both_sources():
    maximum = {"upload": 2**63 - 1, "download": 2**63 - 1, "total": 2**63 - 1, "expire": 253402300799}
    for values, expected in [(maximum, maximum), ({k: v + 1 for k, v in maximum.items()}, {})]:
        assert normalize_subscription_usage(values) == expected
        assert parse_subscription_usage(";".join(f"{k}={v}" for k, v in values.items())) == expected
    assert parse_subscription_usage("expire=1700000000000;total=1") == {"total": 1}


@pytest.mark.parametrize("invalid", [True, False, -1, "50", 50.0, None, [], {"number": 50}])
def test_cached_values_are_strictly_typed_and_whitelisted(invalid):
    cached = {"total": 0, "upload": invalid, "extra": 20, "secret": "hidden", "EXPIRE": 55}
    before = cached.copy()
    assert normalize_subscription_usage(cached) == {"total": 0}
    assert cached == before


@pytest.mark.parametrize("value", [None, "upload=1", [("upload", 1)], 3])
def test_non_dict_cache_is_not_coerced(value):
    assert normalize_subscription_usage(value) == {}
