"""End-to-end subscription diagnostics via synthetic errors on an offline transport."""
import socket
import ssl
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from core import remote_proxy as proxy
from test_subscription_http_integration import URL, transport as transport


PRIVATE = "unauthorized-server-message"


@pytest.mark.parametrize(("code", "hint"), [
    (401, "订阅凭据"), (403, "拒绝"), (404, "地址"), (406, "格式"),
    (407, "代理认证"), (410, "重新获取"), (429, "限流"), (502, "网关"), (503, "稍后"),
])
def test_http_status_has_actionable_feedback_without_server_text(transport, code, hint):
    error = HTTPError(URL, code, PRIVATE, {"Retry-After": "1"}, None)
    with pytest.raises(ValueError if code < 500 else RuntimeError) as failure:
        transport.fetch(error)
    message = str(failure.value)
    assert str(code) in message and hint in message
    assert "链接已失效" not in message
    assert PRIVATE not in "".join(traceback.format_exception(failure.value))
    assert len(transport.requests) == 1


@pytest.mark.parametrize(("reason", "hint"), [
    (socket.gaierror(-2, PRIVATE), "DNS"),
    (ssl.SSLCertVerificationError(1, PRIVATE), "证书"),
    (ssl.SSLError(1, PRIVATE), "TLS"),
    (ConnectionRefusedError(10061, PRIVATE), "端口"),
    (ConnectionResetError(10054, PRIVATE), "重置"),
    (TimeoutError(PRIVATE), "超时"),
    ("timed out", "超时"),
    ("[WinError 10061] " + PRIVATE, "端口"),
    ("[Errno 11001] " + PRIVATE, "DNS"),
    (OSError("Tunnel connection failed: 407 " + PRIVATE), "代理认证"),
    ("Tunnel connection failed: 502 " + PRIVATE, "代理隧道"),
])
def test_url_error_reason_is_not_a_raw_gateway_message(transport, reason, hint):
    with pytest.raises(RuntimeError) as failure:
        transport.fetch(URLError(reason))
    message = str(failure.value)
    assert hint in message and PRIVATE not in message and URL not in message
    assert "链接已失效" not in message


def test_bare_timeout_does_not_expose_upstream_message(transport):
    with pytest.raises(RuntimeError, match="超时") as failure:
        transport.fetch(TimeoutError(PRIVATE))
    assert PRIVATE not in "".join(traceback.format_exception(failure.value))


def test_retry_preserves_first_proxy_diagnosis_and_final_direct_failure(transport, monkeypatch):
    monkeypatch.setattr(proxy.urlrequest, "getproxies", lambda: {"https": "http://127.0.0.1:17897"})
    monkeypatch.setattr(proxy.urlrequest, "build_opener", lambda *_: SimpleNamespace(open=transport.send))
    with pytest.raises(RuntimeError) as failure:
        transport.fetch(HTTPError(URL, 407, PRIVATE, {}, None), URLError(socket.gaierror(-2, PRIVATE)))
    message = str(failure.value)
    assert "代理认证" in message and "DNS" in message
    assert message.index("代理认证") < message.index("DNS")
    assert PRIVATE not in message and len(transport.requests) == 2


def test_local_connect_rejection_keeps_strict_mode_and_drops_reason_phrase(monkeypatch):
    requests = []

    class Reject(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            requests.append(self.path)
            self.send_response_only(407, PRIVATE)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Reject) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        upstream = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(proxy.urlrequest, "getproxies", lambda: {"https": upstream})
        monkeypatch.setattr(proxy, "_subscription_system_proxy_map", lambda *a, **kw: None)
        monkeypatch.setattr(proxy, "_subscription_proxy_environment_diagnostic",
                            lambda _: proxy.ProxyEnvironmentDiagnostic())
        monkeypatch.setattr(proxy, "_reconcile_subscription_proxy_environment", lambda _, diag, **kw: diag)
        thread.start()
        try:
            with pytest.raises(RuntimeError) as failure:
                proxy.fetch_proxy_subscription(
                    "https://127.0.0.1:9/offline", persist=False, timeout=2, retries=1, allow_direct_fallback=False,
                )
        finally:
            server.shutdown()
            thread.join(timeout=2)
    message = str(failure.value)
    assert requests == ["127.0.0.1:9"]
    assert "407" in message and "代理认证" in message and "禁止绕过代理" in message
    assert PRIVATE not in "".join(traceback.format_exception(failure.value))
