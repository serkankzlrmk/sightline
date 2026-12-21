"""GDELT media signals (datasources/gdelt.py): fetch, store, ledger, scheduler and chat tool.

Every HTTP call is mocked; no test reaches api.gdeltproject.org.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from datasources import freshness, gdelt, indicators, scheduler, source_runs

NOW = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    db_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db_path))
    monkeypatch.setenv("SYNC_LOCK_PATH", str(tmp_path / "sync.lock"))
    for name in ("GDELT_COUNTRIES", "GDELT_MIN_INTERVAL_S", "GDELT_RETENTION_DAYS", "SYNC_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    indicators.configure(str(db_path))
    yield
    indicators.configure("")
    indicators.reset_schema_cache()


def _article(url, title="Displaced families flee fighting", seen="20261221T071500Z"):
    return {
        "url": url,
        "title": title,
        "seendate": seen,
        "domain": "example.org",
        "language": "English",
        "sourcecountry": "Sudan",
    }


class FakeGdelt:
    """Answers per query; records each request."""

    def __init__(self, responses):
        self.responses = responses  # country name -> list of (status, body) consumed in order
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append(params)
        name = next(n for n in self.responses if f'"{n}"' in params["query"])
        status, body = self.responses[name].pop(0)
        if isinstance(body, Exception):
            raise body
        text = body if isinstance(body, str) else json.dumps(body)
        return httpx.Response(status, text=text, request=httpx.Request("GET", url))


def _install(monkeypatch, responses):
    fake = FakeGdelt(responses)
    monkeypatch.setattr(gdelt.httpx, "get", fake)
    return fake


def test_build_query_joins_humanitarian_terms():
    query = gdelt.build_query("Sudan")
    assert query.startswith('"Sudan" (')
    assert " OR " in query and query.endswith(")")


def test_refresh_stores_rows_spaces_requests_and_records_ok(monkeypatch):
    fake = _install(
        monkeypatch,
        {
            "Sudan": [(200, {"articles": [_article("https://a.example/1"), _article("https://a.example/2")]})],
            "Yemen": [(200, {"articles": [_article("https://b.example/1")]})],
        },
    )
    sleeps = []
    result = gdelt.refresh(("SDN", "YEM"), now=NOW, sleep=sleeps.append)

    assert result["status"] == "ok" and result["accepted"] == 3
    assert sleeps == [10.0]  # one wait between the two countries
    assert fake.calls[0]["mode"] == "artlist" and fake.calls[0]["format"] == "json"
    signals = gdelt.recent_signals("SDN", hours=24, now=NOW)
    assert sorted(a["url"] for a in signals["articles"]) == ["https://a.example/1", "https://a.example/2"]
    assert signals["source_tier"] == "tier_3_telemetry"
    assert source_runs.source_state("gdelt", "global")["last_attempt_status"] == "ok"


def test_rerun_does_not_duplicate_articles(monkeypatch):
    body = {"articles": [_article("https://a.example/1")]}
    _install(monkeypatch, {"Sudan": [(200, body), (200, body)]})
    gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    gdelt.refresh(("SDN",), now=NOW + timedelta(hours=1), sleep=lambda s: None)
    assert len(gdelt.recent_signals("SDN", hours=24, now=NOW)["articles"]) == 1


def test_429_backs_off_and_retries(monkeypatch):
    limited = (429, "Please limit requests to one every 5 seconds")
    fake = _install(monkeypatch, {"Sudan": [limited, limited, (200, {"articles": [_article("u1")]})]})
    sleeps = []
    result = gdelt.refresh(("SDN",), now=NOW, sleep=sleeps.append)
    assert result["status"] == "ok" and len(fake.calls) == 3 and sleeps == [20.0, 30.0]


def test_persistent_429_fails_the_country(monkeypatch):
    limited = (429, "Please limit requests to one every 5 seconds")
    _install(monkeypatch, {"Sudan": [limited, limited, limited]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["status"] == "failed" and "HTTP 429" in result["failed"]["SDN"]


def test_user_agent_avoids_bot_keyword():
    assert "bot" not in gdelt.USER_AGENT.lower()


def test_one_failing_country_is_partial_country_skipped(monkeypatch):
    _install(
        monkeypatch,
        {
            "Sudan": [(200, {"articles": [_article("u1")]})],
            "Yemen": [(500, "server error")],
        },
    )
    result = gdelt.refresh(("SDN", "YEM"), now=NOW, sleep=lambda s: None)
    assert result["status"] == "partial"
    assert result["error_class"] == "country_skipped"
    assert "YEM" in result["failed"]
    # Stored rows keep the feed from reading as failing.
    entry = next(e for e in freshness.source_freshness(now=NOW)["sources"] if e["source"] == "gdelt")
    assert entry["status"] == "fresh"


def test_all_countries_failing_is_failed(monkeypatch):
    _install(monkeypatch, {"Sudan": [(200, "Your query was too short or too long.")]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["status"] == "failed" and result["accepted"] == 0
    assert source_runs.source_state("gdelt", "global")["last_attempt_status"] == "failed"


def test_network_error_is_retried_then_isolated(monkeypatch):
    reset = (0, httpx.ConnectError("Connection reset by peer"))
    fake = _install(monkeypatch, {"Sudan": [reset, reset, reset]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["status"] == "failed" and "SDN" in result["failed"] and len(fake.calls) == 3


def test_dropped_connection_then_success(monkeypatch):
    reset = (0, httpx.ConnectError("Connection reset by peer"))
    _install(monkeypatch, {"Sudan": [reset, (200, {"articles": [_article("u1")]})]})
    assert gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)["status"] == "ok"


def test_empty_body_is_empty_success(monkeypatch):
    _install(monkeypatch, {"Sudan": [(200, "")]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["status"] == "empty"


def test_rows_without_url_title_or_date_are_skipped(monkeypatch):
    articles = [_article(""), _article("u2", title=" "), _article("u3", seen="bad"), _article("u4")]
    _install(monkeypatch, {"Sudan": [(200, {"articles": articles})]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["accepted"] == 1


def test_old_rows_are_purged(monkeypatch):
    old = _article("old", seen="20261201T000000Z")
    _install(monkeypatch, {"Sudan": [(200, {"articles": [old, _article("new")]})]})
    result = gdelt.refresh(("SDN",), now=NOW, sleep=lambda s: None)
    assert result["purged"] == 1
    urls = [a["url"] for a in gdelt.recent_signals("SDN", hours=24 * 14, now=NOW)["articles"]]
    assert urls == ["new"]


def test_unknown_country_code_is_reported_not_fetched(monkeypatch):
    fake = _install(monkeypatch, {})
    result = gdelt.refresh(("XXX",), now=NOW, sleep=lambda s: None)
    assert result["status"] == "failed" and fake.calls == []


def test_configured_countries_env(monkeypatch):
    monkeypatch.setenv("GDELT_COUNTRIES", "sdn, yem,SDN")
    assert gdelt.configured_countries() == ("SDN", "YEM")


def test_recent_signals_untracked_country():
    out = gdelt.recent_signals("FRA", now=NOW)
    assert out["tracked"] is False and out["articles"] == []


def test_scheduler_has_hourly_gdelt_job():
    job = next(j for j in scheduler.jobs() if j.name == "gdelt")
    assert (job.source, job.scope, job.cadence_h) == ("gdelt", "global", 1.0)


def test_registry_marks_gdelt_integrated_tier3():
    from datasources.registry import get_source

    spec = get_source("gdelt")
    assert spec.integrated and spec.keyless and spec.tier == "tier_3_telemetry"
    assert spec.freshness_ttl_s == 10800


def test_chat_tool_reads_local_store(monkeypatch):
    from reliefweb_api.gdelt_tools import gdelt_news_signals

    now = datetime.now(UTC)
    seen = (now - timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    _install(monkeypatch, {"Sudan": [(200, {"articles": [_article("u1", seen=seen)]})]})
    gdelt.refresh(("SDN",), now=now, sleep=lambda s: None)

    def no_network(*args, **kwargs):  # the tool must never call GDELT live
        raise AssertionError("network call from chat tool")

    monkeypatch.setattr(gdelt.httpx, "get", no_network)
    out = json.loads(gdelt_news_signals.invoke({"country_iso3": "sdn"}))
    assert out["ok"] is True and out["articles"][0]["url"] == "u1"
    assert "Unverified" in out["note"]
