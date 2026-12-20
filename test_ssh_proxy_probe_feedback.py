"""Probe callback feedback with simulated HTTP and SSH, no external I/O."""
import contextlib
import io
import json
import sys
from types import MethodType, SimpleNamespace

import pytest

from core import remote_proxy
from ui.tabs import ssh_tab as module


def payload(results=(), failures=(), names=("synthetic",)):
    return {"ok": True, "result": {
        "results": list(results), "failures": list(failures), "server_names": list(names),
    }}


LEGACY = "synthetic: AI 连通性 3/3 可达；OpenAI 正常；Claude 正常；Gemini 正常"
EXPECTED = [name for name, _ in remote_proxy.REMOTE_AI_STABILITY_TARGETS] + [
    remote_proxy.REMOTE_CODEX_COMPACT_PROBE_LABEL,
]


def check(labels=EXPECTED, server="synthetic"):
    return remote_proxy.RemoteAIServiceCheck(
        server, tuple(remote_proxy.RemoteAIProxyProbeResult(label, True) for label in labels),
    )


GOOD = check()


@pytest.mark.parametrize("result, expected", [
    (payload([GOOD]), "success"),
    (payload([LEGACY]), "warning"),
    (payload([check(EXPECTED[:-1])]), "warning"),
    (payload([check(EXPECTED[:-1] + [EXPECTED[0]])]), "warning"),
    (payload([check(EXPECTED + ["unexpected"])]), "warning"),
    (payload([check(server="old-target")]), "warning"),
    (payload([GOOD, GOOD], names=["synthetic", "second"]), "warning"),
    (payload([GOOD, check(server="second")], names=["synthetic", "second"]), "success"),
    (payload(["synthetic: AI 连通性 0/3 可达；三个目标均不可达"]), "warning"),
    (payload(["synthetic: AI 连通性 2/3 可达；Claude 不可达"]), "warning"),
    (payload(["synthetic: 代理未运行，跳过 AI 连通性探测"]), "warning"),
    (payload(["synthetic: 未得到连通性测试结果"]), "warning"),
    (payload(["synthetic: AI 连通性 0/0 可达"]), "warning"),
    (payload(["synthetic: AI 连通性 1/1 可达"]), "warning"),
    (payload(["synthetic: AI 连通性 4/3 可达"]), "warning"),
    (payload([LEGACY + "；探测结果不完整: 实收 4/3"]), "warning"),
    (payload(), "warning"),
    (payload([GOOD], names=["synthetic", "missing"]), "warning"),
    (payload([GOOD, "second: AI 连通性 0/3 可达"], names=["synthetic", "second"]), "warning"),
    (payload([GOOD], ["second: synthetic SSH failure"], names=["synthetic", "second"]), "warning"),
    (payload(failures=["synthetic: synthetic SSH failure"]), "error"),
    ({"ok": False, "error": "synthetic worker failure"}, "error"),
])
def test_ssh_probe_reports_measured_health_not_just_completed_worker(monkeypatch, result, expected):
    statuses, toasts = [], []

    def set_status(kind, message, severity):
        statuses.append((kind, message, severity))
        if kind == "sync":
            label.text = message

    label = SimpleNamespace(text="")
    label.cget = lambda _key: label.text
    tab = SimpleNamespace(
        _require_selected_servers=lambda _setter: ["synthetic"],
        _format_server_target=lambda _names: "synthetic",
        _set_proxy_status=lambda message, severity: set_status("proxy", message, severity),
        _set_sync_status=lambda message, severity: set_status("sync", message, severity),
        _sync_status_label=label,
        _run_proxy_ssh_task=lambda _message, _worker, on_done: on_done(result),
        winfo_toplevel=lambda: None,
    )
    tab._show_server_batch_result = MethodType(module.SSHTab._show_server_batch_result, tab)
    monkeypatch.setattr(module, "remote_proxy", remote_proxy)
    monkeypatch.setattr(module, "show_toast", lambda _top, message, **kwargs: toasts.append((message, kwargs)))
    module.SSHTab._probe_ai_proxy(tab)
    assert [item[0] for item in statuses] == ["sync", "proxy"]
    assert all(item[2] == expected for item in statuses)
    assert len(toasts) == 1
    assert toasts[0][1]["severity"] == expected
    details = result.get("result") or {}
    for detail in [*details.get("results", []), *details.get("failures", [])]:
        assert all(str(detail) in item[1] for item in statuses)
    if not result["ok"]:
        assert all(result["error"] in item[1] for item in statuses)


def test_manual_probe_button_preserves_per_host_reports(monkeypatch):
    toasts = []
    tab = SimpleNamespace(
        _require_selected_servers=lambda _setter: ["alpha", "beta"],
        _format_server_target=lambda _names: "synthetic",
        _set_proxy_status=lambda *_: None,
        _set_sync_status=lambda *_: None,
        _run_proxy_ssh_task=lambda _message, worker, on_done: on_done({"ok": True, "result": worker()}),
        winfo_toplevel=lambda: None,
    )
    tab._run_server_batch_parallel = MethodType(module.SSHTab._run_server_batch_parallel, tab)
    monkeypatch.setattr(module, "remote_proxy", remote_proxy)
    monkeypatch.setattr(remote_proxy, "check_ai_services", lambda server: check(server=server))
    monkeypatch.setattr(module, "show_toast", lambda _top, message, severity: toasts.append((message, severity)))
    module.SSHTab._probe_ai_proxy(tab)
    (message, severity), = toasts
    assert severity == "success" and "2 台" in message
    assert message.index("alpha") < message.index("beta")


@pytest.mark.parametrize("scenario,passed,hint", [
    ("expected", True, "均符合预期"),
    ("blocked", False, "HTTP 403"),
    ("rate", False, "限流"),
    ("html", False, "HTTP 200"),
    ("short", False, "截断"),
    ("compact", False, "Codex compact"),
    ("curl", False, "仅检查入口"),
    ("offline", False, "代理未运行"),
])
def test_manual_check_runs_one_safe_round_and_checks_response_content(monkeypatch, scenario, passed, hint):
    monkeypatch.setattr(remote_proxy, "inspect_ai_proxy",
                        lambda *_: SimpleNamespace(running=scenario != "offline"))
    monkeypatch.setattr(remote_proxy, "_connect_ssh", lambda *_: (None, object()))
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if "/cdn-cgi/" in request.full_url:
                stream = io.BytesIO(b"loc=US\ncolo=SJC\n")
                stream.status = 200
                return stream
            code = 401
            body = b'{"error":{"message":"missing API key"}}'
            extra = 0
            if request.full_url.endswith("/compact") and scenario == "compact":
                code = 503
            if request.full_url == "https://api.openai.com/v1/models":
                if scenario in ("blocked", "rate", "html"):
                    code = {"blocked": 403, "rate": 429, "html": 200}[scenario]
                    body = b"<html>blocked</html>"
                if scenario == "short":
                    extra = 30
            if code == 200:
                stream = io.BytesIO(body)
                stream.status = 200
                return stream
            raise remote_proxy.HTTPError(request.full_url, code, "synthetic", {
                "Content-Length": str(len(body) + extra),
            }, io.BytesIO(body))

    def execute(_client, command, **kwargs):
        assert scenario != "offline" and not kwargs["log_command"]
        assert "STRICT=1" in command and "ROUNDS=1" in command
        if scenario == "curl":
            return 0, "probe-mode\tcurl\nprobe\tOpenAI API\t1\tHTTP 200\t\n", ""
        program = command.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        monkeypatch.setattr(sys, "argv", ["synthetic", "http://127.0.0.1:7890", "8",
                            json.dumps(remote_proxy.REMOTE_AI_STABILITY_TARGETS), "1", "1"])
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exec(compile(program, "<simulated SSH>", "exec"), {})
        return 0, output.getvalue(), ""

    monkeypatch.setattr(remote_proxy.urlrequest, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(remote_proxy.ssh_manager, "execute_command_with_status", execute)
    report = remote_proxy.check_ai_services("synthetic")
    assert report.passed is passed and hint in str(report)
    message, severity = module._proxy_probe_feedback(payload([report]))
    assert severity == ("success" if passed else "warning")
    assert "未使用账号" in message and "长连接" in message
    if scenario not in {"curl", "offline"}:
        assert len(requests) == 5
        assert all(not request.has_header("Authorization") for request in requests)
        assert sum(request.get_method() == "POST" for request in requests) == 1
    else:
        assert not requests
