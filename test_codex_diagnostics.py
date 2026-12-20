"""The diagnostic runs only on synthetic processes, CLI and HTTP/SSH transports."""
import contextlib
import io
import json
import os
import shlex
import sys
from types import SimpleNamespace

import pytest

from core import codex_diagnostics as diag
from core import codex_remote_runtime as runtime
from core import local_proxy, remote_proxy, persistent_env, vscode_parser


@pytest.fixture
def reader():
    ns = {"__name__": "fixture"}
    exec(compile(runtime.RUNTIME_SCRIPT, "<isolated-linux-check>", "exec"), ns)
    return ns


@pytest.mark.parametrize("environment, expected", [
    (b"HTTPS_PROXY=http://127.0.0.1:7890", "match"),
    (b"https_proxy=http://localhost:7890/", "match"),
    (b"all_proxy=http://localhost:7890\x00NO_PROXY=*.local,localhost", "match"),
    (b"all_proxy=http://localhost:7890\x00no_proxy=*.openai.com", "bypass"),
    (b"NO_PROXY=.chatgpt.com:443", "bypass"),
    (b"no_proxy=*", "bypass"),
    (b"HTTPS_PROXY=http://127.0.0.1:17897", "other"),
    (b"HTTPS_PROXY=http://127.0.0.1:7890\x00https_proxy=http://127.0.0.1:17897", "other"),
    (b"ALL_PROXY=http://user:secret@localhost:7890", "other"),
    (b"HTTP_PROXY=http://127.0.0.1:7890", "missing"),
])
def test_linux_proxy_comparison(reader, environment, expected):
    assert reader["proxy_state"](environment, 7890) == expected


def test_remote_probes_only_selected_user_and_application_processes(tmp_path, reader, monkeypatch):
    def fake(pid, name, argv, env):
        process = tmp_path / str(pid)
        process.mkdir()
        (process / "comm").write_text(name, encoding="ascii")
        (process / "cmdline").write_bytes(argv)
        (process / "environ").write_bytes(env)

    fake(1, "node", b"/home/demo/.vscode-server/node\x00--type=extensionHost", b"NO_PROXY=*")
    fake(2, "node", b"/some/project\x00--type=extensionHost", b"ignored")
    fake(3, "codex", b"/codex\x00app-server", b"HTTPS_PROXY=http://127.0.0.1:7890\x00CODEX_HOME=/custom")
    fake(4, "codex", b"/codex\x00login\x00status", b"ignored")
    monkeypatch.setattr(reader["os"], "getuid", lambda: tmp_path.stat().st_uid, raising=False)
    snapshot = reader["process_proxies"](tmp_path, 7890, "/other")
    assert snapshot == {"extension": "bypass", "app": "match", "home": "other"}
    fake(5, "codex", b"/codex\x00app-server", b"HTTPS_PROXY=http://localhost:9000")
    assert reader["process_proxies"](tmp_path, 7890, "/other")["app"] == "mixed"
    monkeypatch.setattr(reader["os"], "getuid", lambda: tmp_path.stat().st_uid + 1)
    assert reader["process_proxies"](tmp_path, 7890, "/other") == {"extension": "absent", "app": "absent"}


def test_linux_listener_requires_owned_socket_and_managed_command(tmp_path, reader, monkeypatch):
    home, proc = tmp_path / "home", tmp_path / "proc"
    app, process = home / ".config/api-switcher", proc / "123"
    app.mkdir(parents=True)
    (app / "ai-proxy.pid").write_text("123")
    (process / "fd").mkdir(parents=True)
    (process / "fd/9").touch()
    (process / "cmdline").write_bytes(b"/home/me/mihomo\x00-d\x00" + os.fsencode(home / ".config/mihomo"))
    (proc / "net").mkdir()
    tcp = proc / "net/tcp"
    tcp.write_text("0: 0100007F:1ED2 00000000:0000 0A 0 0 0 1000 0 712345\n")
    monkeypatch.setattr(reader["os"], "getuid", lambda: process.stat().st_uid, raising=False)
    monkeypatch.setattr(reader["os"], "readlink", lambda _path: "socket:[712345]")
    assert reader["managed_listener"](proc, home, 7890) == "match"
    assert reader["managed_listener"](proc, home, 7891) == "closed"
    monkeypatch.setattr(reader["os"], "readlink", lambda _path: "socket:[8]")
    assert reader["managed_listener"](proc, home, 7890) == "other"
    (process / "cmdline").write_bytes(b"unrelated")
    assert reader["managed_listener"](proc, home, 7890) == "unknown"


def test_custom_home_and_login_return_only_status_codes(reader, tmp_path, monkeypatch):
    directory = "~/space ' $path"
    assert shlex.split(runtime.runtime_command(7890, directory).splitlines()[1])[5] == directory
    monkeypatch.setattr(reader["sys"], "argv", ["-", "7890", directory])
    monkeypatch.setattr(reader["Path"], "home", lambda: tmp_path)
    monkeypatch.setattr(reader["shutil"], "which", lambda _: str(tmp_path / "codex"))
    monkeypatch.setitem(reader, "process_proxies", lambda *_: {})
    monkeypatch.setitem(reader, "managed_listener", lambda *_: "match")

    def login(args, **kwargs):
        assert args[1:] == ["login", "status"]
        assert kwargs["env"]["CODEX_HOME"] == str(tmp_path / "space ' $path")
        assert kwargs["stdout"] == kwargs["stderr"] == reader["subprocess"].DEVNULL
        return SimpleNamespace(returncode=0, stdout="hidden-account")

    monkeypatch.setattr(reader["subprocess"], "run", login)
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        reader["main"]()
    assert json.loads(stream.getvalue().split("\t")[1]) == {"login": "present", "listener": "match"}


@pytest.fixture
def ssh(monkeypatch):
    fixture = SimpleNamespace(
        state=dict(listener="match", extension="match", app="match", login="present"),
        runtime_code=0, commands=[], raw=None,
        results=["probe\tOpenAI API\t1\t第1/1轮 HTTP 401，OpenAI API 身份已校验\t210",
                 "probe\tChatGPT 出口\t1\t第1/1轮 HTTP 200，ChatGPT 实际出口 loc=JP\t155",
                 "probe\tCodex compact 路径\t1\tHTTP 401 OpenAI 无认证结构完整（128KiB 固定预检）\t660"],
    )
    client = object()
    monkeypatch.setattr(remote_proxy, "_connect_ssh",
                        lambda *a, **kw: (SimpleNamespace(remote_codex_dir="~/.codex"), client))

    def execute(target, command, **kwargs):
        assert target is client and not kwargs["log_command"] and kwargs["max_output_bytes"] <= 8192
        fixture.commands.append(command)
        if "codex-runtime" in command:
            assert shlex.split(command.splitlines()[1])[5] == ""
            output = fixture.raw if fixture.raw is not None else "codex-runtime\t" + json.dumps(fixture.state)
            return fixture.runtime_code, output, "hidden-diagnostic"
        assert "STRICT=1" in command and "ROUNDS=1" in command
        targets = next(line for line in command.splitlines() if line.startswith("TARGETS_JSON="))
        assert "api.openai.com" in targets and "chatgpt.com" in targets
        assert "anthropic.com" not in targets and "googleapis.com" not in targets
        return 0, "\n".join(fixture.results), "hidden-diagnostic"

    monkeypatch.setattr(remote_proxy.ssh_manager, "execute_command_with_status", execute)
    return fixture


def remote():
    return diag.diagnose_remote("fixture")


def test_remote_checks_only_codex_and_compact(ssh):
    result = remote()
    summary, text, level = diag.format_reports([("fixture", result)])
    assert "1/1" in summary and level == "success"
    assert "155 ms" in text and "128 KiB" in text and "hidden-" not in text
    assert len(ssh.commands) == 2


def test_real_generated_probe_with_anonymous_synthetic_http_responses(ssh, monkeypatch):
    # Execute the generated Python on a fake transport. This also checks the
    # exact detail strings and labels sent back to the result formatter.
    original = remote_proxy.ssh_manager.execute_command_with_status
    calls = []

    class Opener:
        def open(self, request, timeout):
            assert not request.has_header("Authorization")
            calls.append(request.full_url)
            if request.full_url.endswith("/trace"):
                response = io.BytesIO(b"loc=JP\ncolo=NRT\n")
                response.status = 200
                return response
            if request.full_url.endswith("/compact"):
                assert len(request.data) == 128 * 1024
            body = b'{"error":{"message":"missing API key"}}'
            raise remote_proxy.HTTPError(request.full_url, 401, "fixture", {"Content-Length": str(len(body))},
                                         io.BytesIO(body))

    def execute(client, command, **kwargs):
        if "codex-runtime" in command:
            return original(client, command, **kwargs)
        targets = next(line for line in command.splitlines() if line.startswith("TARGETS_JSON="))
        argv = ["-", "http://127.0.0.1:7890", "8", shlex.split(targets)[0].partition("=")[2], "1", "1"]
        monkeypatch.setattr(sys, "argv", argv)
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        script = command.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exec(compile(script, "<ssh>", "exec"), {})
        return 0, output.getvalue(), ""

    monkeypatch.setattr(remote_proxy.urlrequest, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(remote_proxy.ssh_manager, "execute_command_with_status", execute)
    assert remote().ready
    assert sorted(calls) == sorted([url for _, url in diag._TARGETS] + [remote_proxy.REMOTE_CODEX_COMPACT_PROBE_URL])


@pytest.mark.parametrize("state,hint", [
    ({"extension": "other"}, "VS Code"), ({"app": "mixed"}, "不一致"),
    ({"login": "unconfirmed"}, "login status"), ({"app": "missing"}, "HTTPS_PROXY"),
    ({"home": "other"}, "CODEX_HOME"), ({"app": "bypass"}, "NO_PROXY"),
    ({"login": "unknown"}, "未验证"),
])
def test_healthy_network_does_not_mask_client_problems(ssh, state, hint):
    ssh.state.update(state)
    _, text, level = diag.format_reports([("fixture", remote())])
    assert level == "warning" and hint in text


@pytest.mark.parametrize("reason", ["closed", "other", "unknown", "hidden-status"])
def test_no_probe_for_unowned_remote_port(ssh, reason):
    ssh.state["listener"] = reason
    _, text, level = diag.format_reports([("fixture", remote())])
    assert len(ssh.commands) == 1 and level != "success" and "未执行" in text
    assert "hidden-" not in text


@pytest.mark.parametrize("output,code", [("", 127), ("codex-runtime\t{}", 0), ("hidden-data", 1),
                                         ("codex-runtime\t{}\ncodex-runtime\t{}", 0),
                                         ('codex-runtime\t{"listener":[]}', 0)])
def test_missing_python_or_invalid_summary_cannot_enable_checks(ssh, output, code):
    ssh.runtime_code, ssh.raw = code, output
    assert not remote().ready and len(ssh.commands) == 1


@pytest.mark.parametrize("replace,expected", [
    ([], "缺失"), (["probe\tOpenAI API\t1\tHTTP 401\t2"], "重复"),
    (["probe\tCodex compact 路径\t0\tHTTP 429 hidden-error\t100"], "限流"),
    (["probe\tCodex compact 路径\t0\tHTTP 403 hidden-error\t100"], "访问限制"),
    (["probe\tCodex compact 路径\t0\t响应截断 hidden-error\t100"], "不完整"),
])
def test_compact_failures_and_duplicates_are_visible_and_redacted(ssh, replace, expected):
    good = remote()
    ssh.results[2:] = replace
    summary, text, level = diag.format_reports([("a", good), ("b", remote())])
    assert level == "warning" and "1/2" in summary and expected in text
    assert "hidden-" not in text


def test_local_no_other_proxy_or_cli_is_used_if_not_managed(monkeypatch):
    monkeypatch.setattr(diag, "_local_listener", lambda: (17897, "other"))
    monkeypatch.setattr(diag, "_local_login", lambda: pytest.fail("no CLI expected"))
    monkeypatch.setattr(diag, "_local_probe", lambda *_: pytest.fail("no network expected"))
    assert not diag.diagnose_local().ready


def test_corrupt_local_state_is_not_renamed_or_repaired(monkeypatch, tmp_path):
    path = tmp_path / "damaged.json"
    path.write_bytes(b"not-json")
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_STATE_PATH", path)
    assert diag._local_listener()[1] == "unknown"
    assert path.read_bytes() == b"not-json"


def test_local_network_uses_only_verified_port_and_no_secret_output(monkeypatch):
    monkeypatch.setattr(diag, "_local_listener", lambda: (17903, "match"))
    monkeypatch.setattr(diag, "_local_login", lambda: "present")
    monkeypatch.setattr(vscode_parser, "read_vscode_settings",
                        lambda: local_proxy._apply_local_vscode_proxy_settings({}, 17903)[0])
    env = local_proxy._local_proxy_env_values(17903)
    monkeypatch.setattr(persistent_env, "_local_user_env_value_strict", env.get)
    calls = []

    def get(proxy, label, url, timeout):
        calls.append((proxy, label))
        return local_proxy.LocalAIProxyProbeResult(label, True, 200 if "ChatGPT" in label else 401, "hidden-url")

    def compact(proxy, timeout, attempts):
        calls.append((proxy, "compact"))
        return local_proxy.CodexCompactTransportProbeResult(True, 1, attempts, 800)

    monkeypatch.setattr(local_proxy, "_probe_url_through_proxy", get)
    monkeypatch.setattr(local_proxy, "_probe_codex_compact_transport_quality", compact)
    report = diag.diagnose_local()
    assert report.ready and len(calls) == 3
    assert {entry[0] for entry in calls} == {"http://127.0.0.1:17903"}
    env["NO_PROXY"] = "*.openai.com"
    _, text, level = diag.format_reports([("test", diag.diagnose_local())])
    assert level == "warning" and "NO_PROXY" in text and "hidden-" not in text


def test_local_status_only_uses_login_status_and_discards_output(monkeypatch, tmp_path):
    monkeypatch.setattr(diag.os, "get_exec_path", lambda: [".", str(tmp_path)])
    monkeypatch.setattr(diag.shutil, "which", lambda path: path)

    def run(args, **kwargs):
        assert args == [str(tmp_path / "codex"), "login", "status"]
        assert kwargs["stdout"] == kwargs["stderr"] == diag.subprocess.DEVNULL
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(diag.subprocess, "run", run)
    assert diag._local_login() == "unconfirmed"


def test_windows_listener_ignores_connections_and_rejects_another_owner(monkeypatch):
    monkeypatch.setenv("SystemRoot", "fixture")
    result = SimpleNamespace(returncode=0, stdout=b"TCP  127.0.0.1:7890  0.0.0.0:0  LISTENING  42\n"
                                                b"TCP  127.0.0.1:7890  127.0.0.1:50  ESTABLISHED  999")
    monkeypatch.setattr(diag.subprocess, "run", lambda *args, **kwargs: result)
    assert diag._windows_listener(7890, 42) == "match"
    assert diag._windows_listener(7890, 1) == "other"
    assert diag._windows_listener(7891, 42) == "closed"


def test_truncated_but_parseable_http_body_fails(monkeypatch):
    response = SimpleNamespace(status=200, read=lambda _: b"loc=US\ncolo=abc\n",
                               getheaders=lambda: [("Content-Length", "4096")])
    connection = SimpleNamespace(set_tunnel=lambda *_: None, request=lambda *a, **k: None,
                                 getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(local_proxy.http.client, "HTTPSConnection", lambda *a, **kw: connection)
    result = local_proxy._probe_url_through_proxy("http://127.0.0.1:7890", "ChatGPT 出口", "https://example.test")
    assert not result.ok and "不完整" in result.detail
