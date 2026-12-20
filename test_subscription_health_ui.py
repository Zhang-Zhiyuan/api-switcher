"""Saved-only status, independent timer/apply feedback, and no network or native Tk."""
from types import SimpleNamespace

import pytest

from core import remote_proxy, subscription_auto_refresh as worker
from test_subscription_auto_refresh import InlineThread, timer as _timer_fixture
from ui import subscription_health as health
from ui.dialogs import feedback_detail_dialog


timer = _timer_fixture
URL = "https://example.invalid/synthetic-only?token=secret-placeholder"
NOW = 1800000000


@pytest.mark.parametrize("usage,text,warn", [
    ({}, "", False),
    (dict(total=0, expire=0), "", False),
    (dict(total=1024, download=999), "总量 1 KiB", False),
    (dict(upload=0, download=1536), "已用 1.5 KiB", False),
    (dict(total=100, upload=0, download=89), "剩余 11 B / 100 B", False),
    (dict(total=100, upload=1, download=89), "剩余 10 B / 100 B", True),
    (dict(total=1024, upload=999, download=100), "流量已用尽", True),
    (dict(total=0, upload=0, download=0), "已用 0 B", False),
])
def test_meaningful_quota_only(usage, text, warn):
    assert health.usage_text(usage, now=NOW) == (text, warn)


@pytest.mark.parametrize("offset,warning", [(0, True), (-60, True), (259200, True), (259201, False)])
def test_expiry_warning(offset, warning):
    text, warn = health.usage_text(dict(expire=NOW + offset), now=NOW)
    assert "到期" in text and warn is warning
    assert ("已到期" in text) == (offset <= 0)


def report(profiles, statuses, **changes):
    options = dict(scope="ssh", enabled=True, interval=30, server_count=2, running=False, deadline=123, now=NOW)
    return health.status_report(profiles, statuses, **{**options, **changes})


def test_report_redacts_links_and_distinguishes_retry_types():
    profiles = [dict(id="a", name=URL, active=True, url=URL, saved_path="subscription-old.yaml"),
                dict(id="b", url=URL, name="合成备用"), dict(id="c", url=URL),
                dict(id="d", name="本地", saved_path="import.yaml")]
    text, severity = report(profiles, {
        "a": dict(apply_failures=1, apply_retry_seconds=0),
        "b": dict(fetch_retry_seconds=61),
    })
    assert severity == "warning"
    assert "已保存 2 台" in text and "下次定时检查" in text
    assert "下载失败 · 最快 2 分钟后重试" in text
    assert "1 个目标应用失败 · 已到重试时间" in text
    assert "旧链接缓存" in text and "本地导入" in text
    assert text.count("不在本页定时范围内") == 1
    assert "synthetic-only" not in text and "secret-placeholder" not in text
    assert "example.invalid" not in text and "subscription-old" not in text


@pytest.mark.parametrize("options,status,expected,level", [
    (dict(enabled=False), {}, "定时刷新已关闭", "info"),
    (dict(server_count=0), {}, "未保存定时目标", "warning"),
    (dict(running=True), {}, "正在定时检查", "info"),
    (dict(deadline=None), {}, "尚未安排", "warning"),
    (dict(scope="local"), None, "未能核对", "warning"),
    ({}, {"a": dict(fetching=True)}, "正在下载", "info"),
    ({}, {"a": dict(applied_targets=2, targets=2)}, "上次任务确认应用 2/2", "info"),
])
def test_status_summary(options, status, expected, level):
    text, severity = report([dict(id="a", url=URL)], status, **options)
    assert severity == level and expected in text
    if not options.get("enabled", True):
        assert "不在本页定时范围内" not in text


def test_compact_cache_line():
    result = SimpleNamespace(url=URL, nodes=(1,), last_fetched_at="2026-04-12T11:55:04", not_modified=True,
                             subscription_usage=dict(upload=0, download=92, total=100))
    text, severity = health.saved_cache_feedback(result)
    assert "内容未变" in text and "剩余 8 B" in text and severity == "warning"
    result.saved_path = "subscription-old.yaml"
    assert "旧链接缓存" in health.saved_cache_feedback(result)[0]
    assert health.cache_feedback("继续使用", None, "warning") == ("继续使用", "warning")


def test_timer_deadline_matches_installed_timer_and_survives_failed_replacement(timer):
    before = health.time.monotonic()
    timer.schedule(delay_seconds=15)
    attr = timer.prefix + "periodic_update_deadline"
    deadline = getattr(timer.tab, attr)
    assert before + 15 <= deadline <= health.time.monotonic() + 15
    timer.tab.after = lambda *args: (_ for _ in ()).throw(RuntimeError("stopped"))
    with pytest.raises(RuntimeError):
        timer.schedule()
    assert getattr(timer.tab, attr) == deadline
    cancel = timer.tab._cancel_periodic_update if timer.kind == "local" else timer.tab._cancel_proxy_periodic_update
    cancel()
    assert getattr(timer.tab, attr) is None and not timer.calls.after


@pytest.mark.parametrize("failed,dirty", [(False, False), (True, False), (False, True)])
def test_saved_result_updates_only_clean_current_editor(timer, monkeypatch, failed, dirty):
    calls = []
    timer.calls.dirty = dirty
    setter = "_set_cache_status" if timer.kind == "local" else "_set_proxy_cache_status"
    setattr(timer.tab, setter, lambda *args: calls.append(args))
    result = SimpleNamespace(url=URL, nodes=("a",), subscription_usage=dict(total=1024),
                             last_fetched_at="2026-04-12T11:55:04")
    steps = [dict(stage="download", profile_id="a" if failed else "b", outcome="failed")]
    monkeypatch.setattr(worker, "refresh_saved_subscriptions", lambda *_a, **_k: dict(results={"a": result}, steps=steps))
    timer.start()
    if dirty:
        assert not calls
        return
    [(message, severity)] = calls
    assert "总量 1 KiB" in message and "04-12 11:55" in message
    assert ("拉取失败" in message) == failed and (severity == "warning") == failed


@pytest.mark.parametrize("case", ["ok", "destroyed", "error"])
def test_snapshot_uses_saved_targets_and_returns_via_ui_thread(timer, monkeypatch, case):
    callbacks, dialogs, scopes = [], [], []
    tab = timer.tab
    timer.schedule()
    tab._run_on_ui_thread = callbacks.append
    tab.winfo_exists = lambda: True
    tab.winfo_toplevel = lambda: tab
    monkeypatch.setattr(health, "threading", SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(feedback_detail_dialog, "FeedbackDetailDialog", lambda *args: dialogs.append(args))

    def read():
        if case == "error":
            raise OSError(URL)
        return {"profiles": {}}

    monkeypatch.setattr(remote_proxy, "load_proxy_subscription_state", read)
    monkeypatch.setattr(worker, "saved_refresh_health", lambda _state, scope, **kw: scopes.append((scope, kw)) or {})
    health.show_subscription_health(tab, timer.kind)
    health.show_subscription_health(tab, timer.kind)
    assert not dialogs and len(callbacks) == 1
    tab._destroyed = case == "destroyed"
    callbacks[0]()
    assert not tab._reading_subscription_health
    if case == "destroyed":
        assert not dialogs
    elif case == "error":
        assert dialogs[0][2] == "error" and "secret-placeholder" not in dialogs[0][1]
    else:
        targets = ("confirmed",) if timer.kind == "ssh" else ()
        assert scopes == [(timer.kind, dict(server_names=targets, interval_seconds=1800))]
        assert "下次定时检查" in dialogs[0][1]
