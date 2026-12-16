"""Tests for scripts/alert_check.py (thresholds, cooldown, delivery)."""

import pytest


@pytest.fixture(autouse=True)
def _stub_source_freshness(monkeypatch):
    import datasources.freshness as freshness

    monkeypatch.setattr(
        freshness,
        "source_freshness",
        lambda **kw: {"generated_at": "", "sources": [], "unavailable_stores": []},
    )
    import reliefweb_api.ingest_status as ingest_status

    # The ingest rule reads INGEST_STATUS_PATH; keep run() tests independent of it.
    monkeypatch.setattr(ingest_status, "read_ingest_status", lambda path=None: {"status": "unknown"})


@pytest.fixture()
def alert_env(tmp_path, monkeypatch):
    import config
    from observability import error_tracking

    monkeypatch.setattr(config, "ERRORS_DB_PATH", tmp_path / "errors.db", raising=False)
    monkeypatch.setattr(config, "ERRORS_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "ERRORS_SALT", "test-salt", raising=False)
    monkeypatch.setattr(config, "ALERT_WEBHOOK_URL", "https://example.test/hook", raising=False)
    monkeypatch.setattr(config, "ALERT_TELEGRAM_BOT_TOKEN", "", raising=False)
    monkeypatch.setattr(config, "ALERT_TELEGRAM_CHAT_ID", "", raising=False)
    monkeypatch.setattr(config, "ALERT_MIN_REQUESTS", 5, raising=False)
    monkeypatch.setattr(config, "ALERT_5XX_RATE", 0.02, raising=False)
    monkeypatch.setattr(config, "ALERT_TOOL_ERROR_RATE", 0.10, raising=False)
    monkeypatch.setattr(config, "ALERT_COOLDOWN_MIN", 30, raising=False)
    error_tracking.reset_for_tests()
    yield error_tracking
    error_tracking.reset_for_tests()


def test_evaluate_thresholds():
    from scripts.alert_check import evaluate

    alerts = evaluate(
        {"requests": 100, "error_rate": 0.05, "tool_calls": 100, "tool_error_rate": 0.2},
        {"checked": False},
        min_requests=20,
        error_rate=0.02,
        tool_rate=0.10,
    )
    assert {a["key"] for a in alerts} == {"5xx_rate", "tool_error_rate"}

    none = evaluate(
        {"requests": 100, "error_rate": 0.01, "tool_calls": 100, "tool_error_rate": 0.01},
        {"checked": False},
        min_requests=20,
        error_rate=0.02,
        tool_rate=0.10,
    )
    assert none == []


def test_cost_thresholds():
    from scripts.alert_check import evaluate

    alerts = evaluate(
        {
            "requests": 10,
            "error_rate": 0.0,
            "tool_calls": 0,
            "tool_error_rate": 0.0,
            "daily_cost": 30.0,
            "top_user_cost": 7.0,
            "top_user_uid": "u1",
        },
        {"checked": False},
        min_requests=100,
        error_rate=0.02,
        tool_rate=0.10,
        daily_cost_limit=25.0,
        user_cost_limit=5.0,
    )
    assert {a["key"] for a in alerts} == {"daily_cost", "user_daily_cost"}


def test_dry_run_does_not_send(alert_env, monkeypatch):
    import scripts.alert_check as ac

    monkeypatch.setattr(
        ac,
        "collect_metrics",
        lambda minutes=15: {
            "window_minutes": 15,
            "requests": 100,
            "errors": 10,
            "error_rate": 0.1,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_error_rate": 0.0,
        },
    )
    monkeypatch.setattr(ac, "check_health", lambda url: {"checked": False})
    report = ac.run(dry_run=True)
    assert report["alerts"]
    assert report["delivery"]["skipped"] is True


def test_webhook_and_cooldown(alert_env, monkeypatch):
    import scripts.alert_check as ac

    monkeypatch.setattr(
        ac,
        "collect_metrics",
        lambda minutes=15: {
            "window_minutes": 15,
            "requests": 100,
            "errors": 10,
            "error_rate": 0.1,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_error_rate": 0.0,
        },
    )
    monkeypatch.setattr(ac, "check_health", lambda url: {"checked": False})
    sent = []

    class FakeResponse:
        status_code = 200

    monkeypatch.setattr(ac.requests, "post", lambda url, **kw: sent.append((url, kw)) or FakeResponse())
    first = ac.run(dry_run=False)
    assert first["alerts"]
    assert sent and sent[0][0] == "https://example.test/hook"

    second = ac.run(dry_run=False)
    assert second["alerts"] == []
    assert second["suppressed"] >= 1


def test_test_message(alert_env, monkeypatch):
    import scripts.alert_check as ac

    sent = []

    class FakeResponse:
        status_code = 200

    monkeypatch.setattr(ac.requests, "post", lambda url, **kw: sent.append(url) or FakeResponse())
    report = ac.run(test=True)
    assert report["test"] is True
    assert sent


def _snap(*entries):
    return {"sources": list(entries)}


def _e(source, tier, status, age_s=0, hard=259200):
    return {"source": source, "tier": tier, "status": status, "age_s": age_s, "hard_max_age_s": hard}


def test_freshness_alert_only_for_tier1_stale():
    import scripts.alert_check as ac

    assert ac.check_source_freshness(_snap(_e("gdacs", "tier_2_context", "stale", 345600))) == []
    assert ac.check_source_freshness(_snap(_e("fts", "tier_1_core", "aging"))) == []
    alerts = ac.check_source_freshness(_snap(_e("fts", "tier_1_core", "stale", 345600)))
    assert alerts == [
        {
            "key": "source_freshness",
            "severity": "warning",
            "title": "Tier-1 source past hard max age",
            "detail": "fts 4.0d (max 3.0d)",
        }
    ]


def test_freshness_alert_lists_stale_tier1_sorted_by_source():
    import scripts.alert_check as ac

    alerts = ac.check_source_freshness(
        _snap(
            _e("hdx", "tier_1_core", "stale", 3110400, 2592000),
            _e("fts", "tier_1_core", "stale", 345600),
            _e("idmc", "tier_1_core", "fresh", 100, 2592000),
        )
    )
    assert alerts[0]["detail"] == "fts 4.0d (max 3.0d), hdx 36.0d (max 30.0d)"


def test_freshness_rule_error_does_not_break_run(alert_env, monkeypatch):
    import datasources.freshness as freshness
    import scripts.alert_check as ac

    monkeypatch.setattr(
        ac,
        "collect_metrics",
        lambda minutes=15: {
            "window_minutes": 15,
            "requests": 0,
            "errors": 0,
            "error_rate": 0.0,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_error_rate": 0.0,
        },
    )
    monkeypatch.setattr(ac, "check_health", lambda url: {"checked": False})
    monkeypatch.setattr(ac, "check_backup", lambda path, age: None)

    def boom(**kwargs):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(freshness, "source_freshness", boom)
    report = ac.run(dry_run=True)

    assert report["freshness"][0]["title"] == "Source freshness check error"
    assert report["freshness"][0]["key"] == "source_freshness"
    assert "source_freshness" in {alert["key"] for alert in report["alerts"]}


def test_freshness_alert_fires_for_failing_tier1_past_hard_max():
    import scripts.alert_check as ac

    alerts = ac.check_source_freshness(_snap(_e("fts", "tier_1_core", "failing", 864000)))
    assert [a["key"] for a in alerts] == ["source_freshness"]
    assert alerts[0]["detail"] == "fts 10.0d (max 3.0d)"


def test_freshness_blind_alert_for_unavailable_stores():
    import scripts.alert_check as ac

    snap = {"sources": [], "unavailable_stores": ["hazards", "corpus"]}
    alerts = ac.check_source_freshness(snap)
    assert alerts == [
        {
            "key": "source_freshness_blind",
            "severity": "warning",
            "title": "Source freshness check cannot see the data stores",
            "detail": "unavailable stores: corpus, hazards",
        }
    ]


def test_freshness_blind_alert_when_every_tier1_never():
    import scripts.alert_check as ac

    alerts = ac.check_source_freshness(
        _snap(_e("fts", "tier_1_core", "never", None), _e("hdx", "tier_1_core", "never", None))
    )
    assert len(alerts) == 1
    assert alerts[0]["key"] == "source_freshness_blind"
    assert (
        alerts[0]["detail"]
        == "every tier-1 source reads never — check DB_PATH / INDICATORS_DB_PATH for the alert_check cron"
    )


def test_freshness_not_blind_when_one_tier1_fresh():
    import scripts.alert_check as ac

    alerts = ac.check_source_freshness(
        _snap(_e("fts", "tier_1_core", "fresh", 10), _e("hdx", "tier_1_core", "never", None))
    )
    assert alerts == []


# ── ReliefWeb corpus ingest rule ────────────────────────────────────────────


def _ingest_status(**overrides):
    base = {
        "status": "completed",
        "window_from": "2026-12-15T04:00:00+00:00",
        "window_to": "2026-12-16T06:00:00+00:00",
        "completed_at": "2026-12-16T06:20:00+00:00",
        "listed": 90,
        "deferred": 0,
        "coverage": 1.0,
        "min_coverage": 0.8,
        "errors": 0,
    }
    base.update(overrides)
    return base


def _now():
    from datetime import UTC, datetime

    return datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def test_ingest_rule_healthy_and_unknown_do_not_alert():
    from scripts.alert_check import check_ingest

    assert check_ingest(_ingest_status(), 30, now=_now()) is None
    assert check_ingest({"status": "unknown"}, 30, now=_now()) is None


def test_ingest_rule_failed_run_is_critical():
    from scripts.alert_check import check_ingest

    alert = check_ingest(_ingest_status(status="failed", error_type="RuntimeError"), 30, now=_now())
    assert alert["key"] == "ingest" and alert["severity"] == "critical"
    assert "RuntimeError" in alert["detail"]


def test_ingest_rule_stale_run_is_critical():
    from scripts.alert_check import check_ingest

    alert = check_ingest(_ingest_status(completed_at="2026-12-14T06:20:00+00:00"), 30, now=_now())
    assert alert["title"] == "ReliefWeb ingest stale"


def test_ingest_rule_shortfall_warns_only_with_enough_reports():
    from scripts.alert_check import check_ingest

    alert = check_ingest(_ingest_status(coverage=0.51, errors=40, pending_retries=40), 30, now=_now())
    assert alert["key"] == "ingest_shortfall" and alert["severity"] == "warning"
    assert "51%" in alert["detail"]
    assert check_ingest(_ingest_status(listed=10, coverage=0.5), 30, now=_now()) is None
