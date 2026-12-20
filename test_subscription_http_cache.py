"""Offline contracts for secret-free subscription HTTP validators."""

from http.client import HTTPMessage
import hashlib
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from core import subscription_http_cache as cache


URL = "https://fixture.example.test/subscription?token=fixture-only"
AGENT = "clash.meta"
BODY = b"proxies:\n- {name: fixture, type: http, server: node.example.test, port: 8080}\n"
TAG = '"v1.a_B-2"'


def validator(**headers):
    return cache.response_validator(URL, AGENT, URL, {"eTag": TAG, **headers}, BODY)


def profile(directory, suffix=".yaml"):
    value = validator()
    file = directory / ("subscription-" + value["url_sha256"][:16] + suffix)
    return {"url": URL, "saved_path": str(file), "http_validator": value}, file


def test_validator_only_keeps_the_tag_and_three_digests():
    value = validator(**{"Subscription-Userinfo": "ignored", "Set-Cookie": "ignored",
                         "VARY": "user-agent, ACCEPT-encoding, Accept, Clash-Version"})
    assert value == {
        "etag": TAG,
        "url_sha256": hashlib.sha256(URL.encode()).hexdigest(),
        "user_agent_sha256": hashlib.sha256(AGENT.encode()).hexdigest(),
        "payload_sha256": hashlib.sha256(BODY).hexdigest(),
    }
    assert cache.normalize_validator(dict(value, url=URL, unknown="ignored")) == value
    for key in value:
        assert cache.normalize_validator({k: v for k, v in value.items() if k != key}) == {}
        for bad in (False, [], None, "malformed"):
            assert cache.normalize_validator({**value, key: bad}) == {}


@pytest.mark.parametrize("tag", [None, "", "12345678", 'W/"12345678"', '"1234567"', '"' + "x" * 129 + '"',
                                 '"abcdefgh"\r\nX: body', '"1234567/"', '"abc"defg"',
                                 '"1234567\x00"', '"1234567字"', '"12345678", "abcdefgh"'])
def test_reject_weak_malformed_or_multiple_etags(tag):
    assert cache.response_validator(URL, AGENT, URL, {"ETag": tag}, BODY) == {}
    assert cache.normalize_validator(dict(validator(), etag=tag)) == {}


@pytest.mark.parametrize("name, value", [
    ("Vary", "*"), ("Vary", "User-Agent, Authorization"), ("Vary", "X-Region"),
    ("Cache-Control", "private, NO-store"), ("Cache-Control", "No-Store, max-age=0"),
    ("ETag", '"abcdefgh"'),
])
def test_every_header_occurrence_is_checked(name, value):
    headers = HTTPMessage()
    headers["ETag"] = '"' + "x" * 128 + '"'
    headers["cache-control"] = "no-cache"
    headers["vary"] = "Accept-Encoding"
    assert cache.response_validator(URL, AGENT, URL, headers, BODY)
    headers[name] = value
    assert cache.response_validator(URL, AGENT, URL, headers, BODY) == {}


@pytest.mark.parametrize("url, agent, final", [
    (URL, AGENT, URL + "&new=1"), (URL, AGENT, "https://another.example.test/path"),
    (URL, "", URL), (URL, AGENT, None), ("http://fixture.test", AGENT, "http://fixture.test"),
    ("https://", AGENT, "https://"), ("https://host:invalid", AGENT, "https://host:invalid"),
])
def test_validate_request_identity(url, agent, final):
    assert not cache.response_validator(url, agent, final, {"ETag": TAG}, BODY)


@pytest.mark.parametrize("suffix", [".yaml", ".txt"])
def test_conditional_cache_reuses_exact_decoded_bytes_only(tmp_path, suffix):
    active, file = profile(tmp_path, suffix)
    read = cache.conditional_cache
    assert read(active, URL, AGENT, tmp_path, len(BODY)) is None
    file.write_bytes(BODY)
    assert read(active, URL, AGENT, tmp_path, len(BODY)) == (TAG, BODY)
    assert read(active, URL, AGENT, tmp_path, len(BODY) - 1) is None
    assert read(active, URL, "another-client", tmp_path, len(BODY)) is None
    assert read(dict(active, url=URL + "2"), URL, AGENT, tmp_path, len(BODY)) is None
    assert read(dict(active, url=URL + "2"), URL + "2", AGENT, tmp_path, len(BODY)) is None
    assert file.read_bytes() == BODY
    for damaged in (b"", BODY[:-1], BODY.replace(b"8080", b"8081")):
        file.write_bytes(damaged)
        assert read(active, URL, AGENT, tmp_path, len(BODY)) is None
        assert file.read_bytes() == damaged


def test_does_not_open_outside_paths_directory_or_oversized_body(tmp_path, monkeypatch):
    active, file = profile(tmp_path)
    monkeypatch.setattr(cache, "_open_cache", lambda *_: pytest.fail("unexpected open"))
    for path in (tmp_path / "other" / file.name, tmp_path / "folder" / ".." / file.name,
                 file.with_suffix(".json"), tmp_path / "subscription-other.txt", None):
        assert cache.conditional_cache(dict(active, saved_path=path), URL, AGENT, tmp_path, 1024) is None
    file.mkdir()
    assert cache.conditional_cache(active, URL, AGENT, tmp_path, 1024) is None
    oversized, file = profile(tmp_path, ".txt")
    file.write_bytes(BODY)
    assert cache.conditional_cache(oversized, URL, AGENT, tmp_path, 1) is None


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("reparse", [False, True])
def test_refuses_symlinks_and_windows_reparse_points(tmp_path, monkeypatch, parent, reparse):
    active, file = profile(tmp_path)
    file.write_bytes(BODY)
    original = Path.lstat
    linked = tmp_path if parent else file

    def lstat(path):
        info = original(path)
        if path != linked:
            return info
        return SimpleNamespace(st_mode=info.st_mode if reparse else stat.S_IFLNK,
                               st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if reparse else 0)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(cache, "_open_cache", lambda *_: pytest.fail("unexpected link traversal"))
    assert cache.conditional_cache(active, URL, AGENT, tmp_path, len(BODY)) is None


def test_replaced_file_is_not_reused_even_with_identical_contents(tmp_path, monkeypatch):
    active, file = profile(tmp_path)
    other = tmp_path / "different-file"
    for path in (other, file):
        path.write_bytes(BODY)
    monkeypatch.setattr(cache, "_open_cache", lambda _path, flags: os.open(other, flags))
    assert cache.conditional_cache(active, URL, AGENT, tmp_path, len(BODY)) is None
