"""Batch quick probes keep complete results without touching the managed proxy."""
from contextlib import contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import errno
import http.client
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from core import local_proxy, remote_proxy


def node(index, **fields):
    return remote_proxy.ProxySubscriptionNode(index, {
        "name": f"node-{index}", "type": "hysteria2", "server": f"n{index}.example.test",
        "port": 443, "password": "synthetic-password", **fields,
    }, node_key=f"key-{index}")


def basics(monkeypatch):
    monkeypatch.setattr(local_proxy, "_ensure_local_dirs", lambda: None)
    monkeypatch.setattr(local_proxy, "_ensure_mihomo_binary", lambda: Path("synthetic-mihomo.exe"))
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_SHUTTING_DOWN", threading.Event())


def windows_startup_error(code):
    error = OSError("synthetic Windows startup failure")
    error.winerror = code
    return error


def fake_batches(monkeypatch):
    basics(monkeypatch)
    batches = []

    @contextmanager
    def session(_binary, nodes, **_):
        batches.append(nodes)
        yield local_proxy._IsolatedMihomoBatchSession(1234, "synthetic", tuple(str(i) for i in range(len(nodes))))

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", session)
    return batches


@pytest.mark.parametrize("line, expected", [
    (b'time="now" level=fatal msg="Parse config error: proxy 0: synthetic-private"', [0]),
    (b'time="now" level=fatal msg="Parse config error: proxy 63: bad type"', [63]),
    (b'time="now" level=info msg="Parse config error: proxy 2: not fatal"', []),
    (b'time="now" level=fatal msg="other: Parse config error: proxy 2: unrelated"', []),
    (b'time="now" level=fatal msg="Parse config error: proxy -1: bad index"', []),
    (b'proxy 0: synthetic-private', []),
    (b'time="now" level=fatal msg="Parse config error: proxy 2: bad"\n' * 2, []),
    (b'x' * 9000 + b'\ntime="now" level=fatal msg="Parse config error: proxy 2: bad"', []),
])
def test_batch_diagnostic_retains_only_an_unambiguous_startup_index(line, expected):
    stream = io.BytesIO(line + b"\n" + b"x" * 32000)
    rejected = []
    local_proxy._drain_mihomo_startup_output(stream, rejected, ("hysteria2",) * 64)
    assert stream.closed and [error.index for error in rejected] == expected
    assert all(not error.unsupported_type and "synthetic-private" not in str(error) for error in rejected)


@pytest.mark.parametrize("reason, expected", [
    (b'unsupport proxy type: proto-2"\n', True),
    (b'unsupport proxy type: proto-2"\r\n', True),
    (b'unsupport proxy type: PROTO-2"\n', False),
    (b'unsupport proxy type: proto-2"', False),  # Possibly truncated at the byte limit.
    (b'unsupport proxy type: proto-2" suffix\n', False),
    (b'unsupport proxy type: proto-2:x"\n', False),
    (b'cipher: unsupport proxy type: proto-2"\n', False),
])
def test_unsupported_type_requires_complete_exact_fatal_diagnostic(reason, expected):
    stream = io.BytesIO(b'time="now" level=fatal msg="Parse config error: proxy 1: ' + reason)
    rejected = []
    local_proxy._drain_mihomo_startup_output(stream, rejected, ("http", "proto-2"))
    assert stream.closed and len(rejected) == 1 and rejected[0].index == 1
    assert rejected[0].unsupported_type is expected
    assert "proto-2" not in str(rejected[0])


def test_cancellation_during_individual_startup_takes_precedence_over_failed_start(monkeypatch):
    basics(monkeypatch)
    event = threading.Event()

    @contextmanager
    def stopped(*_):
        event.set()
        raise local_proxy._IsolatedMihomoNodeConfigError(0)
        yield  # pragma: no cover

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", stopped)
    result = local_proxy.measure_proxy_node_data_plane_latencies([node(0)], cancel_event=event)["key-0"]
    assert result.cancelled and not result.incomplete and not result.config_rejected


def test_shutdown_during_individual_core_startup_counts_as_cancelled(monkeypatch):
    basics(monkeypatch)

    @contextmanager
    def stopped(*_):
        local_proxy._ISOLATED_MIHOMO_SHUTTING_DOWN.set()
        raise RuntimeError("应用正在退出，已取消节点稳定验证")
        yield  # pragma: no cover

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", stopped)
    result = local_proxy.measure_proxy_node_data_plane_latencies([node(0)])["key-0"]
    assert result.cancelled and not result.incomplete and not result.config_rejected


def test_quick_all_nodes_are_chunked_without_candidate_truncation_and_report_once(monkeypatch):
    batches = fake_batches(monkeypatch)
    workers, reports, calls = [], [], []

    def executor(**kwargs):
        workers.append(kwargs["max_workers"])
        return ThreadPoolExecutor(**kwargs)

    monkeypatch.setattr(local_proxy, "ThreadPoolExecutor", executor)
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay",
                        lambda *args: calls.append(args) or 23)
    nodes = [node(index) for index in range(130)]
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        nodes, quick=True, attempts=1, max_workers=999, progress_callback=lambda *args: reports.append(args),
    )
    assert [len(batch) for batch in batches] == [64, 64, 2]
    assert workers == [16, 16, 2]
    assert set(results) == {item.node_key for item in nodes}
    assert len(calls) == len(nodes)
    assert [report[0] for report in reports] == list(range(1, 131))
    assert all(report[1] == 130 for report in reports)
    assert all(result.ok and result.attempts == 1 and result.latency_ms == 23 for result in results.values())


def test_quick_deduplicates_full_connection_not_password_sni_or_protocol(monkeypatch):
    batches = fake_batches(monkeypatch)
    calls = []
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", lambda *args: calls.append(args) or 31)
    original = node(1)
    duplicate = node(2, server=original.node["server"])
    different_password = node(3, server=original.node["server"], password="another-synthetic")
    different_sni = node(4, server=original.node["server"], sni="other.example.test")
    different_type = node(5, server=original.node["server"], type="tuic")
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [original, duplicate, different_password, different_sni, different_type], quick=True, attempts=1,
    )
    assert len(batches[0]) == 4
    assert len(calls) == 4
    assert len(results) == 5
    assert all(key == result.node_key and result.ok for key, result in results.items())
    assert results[original.node_key].measured_at == results[duplicate.node_key].measured_at


def test_quick_invalid_or_dependent_nodes_have_terminal_errors_without_blocking_peers(monkeypatch):
    batches = fake_batches(monkeypatch)
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", lambda *_: 19)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(1, type="DIRECT"), node(2, **{"dialer-proxy": "private-label"}), node(3)], quick=True,
    )
    assert len(batches[0]) == 1
    assert set(results) == {"key-1", "key-2", "key-3"}
    assert not results["key-1"].ok and not results["key-2"].ok and results["key-3"].ok
    assert "private-label" not in results["key-2"].detail


def test_quick_empty_and_all_invalid_inputs_do_not_prepare_core(monkeypatch):
    basics(monkeypatch)
    monkeypatch.setattr(local_proxy, "_ensure_mihomo_binary", lambda: pytest.fail("no core needed"))
    assert local_proxy.measure_proxy_node_data_plane_latencies([], quick=True) == {}
    assert not local_proxy.measure_proxy_node_data_plane_latencies([node(1, type="DIRECT")], quick=True)["key-1"].ok


@pytest.mark.parametrize("quick", [False, True])
def test_cancelled_before_start_does_not_prepare_core_or_report_unreachable(monkeypatch, quick):
    basics(monkeypatch)
    event = threading.Event()
    event.set()
    monkeypatch.setattr(local_proxy, "_ensure_local_dirs", lambda: pytest.fail("must not touch directories"))
    results = local_proxy.measure_proxy_node_data_plane_latencies([node(1), node(2)], quick=quick, cancel_event=event)
    assert len(results) == 2
    assert all(result.cancelled and result.attempts == 0 and result.label() == "已取消" for result in results.values())


def test_quick_cancellation_stops_queued_probes_and_later_cores_but_keeps_success(monkeypatch):
    batches = fake_batches(monkeypatch)
    event = threading.Event()
    calls, reports = [], []

    def probe(*_):
        calls.append(True)
        event.set()
        return 21

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", probe)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(i) for i in range(130)], quick=True, attempts=1, max_workers=1, cancel_event=event,
        progress_callback=lambda *args: reports.append(args),
    )
    assert len(batches) == 1
    assert len(calls) == 1
    assert sum(result.ok for result in results.values()) == 1
    assert sum(result.cancelled for result in results.values()) == 129
    assert len(reports) == len(results) == 130


def test_quick_reports_fast_node_before_slow_peer_and_survives_callback_failure(monkeypatch):
    fake_batches(monkeypatch)
    reported = threading.Event()

    def probe(_session, name, _timeout):
        if name == "1":
            assert reported.wait(2), "progress must be emitted before all peers finish"
        return 19

    def progress(*_):
        reported.set()
        raise RuntimeError("synthetic destroyed UI")

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", probe)
    results = local_proxy.measure_proxy_node_data_plane_latencies([node(1), node(2)], quick=True,
                                                                 progress_callback=progress)
    assert all(result.ok for result in results.values())


def test_cancellation_during_inflight_failure_does_not_mark_node_unreachable(monkeypatch):
    fake_batches(monkeypatch)
    event = threading.Event()

    def probe(*_):
        event.set()
        raise TimeoutError("synthetic request interrupted")

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", probe)
    result = local_proxy.measure_proxy_node_data_plane_latencies([node(1)], quick=True, cancel_event=event)["key-1"]
    assert result.cancelled and not remote_proxy.proxy_node_latency_explicitly_unreachable(result)


@pytest.mark.parametrize("fail_on", (1, 2, 3))
def test_quick_rejection_reports_only_attempts_actually_made(monkeypatch, fail_on):
    fake_batches(monkeypatch)
    calls = []

    def probe(*_args):
        calls.append(True)
        if len(calls) == fail_on:
            raise local_proxy._IsolatedMihomoProbeFailed("expected HTTP 204")
        return 15

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", probe)
    value = local_proxy.measure_proxy_node_data_plane_latencies([node(0)], quick=True, attempts=3)["key-0"]
    assert remote_proxy.proxy_node_latency_explicitly_unreachable(value)
    assert value.attempts == len(calls) == fail_on


def test_single_node_delay_failure_does_not_erase_peers(monkeypatch):
    fake_batches(monkeypatch)

    def probe(_session, name, _timeout):
        if name == "1":
            raise TimeoutError()
        return 17

    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", probe)
    results = local_proxy.measure_proxy_node_data_plane_latencies([node(1), node(2), node(3)], quick=True)
    assert results["key-1"].ok and results["key-3"].ok
    assert not results["key-2"].ok and "TimeoutError" in results["key-2"].detail


@pytest.mark.parametrize("failure_stage", ["create", "submit", "iterate", "shutdown"])
def test_quick_executor_faults_preserve_completed_results(monkeypatch, failure_stage):
    fake_batches(monkeypatch)

    class Executor:
        def __init__(self, **_):
            if failure_stage == "create":
                raise RuntimeError("executor create")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            if failure_stage == "shutdown":
                raise RuntimeError("executor shutdown")

        def submit(self, _action, _session, name, key):
            if failure_stage == "submit" and name == "1":
                raise RuntimeError("executor submit")
            future = Future()
            future.set_result(remote_proxy.ProxyNodeLatencyResult(key, True, 19))
            return future

    def iteration(futures):
        yield next(iter(futures))
        raise RuntimeError("executor iteration")

    monkeypatch.setattr(local_proxy, "ThreadPoolExecutor", Executor)
    if failure_stage == "iterate":
        monkeypatch.setattr(local_proxy, "as_completed", iteration)
    results = local_proxy.measure_proxy_node_data_plane_latencies([node(1), node(2), node(3)], quick=True)
    assert len(results) == 3
    for key, result in results.items():
        failed = failure_stage == "create" or (failure_stage == "submit" and key == "key-2")
        assert result.ok is not failed


@pytest.mark.parametrize("error", [
    FileNotFoundError("synthetic missing executable"),
    PermissionError("synthetic launch denied"),
    OSError(errno.ENOSPC, "synthetic storage exhausted"),
    OSError(errno.EMFILE, "synthetic handle exhaustion"),
    windows_startup_error(1450),
    windows_startup_error(10055),
])
def test_shared_batch_startup_failure_falls_back_without_repeating_failed_batch_mode(monkeypatch, error):
    basics(monkeypatch)
    starts, legacy, reported = [], [], []

    @contextmanager
    def broken(*_args, **_kwargs):
        starts.append(True)
        raise error
        yield  # pragma: no cover

    @contextmanager
    def old_session(_binary, item):
        legacy.append(item)
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1234")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", broken)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", old_session)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *_: local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=17))
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(i) for i in range(65)], quick=True, attempts=1, progress_callback=lambda *args: reported.append(args),
    )
    assert len(starts) == 1 and len(legacy) == 65
    assert len(reported) == len(results) == 65
    assert all(result.ok for result in results.values())


@pytest.mark.parametrize("failed_batches", [{0}, {1}, {0, 1}])
@pytest.mark.parametrize("error_kind", ["configuration", "temporary_port", "windows_port"])
def test_bad_batch_does_not_disable_later_healthy_batches(monkeypatch, failed_batches, error_kind):
    basics(monkeypatch)
    starts, legacy, reports, quick_calls = [], [], [], []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        index = int(candidates[0]["server"].split(".")[0][1:]) // 64
        starts.append(index)
        if index in failed_batches:
            if error_kind == "temporary_port":
                raise OSError(errno.EADDRINUSE, "synthetic temporary port conflict")
            if error_kind == "windows_port":
                raise windows_startup_error(10048)
            raise RuntimeError("synthetic node rejected by batch configuration")
        yield local_proxy._IsolatedMihomoBatchSession(
            1234, "synthetic", tuple(str(i) for i in range(len(candidates))),
        )

    @contextmanager
    def old_session(_binary, candidate):
        legacy.append(candidate["server"])
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1234")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", session)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", old_session)
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", lambda *_: quick_calls.append(True) or 23)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *_: local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=17))
    nodes = [node(i) for i in range(200)]
    # Duplicate connection in the first batch must still receive its own
    # result and progress event, whether that batch uses quick or legacy mode.
    nodes.append(node(999, server=nodes[17].node["server"]))
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        nodes, quick=True, attempts=1, max_workers=16, progress_callback=lambda *args: reports.append(args),
    )
    assert starts == [0, 1, 2, 3]
    assert set(legacy) == {f"n{i}.example.test" for i in range(200) if i // 64 in failed_batches}
    assert len(legacy) == 64 * len(failed_batches)
    assert len(quick_calls) == 200 - len(legacy)
    assert len(results) == len(reports) == 201
    assert [report[0] for report in reports] == list(range(1, 202))
    assert all(report[1] == 201 for report in reports)
    assert all(result.ok and key == result.node_key for key, result in results.items())
    assert results["key-999"].measured_at == results["key-17"].measured_at
    assert results["key-199"].latency_ms == 23


def _simulate_batch_config_errors(monkeypatch, session):
    basics(monkeypatch)
    legacy, quick = [], []

    @contextmanager
    def old_session(_binary, candidate):
        legacy.append(candidate["name"])
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1234")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", session)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", old_session)
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay",
                        lambda _session, name, _timeout: quick.append(name) or 23)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *_: local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=17))
    return legacy, quick


def test_unsupported_type_is_isolated_across_batches_but_rechecked_next_run(monkeypatch):
    starts, reports = [], []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        names = tuple(item["name"] for item in candidates)
        starts.append(names)
        if len(starts) == 1:
            raise local_proxy._IsolatedMihomoNodeConfigError(30, unsupported_type=True)
        yield local_proxy._IsolatedMihomoBatchSession(1234, "synthetic", names)

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    nodes = [node(i, type="proto-2" if i not in (0, 63, 129) else "PROTO-2") for i in range(130)]
    nodes.append(node(200, type="proto-2", server=nodes[30].node["server"]))
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        nodes, quick=True, attempts=1, progress_callback=lambda *args: reports.append(args),
    )
    assert [len(batch) for batch in starts] == [64, 2, 1]
    assert not legacy and sorted(quick) == ["node-0", "node-129", "node-63"]
    assert len(results) == len(reports) == len(nodes)
    assert [done for done, _, _ in reports] == list(range(1, len(nodes) + 1))
    assert results["key-200"].measured_at == results["key-30"].measured_at
    for item in nodes:
        value = results[item.node_key]
        if item.node["type"] == "proto-2":
            assert value.config_rejected and value.incomplete and not value.cancelled
            assert "不支持" in value.detail and "proto-2" not in value.detail
        else:
            assert value.ok
    retry = local_proxy.measure_proxy_node_data_plane_latencies(nodes, quick=True, attempts=1)
    assert [len(batch) for batch in starts[3:]] == [64, 64, 2]
    assert len(retry) == len(nodes) and all(value.ok for value in retry.values())


def test_cancel_while_reporting_unsupported_type_keeps_remaining_nodes_cancelled(monkeypatch):
    event, reports = threading.Event(), []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        raise local_proxy._IsolatedMihomoNodeConfigError(6, unsupported_type=True)
        yield  # pragma: no cover

    def progress(_done, _total, result):
        reports.append(result)
        if len(reports) == 2:
            event.set()

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(i) for i in range(70)], quick=True, cancel_event=event, progress_callback=progress,
    )
    assert not legacy and not quick and len(reports) == len(results) == 70
    assert [result.node_key for result in reports[:2]] == ["key-6", "key-0"]
    assert all(result.config_rejected for result in reports[:2])
    assert all(result.cancelled and not result.config_rejected for result in reports[2:])


def test_indexed_config_errors_remap_aliases_and_reset_restart_budget_per_batch(monkeypatch):
    # Indices refer to the reduced candidate list on each attempt. The fourth
    # rejected node is still known, but only its remaining peers go to legacy.
    bad_indices = [0, 16, 61, 60, 2, 2, 0]
    starts, reports = [], []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        names = tuple(item["name"] for item in candidates)
        starts.append(names)
        if len(starts) <= len(bad_indices):
            raise local_proxy._IsolatedMihomoNodeConfigError(bad_indices[len(starts) - 1])
        yield local_proxy._IsolatedMihomoBatchSession(1234, "synthetic", names)

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    nodes = [node(i) for i in range(70)]
    aliases = ((100, 17), (101, 1), (102, 69))
    nodes.extend(node(alias, server=nodes[original].node["server"]) for alias, original in aliases)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        nodes, quick=True, attempts=1, progress_callback=lambda *args: reports.append(args),
    )
    assert [len(batch) for batch in starts] == [64, 63, 62, 61, 6, 5, 4, 3]
    rejected = [0, 17, 63, 62, 66, 67, 64]
    assert [batch[index] for batch, index in zip(starts, bad_indices)] == [f"node-{i}" for i in rejected]
    assert sorted(legacy) == sorted(f"node-{i}" for i in range(64) if i not in rejected)
    assert sorted(quick) == ["node-65", "node-68", "node-69"]
    assert len(reports) == len(results) == len(nodes)
    assert [done for done, _, _ in reports] == list(range(1, len(nodes) + 1))
    assert all(total == len(nodes) for _, total, _ in reports)
    assert {result.node_key: result for _, _, result in reports} == results
    invalid_keys = {f"key-{i}" for i in (*rejected, 100)}
    for item in nodes:
        value = results[item.node_key]
        if item.node_key in invalid_keys:
            assert value.incomplete and not value.ok and not value.cancelled and value.attempts == 0
            assert not remote_proxy.proxy_node_latency_explicitly_unreachable(value)
            assert "synthetic-password" not in value.detail
        else:
            assert value.ok
    for alias, original in aliases:
        assert results[f"key-{alias}"].measured_at == results[f"key-{original}"].measured_at


@pytest.mark.parametrize("index", [-1, 3, False, True, "1", 1.0, None])
def test_invalid_config_index_falls_back_without_removing_any_node(monkeypatch, index):
    starts = []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        starts.append(len(candidates))
        raise local_proxy._IsolatedMihomoNodeConfigError(index)
        yield  # pragma: no cover

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(i) for i in range(3)], quick=True, attempts=1,
    )
    assert starts == [3] and not quick
    assert sorted(legacy) == ["node-0", "node-1", "node-2"]
    assert len(results) == 3 and all(value.ok for value in results.values())


def test_indexed_error_after_ready_never_restarts_or_marks_successful_nodes_invalid(monkeypatch):
    @contextmanager
    def session(_binary, candidates, **_kwargs):
        names = tuple(item["name"] for item in candidates)
        yield local_proxy._IsolatedMihomoBatchSession(1234, "synthetic", names)
        raise local_proxy._IsolatedMihomoNodeConfigError(0)

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(0), node(1)], quick=True, attempts=1,
    )
    assert not legacy and sorted(quick) == ["node-0", "node-1"]
    assert len(results) == 2 and all(value.ok for value in results.values())


@pytest.mark.parametrize("stop", ["cancel", "cleanup"])
def test_indexed_error_recovery_honors_cancellation_and_cleanup_failures(monkeypatch, stop):
    event = threading.Event()
    starts, reports = [], []

    @contextmanager
    def session(_binary, candidates, **_kwargs):
        starts.append(len(candidates))
        if len(starts) == 1:
            raise local_proxy._IsolatedMihomoNodeConfigError(0)
        raise local_proxy.IsolatedMihomoCleanupError("synthetic second startup cleanup failure")
        yield  # pragma: no cover

    def progress(_done, _total, result):
        reports.append(result)
        if stop == "cancel":
            event.set()

    legacy, quick = _simulate_batch_config_errors(monkeypatch, session)
    nodes = [node(i) for i in range(65)]
    if stop == "cleanup":
        with pytest.raises(local_proxy.IsolatedMihomoCleanupError, match="second startup cleanup"):
            local_proxy.measure_proxy_node_data_plane_latencies(nodes, quick=True, progress_callback=progress)
        assert starts == [64, 63]
    else:
        local_proxy.measure_proxy_node_data_plane_latencies(
            nodes, quick=True, progress_callback=progress, cancel_event=event,
        )
        assert starts == [64]
    assert not legacy and not quick
    assert len(reports) == len({result.node_key for result in reports}) == len(nodes)
    assert reports[0].node_key == "key-0" and reports[0].incomplete and not reports[0].cancelled
    assert all(result.cancelled if stop == "cancel" else result.incomplete for result in reports[1:])


def test_unknown_startup_failure_is_attempted_once_per_bounded_batch(monkeypatch):
    basics(monkeypatch)
    starts, legacy = [], []

    @contextmanager
    def broken(_binary, candidates, **_kwargs):
        starts.append(len(candidates))
        # An ordinary exception mentioning a plausible alias is not evidence
        # from an isolated configuration check.
        raise RuntimeError("synthetic unclassified startup failure: API-SWITCHER-BATCH-1")
        yield  # pragma: no cover

    @contextmanager
    def old_session(_binary, candidate):
        legacy.append(candidate)
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1234")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", broken)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", old_session)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *_: local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=17))
    results = local_proxy.measure_proxy_node_data_plane_latencies([node(i) for i in range(130)],
                                                                 quick=True, attempts=1)
    assert starts == [64, 64, 2]  # No recursive split or retry of a failing batch.
    assert len(legacy) == len(results) == 130
    assert all(result.ok for result in results.values())


@pytest.mark.parametrize("cancel_stage", ["startup", "fallback"])
@pytest.mark.parametrize("cancel_source", ["request", "shutdown"])
def test_cancel_during_failed_batch_does_not_launch_later_batches(monkeypatch, cancel_stage, cancel_source):
    basics(monkeypatch)
    event = threading.Event() if cancel_source == "request" else local_proxy._ISOLATED_MIHOMO_SHUTTING_DOWN
    starts, legacy, reports = [], [], []

    @contextmanager
    def broken(*_args, **_kwargs):
        starts.append(True)
        if cancel_stage == "startup":
            event.set()
        raise RuntimeError("synthetic bad batch")
        yield  # pragma: no cover

    @contextmanager
    def old_session(_binary, candidate):
        legacy.append(candidate)
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1234")

    def legacy_probe(*_):
        event.set()
        return local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=17)

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", broken)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", old_session)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy", legacy_probe)
    results = local_proxy.measure_proxy_node_data_plane_latencies(
        [node(i) for i in range(130)], quick=True, attempts=1, max_workers=1,
        cancel_event=event if cancel_source == "request" else None,
        progress_callback=lambda *args: reports.append(args),
    )
    completed = 1 if cancel_stage == "fallback" else 0
    assert len(starts) == 1 and len(legacy) == completed
    assert len(results) == len(reports) == 130
    assert sum(result.ok for result in results.values()) == completed
    assert sum(result.cancelled for result in results.values()) == 130 - completed


@pytest.mark.parametrize("quick", [False, True])
def test_individual_cleanup_error_stops_queued_launches_and_future_batches(monkeypatch, quick):
    basics(monkeypatch)
    batches, sessions, reports = [], [], []

    @contextmanager
    def unsupported(_binary, candidates, **kwargs):
        batches.append(len(candidates))
        raise RuntimeError("unsupported batch")
        yield  # pragma: no cover

    @contextmanager
    def session(_binary, candidate):
        sessions.append(candidate["name"])
        yield SimpleNamespace(proxy_url="http://127.0.0.1:1")
        if len(sessions) == 2:
            raise local_proxy.IsolatedMihomoCleanupError("synthetic teardown failure")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", unsupported)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", session)
    monkeypatch.setattr(local_proxy, "_probe_ai_url_through_explicit_http_proxy",
                        lambda *_: local_proxy.LocalAIProxyProbeResult("synthetic", True, elapsed_ms=11))
    with pytest.raises(local_proxy.IsolatedMihomoCleanupError, match="synthetic teardown failure"):
        local_proxy.measure_proxy_node_data_plane_latencies(
            [node(i) for i in range(65)], quick=quick, attempts=1, max_workers=1,
            progress_callback=lambda *args: reports.append(args),
        )
    assert batches == ([64] if quick else [])
    assert sessions == ["node-0", "node-1"]
    values = {result.node_key: result for _, _, result in reports}
    assert len(values) == len(reports) == 65 and all(total == 65 for _, total, _ in reports)
    assert values.pop("key-0").ok
    assert all(value.incomplete and not value.cancelled and not value.ok for value in values.values())


def test_shutdown_releases_only_directories_whose_cores_have_exited(monkeypatch, tmp_path):
    basics(monkeypatch)
    stopped, running, retry = (tmp_path / key for key in ("stopped", "running", "retry"))
    for directory in (stopped, running, retry):
        directory.mkdir()
        (directory / "config.yaml").write_text("synthetic", encoding="utf-8")

    class Process:
        def __init__(self, code):
            self.code = code

        def poll(self):
            return self.code

    first, second = Process(0), Process(None)
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_PROCESSES", {first: stopped, second: running})
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_DIRECTORIES", {stopped, running, retry})
    monkeypatch.setattr(local_proxy, "_terminate_isolated_mihomo_process",
                        lambda proc, **kw: proc.poll() is not None)
    local_proxy.cleanup_isolated_mihomo_sessions_for_shutdown()
    assert not stopped.exists() and not retry.exists()
    assert (running / "config.yaml").is_file()
    assert local_proxy._ISOLATED_MIHOMO_PROCESSES == {second: running}
    assert local_proxy._ISOLATED_MIHOMO_DIRECTORIES == {running}
    second.code = 0
    local_proxy.cleanup_isolated_mihomo_sessions_for_shutdown()
    assert not running.exists()
    assert not local_proxy._ISOLATED_MIHOMO_DIRECTORIES and not local_proxy._ISOLATED_MIHOMO_PROCESSES


def test_failed_batch_startup_cleanup_error_never_launches_fallback_or_later_batches(monkeypatch):
    basics(monkeypatch)
    starts = []

    @contextmanager
    def broken(*_args, **_kwargs):
        starts.append(True)
        raise local_proxy.IsolatedMihomoCleanupError("synthetic startup cleanup failed")
        yield  # pragma: no cover

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", broken)
    monkeypatch.setattr(local_proxy, "_isolated_mihomo_session", lambda *_: pytest.fail("cleanup must not be hidden"))
    with pytest.raises(local_proxy.IsolatedMihomoCleanupError, match="startup cleanup failed"):
        local_proxy.measure_proxy_node_data_plane_latencies([node(i) for i in range(130)], quick=True)
    assert len(starts) == 1


def test_cleanup_failure_is_not_swallowed_after_successful_batch_probes(monkeypatch):
    basics(monkeypatch)

    @contextmanager
    def session(*_args, **_kwargs):
        yield local_proxy._IsolatedMihomoBatchSession(1234, "synthetic", ("one",))
        raise local_proxy.IsolatedMihomoCleanupError("synthetic cleanup failed")

    monkeypatch.setattr(local_proxy, "_isolated_mihomo_batch_session", session)
    monkeypatch.setattr(local_proxy, "_probe_isolated_mihomo_batch_delay", lambda *_: 21)
    with pytest.raises(local_proxy.IsolatedMihomoCleanupError, match="cleanup failed"):
        local_proxy.measure_proxy_node_data_plane_latencies([node(1)], quick=True)


@pytest.mark.parametrize("delay", [None, True, 0, -1, "17", 3.5, 65536])
def test_batch_delay_rejects_malformed_controller_values(monkeypatch, delay):
    session = local_proxy._IsolatedMihomoBatchSession(1234, "synthetic-secret", ("node",))
    monkeypatch.setattr(local_proxy, "_isolated_batch_controller_request", lambda *_args, **_kwargs: {"delay": delay})
    with pytest.raises(RuntimeError, match="无效延迟"):
        local_proxy._probe_isolated_mihomo_batch_delay(session, "node", 5)


def test_batch_controller_is_loopback_authenticated_bounded_and_never_redirected(monkeypatch):
    requests, closed = [], []
    response_status = [200]

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == 1234 and timeout in (1, 6)

        def request(self, method, path, headers):
            requests.append((method, path, headers))

        def getresponse(self):
            payload = {"delay": 17} if "/delay?" in requests[-1][1] else {
                "name": "node", "extra": {"https://www.gstatic.com/generate_204": {
                    "alive": True, "history": [{"time": datetime.now(timezone.utc).isoformat(), "delay": 17}],
                }},
            }
            return SimpleNamespace(status=response_status[0], read=lambda _size: json.dumps(payload).encode(),
                                   headers={})

        def close(self):
            closed.append(True)

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    session = local_proxy._IsolatedMihomoBatchSession(1234, "synthetic-secret", ("node",))
    assert "synthetic-secret" not in repr(session)
    assert local_proxy._probe_isolated_mihomo_batch_delay(session, "node", 5) == 17
    method, path, headers = requests[0]
    assert method == "GET" and headers == {"Authorization": "Bearer synthetic-secret"}
    assert parse_qs(urlsplit(path).query) == {
        "expected": ["204"], "timeout": ["5000"], "url": ["https://www.gstatic.com/generate_204"],
    }
    response_status[0] = 302
    with pytest.raises(RuntimeError, match="HTTP 302"):
        local_proxy._probe_isolated_mihomo_batch_delay(session, "node", 5)
    assert len(requests) == len(closed) == 3
    with pytest.raises(ValueError, match="不属于"):
        local_proxy._probe_isolated_mihomo_batch_delay(session, "DIRECT", 5)
    assert len(requests) == 3


@pytest.mark.parametrize("problem", [
    "wrong_status", "wrong_url", "wrong_alias", "missing_extra", "missing_history", "missing_time",
    "old_success", "old_last_record", "future_time", "near_future_time", "different_delay", "malformed_delay", "missing_alive",
])
def test_batch_checks_this_alias_this_url_and_this_attempt_not_generic_success(monkeypatch, problem):
    session = local_proxy._IsolatedMihomoBatchSession(1234, "synthetic-secret", ("node",))
    target = "https://www.gstatic.com/generate_204"
    before = datetime.now(timezone.utc) - timedelta(seconds=1)

    def controller(_session, path, **_):
        if "/delay?" in path:
            return {"delay": 17}
        assert path == "/proxies/node"
        record = {"time": datetime.now(timezone.utc).isoformat(), "delay": 17}
        specific = {"alive": True, "history": [record]}
        state = {"name": "node", "alive": True, "history": [dict(record)], "extra": {target: specific}}
        if problem == "wrong_status":
            specific["alive"] = False
            record["delay"] = 0
        elif problem == "wrong_url":
            state["extra"] = {"https://another.example.test/health": specific}
        elif problem == "wrong_alias":
            state["name"] = "other-node"
        elif problem == "missing_extra":
            state.pop("extra")
        elif problem == "missing_history":
            specific["history"] = []
        elif problem == "missing_time":
            record.pop("time")
        elif problem == "old_success":
            record["time"] = before.isoformat()
        elif problem == "old_last_record":
            specific["history"].append({"time": before.isoformat(), "delay": 17})
        elif problem == "future_time":
            record["time"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        elif problem == "near_future_time":
            record["time"] = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        elif problem == "different_delay":
            record["delay"] = 18
        elif problem == "malformed_delay":
            record["delay"] = True
        elif problem == "missing_alive":
            specific.pop("alive")
        return state

    monkeypatch.setattr(local_proxy, "_isolated_batch_controller_request", controller)
    with pytest.raises(RuntimeError):
        local_proxy._probe_isolated_mihomo_batch_delay(session, "node", 5)


@pytest.mark.parametrize("stage", ["body", "startup", "cancel"])
def test_batch_process_and_secret_directory_cleanup(monkeypatch, tmp_path, stage):
    basics(monkeypatch)
    created = {}
    event = threading.Event()
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_DIRECTORIES", set())
    monkeypatch.setattr(local_proxy, "_ISOLATED_MIHOMO_PROCESSES", {})
    monkeypatch.setattr(local_proxy, "_select_isolated_mihomo_ports", lambda **_: (1234, 1235))
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _: True)

    class Process:
        stopped = False

        def __init__(self, _args, **kwargs):
            created["directory"] = Path(kwargs["cwd"])
            created["config"] = remote_proxy.yaml.safe_load((created["directory"] / "config.yaml").read_text(encoding="utf-8"))
            created["process"] = self
            if stage == "cancel":
                event.set()

        def poll(self):
            return 1 if stage == "startup" or self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, **_):
            return 0

    monkeypatch.setattr(local_proxy.subprocess, "Popen", Process)
    monkeypatch.setattr(local_proxy, "_isolated_batch_controller_request", lambda *_args, **_kwargs: {"version": "synthetic"})
    with pytest.raises(RuntimeError):
        with local_proxy._isolated_mihomo_batch_session(tmp_path / "fake.exe", [node(1, name="DIRECT").node],
                                                       cancel_event=event):
            raise RuntimeError("synthetic body failure")
    config = created["config"]
    assert config["bind-address"] == "127.0.0.1" and config["allow-lan"] is False
    assert config["external-controller"] == "127.0.0.1:1235" and len(config["secret"]) >= 32
    assert config["proxies"][0]["name"] == "API-SWITCHER-BATCH-0"
    assert config["rules"] == ["MATCH,REJECT"] and not config.get("proxy-groups")
    assert not created["directory"].exists()
    assert not local_proxy._ISOLATED_MIHOMO_DIRECTORIES and not local_proxy._ISOLATED_MIHOMO_PROCESSES
