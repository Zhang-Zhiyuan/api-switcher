from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core import local_proxy, remote_proxy


def _node(name: str, server: str, **extra) -> dict:
    return {
        "name": name,
        "type": "vless",
        "server": server,
        "port": 443,
        **extra,
    }


def _managed_state(port: int = 17897) -> dict:
    proxy_url = f"http://127.0.0.1:{port}"
    return {
        "mixed_port": port,
        "proxy_url": proxy_url,
        "managed_proxy_env": {
            "owner": "api-switcher",
            "proxy_url": proxy_url,
            "variables": list(remote_proxy.PROXY_ENV_KEYS),
        },
    }


def test_mihomo_fallback_pool_is_bounded_deduplicated_and_strict_safe():
    primary = _node("primary", "primary.example.com")
    duplicate = _node("same connection, different label", "primary.example.com")
    backup_one = _node("backup one", "backup-1.example.com")
    dependent = _node(
        "dependent",
        "dependent.example.com",
        **{"dialer-proxy": "subscription-only-parent"},
    )
    extras = [
        duplicate,
        backup_one,
        dependent,
        *(_node(f"backup {index}", f"backup-{index}.example.com") for index in range(2, 9)),
    ]

    config = remote_proxy.build_mihomo_config(
        primary,
        17897,
        fallback_proxy_nodes=extras,
        health_checked_group=True,
        strict_privacy=True,
    )
    parsed = remote_proxy.yaml.safe_load(config)

    assert len(parsed["proxies"]) == remote_proxy.AI_PROXY_FALLBACK_MAX_NODES
    assert [node["name"] for node in parsed["proxies"]] == [
        remote_proxy.AI_PROXY_INTERNAL_NODE_NAME,
        *(f"{remote_proxy.AI_PROXY_FALLBACK_NODE_PREFIX}{index}" for index in range(1, 5)),
    ]
    assert all(node["server"] != "dependent.example.com" for node in parsed["proxies"])
    assert [node["server"] for node in parsed["proxies"]].count("primary.example.com") == 1
    assert parsed["proxy-groups"] == [
        {
            "name": "AI-PROXY",
            "type": "fallback",
            "proxies": [node["name"] for node in parsed["proxies"]],
            "url": remote_proxy.AI_PROXY_HEALTH_CHECK_URL,
            "interval": remote_proxy.AI_PROXY_HEALTH_CHECK_INTERVAL_SECONDS,
            "lazy": False,
            "timeout": remote_proxy.AI_PROXY_HEALTH_CHECK_TIMEOUT_MS,
            "max-failed-times": remote_proxy.AI_PROXY_HEALTH_CHECK_MAX_FAILURES,
            "expected-status": remote_proxy.AI_PROXY_HEALTH_CHECK_EXPECTED_STATUS,
        }
    ]
    assert remote_proxy._managed_proxy_display_name(config) == "primary"
    assert remote_proxy._managed_config_strict_privacy_enabled(config) is True


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("url", "https://example.com/health"),
        ("interval", 1),
        ("lazy", True),
        ("timeout", 60_000),
        ("max-failed-times", 99),
        ("expected-status", 204),
    ],
)
def test_strict_validator_rejects_tampered_fallback_health_contract(key, value):
    config = remote_proxy.build_mihomo_config(
        _node("primary", "primary.example.com"),
        fallback_proxy_nodes=[_node("backup", "backup.example.com")],
        health_checked_group=True,
        strict_privacy=True,
    )
    parsed = remote_proxy.yaml.safe_load(config)
    parsed["proxy-groups"][0][key] = value
    drifted = (
        remote_proxy.AI_PROXY_CONFIG_MARKER
        + "\n"
        + remote_proxy.AI_PROXY_STRICT_PRIVACY_MARKER
        + "\n"
        + remote_proxy._dump_yaml(parsed)
    )

    assert remote_proxy._managed_config_strict_privacy_enabled(drifted) is False


def test_local_config_uses_silent_log_and_health_check_even_with_one_node():
    config = local_proxy._build_local_mihomo_config(
        _node("primary", "primary.example.com"),
        17897,
        preferences={},
    )
    parsed = remote_proxy.yaml.safe_load(config)

    assert parsed["log-level"] == "silent"
    assert parsed["tcp-concurrent"] is True
    assert parsed["keep-alive-interval"] == 15
    assert parsed["keep-alive-idle"] == 15
    assert parsed["disable-keep-alive"] is False
    assert parsed["dns"]["proxy-server-nameserver"] == [
        "https://doh.pub/dns-query#DIRECT",
        "https://dns.alidns.com/dns-query#DIRECT",
    ]
    assert parsed["dns"]["nameserver"] == ["system"]
    assert parsed["dns"]["direct-nameserver"] == ["system"]
    assert parsed["dns"]["direct-nameserver-follow-policy"] is False
    assert parsed["dns"]["nameserver-policy"]["+.openai.com"] == [
        "https://1.1.1.1/dns-query#AI-PROXY",
        "https://8.8.8.8/dns-query#AI-PROXY",
    ]
    assert len(parsed["proxies"]) == 1
    assert parsed["proxy-groups"][0]["type"] == "fallback"
    assert parsed["proxy-groups"][0]["url"] == remote_proxy.AI_PROXY_HEALTH_CHECK_URL


def test_local_mainland_dns_routes_custom_proxy_domains_through_ai_proxy():
    config = local_proxy._build_local_mihomo_config(
        _node("primary", "primary.example.com"),
        17897,
        preferences={
            "custom_targets": [
                {"kind": "domain", "value": "example.org", "enabled": True}
            ]
        },
    )
    parsed = remote_proxy.yaml.safe_load(config)

    assert parsed["dns"]["nameserver-policy"]["+.example.org"] == [
        "https://1.1.1.1/dns-query#AI-PROXY",
        "https://8.8.8.8/dns-query#AI-PROXY",
    ]
    assert parsed["dns"]["nameserver"] == ["system"]
    assert parsed["dns"]["direct-nameserver"] == ["system"]


def test_youtube_builtin_rule_includes_page_media_and_embed_domains():
    config = local_proxy._build_local_mihomo_config(
        _node("primary", "primary.example.com"),
        17897,
        preferences={"builtin_sites": {"youtube": True}},
    )
    parsed = remote_proxy.yaml.safe_load(config)

    for domain in (
        "youtube.com",
        "youtube-nocookie.com",
        "youtu.be",
        "ytimg.com",
        "googlevideo.com",
        "ggpht.com",
    ):
        assert f"DOMAIN-SUFFIX,{domain},AI-PROXY" in parsed["rules"]
        assert parsed["dns"]["nameserver-policy"][f"+.{domain}"] == [
            "https://1.1.1.1/dns-query#AI-PROXY",
            "https://8.8.8.8/dns-query#AI-PROXY",
        ]


def test_direct_compatibility_probe_detects_proxy_regression(monkeypatch):
    monkeypatch.setattr(
        local_proxy,
        "inspect_local_ai_proxy",
        lambda: local_proxy.LocalAIProxyStatus(
            installed=True,
            running=True,
            config_path="config.yaml",
            proxy_url="http://127.0.0.1:17897",
        ),
    )
    monkeypatch.setattr(
        local_proxy,
        "_load_local_proxy_routing_preferences_strict",
        lambda: {},
    )
    calls = []

    def probe(label, _url, **kwargs):
        calls.append(kwargs.get("proxy_url", ""))
        if kwargs.get("proxy_url"):
            return local_proxy.LocalAIProxyProbeResult(label, False, detail="timeout")
        return local_proxy.LocalAIProxyProbeResult(label, True, status=204)

    monkeypatch.setattr(local_proxy, "_probe_https_reachability", probe)

    result = local_proxy._probe_local_direct_compatibility()

    assert result.checked is True
    assert result.ok is False
    assert "原生直连可达" in result.detail
    assert calls == ["", "http://127.0.0.1:17897"]


def test_direct_compatibility_probe_skips_site_intended_for_proxy(monkeypatch):
    monkeypatch.setattr(
        local_proxy,
        "inspect_local_ai_proxy",
        lambda: local_proxy.LocalAIProxyStatus(
            installed=True,
            running=True,
            config_path="config.yaml",
            proxy_url="http://127.0.0.1:17897",
        ),
    )
    monkeypatch.setattr(
        local_proxy,
        "_load_local_proxy_routing_preferences_strict",
        lambda: {"builtin_sites": {"youtube": True}},
    )
    monkeypatch.setattr(
        local_proxy,
        "_probe_https_reachability",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("proxied sites are not DIRECT compatibility baselines")
        ),
    )

    result = local_proxy._probe_local_direct_compatibility()

    assert result.checked is False
    assert result.ok is True


def test_new_proxy_start_rolls_back_when_direct_site_regresses(monkeypatch):
    monkeypatch.setattr(
        local_proxy,
        "_probe_local_ai_proxy_after_failover_warmup",
        lambda: ("AI 连通性 4/4 可达", False),
    )
    monkeypatch.setattr(
        local_proxy,
        "_probe_local_direct_compatibility",
        lambda: local_proxy.LocalProxyCompatibilityProbeResult(
            "普通网站兼容性",
            checked=True,
            ok=False,
            detail="YouTube 原生直连可达，但经本机代理失败（timeout）",
        ),
    )
    rollbacks = []
    monkeypatch.setattr(
        local_proxy,
        "stop_local_ai_proxy",
        lambda **_kwargs: rollbacks.append(True) or "本机 AI 代理已停止",
    )

    message = local_proxy._verify_new_local_proxy_start("started")

    assert "普通网站兼容性验证失败" in message
    assert "已恢复启动前设置" in message
    assert rollbacks == [True]


def test_startup_probe_retries_once_after_fallback_health_initializes(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("proxy-groups: []", encoding="utf-8")
    probes = iter(["AI 连通性 0/4 可达", "AI 连通性 4/4 可达"])
    monkeypatch.setattr(local_proxy, "probe_local_ai_proxy", lambda **_kwargs: next(probes))
    monkeypatch.setattr(
        local_proxy,
        "inspect_local_ai_proxy",
        lambda: local_proxy.LocalAIProxyStatus(
            installed=True,
            running=True,
            config_path=str(config_path),
            proxy_url="http://127.0.0.1:17897",
            fallback_candidates=2,
        ),
    )
    monkeypatch.setattr(
        local_proxy,
        "_local_mihomo_failover_status",
        lambda *_args: local_proxy._LocalMihomoFailoverStatus(
            healthy=True,
            candidates=2,
        ),
    )

    summary, retried = local_proxy._probe_local_ai_proxy_after_failover_warmup()

    assert retried is True
    assert "4/4 可达" in summary


def test_startup_probe_does_not_wait_when_codex_paths_are_ready(monkeypatch):
    summary = (
        "AI 连通性 2/4 可达；"
        "OpenAI API: 可达 / HTTP 401；"
        "OpenAI/ChatGPT: 可达 / HTTP 200；"
        "Claude/Anthropic: 失败 / timeout；"
        "Gemini/Google AI: 失败 / timeout"
    )
    monkeypatch.setattr(local_proxy, "probe_local_ai_proxy", lambda **_kwargs: summary)
    monkeypatch.setattr(
        local_proxy,
        "inspect_local_ai_proxy",
        lambda: (_ for _ in ()).throw(AssertionError("must not wait for optional services")),
    )

    result, retried = local_proxy._probe_local_ai_proxy_after_failover_warmup()

    assert result == summary
    assert retried is False


def test_local_fallback_candidates_exclude_unsafe_and_cap_pool():
    primary = _node("primary", "primary.example.com")
    duplicate = remote_proxy.ProxySubscriptionNode(
        1,
        _node("duplicate", "primary.example.com"),
        region="日本",
    )
    hong_kong = remote_proxy.ProxySubscriptionNode(
        2,
        _node("hong kong", "hk.example.com"),
        region="香港",
    )
    bad = remote_proxy.ProxySubscriptionNode(
        3,
        _node("bad", "bad.example.com"),
        region="日本",
    )
    dependent = remote_proxy.ProxySubscriptionNode(
        4,
        _node(
            "dependent",
            "dependent.example.com",
            **{"dialer-proxy": "parent"},
        ),
        region="日本",
    )
    safe = [
        remote_proxy.ProxySubscriptionNode(
            5 + index,
            _node(f"safe-{index}", f"safe-{index}.example.com"),
            region="日本",
        )
        for index in range(7)
    ]
    bad_key = remote_proxy.proxy_subscription_node_key(bad)
    qualities = {
        bad_key: remote_proxy.ProxyNodeQualityResult(
            bad_key,
            True,
            ip_type="VPN 高风险",
            risk_score=95,
            quality_score=10,
            confidence="高",
            coverage_complete=True,
            classification_basis="信誉源网络/风险字段",
        )
    }

    selected = local_proxy._local_proxy_fallback_nodes(
        primary,
        [duplicate, hong_kong, bad, dependent, *safe],
        qualities,
    )
    servers = [node["server"] for node in selected]

    assert len(selected) == remote_proxy.AI_PROXY_FALLBACK_MAX_NODES - 1
    assert "primary.example.com" not in servers
    assert "hk.example.com" not in servers
    assert "bad.example.com" not in servers
    assert "dependent.example.com" not in servers
    assert all(server.startswith("safe-") for server in servers)


def test_remote_fallback_candidates_exclude_unsafe_and_cap_pool():
    primary = _node("primary", "primary.example.com")
    duplicate = remote_proxy.ProxySubscriptionNode(
        1,
        _node("duplicate", "primary.example.com"),
        region="日本",
    )
    hong_kong = remote_proxy.ProxySubscriptionNode(
        2,
        _node("hong kong", "hk.example.com"),
        region="香港",
    )
    rejected = remote_proxy.ProxySubscriptionNode(
        3,
        _node("rejected", "rejected.example.com"),
        region="日本",
    )
    dependent = remote_proxy.ProxySubscriptionNode(
        4,
        _node("dependent", "dependent.example.com", **{"dialer-proxy": "parent"}),
        region="日本",
    )
    safe = [
        remote_proxy.ProxySubscriptionNode(
            5 + index,
            _node(f"safe-{index}", f"safe-{index}.example.com"),
            region="日本",
        )
        for index in range(7)
    ]
    rejected_key = remote_proxy.proxy_subscription_node_key(rejected)
    qualities = {
        rejected_key: remote_proxy.ProxyNodeQualityResult(
            rejected_key,
            True,
            ip_type="VPN 高风险",
            risk_score=95,
            quality_score=10,
            confidence="高",
            coverage_complete=True,
            classification_basis="信誉源网络/风险字段",
        )
    }

    selected = remote_proxy._remote_proxy_fallback_nodes(
        primary,
        [duplicate, hong_kong, rejected, dependent, *safe],
        qualities,
    )
    servers = [node["server"] for node in selected]

    assert len(selected) == remote_proxy.AI_PROXY_FALLBACK_MAX_NODES - 1
    assert "primary.example.com" not in servers
    assert "hk.example.com" not in servers
    assert "rejected.example.com" not in servers
    assert "dependent.example.com" not in servers
    assert all(server.startswith("safe-") for server in servers)


def test_remote_existing_pool_is_preserved_for_direct_reload():
    primary = _node("new primary", "backup-1.example.com")
    content = remote_proxy.build_mihomo_config(
        _node("old primary", "old.example.com"),
        fallback_proxy_nodes=[
            _node("backup one", "backup-1.example.com"),
            _node("backup two", "backup-2.example.com"),
        ],
        health_checked_group=True,
    )

    preserved = remote_proxy._existing_remote_proxy_fallback_nodes(content, primary)

    assert [node["server"] for node in preserved] == [
        "old.example.com",
        "backup-2.example.com",
    ]


def test_existing_pool_is_preserved_for_routing_only_reload(monkeypatch, tmp_path):
    config_path = tmp_path / "config.yaml"
    primary = _node("primary", "primary.example.com")
    backups = [
        _node("backup one", "backup-1.example.com"),
        _node("backup two", "backup-2.example.com"),
    ]
    config_path.write_text(
        remote_proxy.build_mihomo_config(
            primary,
            17897,
            fallback_proxy_nodes=backups,
            health_checked_group=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {"config_path": str(config_path)})

    preserved = local_proxy._existing_local_proxy_fallback_nodes(primary)

    assert [node["server"] for node in preserved] == [
        "backup-1.example.com",
        "backup-2.example.com",
    ]


def test_failover_status_reports_healthy_backup_without_exposing_node_name(
    monkeypatch,
    tmp_path,
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        remote_proxy.build_mihomo_config(
            _node("primary", "primary.example.com"),
            17897,
            fallback_proxy_nodes=[_node("secret backup label", "backup.example.com")],
            health_checked_group=True,
        ),
        encoding="utf-8",
    )
    backup_name = f"{remote_proxy.AI_PROXY_FALLBACK_NODE_PREFIX}1"

    def controller(_port, path):
        if path == "/proxies/AI-PROXY":
            return {"now": backup_name, "alive": True}
        assert path == "/proxies/" + backup_name
        return {"extra": {remote_proxy.AI_PROXY_HEALTH_CHECK_URL: {
            "alive": True, "history": [{"delay": 47, "time": datetime.now(timezone.utc).isoformat()}],
        }}}

    monkeypatch.setattr(local_proxy, "_read_local_mihomo_controller_json", controller)

    status = local_proxy._local_mihomo_failover_status(config_path, 17897)

    assert status.healthy is True
    assert status.candidates == 2
    assert status.active_fallback is True
    assert "已切到备用节点" in status.detail
    assert "47ms" in status.detail
    assert "secret backup label" not in status.detail


def test_failover_status_uses_target_specific_history_and_reports_failure(monkeypatch, tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        remote_proxy.build_mihomo_config(
            _node("primary", "primary.example.com"),
            17897,
            health_checked_group=True,
        ),
        encoding="utf-8",
    )

    def controller(_port, path):
        if path == "/proxies/AI-PROXY":
            return {
                "now": remote_proxy.AI_PROXY_INTERNAL_NODE_NAME,
                "alive": False,
            }
        return {"extra": {remote_proxy.AI_PROXY_HEALTH_CHECK_URL: {
            "alive": False, "history": [{"delay": 0, "time": datetime.now(timezone.utc).isoformat()}],
        }}}

    monkeypatch.setattr(local_proxy, "_read_local_mihomo_controller_json", controller)

    status = local_proxy._local_mihomo_failover_status(config_path, 17897)

    assert status.healthy is False
    assert status.candidates == 1
    assert "健康检查失败" in status.detail


def test_legacy_select_status_does_not_query_controller(monkeypatch, tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        remote_proxy.build_mihomo_config(
            _node("primary", "primary.example.com"),
            17897,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        local_proxy,
        "_read_local_mihomo_controller_json",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must not query legacy group")),
    )

    status = local_proxy._local_mihomo_failover_status(config_path, 17897)

    assert status.healthy is None
    assert status.candidates == 1
    assert "未启用" in status.detail


def test_status_summary_distinguishes_process_health_from_upstream_health():
    status = local_proxy.LocalAIProxyStatus(
        installed=True,
        running=True,
        config_path="config.yaml",
        proxy_url="http://127.0.0.1:17897",
        network_healthy=False,
    )

    assert "进程运行，但上游健康检查失败" in status.summary()


def test_reconcile_repairs_only_missing_owned_environment_values(monkeypatch, tmp_path):
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_DIR", tmp_path)
    monkeypatch.setattr(local_proxy.vscode_parser, "read_vscode_settings", lambda: {})
    monkeypatch.setattr(local_proxy, "_read_windows_system_proxy_values", lambda: {})
    expected = local_proxy._local_proxy_env_values(17897)
    current = dict(expected)
    current["HTTPS_PROXY"] = None
    current["https_proxy"] = ""
    current["NO_PROXY"] = current["no_proxy"] = "intranet.test"
    writes = []
    process_env = {}
    monkeypatch.setattr(local_proxy.os, "name", "nt", raising=False)
    monkeypatch.setattr(local_proxy.os, "environ", process_env)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: _managed_state())
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    monkeypatch.setattr(
        local_proxy.persistent_env,
        "_local_user_env_value_strict",
        lambda name: current[name],
    )
    def write(updates, *, expected_values):
        assert expected_values == {"HTTPS_PROXY": None, "https_proxy": ""}
        writes.append(dict(updates))
        current.update(updates)
        return local_proxy.persistent_env.EnvWriteResult("test", list(updates))

    monkeypatch.setattr(local_proxy.persistent_env, "set_local_user_env", write)

    message = local_proxy.reconcile_running_local_ai_proxy_settings()

    assert writes == [
        {
            "HTTPS_PROXY": expected["HTTPS_PROXY"],
            "https_proxy": expected["https_proxy"],
        }
    ]
    assert process_env["HTTP_PROXY"] == expected["HTTP_PROXY"]
    assert "NO_PROXY" not in process_env
    assert "HTTPS_PROXY" in message and "https_proxy" in message
    assert "NO_PROXY" in message and "未覆盖" in message


@pytest.fixture
def isolated_startup(monkeypatch, tmp_path):
    state = _managed_state()
    settings = {}
    monkeypatch.setattr(local_proxy.os, "name", "nt")
    monkeypatch.setattr(local_proxy.os, "environ", {})
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_DIR", tmp_path)
    monkeypatch.setattr(local_proxy.vscode_parser, "read_vscode_settings", lambda: {})
    monkeypatch.setattr(local_proxy.vscode_parser, "write_vscode_settings", lambda *_: pytest.fail("editor mutation"))
    monkeypatch.setattr(local_proxy, "_load_state", lambda: dict(state))
    monkeypatch.setattr(local_proxy, "_load_local_proxy_routing_preferences_strict",
                        lambda: {"start_on_login": True, "last_node": _node("saved", "test.invalid")})
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_PID_PATH", tmp_path / "mihomo.pid")
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: False)
    monkeypatch.setattr(local_proxy, "_read_windows_system_proxy_values", lambda: settings)
    monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict", lambda _key: None)
    monkeypatch.setattr(local_proxy.persistent_env, "set_local_user_env", lambda *_: pytest.fail("env mutation"))
    monkeypatch.setattr(local_proxy, "_restore_managed_settings", lambda *_: pytest.fail("unexpected restore"))
    monkeypatch.setattr(local_proxy, "_existing_local_proxy_fallback_nodes", lambda *_: pytest.fail("unexpected start"))
    return state, settings


@pytest.mark.parametrize("settings", [
    {"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7897"},
    {"ProxyEnable": 1, "ProxyServer": "http=127.0.0.1:7890;https=127.0.0.1:7891"},
    {"ProxyEnable": 1, "ProxyServer": "127.0.0.1:17897", "ProxyOverride": "changed"},
    {"ProxyEnable": 0, "AutoConfigURL": "https://test.invalid/private-value"},
    {"ProxyEnable": "unexpected"},
])
def test_automatic_actions_respect_external_windows_proxy(monkeypatch, isolated_startup, settings):
    _state, current = isolated_startup
    current.update(settings)
    result = local_proxy.auto_start_local_ai_proxy_if_enabled()
    assert "跳过自启" in result and "private-value" not in result
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    assert "未自动补写" in local_proxy.reconcile_running_local_ai_proxy_settings()
    assert not set(remote_proxy.PROXY_ENV_KEYS).intersection(local_proxy.os.environ)


@pytest.mark.parametrize("source", ["process", "persistent"])
def test_autostart_respects_external_proxy_env_without_disclosing_values(monkeypatch, isolated_startup, source):
    value = "http://private-value@127.0.0.1:7890"
    if source == "process":
        local_proxy.os.environ["HTTPS_PROXY"] = value
    else:
        monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict",
                            lambda key: value if key == "HTTPS_PROXY" else None)
    result = local_proxy.auto_start_local_ai_proxy_if_enabled()
    assert "HTTPS_PROXY" in result and "跳过自启" in result and "private-value" not in result


def test_startup_needs_complete_ownership_for_same_windows_endpoint(isolated_startup):
    state, settings = isolated_startup
    settings.update(local_proxy._windows_system_proxy_expected_values(17897))
    assert local_proxy._automatic_proxy_conflict(state, 17897, starting=True) == ""
    state.clear()
    assert "跳过自启" in local_proxy.auto_start_local_ai_proxy_if_enabled()


def test_repair_preserves_an_explicit_process_proxy(monkeypatch, isolated_startup):
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    expected = local_proxy._local_proxy_env_values(17897)
    monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict", expected.get)
    local_proxy.os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7897"
    assert "未覆盖" in local_proxy.reconcile_running_local_ai_proxy_settings()
    assert local_proxy.os.environ["HTTPS_PROXY"] == "http://127.0.0.1:7897"


@pytest.mark.parametrize("source", ["process", "persistent"])
def test_running_repair_rechecks_external_proxy_after_broadcast(monkeypatch, isolated_startup, source):
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    registry = local_proxy._local_proxy_env_values(17897)
    registry.pop("NO_PROXY")
    monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict", registry.get)
    target = local_proxy.os.environ if source == "process" else registry
    external = "http://127.0.0.1:7897"

    def write(updates, *, expected_values):
        assert expected_values == {"NO_PROXY": None}
        registry.update(updates)
        target["ALL_PROXY"] = external
        return local_proxy.persistent_env.EnvWriteResult("test", list(updates))

    monkeypatch.setattr(local_proxy.persistent_env, "set_local_user_env", write)
    message = local_proxy.reconcile_running_local_ai_proxy_settings()
    assert "ALL_PROXY" in message and external not in message
    assert target["ALL_PROXY"] == external
    assert "HTTPS_PROXY" not in local_proxy.os.environ


@pytest.mark.parametrize("source", ["process", "persistent"])
@pytest.mark.parametrize("changed", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"])
def test_repair_never_shadows_an_external_proxy_with_a_missing_alias(
    monkeypatch, isolated_startup, source, changed,
):
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    value = "http://private-value@127.0.0.1:7897"
    user_env = {"API_SWITCHER_AI_PROXY_URL": "http://127.0.0.1:17897"}
    monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict", user_env.get)
    if source == "process":
        local_proxy.os.environ[changed] = value
    else:
        user_env[changed] = value
    before = dict(local_proxy.os.environ)
    message = local_proxy.reconcile_running_local_ai_proxy_settings()
    assert "未自动补写" in message and changed in message and "private-value" not in message
    assert local_proxy.os.environ == before


@pytest.mark.parametrize("settings", [
    {"http.proxy": "http://private-value@127.0.0.1:7897"},
    {"http.proxySupport": "off"},
    {"terminal.integrated.env.windows": {"HTTPS_PROXY": "http://private-value@127.0.0.1:7897"}},
    {"terminal.integrated.env.windows": {"all_proxy": "http://private-value@127.0.0.1:7897"}},
])
def test_automatic_actions_preserve_independent_vscode_proxy(monkeypatch, isolated_startup, settings):
    monkeypatch.setattr(local_proxy.vscode_parser, "read_vscode_settings", lambda: settings)
    result = local_proxy.auto_start_local_ai_proxy_if_enabled()
    assert "VS Code" in result and "跳过自启" in result and "private-value" not in result
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    assert "未自动补写" in local_proxy.reconcile_running_local_ai_proxy_settings()
    assert not set(remote_proxy.PROXY_ENV_KEYS).intersection(local_proxy.os.environ)


def test_vscode_proxy_check_requires_ownership_for_same_endpoint(monkeypatch, isolated_startup):
    state, _settings = isolated_startup
    editor, _ = local_proxy._apply_local_vscode_proxy_settings({}, 17897)
    monkeypatch.setattr(local_proxy.vscode_parser, "read_vscode_settings", lambda: editor)
    assert local_proxy._automatic_proxy_conflict(state, 17897, starting=True) == ""
    state.clear()
    assert "跳过自启" in local_proxy.auto_start_local_ai_proxy_if_enabled()


@pytest.mark.parametrize("external", ["http://127.0.0.1:7897", None])
def test_restore_does_not_disable_an_external_vscode_proxy(external):
    settings = {"http.proxySupport": "off"}
    previous = local_proxy._capture_vscode_proxy_state(settings)
    editor, _ = local_proxy._apply_local_vscode_proxy_settings(settings, 17897)
    if external is None:
        editor.pop("http.proxy")
    else:
        editor["http.proxy"] = external
    restored, changed = local_proxy._restore_vscode_proxy_settings(editor, previous, 17897)
    assert changed and "terminal.integrated.env.windows" not in restored
    assert restored.get("http.proxy") == external
    assert restored["http.proxySupport"] == "override"


def test_reused_port_does_not_allow_automatic_takeover_or_restore(monkeypatch, isolated_startup):
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    assert "跳过自启" in local_proxy.auto_start_local_ai_proxy_if_enabled()
    assert "保留代理设置" in local_proxy.stop_local_ai_proxy()


def test_failed_stop_keeps_ownership_and_settings(monkeypatch, isolated_startup):
    local_proxy.LOCAL_PROXY_PID_PATH.write_text("1234", encoding="ascii")
    monkeypatch.setattr(local_proxy, "_is_pid_running", lambda _pid: True)
    monkeypatch.setattr(local_proxy, "_is_managed_mihomo_pid", lambda *_a, **_kw: True)
    monkeypatch.setattr(local_proxy.os, "kill", lambda *_: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(RuntimeError, match="仍在运行"):
        local_proxy.stop_local_ai_proxy()
    assert local_proxy._read_pid() == 1234


@pytest.mark.parametrize("claim_at", ["core", "env", "editor"])
def test_autostart_loses_race_to_external_proxy(monkeypatch, tmp_path, isolated_startup, claim_at):
    original, settings = isolated_startup
    states = []
    cleaned = []
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(local_proxy, "_ensure_local_dirs", lambda: None)
    monkeypatch.setattr(local_proxy, "_ensure_mihomo_binary", lambda: tmp_path / "mihomo.exe")
    monkeypatch.setattr(local_proxy, "_select_local_mixed_port", lambda _port: 17897)
    monkeypatch.setattr(local_proxy, "_capture_previous_env", lambda: {})
    editor = {}
    monkeypatch.setattr(local_proxy.vscode_parser, "read_vscode_settings", lambda: dict(editor))
    monkeypatch.setattr(local_proxy, "_capture_windows_system_proxy_state", lambda: {})
    monkeypatch.setattr(local_proxy, "_build_local_mihomo_config", lambda *_a, **_kw: "proxies: []")
    monkeypatch.setattr(local_proxy, "_read_pid", lambda: 1234)
    monkeypatch.setattr(local_proxy, "_save_state", lambda value: states.append(dict(value)))
    def claim(stage):
        if stage == claim_at:
            if stage == "env":
                editor["http.proxy"] = "http://127.0.0.1:7897"
            else:
                settings.update(ProxyEnable=1, ProxyServer="127.0.0.1:7897")

    def write_editor(updated):
        assert claim_at == "editor", "automatic startup overwrote an external editor proxy"
        editor.update(updated)
        claim("editor")

    restored = []
    monkeypatch.setattr(local_proxy, "_start_local_mihomo", lambda *_: claim("core"))
    monkeypatch.setattr(local_proxy, "_apply_local_env", lambda _port: claim("env"))
    monkeypatch.setattr(local_proxy.vscode_parser, "write_vscode_settings", write_editor)
    monkeypatch.setattr(local_proxy, "_apply_windows_system_proxy", lambda *_: pytest.fail("proxy takeover"))
    monkeypatch.setattr(local_proxy, "_restore_managed_settings", lambda state, _port: restored.append(state) or [])
    monkeypatch.setattr(local_proxy, "_cleanup_managed_process", lambda *_: cleaned.append(True))
    with pytest.raises(RuntimeError, match="中止本机代理自启"):
        local_proxy.install_local_ai_proxy("{ name: test, type: http, server: test.invalid, port: 443 }",
                                           _automatic=True)
    assert cleaned == [True]
    if claim_at == "env":
        assert editor == {"http.proxy": "http://127.0.0.1:7897"}
        assert len(restored) == 1 and "previous_env" in restored[0]
        assert "previous_system_proxy" not in restored[0] and "previous_vscode" not in restored[0]
        return
    assert settings["ProxyServer"] == "127.0.0.1:7897"
    if claim_at == "core":
        assert states[-1] == original and not restored
    else:
        assert len(restored) == 1 and "previous_system_proxy" not in restored[0]
        assert "previous_env" in restored[0] and "previous_vscode" in restored[0]


def test_reconcile_never_writes_without_complete_ownership(monkeypatch):
    writes = []
    monkeypatch.setattr(local_proxy.os, "name", "nt", raising=False)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: {"mixed_port": 17897})
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: True)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: True)
    monkeypatch.setattr(
        local_proxy.persistent_env,
        "set_local_user_env",
        lambda updates: writes.append(dict(updates)),
    )

    message = local_proxy.reconcile_running_local_ai_proxy_settings()

    assert writes == []
    assert "所有权记录" in message


def test_startup_reconcile_restores_settings_owned_by_dead_proxy(monkeypatch, tmp_path):
    state = _managed_state()
    state["previous_env"] = {}
    state["previous_vscode"] = {}
    state["previous_system_proxy"] = {}
    pid_path = tmp_path / "mihomo.pid"
    pid_path.write_text("1234", encoding="utf-8")
    restores = []
    saved_states = []
    monkeypatch.setattr(local_proxy.os, "name", "nt", raising=False)
    monkeypatch.setattr(local_proxy, "LOCAL_PROXY_PID_PATH", pid_path)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: dict(state))
    monkeypatch.setattr(local_proxy, "_managed_local_proxy_is_running", lambda _state: False)
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: False)
    monkeypatch.setattr(
        local_proxy,
        "_restore_managed_settings",
        lambda value, port: restores.append((dict(value), port)) or [],
    )
    monkeypatch.setattr(local_proxy, "_save_state", lambda value: saved_states.append(dict(value)))

    message = local_proxy.reconcile_local_ai_proxy_startup_settings()

    assert restores == [(state, 17897)]
    assert saved_states == [{}]
    assert not pid_path.exists()
    assert "已自动恢复" in message
    assert "已打开的终端需重开" in message


def test_restore_env_drops_stale_process_value_after_persistent_value_changed(
    monkeypatch,
):
    expected = local_proxy._local_proxy_env_values(17897)
    process_env = dict(expected)
    persistent = dict(expected)
    persistent["HTTPS_PROXY"] = None
    persistent["HTTP_PROXY"] = "http://127.0.0.1:19000"
    writes = []
    deletes = []
    monkeypatch.setattr(local_proxy.os, "environ", process_env)
    monkeypatch.setattr(
        local_proxy.persistent_env,
        "_local_user_env_value_strict",
        lambda name: persistent[name],
    )
    monkeypatch.setattr(
        local_proxy.persistent_env,
        "set_local_user_env",
        lambda updates, **_kw: writes.append(dict(updates)),
    )
    monkeypatch.setattr(
        local_proxy.persistent_env,
        "delete_local_user_env",
        lambda names, **_kw: deletes.append(tuple(names)),
    )

    local_proxy._restore_local_env(
        {
            "previous_env": {
                key: {"exists": False, "value": ""}
                for key in remote_proxy.PROXY_ENV_KEYS
            }
        },
        17897,
    )

    assert "HTTPS_PROXY" not in process_env
    assert process_env["HTTP_PROXY"] == "http://127.0.0.1:19000"
    assert "HTTPS_PROXY" not in {name for batch in deletes for name in batch}
    assert not any("HTTP_PROXY" in update for update in writes)


@pytest.mark.parametrize("race", ["open", "after_first_write", "field", "none"])
def test_wininet_restore_rechecks_ownership_at_write_time(monkeypatch, race):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import sys

    current = local_proxy._windows_system_proxy_expected_values(17897)
    external = "127.0.0.1:7897"
    writes = []
    notified = []

    def take_over():
        current.update(ProxyEnable=1, ProxyServer=external, ProxyOverride="external")

    def open_key(*_args):
        if race == "open":
            take_over()
        if race == "field":
            current["ProxyOverride"] = "user-choice"
        return nullcontext()

    def record(_key, name, _reserved, _kind, value):
        assert current.get("ProxyServer") != external, "wrote after another program took over"
        writes.append(name)
        current[name] = value
        if race == "after_first_write" and len(writes) == 1:
            take_over()

    fake = SimpleNamespace(
        HKEY_CURRENT_USER=0, KEY_SET_VALUE=1, REG_DWORD=4, REG_SZ=1,
        CreateKeyEx=open_key, SetValueEx=record,
        DeleteValue=lambda key, name: record(key, name, 0, 0, None),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(local_proxy, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(local_proxy, "_read_windows_system_proxy_value", lambda name: (True, current[name], 1))
    monkeypatch.setattr(local_proxy, "_notify_windows_proxy_change", lambda: notified.append(True))
    previous = {"ProxyEnable": {"exists": True, "value": 0}}
    local_proxy._restore_windows_system_proxy({"previous_system_proxy": previous}, 17897)
    if race in {"open", "after_first_write"}:
        assert current["ProxyEnable"] == 1 and current["ProxyServer"] == external
        assert current["ProxyOverride"] == "external"
        assert len(writes) == (0 if race == "open" else 1)
    else:
        assert current["ProxyEnable"] == 0 and current["ProxyServer"] is None
        assert writes[-1] == "ProxyServer"
        if race == "field":
            assert current["ProxyOverride"] == "user-choice"
    assert notified == ([True] if writes else [])


@pytest.mark.parametrize("switch_during_broadcast", [False, True])
def test_restore_user_env_never_replaces_a_newer_process_proxy(monkeypatch, switch_during_broadcast):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import sys

    old = "http://127.0.0.1:17897"
    external = "http://127.0.0.1:7897"
    previous = "http://127.0.0.1:8999"
    process = {"HTTP_PROXY": external, "HTTPS_PROXY": external, "ALL_PROXY": old}
    registry = {"HTTP_PROXY": old, "HTTPS_PROXY": old, "ALL_PROXY": old}
    fake_os = SimpleNamespace(name="nt", environ=process)
    fake = SimpleNamespace(
        HKEY_CURRENT_USER=0, KEY_SET_VALUE=1, REG_SZ=1, REG_EXPAND_SZ=2,
        CreateKeyEx=lambda *_args: nullcontext(),
        SetValueEx=lambda _k, name, _r, _t, value: registry.update({name: value}),
        DeleteValue=lambda _k, name: registry.pop(name, None),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(local_proxy, "os", fake_os)
    monkeypatch.setattr(local_proxy.persistent_env, "os", fake_os)
    monkeypatch.setattr(local_proxy.persistent_env, "_local_user_env_value_strict", registry.get)
    broadcasts = []

    def broadcast():
        if switch_during_broadcast and not broadcasts:
            registry.update(HTTPS_PROXY=external, ALL_PROXY=external)
        broadcasts.append(dict(process))

    monkeypatch.setattr(local_proxy.persistent_env, "_broadcast_windows_environment_change", broadcast)
    local_proxy._restore_local_env(
        {"previous_env": {"HTTP_PROXY": {"exists": True, "value": previous}}}, 17897,
    )
    extra = {"ALL_PROXY": external} if switch_during_broadcast else {}
    assert registry == ({"HTTP_PROXY": previous, "HTTPS_PROXY": external, **extra}
                        if switch_during_broadcast else {"HTTP_PROXY": previous})
    assert process == {"HTTP_PROXY": external, "HTTPS_PROXY": external, **extra}
    assert len(broadcasts) == (1 if switch_during_broadcast else 2)
    assert all(p.get("HTTP_PROXY") == p.get("HTTPS_PROXY") == external for p in broadcasts)

    # Ordinary, explicit changes still update both views.
    local_proxy.persistent_env.set_local_user_env({"HTTP_PROXY": previous})
    local_proxy.persistent_env.delete_local_user_env(["HTTPS_PROXY"])
    assert process == registry == {"HTTP_PROXY": previous, **extra}


@pytest.mark.parametrize(("managed", "listening"), [(True, False), (False, True)])
def test_startup_reconcile_preserves_settings_while_process_or_port_exists(
    monkeypatch,
    managed,
    listening,
):
    monkeypatch.setattr(local_proxy.os, "name", "nt", raising=False)
    monkeypatch.setattr(local_proxy, "_load_state", lambda: _managed_state())
    monkeypatch.setattr(
        local_proxy,
        "_managed_local_proxy_is_running",
        lambda _state: managed,
    )
    monkeypatch.setattr(local_proxy, "_is_port_listening", lambda _port: listening)
    monkeypatch.setattr(
        local_proxy,
        "_restore_managed_settings",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must preserve settings")),
    )

    message = local_proxy.reconcile_local_ai_proxy_startup_settings()

    assert "未自动改动" in message


def test_app_startup_reconciles_live_proxy_even_when_autostart_is_off(monkeypatch):
    from ui import app as app_module

    events = []

    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    class DummyApp:
        _exit_requested = False

        def _run_on_ui_thread(self, callback):
            callback()

        def _set_app_status(self, message):
            events.append(("status", message))

        def _refresh_loaded_tab(self, name):
            events.append(("refresh", name))

    monkeypatch.setattr(app_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(
        local_proxy,
        "reconcile_local_ai_proxy_startup_settings",
        lambda: "repaired",
    )
    monkeypatch.setattr(local_proxy, "local_proxy_start_on_login_enabled", lambda: False)
    monkeypatch.setattr(
        local_proxy,
        "auto_start_local_ai_proxy_if_enabled",
        lambda: (_ for _ in ()).throw(AssertionError("autostart must remain off")),
    )

    app_module.App._auto_start_local_proxy(DummyApp())

    assert ("status", "repaired") in events
    assert ("refresh", "_local_proxy_tab") in events


def test_app_watchdog_restores_dead_owned_proxy_and_reschedules(monkeypatch):
    from ui import app as app_module

    events = []

    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    class DummyApp:
        _exit_requested = False
        _local_proxy_watchdog_after_id = "expired"
        _local_proxy_watchdog_running = False

        def _run_on_ui_thread(self, callback):
            callback()

        def _set_app_status(self, message):
            events.append(("status", message))

        def _refresh_loaded_tab(self, name):
            events.append(("refresh", name))

        def _schedule_local_proxy_watchdog(self):
            events.append(("reschedule", True))

    monkeypatch.setattr(app_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(
        local_proxy,
        "reconcile_local_ai_proxy_startup_settings",
        lambda: "检测到本工具上次代理已退出，已自动恢复本机设置",
    )

    app_module.App._run_local_proxy_watchdog(DummyApp())

    assert ("status", "检测到本工具上次代理已退出，已自动恢复本机设置") in events
    assert ("refresh", "_local_proxy_tab") in events
    assert ("reschedule", True) in events
