"""No-network checks for failed queue submissions and obsolete completions."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core import remote_proxy, subscription_auto_refresh as worker
from test_subscription_auto_refresh import InlineThread, timer as _timer
from test_subscription_refresh_parallel import batch as _batch

timer = _timer
batch = _batch


def test_submit_failure_after_enqueue_cannot_start_an_orphan_download(monkeypatch, batch):
    class LateFailure(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            if not getattr(self, "failed", False):
                self.failed = True
                raise RuntimeError("synthetic worker creation failure")
            return future

    monkeypatch.setattr(worker, "ThreadPoolExecutor", LateFailure)
    result = batch.run()
    assert result["errors"] and set(result["results"]) == set("bcd")
    assert sorted(batch.fetches) == list("bcd") and "a" not in batch.cache
    assert all(state.reservation is None for state in batch.schedule._sources.values())


def test_interrupted_coordinator_does_not_leave_downloads_busy(monkeypatch, batch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic interrupted wait")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "wait", fail)
        with pytest.raises(RuntimeError, match="interrupted wait"):
            batch.run()
    assert all(state.reservation is None for state in batch.schedule._sources.values())
    assert set(batch.run()["results"]) == set("abcd")


def test_manual_cache_commit_while_waiting_for_download_slot_wins(monkeypatch, batch):
    def fetch(url, **kwargs):
        if kwargs["profile_id"] in {"a", "b"}:
            batch.state["profiles"]["c"]["cache_revision"] = "manual"
        return batch.fetch(url, **kwargs)

    monkeypatch.setattr(remote_proxy, "fetch_proxy_subscription", fetch)
    result = batch.run()
    assert sorted(batch.fetches) == list("abd")
    assert result["errors"] and set(result["results"]) == set("abd")


@pytest.mark.parametrize("replacement", [("replacement",), ()])
def test_changed_cache_without_url_change_does_not_reach_ui_or_runtime(batch, replacement):
    def replace_cache(event):
        if event["stage"] == "apply" and not event["completed"]:
            batch.cache["a"] = SimpleNamespace(nodes=replacement)

    result = batch.run(on_progress=replace_cache)
    assert result["errors"] and not batch.applications
    assert set(result["results"]) == set(result["result_sources"]) == set("bcd")


def test_same_url_refresh_after_apply_does_not_relabel_old_nodes(batch):
    def replace_cache(event):
        if event["stage"] == "apply" and event["completed"]:
            batch.state["profiles"]["a"]["cache_revision"] = "newer"

    result = batch.run(on_progress=replace_cache)
    assert result["errors"] and set(result["results"]) == set("bcd")
    assert result["retryable"] and result["next_delay_seconds"] <= 60


@pytest.mark.parametrize("scheduled", [True, False])
def test_same_url_committed_again_before_coordinator_collects_future(monkeypatch, batch, scheduled):
    def fetch(url, **kwargs):
        result = batch.fetch(url, **kwargs)
        if kwargs["profile_id"] == "a":
            result.committed_cache_revision = "background"
            batch.state["profiles"]["a"]["cache_revision"] = "manual"
        return result

    monkeypatch.setattr(remote_proxy, "fetch_proxy_subscription", fetch)
    result = batch.run() if scheduled else worker.refresh_saved_subscriptions("local")
    assert result["errors"]
    assert set(result["results"]) == set(result["result_sources"]) == set("bcd")


def test_current_download_can_change_its_own_cache_revision(monkeypatch, batch):
    def fetch(url, **kwargs):
        batch.state["profiles"][kwargs["profile_id"]]["cache_revision"] = "new"
        return batch.fetch(url, **kwargs)

    monkeypatch.setattr(remote_proxy, "fetch_proxy_subscription", fetch)
    result = batch.run()
    assert not result["errors"] and set(result["results"]) == set("abcd")
    assert result["result_sources"] == {
        key: worker.subscription_source_identity(key, profile)
        for key, profile in batch.state["profiles"].items()
    }


def deferred(timer):
    pending = []

    class Deferred(InlineThread):
        def start(self):
            pending.append(self.target)

    timer.start(Deferred)
    return pending.pop(), timer.calls.after.pop(getattr(timer.tab, timer.prefix + "periodic_update_poll_after_id"))


def test_newer_same_url_download_wins_while_timer_result_queued(monkeypatch, timer):
    profile = {"url": "https://a.example/sub", "cache_revision": "old"}
    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", lambda: {"profiles": {"a": profile}})
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_args, **_kwargs: {
        "results": {"a": SimpleNamespace(nodes=("old",))}, "errors": [], "steps": [],
        "result_sources": {"a": worker.subscription_source_identity("a", profile)},
        "next_delay_seconds": 7200,
    })
    run, poll = deferred(timer)
    run()
    profile["cache_revision"] = "new"
    poll()
    assert not timer.calls.nodes and timer.calls.delays[-1] == 60000
    assert timer.calls.status[-1][1] == "warning"


def test_duplicate_worker_and_old_poll_cannot_disrupt_next_timer(timer):
    run, poll = deferred(timer)
    run()
    run()
    poll()
    assert len(timer.calls.worker) == 1 and timer.calls.release == [True]
    next_run, next_poll = deferred(timer)
    attr = timer.prefix + "periodic_update_poll_after_id"
    expected = getattr(timer.tab, attr)
    poll()
    assert getattr(timer.tab, attr) == expected
    next_run()
    next_poll()
    assert timer.calls.release == [True, True] and timer.calls.busy == [True, False, True, False]


def test_repeated_inflight_poll_keeps_one_callback(timer):
    run, poll = deferred(timer)
    poll()
    poll()
    assert len(timer.calls.after) == 1
    run()
    timer.calls.after.pop(next(iter(timer.calls.after)))()
    assert timer.calls.busy == [True, False]


def test_worker_interrupted_before_result_still_finishes_ui(monkeypatch, timer):
    def interrupted(*args, **kwargs):
        raise SystemExit("synthetic background interruption")

    monkeypatch.setattr(worker, "refresh_saved_subscriptions", interrupted)
    run, poll = deferred(timer)
    with pytest.raises(SystemExit):
        run()
    poll()
    assert timer.calls.release == [True] and timer.calls.busy == [True, False]
    assert timer.calls.delays[-1] == 60000 and timer.calls.status[-1][1] == "warning"


def test_old_server_deadline_only_applies_to_its_confirmed_targets(monkeypatch, timer):
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_args, **_kwargs: {
        "results": {}, "steps": [], "next_delay_seconds": 1800,
    })
    run, poll = deferred(timer)
    run()
    timer.tab._proxy_periodic_update_servers = ("replacement",)
    poll()
    assert timer.calls.delays[-1] == (60000 if timer.kind == "ssh" else 1800000)


@pytest.mark.parametrize("broken", ["read_error", "empty"])
def test_bad_shared_cache_is_downloaded_again_on_retry(monkeypatch, batch, broken):
    batch.run("local")
    batch.fetches.clear()

    def read(profile):
        if profile["id"] == "a" and "a" not in batch.fetches:
            if broken == "read_error":
                raise PermissionError("synthetic unreadable cache")
            return SimpleNamespace(nodes=())
        return batch.cache[profile["id"]]

    monkeypatch.setattr(remote_proxy, "load_cached_proxy_subscription", read)
    first = batch.run("ssh")
    assert first["errors"] and first["next_delay_seconds"] == 60
    assert not batch.fetches and set(first["results"]) == set("bcd")
    batch.schedule._clock = lambda: 60.0
    retry = batch.run("ssh")
    assert batch.fetches == ["a"]
    assert not retry["errors"] and retry["downloaded_count"] == 1
    assert all(state.reservation is None for state in batch.schedule._sources.values())


def test_cancelled_download_does_not_count_as_accepted(batch, monkeypatch):
    finish = batch.schedule.finish_success

    def cancel_one(token, revision):
        if revision == worker._content_revision(SimpleNamespace(nodes=("a",))):
            batch.schedule.cancel(token)
        return finish(token, revision)

    monkeypatch.setattr(batch.schedule, "finish_success", cancel_one)
    result = batch.run()
    assert result["errors"] and set(result["results"]) == set("bcd")
    assert result["downloaded_count"] == 3
    assert all(state.reservation is None for state in batch.schedule._sources.values())


def test_failed_start_and_release_still_unlock_ui_and_schedule_retry(timer, monkeypatch):
    class BrokenThread(InlineThread):
        def start(self):
            raise RuntimeError("synthetic startup failure")

    def release():
        timer.calls.release.append(True)
        raise RuntimeError("synthetic release failure")

    monkeypatch.setattr(remote_proxy, "release_proxy_subscription_hot_update", release)
    timer.start(BrokenThread)
    assert timer.calls.release == [True] and timer.calls.busy == [True, False]
    assert not getattr(timer.tab, timer.prefix + "periodic_update_running")
    assert timer.calls.delays[-1] == 60000
    assert "synthetic startup failure" in timer.calls.status[-1][0]
    assert "synthetic release failure" in timer.calls.status[-1][0]
