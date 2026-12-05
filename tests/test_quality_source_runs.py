"""A04 — source-run outcomes feed the quality report, weekly artefact and admin helpers.

Covers the **download/run** axis (``source_fetch_health`` gate + the additive
``source_runs`` report section) and proves it stays separate from the
**observation-freshness** axis (``indicator_freshness`` /
``indicator_row_staleness``): a stale observation is not a broken download and a
broken download with fresh rows is not a stale observation.

No network: the ledger is populated directly through ``datasources.source_runs``
against a temp indicators DB.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _point(
    source: str = "fts",
    *,
    indicator: str = "fts_requirements_revised",
    as_of: str | None = None,
    value: float = 1_000.0,
):
    from datasources import IndicatorPoint

    return IndicatorPoint(
        source=source,
        indicator=indicator,
        country_iso3="SDN",
        value=value,
        unit="USD",
        measure_type="flow",
        source_tier="tier_1_core",
        as_of_date=as_of or _today(),
    )


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """Isolated indicators DB with the A04 run ledger, via env + configure()."""
    from datasources import indicators

    db = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db))
    monkeypatch.setenv("SOURCE_RUN_INSTRUMENTED", "fts,hdx,idmc")
    indicators.configure(str(db))
    indicators.reset_schema_cache()
    yield db
    indicators.configure("")
    indicators.reset_schema_cache()


def _start(source: str, window: str = "2026-12-05", scope: str = "year=2026"):
    from datasources import source_runs

    begin = source_runs.begin_run(source, scope, window)
    assert begin["status"] == source_runs.STATUS_RUNNING, begin
    return begin


def _finish_ok(source: str, points=None):
    from datasources import source_runs

    begin = _start(source)
    if points:
        source_runs.record_page(points, run_key=begin["run_key"], attempt=begin["attempt"], cursor_after='{"page": 1}')
    source_runs.finish_run(begin["run_key"], begin["attempt"], source_runs.STATUS_OK)
    return begin


def _finish_failed(source: str, error_class: str = "server"):
    from datasources import source_runs

    begin = _start(source)
    source_runs.finish_run(begin["run_key"], begin["attempt"], source_runs.STATUS_FAILED, error_class=error_class)
    return begin


# ── quality.report(): source_runs section + source_fetch_health gate ───────


def test_fetch_gate_fails_failed_and_missing_but_passes_healthy(ledger, tmp_path):
    from datasources import quality

    _finish_ok("fts", [_point(as_of=_today())])  # healthy download + fresh rows
    _finish_failed("hdx", "server")  # broken download
    # idmc is instrumented but never ran -> missing.

    report = quality.report(db_path=str(tmp_path / "corpus.db"))

    assert "source_runs" in report
    section = report["source_runs"]
    assert section["available"] is True
    assert section["sources"]["fts"]["status_label"] == "healthy"
    assert section["sources"]["hdx"]["status_label"] == "failed"
    assert section["sources"]["idmc"]["status_label"] == "missing"
    assert section["sources"]["hdx"]["last_error_class"] == "server"
    assert section["run_history"], "source_runs must carry the run history"
    assert section["failing_sources"] == ["hdx", "idmc"]

    gate = next(c for c in report["checks"] if c["name"] == "source_fetch_health")
    assert gate["ok"] is False
    assert "hdx" in gate["detail"] and "idmc" in gate["detail"]
    assert "failed" in gate["detail"] and "missing" in gate["detail"]
    assert "last success" in gate["detail"] and "error class server" in gate["detail"]
    assert "source_fetch_health" in report["failed"]

    # Observation freshness is a separate axis and stays green: a broken
    # download must not be reported as stale data (and vice versa).
    assert "indicator_freshness" not in report["failed"]
    assert "indicator_row_staleness" not in report["failed"]
    assert any(c["name"] == "indicator_freshness" for c in report["checks"])


def test_stale_observation_is_not_a_broken_download(ledger, tmp_path, monkeypatch):
    from datasources import quality

    monkeypatch.setenv("SOURCE_RUN_INSTRUMENTED", "fts")
    old = (datetime.now(UTC).date() - timedelta(days=800)).isoformat()
    _finish_ok("fts", [_point(as_of=old)])  # download succeeds, rows are old

    report = quality.report(db_path=str(tmp_path / "corpus.db"))
    assert report["source_runs"]["sources"]["fts"]["status_label"] == "healthy"
    assert report["source_runs"]["sources"]["fts"]["observation"]["age_days"] > 400
    gate = next(c for c in report["checks"] if c["name"] == "source_fetch_health")
    assert gate["ok"] is True
    # The old observation gates fail; the fetch gate does not.
    assert "indicator_freshness" in report["failed"]
    assert "indicator_row_staleness" in report["failed"]
    assert "source_fetch_health" not in report["failed"]


def test_empty_ledger_reports_missing_without_failing(ledger, tmp_path):
    from datasources import quality

    report = quality.report(db_path=str(tmp_path / "corpus.db"))
    section = report["source_runs"]
    assert section["available"] is True
    assert {name: state["status_label"] for name, state in section["sources"].items()} == {
        "fts": "missing",
        "hdx": "missing",
        "idmc": "missing",
    }
    gate = next(c for c in report["checks"] if c["name"] == "source_fetch_health")
    # Nothing has run yet: visible as "missing" per source, but not a failure.
    assert gate["ok"] is True
    assert "run ledger empty" in gate["detail"]
    assert section["failing_sources"] == []


# ── admin surfaces: guarded when the ledger is absent ──────────────────────


def test_indicator_source_status_degrades_when_ledger_unavailable(monkeypatch):
    from datasources import source_runs
    from reliefweb_api import ingest_status

    def _boom(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: source_runs")

    monkeypatch.setattr(source_runs, "summary", _boom)
    payload = ingest_status.indicator_source_status()
    assert payload["available"] is False
    assert payload["status"] == "unavailable"
    assert "no such table" in payload["reason"]
    assert payload["sources"] == {}


def test_health_report_carries_live_ingest_runs(ledger, monkeypatch):
    from datasources import registry

    monkeypatch.setenv("SOURCE_RUN_INSTRUMENTED", "fts")
    _finish_ok("fts", [_point()])
    report = registry.health_report()
    assert report["ingest_runs"]["available"] is True
    assert report["ingest_runs"]["sources"]["fts"]["status_label"] == "healthy"
    assert report["ingest_runs"]["failing_sources"] == []


def test_health_report_ingest_runs_is_additive_and_guarded(monkeypatch):
    from datasources import registry, source_runs

    def _boom(*args, **kwargs):
        raise sqlite3.OperationalError("ledger gone")

    monkeypatch.setattr(source_runs, "summary", _boom)
    report = registry.health_report()
    assert "ingest_runs" in report
    assert report["ingest_runs"]["available"] is False
    assert report["ingest_runs"]["status"] == "unavailable"
    assert "ledger gone" in report["ingest_runs"]["reason"]


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_ingest_status_endpoint_lists_source_runs(client, ledger):
    _finish_ok("fts", [_point()])
    resp = client.get("/api/ingest/status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert "last_run" in body and "database" in body
    assert body["sources"]["available"] is True
    assert body["sources"]["sources"]["fts"]["status_label"] == "healthy"


def test_ingest_status_endpoint_survives_broken_ledger(client, monkeypatch):
    from reliefweb_api import ingest_status

    def _boom(*args, **kwargs):
        raise RuntimeError("ledger import exploded")

    monkeypatch.setattr(ingest_status, "indicator_source_status", _boom)
    resp = client.get("/api/ingest/status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["sources"]["available"] is False
    assert body["sources"]["status"] == "unavailable"


def test_admin_indicators_endpoint_carries_source_runs(client, ledger):
    _finish_failed("hdx", "server")
    resp = client.get("/api/admin/sources/indicators")
    assert resp.status_code == 200
    body = resp.get_json()
    assert "summary" in body and "quality" in body
    assert body["source_runs"]["sources"]["hdx"]["status_label"] == "failed"


def test_admin_data_quality_endpoint_carries_source_runs(client, ledger, tmp_path, monkeypatch):
    _finish_ok("fts", [_point()])
    corpus = tmp_path / "corpus.db"
    monkeypatch.setenv("DB_PATH", str(corpus))
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(corpus))
    resp = client.get("/api/admin/data-quality")
    assert resp.status_code == 200
    body = resp.get_json()
    assert "source_runs" in body
    assert any(check["name"] == "source_fetch_health" for check in body["checks"])
    assert body["source_runs"]["sources"]["fts"]["status_label"] == "healthy"


# ── weekly artefact: explicit per-source outcomes + non-zero exit ──────────


def _fake_quality_report() -> dict:
    return {
        "ok": False,
        "generated_at": "2026-12-05T06:10:00+00:00",
        "corpus": {"reports": 12},
        "indicators": {"points": 5},
        "checks": [
            {"name": "corpus_present", "ok": True, "detail": "12 reports"},
            {"name": "source_fetch_health", "ok": False, "detail": "unhealthy source download(s): hdx: failed"},
        ],
        "failed": ["source_fetch_health"],
        "source_runs": {
            "available": True,
            "generated_at": "2026-12-05T06:10:00+00:00",
            "instrumented_sources": ["fts", "hdx", "idmc", "iom_dtm", "unhcr", "wfp"],
            "sources": {
                "fts": {
                    "status_label": "healthy",
                    "last_success_at": "2026-12-05T06:00:00+00:00",
                    "last_success_age_hours": 0.2,
                    "last_error_class": "",
                    "observation": {"latest": "2026-12-04", "age_days": 1, "count": 72},
                },
                "hdx": {
                    "status_label": "failed",
                    "last_success_at": "2026-11-20T06:00:00+00:00",
                    "last_success_age_hours": 360.0,
                    "last_error_class": "server",
                    "observation": {"latest": "2026-10-31", "age_days": 35, "count": 106},
                },
                "idmc": {
                    "status_label": "partial",
                    "last_success_at": "2026-11-28T06:00:00+00:00",
                    "last_success_age_hours": 168.0,
                    "last_error_class": "identity_collision",
                    "observation": {"latest": "2025-12-31", "age_days": 339, "count": 411},
                },
                "iom_dtm": {
                    "status_label": "missing",
                    "last_success_at": "",
                    "last_success_age_hours": None,
                    "last_error_class": "",
                    "observation": {"latest": "", "age_days": None, "count": 0},
                },
                "unhcr": {
                    "status_label": "fetch_stale",
                    "last_success_at": "2026-11-10T06:00:00+00:00",
                    "last_success_age_hours": 600.0,
                    "last_error_class": "",
                    "observation": {"latest": "2025-12-31", "age_days": 339, "count": 57},
                },
                "wfp": {
                    "status_label": "interrupted",
                    "last_success_at": "",
                    "last_success_age_hours": None,
                    "last_error_class": "lease_expired",
                    "observation": {"latest": "", "age_days": None, "count": 0},
                },
            },
            "run_history": [],
            "failing_sources": ["hdx", "idmc", "iom_dtm", "unhcr", "wfp"],
        },
    }


def _patch_weekly_collectors(monkeypatch):
    import datasources.quality as quality

    monkeypatch.setattr(quality, "report", lambda *args, **kwargs: _fake_quality_report())
    monkeypatch.setattr(
        "datasources.scorecard.build_scorecard",
        lambda *args, **kwargs: {"overall": {"score": 80.0, "grade": "B", "sources": 1}, "sources": [], "gaps": []},
    )
    monkeypatch.setattr("mcp_server.quality_log.summary", lambda *args, **kwargs: {"submissions": 0})
    monkeypatch.setattr("growth.access_requests.count", lambda: 0)


def test_weekly_report_lists_failed_partial_missing_sources(monkeypatch, tmp_path):
    import scripts.weekly_quality_report as wr

    _patch_weekly_collectors(monkeypatch)

    report = wr.build_weekly_report()
    assert report["source_runs"]["sources"]["hdx"]["status_label"] == "failed"
    assert report["source_runs"]["failing_sources"] == ["hdx", "idmc", "iom_dtm", "unhcr", "wfp"]
    assert report["failures"] == 1  # one failing gate counts once, no double count

    markdown = wr.format_markdown(report)
    for label in ("healthy", "failed", "partial", "missing", "fetch_stale", "interrupted"):
        assert label in markdown, f"markdown must define the {label!r} label"
    assert "## Source downloads (run ledger)" in markdown
    assert "`hdx`: **failed**" in markdown
    assert "error class server" in markdown
    assert "last success" in markdown
    assert "observation" in markdown

    # The artefact is still written and the failing source makes the run non-zero.
    rc = wr.main(["--write", "--out-dir", str(tmp_path)])
    assert rc == 1
    md_files = list(tmp_path.glob("weekly_*.md"))
    json_files = list(tmp_path.glob("weekly_*.json"))
    assert len(md_files) == 1 and len(json_files) == 1
    written = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert written["source_runs"]["sources"]["hdx"]["last_error_class"] == "server"
    assert written["source_runs"]["failing_sources"] == ["hdx", "idmc", "iom_dtm", "unhcr", "wfp"]
    assert "## Source downloads (run ledger)" in md_files[0].read_text(encoding="utf-8")


def test_weekly_report_counts_unhealthy_sources_without_the_gate(monkeypatch):
    """Even when the gates payload is green/missing the ledger verdict counts."""
    import scripts.weekly_quality_report as wr

    _patch_weekly_collectors(monkeypatch)
    fake = _fake_quality_report()
    fake["ok"] = True
    fake["failed"] = []
    monkeypatch.setattr("datasources.quality.report", lambda *args, **kwargs: fake)

    report = wr.build_weekly_report()
    assert report["failures"] == 1
    assert wr.main([]) == 1
