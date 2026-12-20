"""Exercise the real subscription download, validation and commit with no sockets."""

from http.client import HTTPMessage
import io
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from core import remote_proxy as proxy
from test_subscription_transport_limits import PAYLOAD, URL, ReadOnlyResponse


TAG = '"example-v1"'
NEXT_TAG = '"example-v2"'
UPDATED = PAYLOAD.replace(b"8080", b"9090")
COUNTERS = "upload=1; download=2; total=100; expire=1800000000"
USAGE = {"upload": 1, "download": 2, "total": 100, "expire": 1800000000}


def response(status=200, *, body=PAYLOAD, tag=None, counters=None, headers=(), url=URL):
    message = HTTPMessage()
    if tag is not None:
        message["ETag"] = tag
    if counters is not None:
        message["subscription-userinfo"] = counters
    for name, value in headers:
        message[name] = value
    reply = ReadOnlyResponse(body if status == 200 else b"", headers=message, chunk_size=7)
    reply.url, reply.status = url, status
    return reply


@pytest.fixture
def transport(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("subscription fixture escaped the offline transport")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(proxy.urlrequest, "getproxies", lambda: {})
    monkeypatch.setattr(proxy.urlrequest, "build_opener", forbidden)
    monkeypatch.setattr(proxy, "_subscription_proxy_environment_diagnostic",
                        lambda _: proxy.ProxyEnvironmentDiagnostic())
    monkeypatch.setattr(proxy, "_reconcile_subscription_proxy_environment", lambda _, diag, **kw: diag)
    monkeypatch.setattr(proxy, "_subscription_system_proxy_map", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "STORAGE_DIR", tmp_path)
    proxy.clear_proxy_subscription_state_cache()
    requests, pending = [], []

    def send(request, *, timeout):
        if not pending:
            pytest.fail("unexpected subscription request")
        requests.append(request)
        reply = pending.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def fetch(*replies, url=URL, retries=1, **kwargs):
        requests.clear()
        pending.extend(replies or (response(tag=TAG, counters=COUNTERS),))
        result = proxy.fetch_proxy_subscription(url, retries=retries, retry_base_delay=0, **kwargs)
        assert not pending
        return result

    monkeypatch.setattr(proxy, "_open_current_proxy_subscription_request", send)
    yield SimpleNamespace(fetch=fetch, requests=requests, send=send)
    proxy.clear_proxy_subscription_state_cache()


def validators(transport):
    return [request.get_header("If-none-match") for request in transport.requests]


def test_usage_and_validator_survive_disk_reload_but_sensitive_headers_do_not(transport):
    reply = response(tag=TAG, counters=COUNTERS + "; token=hidden-fixture",
                     headers=[("Set-Cookie", "private=hidden-fixture"), ("Authorization", "Bearer hidden-fixture"),
                              ("X-Private", "hidden-fixture"), ("Vary", "Accept-Encoding, User-Agent")])
    result = transport.fetch(reply)
    assert result.subscription_usage == USAGE and not result.not_modified
    assert validators(transport) == [None] and reply.body.closed
    proxy.clear_proxy_subscription_state_cache()
    profile = proxy.active_proxy_subscription_profile()
    assert profile["http_validator"]["etag"] == TAG
    assert profile["subscription_usage"] == proxy.load_cached_proxy_subscription().subscription_usage == USAGE
    assert proxy.load_proxy_subscription_state()["subscription_usage"] == USAGE
    assert Path(result.saved_path).read_bytes() == PAYLOAD
    assert "hidden-fixture" not in proxy._proxy_subscription_state_path().read_text(encoding="utf-8")
    assert "hidden-fixture" not in str(result)


@pytest.mark.parametrize("counters, expected", [(None, USAGE), ("download=7;total=90", {"download": 7, "total": 90})])
def test_304_uses_previous_document_once_and_refreshes_quota(transport, monkeypatch, counters, expected):
    original = transport.fetch()
    parser = Mock(wraps=proxy.parse_proxy_subscription_content)
    monkeypatch.setattr(proxy, "parse_proxy_subscription_content", parser)
    monkeypatch.setattr(proxy, "_write_proxy_subscription_cache", lambda *_: pytest.fail("rewrote unchanged YAML"))
    reply = response(304, counters=counters)
    result = transport.fetch(reply)
    assert validators(transport) == [TAG] and "If-none-match" not in transport.requests[0].headers
    assert result.not_modified and result.nodes == original.nodes and parser.call_count <= 1
    assert result.saved_path == original.saved_path and reply.body.closed
    assert result.subscription_usage == expected
    proxy.clear_proxy_subscription_state_cache()
    profile = proxy.active_proxy_subscription_profile()
    assert profile["subscription_usage"] == expected and profile["http_validator"]["etag"] == TAG
    assert profile["cache_revision"] == result.committed_cache_revision != original.committed_cache_revision


def test_urllib_raises_http_error_for_304_with_separate_counter_headers(transport):
    original = transport.fetch()
    headers = HTTPMessage()
    headers["ETag"] = TAG
    headers["Subscription-Userinfo"] = "UPLOAD=4"
    headers["Subscription-Userinfo"] = "download=15"
    body = io.BytesIO()
    result = transport.fetch(HTTPError(URL, 304, "Not Modified", headers, body))
    assert body.closed and result.not_modified and result.nodes == original.nodes
    assert result.subscription_usage == {"upload": 4, "download": 15}


@pytest.mark.parametrize("status, headers, final", [
    (412, [], URL),
    (304, [("ETag", NEXT_TAG)], URL),
    (304, [("ETag", TAG), ("ETag", NEXT_TAG)], URL),
    (304, [("Vary", "Cookie")], URL),
    (304, [("Cache-Control", "no-store")], URL),
    (304, [], "https://another.example.test/sub"),
])
def test_unusable_conditional_response_gets_one_unconditional_retry(transport, status, headers, final):
    transport.fetch()
    result = transport.fetch(response(status, headers=headers, url=final, counters="download=99"),
                             response(tag=NEXT_TAG, body=UPDATED, counters="download=11"))
    assert validators(transport) == [TAG, None]
    assert all(req.full_url == URL and req.get_method() == "GET" for req in transport.requests)
    assert not result.not_modified and result.subscription_usage == {"download": 11}
    assert Path(result.saved_path).read_bytes() == UPDATED
    assert proxy.active_proxy_subscription_profile()["http_validator"]["etag"] == NEXT_TAG


def test_304_when_cached_document_no_longer_parses_fetches_a_new_document(transport, monkeypatch):
    transport.fetch()
    proxy.clear_proxy_subscription_state_cache()
    parse = proxy.parse_proxy_subscription_content

    def stricter_parser(text):
        if "8080" in text:
            raise ValueError("previous document rejected by the current parser")
        return parse(text)

    monkeypatch.setattr(proxy, "parse_proxy_subscription_content", stricter_parser)
    result = transport.fetch(response(304), response(body=UPDATED))
    assert validators(transport) == [TAG, None]
    assert not result.not_modified and result.nodes[0].node["port"] == 9090


@pytest.mark.parametrize("missing", [False, True])
def test_untrusted_or_missing_cache_skips_the_conditional_request(transport, missing):
    path = Path(transport.fetch().saved_path)
    if missing:
        path.unlink()
    else:
        path.write_bytes(UPDATED)
    transport.fetch(response())
    assert validators(transport) == [None] and path.read_bytes() == PAYLOAD


def test_success_without_headers_drops_old_metadata_even_for_unchanged_bytes(transport):
    transport.fetch()
    result = transport.fetch(response())
    assert validators(transport) == [TAG] and not result.not_modified and not result.subscription_usage
    profile = proxy.active_proxy_subscription_profile()
    assert "http_validator" not in profile and "subscription_usage" not in profile
    assert "subscription_usage" not in proxy.load_proxy_subscription_state()
    transport.fetch()
    assert validators(transport) == [None]


def test_invalid_new_response_preserves_previous_state_and_cached_yaml(transport):
    first = transport.fetch()
    before = proxy._proxy_subscription_state_path().read_bytes()
    with pytest.raises(ValueError):
        transport.fetch(response(body=b"<html>blocked</html>", tag=NEXT_TAG, counters="total=8"))
    assert proxy._proxy_subscription_state_path().read_bytes() == before
    assert Path(first.saved_path).read_bytes() == PAYLOAD
    assert transport.fetch(response(304)).subscription_usage == USAGE
    assert validators(transport) == [TAG]


def test_profile_switch_background_fetch_and_url_edit_do_not_mix_metadata(transport):
    transport.fetch()
    a = proxy.active_proxy_subscription_profile()["id"]
    other = URL + "/other"
    transport.fetch(response(url=other, tag=NEXT_TAG, counters="total=5"), url=other)
    assert validators(transport) == [None]
    b = proxy.active_proxy_subscription_profile()["id"]
    transport.fetch(response(304, counters="total=123"), profile_id=a, activate=False)
    assert validators(transport) == [TAG]
    state = proxy.load_proxy_subscription_state()
    assert state["active_profile_id"] == b and state["subscription_usage"] == {"total": 5}
    assert state["profiles"][b]["http_validator"]["etag"] == NEXT_TAG
    proxy.set_active_proxy_subscription_profile(a)
    assert proxy.load_proxy_subscription_state()["subscription_usage"] == {"total": 123}
    edited = URL + "/edited"
    profile = proxy.save_proxy_subscription_profile("edited", edited, profile_id=a)
    assert "http_validator" not in profile and "subscription_usage" not in profile
    assert "subscription_usage" not in proxy.load_proxy_subscription_state()
    transport.fetch(response(url=edited), url=edited, profile_id=a)
    assert validators(transport) == [None]


def test_non_persistent_request_does_not_consume_or_update_metadata(transport):
    first = transport.fetch()
    before = proxy._proxy_subscription_state_path().read_bytes()
    result = transport.fetch(response(body=UPDATED, tag=NEXT_TAG, counters="upload=3"), persist=False)
    assert validators(transport) == [None] and not result.saved_path
    assert result.subscription_usage == {"upload": 3} and not result.committed_cache_revision
    assert Path(first.saved_path).read_bytes() == PAYLOAD
    assert proxy._proxy_subscription_state_path().read_bytes() == before


def test_user_agent_retry_never_inherits_another_clients_validator(transport):
    transport.fetch()
    transport.fetch(response(403), response(body=UPDATED, tag=NEXT_TAG), retries=2)
    assert validators(transport) == [TAG, None]
    assert len({request.get_header("User-agent") for request in transport.requests}) == 2
    transport.fetch()
    assert validators(transport) == [None]


def test_system_proxy_recovery_preserves_winning_metadata_and_parses_only_once(transport, monkeypatch):
    monkeypatch.setattr(proxy, "_subscription_system_proxy_map", lambda *a, **k: {"https": "http://127.0.0.1:8080"})
    monkeypatch.setattr(proxy.urlrequest, "build_opener", lambda *_: SimpleNamespace(open=transport.send))
    parser = Mock(wraps=proxy.parse_proxy_subscription_content)
    monkeypatch.setattr(proxy, "parse_proxy_subscription_content", parser)
    result = transport.fetch(TimeoutError(), response(tag=TAG, counters=COUNTERS))
    assert result.subscription_usage == USAGE and parser.call_count == 1
    assert proxy.active_proxy_subscription_profile()["http_validator"]["etag"] == TAG
    updated = transport.fetch(TimeoutError(), response(304, counters="upload=42"))
    assert validators(transport) == [TAG, TAG]
    assert updated.not_modified and updated.subscription_usage == {"upload": 42}
