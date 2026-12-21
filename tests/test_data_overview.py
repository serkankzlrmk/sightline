"""Admin data overview (datasources.overview + GET /api/admin/data/overview)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from datasources import indicators as ind
from datasources import overview

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


@pytest.fixture
def stores(tmp_path, monkeypatch):
    db = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db))
    monkeypatch.setenv("WFP_PRICES_INGEST_COUNTRIES", "SDN,TCD")
    monkeypatch.setenv("DTM_INGEST_COUNTRIES", "SDN")
    ind.configure(str(db))
    ind.reset_schema_cache()
    corpus = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(corpus)
    conn.executescript(
        """
        CREATE TABLE reports (report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, ingested_at TEXT NOT NULL);
        CREATE TABLE chunks (id INTEGER PRIMARY KEY, report_id INTEGER, content TEXT);
        """
    )
    conn.executemany(
        "INSERT INTO reports VALUES (?, ?, ?, ?)",
        [(1, "Secret title A", "2026-12-01T00:00:00", "2026-12-12T06:00:00+00:00"), (2, "B", "2026-01-01", "x")],
    )
    conn.execute("INSERT INTO chunks VALUES (1, 1, 'Sensitive chunk text')")
    conn.commit()
    conn.close()
    yield {"indicators": db, "corpus": str(corpus)}
    ind.configure("")
    ind.reset_schema_cache()


def _points():
    fetched = NOW.isoformat()
    return [
        ind.IndicatorPoint(
            source="iom_dtm",
            indicator="dtm_idp_caseload",
            country_iso3="SDN",
            value=10.0,
            as_of_date="2026-11-30",
            fetched_at=fetched,
        ),
        ind.IndicatorPoint(
            source="unhcr_population",
            indicator="unhcr_idps",
            country_iso3="YEM",
            value=5.0,
            as_of_date="2024-12-31",
            fetched_at="2026-10-01T00:00:00+00:00",
        ),
        ind.IndicatorPoint(
            source="unhcr_population",
            indicator="unhcr_idps",
            country_iso3="YEM",
            value=6.0,
            as_of_date="2025-12-31",
            fetched_at="2026-10-01T00:00:00+00:00",
        ),
    ]


def test_overview_reports_stores_without_row_contents(stores):
    ind.store_points(_points())
    data = overview.data_overview(now=NOW, corpus_db_path=stores["corpus"])
    by_key = {s["key"]: s for s in data["stores"]}
    assert by_key["reports"]["tables"][0]["rows"] == 2
    assert by_key["reports"]["tables"][1] == {"table": "chunks", "rows": 1}
    assert by_key["reports"]["retention"]["rows_past_window"] == 1
    assert by_key["reports"]["retention"]["ok"] is False
    points = by_key["indicators"]["tables"][0]
    assert points["rows"] == 3
    assert points["oldest"] == "2024-12-31"
    assert by_key["indicators"]["retention"]["rows_past_window"] == 1
    assert data["unavailable"] == []
    dumped = json.dumps(data)
    assert "Secret title" not in dumped and "Sensitive chunk" not in dumped


def test_coverage_grid_flags_scheduled_countries_without_data(stores):
    ind.store_points(_points())
    data = overview.data_overview(now=NOW, corpus_db_path=stores["corpus"])
    cov = data["coverage"]
    rows = {c["iso3"]: c for c in cov["countries"]}
    assert rows["SDN"]["priority"] is True
    assert rows["SDN"]["cells"]["iom_dtm"]["status"] == "fresh"
    assert rows["SDN"]["cells"]["iom_dtm"]["latest"] == "2026-11-30"
    assert rows["YEM"]["priority"] is False
    assert rows["YEM"]["cells"]["unhcr_population"]["status"] == "stale"
    assert {"source": "wfp_markets", "country": "TCD"} in cov["missing_scheduled"]
    messages = [a["message"] for a in data["alerts"]]
    assert any("WFP market prices" in m and "SDN, TCD" in m for m in messages)
    assert any("rows past the retention window" in m for m in messages)


def test_overview_survives_unreadable_corpus(stores, tmp_path):
    data = overview.data_overview(now=NOW, corpus_db_path=str(tmp_path / "missing" / "nope.db"))
    assert "reports" in data["unavailable"]
    assert any(a["area"] == "store" for a in data["alerts"])
    assert any(s["key"] == "indicators" for s in data["stores"])


@pytest.fixture
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_endpoint_returns_overview_for_admin(client, stores):
    with patch("config.DB_PATH", stores["corpus"]):
        resp = client.get("/api/admin/data/overview")
    assert resp.status_code == 200
    body = resp.get_json()
    assert {"alerts", "stores", "sources", "coverage", "generated_at"} <= body.keys()
    assert resp.headers["Cache-Control"] == "no-store"


def test_endpoint_rejects_non_admin(client, stores):
    import auth

    with (
        patch.object(auth, "_dev_mode", return_value=False),
        patch.object(auth, "_api_key", return_value=""),
        patch.object(auth, "verify_firebase_token", return_value={"uid": "u1", "role": "free"}),
        patch.object(auth, "_resolve_role", return_value="free"),
    ):
        resp = client.get("/api/admin/data/overview", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 403


def test_recently_expired_hazards_are_not_flagged(stores):
    from datetime import timedelta

    from datasources.hazards import store_hazards

    def _row(key: str, expires: datetime):
        return {
            "event_key": f"gdacs:flood:{key}",
            "source": "gdacs",
            "hazard_type": "flood",
            "severity": "Orange",
            "title": "Flood",
            "event_date": "2026-12-10",
            "expires_at": expires.isoformat(),
            "fetched_at": (NOW - timedelta(hours=3)).isoformat(),
        }

    store_hazards(
        [_row("recent", NOW - timedelta(minutes=30)), _row("old", NOW - timedelta(hours=5))], purge_expired=False
    )
    data = overview.data_overview(now=NOW, corpus_db_path=stores["corpus"])
    hazards = next(s for s in data["stores"] if s["key"] == "hazards")
    assert hazards["retention"]["rows_past_window"] == 1


def test_alerts_show_validation_and_failure_reasons():
    from datasources.overview import _alerts

    sources = [
        {"label": "IDMC", "status": "fresh", "last_error_class": "validation", "last_error_detail": "2 rows rejected"},
        {"label": "FTS", "status": "failing", "last_error_class": "upstream", "last_error_detail": "HTTP 503"},
    ]
    messages = [a["message"] for a in _alerts([], sources, None, [])]
    assert "FTS: failing (upstream) - HTTP 503" in messages
    assert "IDMC: 2 rows rejected" in messages
