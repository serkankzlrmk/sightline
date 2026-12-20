"""Shared upstream request budget (datasources/budget.py) and its alarms."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from datasources import budget


@pytest.fixture(autouse=True)
def state_file(tmp_path, monkeypatch):
    monkeypatch.setenv("UPSTREAM_BUDGET_ENABLED", "1")
    monkeypatch.setenv("SYNC_STATE_DB_PATH", str(tmp_path / "sync_state.db"))
    monkeypatch.delenv("UPSTREAM_BUDGET_LANE", raising=False)
    monkeypatch.setenv("UPSTREAM_BUDGET_HDX_PER_MINUTE", "10")
    monkeypatch.setenv("UPSTREAM_BUDGET_HDX_SYNC_SHARE", "0.6")
    return tmp_path / "sync_state.db"


def _alert_check():
    path = Path(__file__).resolve().parents[1] / "scripts" / "alert_check.py"
    spec = importlib.util.spec_from_file_location("alert_check_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unknown_upstream_and_disabled_budget_always_allow(monkeypatch):
    assert budget.try_acquire("nope") == (True, 0.0)
    monkeypatch.setenv("UPSTREAM_BUDGET_ENABLED", "0")
    for _ in range(50):
        assert budget.try_acquire("hdx")[0]


def test_per_minute_cap_is_shared_and_refuses_past_it():
    now = 1_000_000.0
    allowed = [budget.try_acquire("hdx", now=now + i * 0.01, lane_name="sync")[0] for i in range(9)]
    assert all(allowed)
    # Interactive still has a reserved slot; then the shared cap of 10 is spent.
    assert budget.try_acquire("hdx", now=now + 0.5, lane_name="interactive")[0]
    ok, retry_after = budget.try_acquire("hdx", now=now + 1, lane_name="interactive")
    assert not ok
    assert 0 < retry_after <= 60
    # The window rolls over after a minute.
    assert budget.try_acquire("hdx", now=now + 61, lane_name="interactive")[0]


def test_each_lane_keeps_its_reserved_share():
    now = 2_000_000.0
    # Sync alone: its 6 reserved slots plus spare capacity, minus one slot of
    # headroom kept for the interactive lane.
    results = [budget.try_acquire("hdx", now=now + i * 0.01, lane_name="sync")[0] for i in range(10)]
    assert results == [True] * 9 + [False]
    # The headroom slot is there for chat.
    assert budget.try_acquire("hdx", now=now + 1, lane_name="interactive")[0]
    assert not budget.try_acquire("hdx", now=now + 2, lane_name="interactive")[0]


def test_lane_context_and_env(monkeypatch):
    assert budget.current_lane() == "interactive"
    with budget.lane("sync"):
        assert budget.current_lane() == "sync"
    monkeypatch.setenv("UPSTREAM_BUDGET_LANE", "sync")
    assert budget.current_lane() == "sync"


def test_daily_cap(monkeypatch):
    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_PER_DAY", "3")
    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_PER_MINUTE", "0")
    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_SYNC_SHARE", "0")
    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_MODE", "enforce")
    now = 3_000_000.0
    results = [budget.try_acquire("reliefweb", now=now + i * 120, lane_name="interactive")[0] for i in range(4)]
    assert results == [True, True, True, False]


def test_acquire_waits_for_the_window(monkeypatch):
    clock = {"t": 4_000_000.0}
    for i in range(10):
        budget.try_acquire("hdx", now=clock["t"] + i * 0.01, lane_name="interactive")
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        clock["t"] += seconds

    assert budget.acquire("hdx", max_wait_s=70, sleep=sleep, clock=lambda: clock["t"])
    assert slept and slept[0] <= 60


def test_fail_open_when_state_file_is_unusable(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("SYNC_STATE_DB_PATH", str(blocker / "sub" / "state.db"))
    assert budget.try_acquire("hdx") == (True, 0.0)


def test_usage_reports_requests_refusals_and_429s():
    now = 5_000_000.0
    for i in range(11):
        budget.try_acquire("hdx", now=now + i * 0.01, lane_name="interactive")
    budget.record_rate_limited("hdx", now=now + 1)
    report = budget.usage(now=now + 2)
    hdx = report["upstreams"]["hdx"]
    assert sum(hdx["requests"].values()) == 9  # one slot of headroom stays for the sync lane
    assert hdx["denied"] == {"interactive": 2}
    assert sum(hdx["rate_limited"].values()) == 1


def test_upstream_for_url():
    assert budget.upstream_for_url("https://hapi.humdata.org/api/v2/x") == "hdx"
    assert budget.upstream_for_url("https://api.reliefweb.int/v2/reports") == "reliefweb"
    assert budget.upstream_for_url("https://example.org/") == ""


def test_retry_request_refuses_when_budget_is_spent(monkeypatch):
    import requests

    from reliefweb_api import reliefweb_utils

    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_PER_MINUTE", "1")
    monkeypatch.setenv("UPSTREAM_BUDGET_MAX_WAIT_S", "0")
    monkeypatch.setenv("UPSTREAM_BUDGET_RELIEFWEB_MODE", "enforce")
    calls: list[str] = []

    class Resp:
        status_code = 200

    monkeypatch.setattr(requests, "get", lambda url, **kw: calls.append(url) or Resp())
    reliefweb_utils.retry_request("get", "https://api.reliefweb.int/v2/reports")
    with pytest.raises(requests.exceptions.RequestException):
        reliefweb_utils.retry_request("get", "https://api.reliefweb.int/v2/reports")
    assert len(calls) == 1


def test_budget_alarms():
    alert_check = _alert_check()
    report = {
        "available": True,
        "upstreams": {
            "hdx": {"denied": {"sync": 2}, "rate_limited": {"sync": 4}, "day_used_pct": None},
            "reliefweb": {"denied": {}, "rate_limited": {}, "day_used_pct": 95.0, "day_requests": 950, "per_day": 1000},
        },
    }
    alerts = {a["key"]: a for a in alert_check.check_upstream_budget(report)}
    assert "hdx (sync 2)" in alerts["upstream_budget_exhausted"]["detail"]
    assert "hdx 4x HTTP 429" in alerts["upstream_pushback"]["detail"]
    assert "reliefweb 95%" in alerts["upstream_pushback"]["detail"]
    assert alert_check.check_upstream_budget({"available": False}) == []
    quiet = {"available": True, "upstreams": {"hdx": {"denied": {}, "rate_limited": {"sync": 1}, "day_used_pct": None}}}
    assert alert_check.check_upstream_budget(quiet) == []


def test_source_failure_alarm():
    alert_check = _alert_check()
    states = [
        {"name": "hdx", "consecutive_failures": 3, "last_attempt_status": "failed", "last_success_at": ""},
        {"name": "idmc", "consecutive_failures": 1, "last_attempt_status": "failed", "last_success_at": "x"},
    ]
    alert = alert_check.check_source_failures(states, threshold=3)
    assert alert["key"] == "source_failures"
    assert "hdx x3" in alert["detail"] and "idmc" not in alert["detail"]
    assert alert_check.check_source_failures(states[1:], threshold=3) is None


def test_observe_mode_lets_requests_through_but_records_them(monkeypatch):
    monkeypatch.setenv("UPSTREAM_BUDGET_HDX_MODE", "observe")
    now = 6_000_000.0
    assert all(budget.try_acquire("hdx", now=now + i * 0.01, lane_name="sync")[0] for i in range(12))
    hdx = budget.usage(now=now + 1)["upstreams"]["hdx"]
    assert hdx["mode"] == "observe"
    assert sum(hdx["over_budget"].values()) == 3
    assert hdx["denied"] == {}
    alerts = _alert_check().check_upstream_budget({"available": True, "upstreams": {"hdx": hdx}})
    assert "over budget" in alerts[0]["detail"]


def test_reliefweb_defaults_to_observe_mode():
    assert budget.budget_for("reliefweb").mode == "observe"
    assert budget.budget_for("hdx").mode == "enforce"
