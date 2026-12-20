"""Regression tests for API tester proxy diagnostics."""

import urllib.request
import os
import threading
from types import SimpleNamespace

import pytest

from core import api_tester
from core.api_tester import APITester, InvalidProxySettingsInspection


def test_invalid_loopback_proxy_is_detected_without_mutating_environment(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.delenv("API_SWITCHER_AI_PROXY_URL", raising=False)
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897", "all": "http://127.0.0.1:17897"},
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")

    def refused(*_args, **_kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr("core.api_tester.socket.create_connection", refused)

    warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")

    assert "127.0.0.1:17897" in warning
    assert "临时直连" in warning


def test_non_loopback_proxy_is_not_automatically_bypassed(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://proxy.example:8080"},
    )

    assert APITester._invalid_local_proxy_warning("https://gateway.example/v1/models") == ""


def test_refused_wininet_loopback_proxy_without_env_is_bypassed(monkeypatch):
    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:7897"},
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )

    warning = APITester._invalid_local_proxy_warning(
        "https://gateway.example/v1/models"
    )

    assert "失效的 Windows 系统代理 127.0.0.1:7897" in warning
    assert "临时直连" in warning
    assert "未修改该系统代理设置" in warning


def test_confirmed_refused_wininet_proxy_only_disables_enable_switch(monkeypatch):
    from contextlib import nullcontext
    import winreg

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:7897"},
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    values = {
        "ProxyEnable": (True, 1, winreg.REG_DWORD),
        "ProxyServer": (True, "127.0.0.1:7897", winreg.REG_SZ),
    }
    monkeypatch.setattr(
        local_proxy,
        "_read_windows_system_proxy_value",
        lambda name: values[name],
    )
    writes = []
    notifications = []

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(winreg, "CreateKeyEx", lambda *_args, **_kwargs: Key())
    monkeypatch.setattr(
        winreg,
        "SetValueEx",
        lambda _key, name, _reserved, value_type, value: writes.append(
            (name, value_type, value)
        ),
    )
    monkeypatch.setattr(
        local_proxy,
        "_notify_windows_proxy_change",
        lambda: notifications.append(True),
    )

    disabled = APITester.disable_invalid_windows_system_proxy()

    assert disabled == ("127.0.0.1", 7897)
    assert writes == [("ProxyEnable", winreg.REG_DWORD, 0)]
    assert notifications == [True]


def test_explicit_wininet_scan_reads_registry_when_environment_shadows_it(
    monkeypatch,
):
    import winreg

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    values = {
        "ProxyEnable": (True, 1, winreg.REG_DWORD),
        "ProxyServer": (True, "127.0.0.1:7897", winreg.REG_SZ),
    }
    monkeypatch.setattr(
        local_proxy,
        "_read_windows_system_proxy_value",
        lambda name: values[name],
    )
    checked = []

    def refused(address, **_kwargs):
        checked.append(address)
        raise ConnectionRefusedError()

    monkeypatch.setattr(api_tester.socket, "create_connection", refused)

    endpoint = APITester.invalid_windows_system_proxy_endpoint(
        force=True,
        include_environment_match=True,
    )

    assert endpoint == ("127.0.0.1", 7897)
    assert checked == [("127.0.0.1", 7897)]


def test_confirmed_wininet_cleanup_rejects_changed_endpoint(monkeypatch):
    from contextlib import nullcontext
    import winreg

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    values = {
        "ProxyEnable": (True, 1, winreg.REG_DWORD),
        "ProxyServer": (True, "127.0.0.1:7898", winreg.REG_SZ),
    }
    monkeypatch.setattr(
        local_proxy,
        "_read_windows_system_proxy_value",
        lambda name: values[name],
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    writes = []
    monkeypatch.setattr(
        winreg,
        "SetValueEx",
        lambda *_args, **_kwargs: writes.append(True),
    )

    disabled = APITester.disable_invalid_windows_system_proxy(
        expected_endpoint=("127.0.0.1", 7897)
    )

    assert disabled is None
    assert writes == []


def test_urlopen_bypasses_refused_loopback_proxy(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"https": "http://localhost:17897"},
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:17897")

    def refused(*_args, **_kwargs):
        raise ConnectionRefusedError()

    monkeypatch.setattr("core.api_tester.socket.create_connection", refused)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    calls = []

    class DirectOpener:
        def open(self, request, timeout):
            calls.append((request.full_url, timeout))
            return Response()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: DirectOpener())
    request = urllib.request.Request("https://gateway.example/v1/models")

    response, warning = APITester._urlopen(request, timeout=7)

    assert isinstance(response, Response)
    assert calls == [(request.full_url, 7)]
    assert "localhost:17897" in warning


def test_request_keeps_direct_bypass_after_precheck_auto_cleanup(monkeypatch):
    checks = []
    direct_calls = []

    def warning(_cls, _url):
        checks.append(True)
        return "已自动清理失效本机代理，本次请求已直连" if len(checks) == 1 else ""

    class Response:
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read(_size=-1):
            return b"{}"

        @staticmethod
        def getcode():
            return 200

    class DirectOpener:
        def open(self, request, timeout):
            direct_calls.append((request.full_url, timeout))
            return Response()

    monkeypatch.setattr(APITester, "_invalid_local_proxy_warning", classmethod(warning))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: DirectOpener())
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must preserve direct bypass")
        ),
    )

    ok, payload, result = APITester._request_json(
        "https://gateway.example/v1/models",
        {},
        timeout=3,
    )

    assert ok is True
    assert payload == {}
    assert result.proxy_warning
    assert len(checks) == 1
    assert direct_calls == [("https://gateway.example/v1/models", 3)]


def test_loopback_proxy_probe_cache_is_capacity_bounded(monkeypatch):
    class ConnectedSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: ConnectedSocket(),
    )

    for port in range(20000, 20000 + APITester.MAX_PROXY_CHECK_CACHE_ENTRIES + 20):
        endpoint, available = APITester._check_loopback_proxy(
            f"http://127.0.0.1:{port}",
            force=True,
        )
        assert endpoint == ("127.0.0.1", port)
        assert available is True

    assert len(APITester._proxy_check_cache) == APITester.MAX_PROXY_CHECK_CACHE_ENTRIES
    APITester._proxy_check_cache.clear()


def test_invalid_local_proxy_env_names_only_returns_refused_loopback_values(monkeypatch):
    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:17897")

    def refused(*_args, **_kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(api_tester.socket, "create_connection", refused)

    names = APITester.invalid_local_proxy_env_names()

    assert set(names) == {"HTTPS_PROXY", "ALL_PROXY"}
    assert os.environ["HTTP_PROXY"] == "http://proxy.example:8080"


def test_clear_invalid_local_proxy_env_changes_only_process_values(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(
        APITester,
        "invalid_local_proxy_env_names",
        classmethod(lambda _cls, **_kwargs: ("HTTPS_PROXY",)),
    )
    monkeypatch.setattr("core.persistent_env._local_user_env_value_strict", lambda _name: None)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")

    removed = APITester.clear_invalid_local_proxy_env()

    assert removed == ("HTTPS_PROXY",)
    assert "HTTPS_PROXY" not in os.environ
    assert os.environ["HTTP_PROXY"] == "http://proxy.example:8080"


def test_environment_cleanup_keeps_value_changed_after_confirmation(monkeypatch):
    from contextlib import nullcontext

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18888")
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )

    removed = APITester.clear_invalid_local_proxy_env(
        ("HTTPS_PROXY",),
        expected_endpoints=(("HTTPS_PROXY", "127.0.0.1", 17897),),
    )

    assert removed == ()
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:18888"


def test_clear_invalid_local_proxy_env_deletes_windows_user_values(monkeypatch):
    APITester._proxy_check_cache.clear()
    deleted = []
    monkeypatch.setattr(
        APITester,
        "invalid_local_proxy_env_names",
        classmethod(lambda _cls, **_kwargs: ("HTTPS_PROXY", "ALL_PROXY")),
    )
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: "http://127.0.0.1:17897",
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    def delete(names, *, expected_values):
        assert expected_values == dict.fromkeys(names, "http://127.0.0.1:17897")
        deleted.append(tuple(names))
        return SimpleNamespace(variable_names=list(names))

    monkeypatch.setattr("core.persistent_env.delete_local_user_env", delete)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:17897")

    removed = APITester.clear_invalid_local_proxy_env()

    assert removed == ("HTTPS_PROXY", "ALL_PROXY")
    assert deleted == [("HTTPS_PROXY", "ALL_PROXY")]
    assert "HTTPS_PROXY" not in os.environ
    assert "ALL_PROXY" not in os.environ


def test_vscode_stale_proxy_cleanup_preserves_unrelated_settings(monkeypatch):
    from contextlib import nullcontext

    from core import local_proxy, vscode_parser

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.os, "name", "nt")
    settings = {
        "editor.fontSize": 15,
        "http.proxy": "http://127.0.0.1:17897",
        "http.proxySupport": "override",
        "terminal.integrated.env.windows": {
            "HTTPS_PROXY": "http://localhost:17897",
            "API_SWITCHER_AI_PROXY_URL": "http://127.0.0.1:17897",
            "NO_PROXY": "localhost,127.0.0.1",
            "CUSTOM_VALUE": "keep-me",
        },
    }
    monkeypatch.setattr(vscode_parser, "read_vscode_settings", lambda: settings)
    writes = []
    monkeypatch.setattr(vscode_parser, "write_vscode_settings", writes.append)
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )

    fields = APITester.invalid_vscode_local_proxy_fields(force=True)
    removed = APITester.clear_invalid_vscode_local_proxy_fields(
        fields,
        expected_endpoints=(
            ("http.proxy", "127.0.0.1", 17897),
            (
                "terminal.integrated.env.windows.HTTPS_PROXY",
                "localhost",
                17897,
            ),
            (
                "terminal.integrated.env.windows.API_SWITCHER_AI_PROXY_URL",
                "127.0.0.1",
                17897,
            ),
        ),
    )

    assert set(fields) == {
        "http.proxy",
        "terminal.integrated.env.windows.HTTPS_PROXY",
        "terminal.integrated.env.windows.API_SWITCHER_AI_PROXY_URL",
    }
    assert set(removed) == set(fields)
    assert len(writes) == 1
    updated = writes[0]
    assert "http.proxy" not in updated
    assert updated["http.proxySupport"] == "override"
    assert updated["editor.fontSize"] == 15
    assert updated["terminal.integrated.env.windows"] == {
        "NO_PROXY": "localhost,127.0.0.1",
        "CUSTOM_VALUE": "keep-me",
    }


def test_vscode_cleanup_keeps_field_changed_after_confirmation(monkeypatch):
    from contextlib import nullcontext

    from core import local_proxy, vscode_parser

    APITester._proxy_check_cache.clear()
    monkeypatch.setattr(api_tester.os, "name", "nt")
    settings = {"http.proxy": "http://127.0.0.1:18888"}
    monkeypatch.setattr(vscode_parser, "read_vscode_settings", lambda: settings)
    writes = []
    monkeypatch.setattr(vscode_parser, "write_vscode_settings", writes.append)
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )

    removed = APITester.clear_invalid_vscode_local_proxy_fields(
        ("http.proxy",),
        expected_endpoints=(("http.proxy", "127.0.0.1", 17897),),
    )

    assert removed == ()
    assert writes == []


@pytest.mark.parametrize("keep_stale_terminal", [False, True])
def test_vscode_cleanup_rechecks_the_editor_after_slow_probes(monkeypatch, keep_stale_terminal):
    from contextlib import nullcontext
    from copy import deepcopy
    from types import SimpleNamespace

    from core import local_proxy, vscode_parser

    old, replacement = "http://127.0.0.1:17897", "http://127.0.0.1:7897"
    terminal = "terminal.integrated.env.windows"
    settings = {"http.proxy": old, "editor.fontSize": 13, terminal: {"HTTPS_PROXY": old}}
    writes = []

    def probe(value, *, force):
        assert force and value == old
        settings["http.proxy"] = replacement
        settings["editor.fontSize"] = 16
        settings[terminal]["UNRELATED"] = "keep"
        if not keep_stale_terminal:
            settings[terminal]["HTTPS_PROXY"] = replacement
        return ("127.0.0.1", 17897), False

    monkeypatch.setattr(api_tester, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(APITester, "_check_loopback_proxy", probe)
    monkeypatch.setattr(local_proxy, "_local_proxy_operation_lock", lambda *_: nullcontext())
    monkeypatch.setattr(vscode_parser, "read_vscode_settings", lambda: deepcopy(settings))
    monkeypatch.setattr(vscode_parser, "write_vscode_settings", writes.append)
    fields = ("http.proxy", terminal + ".HTTPS_PROXY")
    removed = APITester.clear_invalid_vscode_local_proxy_fields(
        fields, expected_endpoints=tuple((field, "127.0.0.1", 17897) for field in fields),
    )
    if keep_stale_terminal:
        assert removed == (terminal + ".HTTPS_PROXY",)
        assert writes == [{"http.proxy": replacement, "editor.fontSize": 16, terminal: {"UNRELATED": "keep"}}]
    else:
        assert removed == () and not writes


def test_explicit_cleanup_summary_never_contains_proxy_credentials():
    inspection = InvalidProxySettingsInspection(
        environment_names=("HTTPS_PROXY",),
        environment_endpoints=(("HTTPS_PROXY", "127.0.0.1", 17897),),
        windows_system_endpoint=("localhost", 7897),
        vscode_fields=("http.proxy",),
        vscode_endpoints=(("http.proxy", "127.0.0.1", 17897),),
    )

    details = inspection.confirmation_details()

    assert "HTTPS_PROXY (127.0.0.1:17897)" in details
    assert "Windows 当前用户系统代理：localhost:7897" in details
    assert "http.proxy (127.0.0.1:17897)" in details
    assert "@" not in details


def test_explicit_scan_never_lists_a_working_loopback_proxy(monkeypatch):
    import winreg

    from core import local_proxy, vscode_parser

    class ConnectedSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: ConnectedSocket(),
    )
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {})
    values = {
        "ProxyEnable": (True, 1, winreg.REG_DWORD),
        "ProxyServer": (True, "127.0.0.1:7897", winreg.REG_SZ),
    }
    monkeypatch.setattr(
        local_proxy,
        "_read_windows_system_proxy_value",
        lambda name: values[name],
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(
        vscode_parser,
        "read_vscode_settings",
        lambda: {
            "http.proxy": "http://127.0.0.1:7897",
            "terminal.integrated.env.windows": {
                "HTTPS_PROXY": "http://127.0.0.1:7897"
            },
        },
    )

    inspection = APITester.inspect_invalid_proxy_settings_for_cleanup()

    assert inspection.has_invalid_settings is False
    assert "未发现失效" in str(inspection)


def test_invalid_local_proxy_written_by_app_is_auto_cleaned(monkeypatch):
    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )

    def refused(*_args, **_kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(api_tester.socket, "create_connection", refused)
    monkeypatch.setattr(
        "core.local_proxy._load_state",
        lambda: {
            "mixed_port": 17897,
            "proxy_url": "http://127.0.0.1:17897",
            "previous_env": {},
            "managed_proxy_env": {
                "owner": "api-switcher",
                "proxy_url": "http://127.0.0.1:17897",
                "variables": ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"],
            },
        },
    )
    monkeypatch.setattr("core.persistent_env._local_user_env_value_strict", lambda _name: None)
    deleted = []
    monkeypatch.setattr(
        "core.persistent_env.delete_local_user_env",
        lambda names: deleted.append(tuple(names)),
    )

    warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")

    assert "已自动清理变量" in warning
    assert "HTTPS_PROXY" not in os.environ
    assert deleted == []


def test_owned_dead_proxy_restores_all_managed_settings_before_request(monkeypatch):
    from contextlib import nullcontext

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    state = {
        "mixed_port": 17897,
        "proxy_url": "http://127.0.0.1:17897",
        "managed_proxy_env": {
            "owner": "api-switcher",
            "proxy_url": "http://127.0.0.1:17897",
            "variables": list(local_proxy.remote_proxy.PROXY_ENV_KEYS),
        },
    }
    monkeypatch.setattr(local_proxy, "_load_state", lambda: state)
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        local_proxy,
        "reconcile_local_ai_proxy_startup_settings",
        lambda: (
            "检测到本工具上次代理已退出，已自动恢复它写入的 Windows 环境变量、"
            "VS Code 和系统代理设置；已打开的终端需重开"
        ),
    )
    monkeypatch.setattr(
        APITester,
        "clear_invalid_local_proxy_env",
        classmethod(
            lambda _cls, *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("full checkpoint restore must run first")
            )
        ),
    )

    warning = APITester._invalid_local_proxy_warning(
        "https://gateway.example/v1/models"
    )

    assert "已自动恢复本程序启动前保存的 Windows 环境变量" in warning
    assert "VS Code 和系统代理设置" in warning


def test_request_cleanup_respects_port_reclaimed_after_refusal(monkeypatch):
    from contextlib import nullcontext
    from core import local_proxy

    endpoint = ("127.0.0.1", 17897)
    url = "http://127.0.0.1:17897"
    monkeypatch.setattr(local_proxy, "_local_proxy_operation_lock", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {})
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(APITester, "_check_loopback_proxy", lambda *_a, **_kw: (endpoint, False))
    monkeypatch.setattr(APITester, "_local_proxy_env_values", lambda: {"HTTPS_PROXY": url})
    monkeypatch.setattr(APITester, "invalid_local_proxy_env_names", lambda **_kw: ("HTTPS_PROXY",))
    monkeypatch.setattr(APITester, "_program_owned_invalid_local_proxy_env_names", lambda *_: ("HTTPS_PROXY",))
    monkeypatch.setattr(local_proxy, "reconcile_local_ai_proxy_startup_settings",
                        lambda: "本机代理端口由其他进程监听，未自动改动代理设置")
    removed = []
    monkeypatch.setattr(APITester, "clear_invalid_local_proxy_env", lambda names, **_kw: removed.extend(names))
    monkeypatch.setattr(APITester, "_clear_program_owned_proxy_marker", lambda *_: removed.append("marker"))
    assert APITester._auto_clear_program_owned_invalid_proxy(url, endpoint) == ((), "transitioning")
    assert removed == []


@pytest.fixture
def isolated_legacy_cleanup(monkeypatch, tmp_path):
    from core import local_proxy, persistent_env

    url = "http://127.0.0.1:17897"
    process = {"HTTPS_PROXY": url, "API_SWITCHER_AI_PROXY_URL": url}
    user = dict(process)
    deleted = []
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(api_tester.os, "environ", process)
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_DIR", tmp_path)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {"proxy_url": url, "previous_env": {}})
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(local_proxy, "reconcile_local_ai_proxy_startup_settings", lambda: "")
    monkeypatch.setattr(persistent_env, "_local_user_env_value_strict", user.get)
    def delete(names, *, expected_values):
        applied = [name for name in names if user.get(name) == expected_values[name]]
        deleted.extend(applied)
        return SimpleNamespace(variable_names=applied)

    monkeypatch.setattr(persistent_env, "delete_local_user_env", delete)
    monkeypatch.setattr(api_tester.socket, "create_connection", lambda *_a, **_kw: pytest.fail("real network"))
    monkeypatch.setattr(
        APITester, "_check_loopback_proxy",
        lambda value, **_kw: (APITester._local_proxy_endpoint(value), False),
    )
    return process, user, deleted


@pytest.mark.parametrize("when", ["reconciliation", "registry_probe"])
def test_legacy_cleanup_preserves_replaced_refused_proxy_and_marker(
    monkeypatch, isolated_legacy_cleanup, when,
):
    from core import local_proxy

    process, user, deleted = isolated_legacy_cleanup
    original = process["HTTPS_PROXY"]
    replacement = "http://127.0.0.1:7897"

    def change_endpoint():
        process["HTTPS_PROXY"] = user["HTTPS_PROXY"] = replacement
        return ""

    if when == "reconciliation":
        monkeypatch.setattr(local_proxy, "reconcile_local_ai_proxy_startup_settings", change_endpoint)
    else:
        # Same endpoint with a trailing slash identifies the registry probe.
        user["HTTPS_PROXY"] = original + "/"

        def probe(value, **_kwargs):
            if value == original + "/":
                change_endpoint()
            return APITester._local_proxy_endpoint(value), False

        monkeypatch.setattr(APITester, "_check_loopback_proxy", probe)

    result = APITester._auto_clear_program_owned_invalid_proxy(original, ("127.0.0.1", 17897))
    assert result == ((), "changed")
    assert process["HTTPS_PROXY"] == user["HTTPS_PROXY"] == replacement
    assert process["API_SWITCHER_AI_PROXY_URL"] == original
    assert deleted == []


@pytest.mark.parametrize("expected", [(), (("ALL_PROXY", "127.0.0.1", 17897),)])
def test_empty_or_missing_endpoint_expectation_cannot_authorize_cleanup(
    monkeypatch, isolated_legacy_cleanup, expected,
):
    process, user, deleted = isolated_legacy_cleanup
    monkeypatch.setattr(APITester, "invalid_local_proxy_env_names", lambda **_kw: ("HTTPS_PROXY",))
    # A non-loopback replacement parses as None. A missing expectation must
    # never compare equal just because both sides are None.
    process["HTTPS_PROXY"] = user["HTTPS_PROXY"] = "https://proxy.example.test"
    assert APITester.clear_invalid_local_proxy_env(("HTTPS_PROXY",), expected_endpoints=expected) == ()
    assert process["HTTPS_PROXY"] == "https://proxy.example.test"
    assert deleted == []


def test_legacy_cleanup_removes_unchanged_refused_proxy_with_marker(isolated_legacy_cleanup):
    process, _user, deleted = isolated_legacy_cleanup
    result = APITester._auto_clear_program_owned_invalid_proxy(process["HTTPS_PROXY"], ("127.0.0.1", 17897))
    assert result == (("HTTPS_PROXY", "API_SWITCHER_AI_PROXY_URL"), "")
    assert deleted == ["HTTPS_PROXY", "API_SWITCHER_AI_PROXY_URL"]
    assert "HTTPS_PROXY" not in process and "API_SWITCHER_AI_PROXY_URL" not in process


@pytest.mark.parametrize("replacement", ["http://127.0.0.1:7897", "socks5://127.0.0.1:17897"])
def test_cleanup_cannot_erase_a_proxy_changed_when_opening_registry(
    monkeypatch, isolated_legacy_cleanup, replacement,
):
    from core import persistent_env

    process, user, deleted = isolated_legacy_cleanup
    old = process["HTTPS_PROXY"]
    guarded_delete = persistent_env.delete_local_user_env

    def switch(names, *, expected_values):
        process["HTTPS_PROXY"] = user["HTTPS_PROXY"] = replacement
        return guarded_delete(names, expected_values=expected_values)

    monkeypatch.setattr(persistent_env, "delete_local_user_env", switch)
    assert APITester._auto_clear_program_owned_invalid_proxy(old, ("127.0.0.1", 17897)) == ((), "changed")
    assert not deleted
    assert process["HTTPS_PROXY"] == user["HTTPS_PROXY"] == replacement
    assert process["API_SWITCHER_AI_PROXY_URL"] == old


def test_legacy_cleanup_does_not_delete_marker_reassigned_during_cleanup(
    monkeypatch, isolated_legacy_cleanup,
):
    from core import persistent_env

    process, user, deleted = isolated_legacy_cleanup
    marker = "API_SWITCHER_AI_PROXY_URL"
    replacement = "http://127.0.0.1:7897"

    def delete(names, *, expected_values):
        # The Windows registry adapter also removes the process value.
        for name in names:
            assert user[name] == expected_values[name]
            deleted.append(name)
            user.pop(name, None)
            process.pop(name, None)
        if "HTTPS_PROXY" in names:
            process[marker] = replacement
        return SimpleNamespace(variable_names=list(names))

    monkeypatch.setattr(persistent_env, "delete_local_user_env", delete)
    result = APITester._auto_clear_program_owned_invalid_proxy(process["HTTPS_PROXY"], ("127.0.0.1", 17897))
    assert result == (("HTTPS_PROXY",), "")
    assert deleted == ["HTTPS_PROXY"] and process[marker] == replacement


def test_owned_dead_system_proxy_restores_checkpoint_without_proxy_env(monkeypatch):
    from contextlib import nullcontext

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    state = {
        "mixed_port": 17897,
        "proxy_url": "http://127.0.0.1:17897",
        "managed_proxy_env": {
            "owner": "api-switcher",
            "proxy_url": "http://127.0.0.1:17897",
            "variables": list(local_proxy.remote_proxy.PROXY_ENV_KEYS),
        },
    }
    monkeypatch.setattr(local_proxy, "_load_state", lambda: state)
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    reconciled = []
    monkeypatch.setattr(
        local_proxy,
        "reconcile_local_ai_proxy_startup_settings",
        lambda: reconciled.append(True) or (
            "检测到本工具上次代理已退出，已自动恢复它写入的 Windows 环境变量、"
            "VS Code 和系统代理设置；已打开的终端需重开"
        ),
    )

    warning = APITester._invalid_local_proxy_warning(
        "https://gateway.example/v1/models"
    )

    assert reconciled == [True]
    assert "已自动恢复本程序启动前保存的 Windows 环境变量" in warning
    assert "VS Code 和系统代理设置" in warning


def test_unknown_invalid_local_proxy_is_not_auto_cleaned(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.delenv("API_SWITCHER_AI_PROXY_URL", raising=False)
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError("connection refused")),
    )
    monkeypatch.setattr("core.local_proxy._load_state", lambda: {})

    warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")

    assert "已自动清理变量" not in warning
    assert "临时直连" in warning
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:17897"


def test_invalid_proxy_uses_app_markers_when_state_file_is_missing(monkeypatch, tmp_path):
    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setenv("API_SWITCHER_AI_PROXY_URL", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError("connection refused")),
    )
    monkeypatch.setattr("core.local_proxy._load_state", lambda: {})
    monkeypatch.setattr("core.persistent_env._local_user_env_value_strict", lambda _name: None)
    monkeypatch.setattr("core.local_proxy.LOCAL_PROXY_CONFIG_DIR", tmp_path)
    (tmp_path / "config.yaml").write_text("# Managed by API切换器 AI proxy\n", encoding="utf-8")
    deleted = []
    monkeypatch.setattr(
        "core.persistent_env.delete_local_user_env",
        lambda names: deleted.append(tuple(names)),
    )

    warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")

    assert "已自动清理变量" in warning
    assert deleted == []


def test_explicit_scan_auto_cleans_proven_app_residue_without_state(
    monkeypatch,
    tmp_path,
):
    from contextlib import nullcontext

    from core import local_proxy

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setenv("API_SWITCHER_AI_PROXY_URL", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {})
    monkeypatch.setattr(
        local_proxy,
        "_local_proxy_operation_lock",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: None,
    )
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_CONFIG_DIR", tmp_path)
    (tmp_path / "config.yaml").write_text(
        "# Managed by API切换器 AI proxy\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        APITester,
        "invalid_windows_system_proxy_endpoint",
        classmethod(lambda _cls, **_kwargs: None),
    )
    monkeypatch.setattr(
        APITester,
        "invalid_vscode_local_proxy_fields",
        classmethod(lambda _cls, **_kwargs: ()),
    )
    monkeypatch.setattr("core.vscode_parser.read_vscode_settings", lambda: {})

    inspection = APITester.inspect_invalid_proxy_settings_for_cleanup()

    assert inspection.environment_names == ()
    assert "已自动清理本程序写入的失效代理变量" in str(inspection)
    assert "HTTPS_PROXY" not in os.environ
    assert "API_SWITCHER_AI_PROXY_URL" not in os.environ


def test_cleanup_does_not_delete_a_newer_persistent_user_proxy(monkeypatch):
    APITester._proxy_check_cache.clear()
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        APITester,
        "invalid_local_proxy_env_names",
        classmethod(lambda _cls, **_kwargs: ("HTTPS_PROXY",)),
    )
    monkeypatch.setattr(
        "core.persistent_env._local_user_env_value_strict",
        lambda _name: "http://127.0.0.1:18888",
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    deleted = []
    monkeypatch.setattr(
        "core.persistent_env.delete_local_user_env",
        lambda names: deleted.append(tuple(names)),
    )

    removed = APITester.clear_invalid_local_proxy_env()

    assert removed == ("HTTPS_PROXY",)
    assert "HTTPS_PROXY" not in os.environ
    assert deleted == []


def test_owned_proxy_is_not_auto_cleaned_while_lifecycle_operation_holds_lock(monkeypatch):
    from core import local_proxy

    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    monkeypatch.setattr(
        api_tester.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionRefusedError()),
    )
    state = {
        "mixed_port": 17897,
        "proxy_url": "http://127.0.0.1:17897",
        "previous_env": {},
        "managed_proxy_env": {
            "owner": "api-switcher",
            "proxy_url": "http://127.0.0.1:17897",
            "variables": ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"],
        },
    }
    monkeypatch.setattr(local_proxy, "_load_state", lambda: state)
    monkeypatch.setattr("core.persistent_env._local_user_env_value_strict", lambda _name: None)
    deleted = []
    monkeypatch.setattr(
        "core.persistent_env.delete_local_user_env",
        lambda names: deleted.append(tuple(names)),
    )
    ready = threading.Event()
    release = threading.Event()

    def hold_lifecycle_lock():
        with local_proxy._local_proxy_operation_lock("test-reload", timeout=1):
            ready.set()
            release.wait(timeout=3)

    worker = threading.Thread(target=hold_lifecycle_lock, daemon=True)
    worker.start()
    assert ready.wait(timeout=2)
    try:
        warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")
    finally:
        release.set()
        worker.join(timeout=3)

    assert "未清理环境变量" in warning
    assert "HTTPS_PROXY" in os.environ
    assert deleted == []


def test_cached_refusal_is_rechecked_before_auto_cleanup(monkeypatch):
    APITester._proxy_check_cache.clear()
    for name in APITester.LOCAL_PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17897")
    monkeypatch.setattr(api_tester.os, "name", "nt")
    monkeypatch.setattr(
        api_tester.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:17897"},
    )
    calls = {"count": 0}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def refused_then_recovered(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise ConnectionRefusedError()
        return Connection()

    monkeypatch.setattr(api_tester.socket, "create_connection", refused_then_recovered)
    monkeypatch.setattr(
        "core.local_proxy._load_state",
        lambda: {
            "mixed_port": 17897,
            "proxy_url": "http://127.0.0.1:17897",
            "previous_env": {},
            "managed_proxy_env": {
                "owner": "api-switcher",
                "proxy_url": "http://127.0.0.1:17897",
                "variables": ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"],
            },
        },
    )

    warning = APITester._invalid_local_proxy_warning("https://gateway.example/v1/models")

    assert warning == ""
    assert calls["count"] >= 2
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:17897"
