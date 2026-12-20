"""Actual disposable-core alias tests and startup benchmark, entirely loopback.

HTTP replaces only the synthetic target so no certificate, DNS, real service,
user subscription or live core is needed. This measures core-startup overhead,
not real UDP-provider throughput or service availability.
"""
from collections import Counter
from contextlib import ExitStack
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import threading
import time

import pytest

from core import local_proxy, remote_proxy


class LoopbackProxy:
    def __init__(self, stack, *, delay=0.015, status=204):
        self.hits = Counter()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                owner.hits[self.path] += 1
                time.sleep(delay)
                body = b"<html>synthetic intercepted error page</html>" if status == 200 else b""
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "http://127.0.0.1:1/must-not-follow")
                self.send_header("Content-Length", str(len(body)))
                if body:
                    self.send_header("Content-Type", "text/html")
                self.send_header("Connection", "close")
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)
                self.close_connection = True

            def do_CONNECT(self):
                self.connection.settimeout(5)
                self.send_response(200, "Connection established")
                self.end_headers()
                self.close_connection = True
                # Only parse/respond locally; never open the requested target.
                self.handle_one_request()

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True)
        self.thread.start()
        stack.callback(self.stop)
        self.node = {"name": "synthetic", "type": "http", "server": "127.0.0.1", "port": self.server.server_port}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def binary_path():
    binary = Path(os.environ.get("API_SWITCHER_MIHOMO_TEST_CORE") or local_proxy.LOCAL_PROXY_BIN_DIR / "mihomo.exe")
    if not binary.is_file():
        pytest.skip("Local mihomo core is not installed")
    return binary


def assert_complete_progress(nodes, reports, results):
    keys = [remote_proxy.proxy_subscription_node_key(item) for item in nodes]
    assert len(set(keys)) == len(nodes)
    assert set(results) == set(keys)
    assert [done for done, _, _ in reports] == list(range(1, len(keys) + 1))
    assert all(total == len(keys) for _, total, _ in reports)
    assert Counter(value.node_key for _, _, value in reports) == Counter(keys)
    assert all(results[value.node_key] == value for _, _, value in reports)


def test_real_batch_alias_probes_are_authenticated_and_never_select_direct(monkeypatch):
    binary = binary_path()
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_SHUTTING_DOWN", threading.Event())
    before_processes = dict(local_proxy._ISOLATED_MIHOMO_PROCESSES)
    before_directories = set(local_proxy._ISOLATED_MIHOMO_DIRECTORIES)
    with ExitStack() as stack:
        upstreams = [LoopbackProxy(stack) for _ in range(6)]
        sentinel = LoopbackProxy(stack)
        url = f"http://127.0.0.1:{sentinel.server.server_port}/health"
        closed_upstream = stack.enter_context(socket.socket())
        closed_upstream.bind(("127.0.0.1", 0))
        dead_node = {**upstreams[0].node, "port": closed_upstream.getsockname()[1]}
        with local_proxy._isolated_mihomo_batch_session(binary, [*(proxy.node for proxy in upstreams), dead_node]) as session:
            connection = http.client.HTTPConnection("127.0.0.1", session.controller_port, timeout=2)
            try:
                connection.request("GET", "/version")
                assert connection.getresponse().status == 401
            finally:
                connection.close()
            for index, name in enumerate(session.route_names[:-1]):
                before = [sum(proxy.hits.values()) for proxy in upstreams]
                assert local_proxy._probe_isolated_mihomo_batch_delay(session, name, 2, probe_url=url) > 0
                after = [sum(proxy.hits.values()) for proxy in upstreams]
                assert after[index] > before[index]
                assert all(after[other] == before[other] for other in range(len(upstreams)) if other != index)
            with pytest.raises(RuntimeError, match="HTTP 503"):
                local_proxy._probe_isolated_mihomo_batch_delay(session, session.route_names[-1], 2, probe_url=url)
            assert not sentinel.hits
    assert local_proxy._ISOLATED_MIHOMO_PROCESSES == before_processes
    assert local_proxy._ISOLATED_MIHOMO_DIRECTORIES == before_directories


@pytest.mark.parametrize("status", [503, 403, 302, 200, 204])
def test_real_batch_rejects_wrong_target_status_despite_successful_delay_api(monkeypatch, status):
    binary = binary_path()
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_SHUTTING_DOWN", threading.Event())
    with ExitStack() as stack:
        upstream = LoopbackProxy(stack, status=status)
        sentinel = LoopbackProxy(stack)
        url = f"http://127.0.0.1:{sentinel.server.server_port}/health"
        with local_proxy._isolated_mihomo_batch_session(binary, [upstream.node]) as session:
            name = session.route_names[0]
            if status == 204:
                assert local_proxy._probe_isolated_mihomo_batch_delay(session, name, 2, probe_url=url) > 0
            else:
                with pytest.raises(RuntimeError, match="预期 HTTP 204 验证"):
                    local_proxy._probe_isolated_mihomo_batch_delay(session, name, 2, probe_url=url)
                # The core's generic successful latency is not authoritative:
                # only its per-URL history records expected-status rejection.
                state = local_proxy._isolated_batch_controller_request(session, "/proxies/" + name)
                assert state["alive"] is True
                assert state["extra"][url]["alive"] is False
            assert upstream.hits
            assert not sentinel.hits


def test_real_batch_reduces_core_startups_for_full_node_list(monkeypatch):
    binary = binary_path()
    monkeypatch.setattr(local_proxy, "_ensure_local_dirs", lambda: None)
    monkeypatch.setattr(local_proxy, "_ensure_mihomo_binary", lambda: binary)
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_SHUTTING_DOWN", threading.Event())
    original_delay = local_proxy._probe_isolated_mihomo_batch_delay
    original_popen = local_proxy.subprocess.Popen
    starts = []

    def popen(*args, **kwargs):
        starts.append(True)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(local_proxy.subprocess, "Popen", popen)
    with ExitStack() as stack:
        upstreams = [LoopbackProxy(stack) for _ in range(24)]
        sentinel = LoopbackProxy(stack)
        url = f"http://127.0.0.1:{sentinel.server.server_port}/health"
        nodes = [remote_proxy.ProxySubscriptionNode(i, {**proxy.node, "name": f"node-{i}"})
                 for i, proxy in enumerate(upstreams)]
        monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay",
                            lambda session, name, timeout: original_delay(session, name, timeout, probe_url=url))

        def legacy_probe(proxy_url, label, _url, timeout):
            # Match the application's explicit CONNECT tunnel. Inside it use a
            # synthetic plain request so no TLS certificate or real host is needed.
            port = int(proxy_url.rsplit(":", 1)[1])
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            connection.set_tunnel("127.0.0.1", sentinel.server.server_port)
            started = time.monotonic()
            try:
                connection.request("GET", "/health")
                response = connection.getresponse()
                assert response.status == 204
                return local_proxy.LocalAIProxyProbeResult(label, True, status=204,
                                                           elapsed_ms=max(1, int((time.monotonic() - started) * 1000)))
            finally:
                connection.close()

        monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy", legacy_probe)
        started = time.monotonic()
        baseline = local_proxy.measure_proxy_node_data_plane_latencies(nodes, attempts=1, max_workers=4)
        old_seconds = time.monotonic() - started
        baseline_starts = len(starts)
        assert len(baseline) == len(nodes)
        assert all(result.ok for result in baseline.values()), {
            key: (result.detail, result.incomplete, result.cancelled)
            for key, result in baseline.items() if not result.ok
        }
        assert baseline_starts == len(nodes)
        baseline_hits = [sum(proxy.hits.values()) for proxy in upstreams]
        assert all(proxy.hits["/health"] for proxy in upstreams)
        reports = []
        started = time.monotonic()
        quick = local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, attempts=1, max_workers=16, progress_callback=lambda *args: reports.append(args),
        )
        quick_seconds = time.monotonic() - started
        assert len(starts) - baseline_starts == 1, "quick mode must not silently use the per-node fallback"
        assert set(quick) == set(baseline)
        assert_complete_progress(nodes, reports, quick)
        assert all(result.ok for result in quick.values()), {
            key: (result.detail, result.incomplete, result.cancelled)
            for key, result in quick.items() if not result.ok
        }
        assert all(sum(proxy.hits.values()) > before for proxy, before in zip(upstreams, baseline_hits))
        assert not sentinel.hits
        # Do not encode a flaky wall-time ratio as a correctness assertion.
        print(f"\nloopback 24-node probe: legacy={old_seconds:.3f}s/24 cores, "
              f"quick={quick_seconds:.3f}s/1 core, speedup={old_seconds / quick_seconds:.2f}x")


@pytest.fixture
def loopback_batches(monkeypatch, request):
    binary = binary_path()
    monkeypatch.setattr(local_proxy, "_ensure_local_dirs", lambda: None)
    monkeypatch.setattr(local_proxy, "_ensure_mihomo_binary", lambda: binary)
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_SHUTTING_DOWN", threading.Event())
    expected_singles = getattr(request, "param", 0)
    open_single = local_proxy._isolated_mihomo_session
    singles = []

    def tracked_single(binary_path, node, **kwargs):
        if len(singles) >= expected_singles:
            pytest.fail("unexpected fallback to individual cores")
        singles.append(node["name"])
        return open_single(binary_path, node, **kwargs)

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", tracked_single)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *a, **kw: pytest.fail("only the loopback delay probe is allowed"))
    before_processes = dict(local_proxy._ISOLATED_MIHOMO_PROCESSES)
    before_directories = set(local_proxy._ISOLATED_MIHOMO_DIRECTORIES)
    open_batch = local_proxy._isolated_mihomo_batch_session
    probe = local_proxy._probe_isolated_mihomo_batch_delay
    popen = local_proxy.subprocess.Popen
    batches, launched = [], []

    def tracked_launch(*args, **kwargs):
        directory = Path(kwargs["cwd"])
        process = popen(*args, **kwargs)
        launched.append((process, directory))
        return process

    def tracked_batch(binary_path, candidates, **kwargs):
        batches.append(len(candidates))
        return open_batch(binary_path, candidates, **kwargs)

    monkeypatch.setattr(local_proxy.subprocess, "Popen", tracked_launch)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", tracked_batch)
    with ExitStack() as stack:
        sentinel = LoopbackProxy(stack)
        url = f"http://127.0.0.1:{sentinel.server.server_port}/health"
        monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay",
                            lambda session, name, timeout: probe(session, name, timeout, probe_url=url))
        yield batches
        assert not sentinel.hits
    assert len(singles) == len(set(singles)) == expected_singles
    assert len(launched) == len(batches) + expected_singles
    assert all(process.stdout.closed for process, _ in launched)
    assert all(process.poll() is not None and not directory.exists() for process, directory in launched)
    assert local_proxy._ISOLATED_MIHOMO_PROCESSES == before_processes
    assert local_proxy._ISOLATED_MIHOMO_DIRECTORIES == before_directories


def test_real_quick_crosses_batch_boundary_with_aliases_and_refused_upstream(loopback_batches):
    reports = []
    with ExitStack() as stack:
        upstreams = [LoopbackProxy(stack) for _ in range(65)]
        # Keep the port bound but not listening so another process cannot take it.
        closed = stack.enter_context(socket.socket())
        closed.bind(("127.0.0.1", 0))
        dead = {**upstreams[0].node, "port": closed.getsockname()[1]}
        endpoints = [upstream.node for upstream in upstreams]
        endpoints.insert(63, dead)
        endpoints.extend([endpoints[0], dead])  # Aliases after the 64th unique connection.
        nodes = [remote_proxy.ProxySubscriptionNode(i, {**endpoint, "name": f"node-{i}"})
                 for i, endpoint in enumerate(endpoints)]
        results = local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, attempts=1, max_workers=16, progress_callback=lambda *args: reports.append(args),
        )
        assert loopback_batches == [64, 2]
        assert_complete_progress(nodes, reports, results)
        values = [results[remote_proxy.proxy_subscription_node_key(item)] for item in nodes]
        for index, value in enumerate(values):
            if index in (63, len(nodes) - 1):
                assert remote_proxy.proxy_node_latency_explicitly_unreachable(value), value
            else:
                assert remote_proxy.proxy_node_latency_ok(value), value
        assert values[-2].measured_at == values[0].measured_at
        assert values[-2].latency_ms == values[0].latency_ms
        assert values[-1].measured_at == values[63].measured_at
        assert all(upstream.hits for upstream in upstreams)


@pytest.mark.parametrize("rejected_count", [1, 8])
def test_real_quick_removes_only_rejected_connection_and_retries_healthy_batch(loopback_batches, rejected_count):
    reports = []
    with ExitStack() as stack:
        upstreams = [LoopbackProxy(stack) for _ in range(24)]
        endpoints = [upstream.node for upstream in upstreams]
        # Every bad connection shares its port with a working HTTP node. A
        # matching endpoint alone must never decide which nodes to exclude.
        bad_type = "synthetic-unsupported-type"
        rejected = [{**endpoint, "type": bad_type, "password": "synthetic-private-value"}
                    for endpoint in endpoints[:rejected_count]]
        middle = len(upstreams) // 2
        endpoints[middle:middle] = rejected
        endpoints.append(rejected[-1])  # Alias of one rejected connection.
        nodes = [remote_proxy.ProxySubscriptionNode(i, {**endpoint, "name": f"node-{i}"})
                 for i, endpoint in enumerate(endpoints)]
        started = time.monotonic()
        results = local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, attempts=1, max_workers=16, progress_callback=lambda *args: reports.append(args),
        )
        elapsed = time.monotonic() - started
        assert loopback_batches == [len(upstreams) + rejected_count, len(upstreams)]
        assert_complete_progress(nodes, reports, results)
        for item in nodes:
            value = results[remote_proxy.proxy_subscription_node_key(item)]
            if item.node["type"] == bad_type:
                assert value.incomplete and not value.ok and not value.cancelled and value.attempts == 0
                assert value.config_rejected
                assert value.label() == "配置异常" and remote_proxy.proxy_node_latency_needs_test(value)
                assert all(text not in value.detail for text in (
                    bad_type, item.node["password"], "Parse config error", "API-SWITCHER-BATCH-",
                ))
            else:
                assert remote_proxy.proxy_node_latency_ok(value), value
        assert all(upstream.hits for upstream in upstreams)
        print(f"\nloopback 24 healthy + {rejected_count} rejected + alias: "
              f"{elapsed:.3f}s, batches={loopback_batches}")


def test_real_invalid_cipher_does_not_reject_another_node_of_same_protocol(loopback_batches):
    reports = []
    with socket.socket() as closed:
        # The valid SS configuration reaches a refused loopback port, so it
        # should receive a network verdict rather than a configuration error.
        closed.bind(("127.0.0.1", 0))
        endpoint = {"type": "ss", "server": "127.0.0.1", "port": closed.getsockname()[1],
                    "password": "synthetic-private-value"}
        nodes = [remote_proxy.ProxySubscriptionNode(i, {**endpoint, "name": f"ss-{i}", "cipher": cipher})
                 for i, cipher in enumerate(("aes-128-gcm", "synthetic-invalid-cipher"))]
        results = local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, attempts=1, progress_callback=lambda *args: reports.append(args),
        )
        assert loopback_batches == [2, 1]
        assert_complete_progress(nodes, reports, results)
        valid, invalid = (results[remote_proxy.proxy_subscription_node_key(item)] for item in nodes)
        assert not valid.config_rejected and remote_proxy.proxy_node_latency_explicitly_unreachable(valid)
        assert invalid.config_rejected and invalid.incomplete and invalid.attempts == 0
        assert "synthetic-invalid-cipher" not in invalid.detail and endpoint["password"] not in invalid.detail


@pytest.mark.parametrize("loopback_batches", [2], indirect=True)
def test_real_quick_rejected_ciphers_survive_individual_fallback(loopback_batches, monkeypatch, caplog, capfd):
    reports = []

    def unexpected_probe(*args, **kwargs):
        pytest.fail("rejected configurations must not cause any probes")

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", unexpected_probe)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy", unexpected_probe)
    with ExitStack() as stack:
        nodes = []
        for index in range(6):
            closed = stack.enter_context(socket.socket())
            closed.bind(("127.0.0.1", 0))
            nodes.append(remote_proxy.ProxySubscriptionNode(index, {
                "name": f"ss-{index}", "type": "ss", "server": "127.0.0.1", "port": closed.getsockname()[1],
                "cipher": f"synthetic-invalid-cipher-{index}", "password": "synthetic-private-value",
            }))
        results = local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, attempts=1, progress_callback=lambda *args: reports.append(args),
        )
    assert loopback_batches == [6, 5, 4, 3]
    assert_complete_progress(nodes, reports, results)
    for value in results.values():
        assert value.config_rejected and value.incomplete and value.attempts == 0
        assert not value.cancelled and not value.ok and value.label() == "配置异常"
    captured = capfd.readouterr()
    output = captured.out + captured.err + caplog.text + "".join(value.detail for value in results.values())
    assert all(text not in output for text in (
        "synthetic-invalid-cipher", "synthetic-private-value", "Parse config error", "API-SWITCHER-BATCH-",
    ))
