"""Subscription recovery must not forward headers added by a previous proxy."""

from types import SimpleNamespace

import pytest

from core import remote_proxy as proxy
from test_subscription_http_integration import TAG, response, transport as transport


@pytest.mark.parametrize("via_system", [False, True], ids=["direct", "system"])
def test_subscription_recovery_starts_with_clean_headers(transport, monkeypatch, via_system):
    upstream = "http://fixture:fake@127.0.0.1:17897"
    monkeypatch.setattr(proxy.urlrequest, "getproxies", lambda: {"https": upstream})

    def fail_upstream(request, *, timeout):
        # Like urllib's HTTP and proxy handlers, mutate the request before I/O.
        request.add_unredirected_header("Host", request.host)
        proxy._NoBypassProxyHandler({}).proxy_open(request, upstream, "https")
        return transport.send(request, timeout=timeout)

    monkeypatch.setattr(proxy, "_open_current_proxy_subscription_request", fail_upstream)
    monkeypatch.setattr(proxy.urlrequest, "build_opener", lambda *_: SimpleNamespace(open=transport.send))
    replies = [TimeoutError("upstream unavailable")]
    if via_system:
        monkeypatch.setattr(proxy, "_subscription_system_proxy_map",
                            lambda *args, **kwargs: {"https": "http://127.0.0.1:17898"})
        replies.append(TimeoutError("direct unavailable"))
    result = transport.fetch(*replies, response(tag=TAG))
    first, *retried = transport.requests
    assert result.nodes and first.has_header("Proxy-authorization")
    assert len(retried) == len(replies)
    for request in retried:
        assert not request.has_header("Proxy-authorization")
        assert not request.has_header("Host")
        assert request.get_header("Accept") == first.get_header("Accept")
        assert request.full_url == first.full_url
    assert proxy.active_proxy_subscription_profile()["http_validator"]["etag"] == TAG
