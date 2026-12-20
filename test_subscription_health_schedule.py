"""Synthetic saved profiles and a fake monotonic clock only."""
import copy

import pytest

from core import local_proxy, proxy_routing, remote_proxy, subscription_auto_refresh as worker
from core.proxy_update_result import update_result
from core.subscription_refresh_schedule import SubscriptionRefreshSchedule
from test_subscription_refresh_integration import scenario as _scenario


scenario = _scenario


def health(case, scope="local", servers=("server",), interval=1800):
    return worker.saved_refresh_health(case.state, scope, server_names=servers,
                                       interval_seconds=interval, schedule=case.schedule)


def test_health_reads_saved_online_bindings_only_and_never_reserves_or_downloads(scenario, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("health should only consult saved routing metadata and the clock")

    for attr in ("load_proxy_subscription_state", "fetch_proxy_subscription",
                 "load_cached_proxy_subscription", "_connect_ssh"):
        monkeypatch.setattr(remote_proxy, attr, forbidden)
    scenario.state["profiles"].update(other={"url": "https://user:secret@example.test"},
                                      file={"source_path": "synthetic.yaml"})
    scenario.routes["local"] = {"service_profile_bindings": {"claude": "file"}}
    scenario.routes["server"] = {"service_profile_bindings": {"youtube": "other"}}
    before = copy.deepcopy(scenario.state)
    assert set(health(scenario)) == {"a"}
    ssh = health(scenario, "ssh", ("server", "server"))
    assert set(ssh) == {"a", "other"} and "secret" not in str(ssh)
    assert health(scenario, "ssh", ()) == {}
    assert len(scenario.schedule) == 0 and not scenario.events
    assert scenario.state == before
    with pytest.raises(ValueError):
        health(scenario, "bad")


def test_unreadable_metadata_is_not_a_healthy_scope(scenario, monkeypatch):
    def broken(*args):
        raise OSError("synthetic unreadable metadata")

    monkeypatch.setattr(proxy_routing, "load_ssh_routes", broken)
    monkeypatch.setattr(local_proxy, "_load_local_proxy_routing_preferences_strict", broken)
    for scope in ("local", "ssh"):
        with pytest.raises(OSError):
            health(scenario, scope)


def test_manual_commit_hides_previous_download_and_apply_backoff(scenario):
    scenario.state["profiles"]["a"]["cache_revision"] = "scheduled"
    scenario.outcomes["local"] = update_result("held", "retained", warning=True, retryable=True)
    scenario.run(period=300)
    scenario.clock.now = 300
    scenario.failures.add("a")
    scenario.run(period=300)
    scenario.clock.now = 300.9
    item = health(scenario, interval=300)["a"]
    assert item["fetch_retry_seconds"] == 60 and item["apply_retry_seconds"] == 120
    assert item["apply_failures"] == 1
    # A slower consumer's next eligible fetch can be later than the shared retry.
    assert health(scenario, "ssh")["a"]["fetch_retry_seconds"] == 1500
    scenario.clock.now = 421
    item = health(scenario, interval=300)["a"]
    assert item["fetch_retry_seconds"] == item["apply_retry_seconds"] == 0
    scenario.state["profiles"]["a"]["cache_revision"] = "manual"
    assert health(scenario)["a"] == {"fetching": False, "apply_failures": 0}


def test_retry_scope_and_earliest_per_consumer_deadline(scenario):
    scenario.state["profiles"]["b"]["cache_revision"] = "download"
    scenario.run()
    scenario.routes["second"] = scenario.routes["third"] = scenario.routes["server"]
    bad = update_result("failed", "failed", retryable=True, warning=True)
    scenario.outcomes.update(server=bad, second=bad)
    scenario.run("ssh")
    scenario.clock.now = 10
    names = ("second", "third", "server")
    worker.refresh_saved_subscriptions("ssh", server_names=names, schedule=scenario.schedule,
                                       interval_seconds=1800)
    assert health(scenario, "ssh", names)["b"] == {
        "fetching": False, "apply_retry_seconds": 50, "apply_failures": 2,
        "applied_targets": 1, "targets": 3,
    }
    assert health(scenario, "ssh", ("second",))["b"]["apply_retry_seconds"] == 60
    assert health(scenario)["b"]["applied_targets"] == 1
    scenario.routes["server"] = {**scenario.routes["server"], "service_node_pools": {"youtube": ["x"]}}
    assert health(scenario, "ssh")["b"] == {"fetching": False, "apply_failures": 0}


def test_inflight_read_does_not_change_reservations_or_lru(scenario, monkeypatch):
    schedule = scenario.schedule
    scenario.run()
    scenario.run("ssh")
    scenario.clock.now = 1800
    key = worker._schedule_key("a", scenario.state["profiles"]["a"], False)
    token = schedule.begin(key, "another", 1800).token
    before = copy.deepcopy(schedule._sources)
    assert health(scenario)["a"]["fetching"]
    assert health(scenario, "ssh")["a"]["fetching"]
    monkeypatch.setattr(local_proxy, "local_proxy_subscription_direct_fallback_allowed", lambda: True)
    assert not health(scenario)["a"]["fetching"]
    scenario.state["profiles"]["a"]["source_revision"] = "changed"
    monkeypatch.setattr(local_proxy, "local_proxy_subscription_direct_fallback_allowed", lambda: False)
    assert not health(scenario)["a"]["fetching"]
    assert schedule._sources == before and schedule.cancel(token)


def test_new_manual_cache_does_not_inherit_old_success_or_expose_scheduler_tokens():
    schedule = SubscriptionRefreshSchedule(clock=lambda: 0)
    token = schedule.begin("profile", "local", 300).token
    version = schedule.finish_success(token, "content", cache_tag="before")
    schedule.mark_applied("profile", "local", "content", version=version)
    assert schedule.health("profile", ["local"], 300, cache_tag="before")["applied_targets"] == 1
    assert schedule.health("profile", ["local"], 300, cache_tag="after") == {
        "fetching": False, "apply_failures": 0,
    }


def test_new_download_needs_a_fresh_ack_even_for_identical_nodes(scenario):
    profile = scenario.state["profiles"]["a"]
    profile["cache_revision"] = "first"
    scenario.run("ssh", period=1800)
    assert health(scenario, "ssh")["a"]["applied_targets"] == 1
    scenario.clock.now = 300
    profile["cache_revision"] = "second"
    scenario.outcomes["local"] = update_result("skipped", "skipped", warning=True)
    scenario.run("local", period=300)
    # The Win download did not confirm SSH application. A skipped application
    # is neither a failure nor a confirmation on the local side.
    for scope in ("local", "ssh"):
        assert health(scenario, scope)["a"] == {"fetching": False, "apply_failures": 0}
