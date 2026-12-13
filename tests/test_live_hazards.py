"""Tests for keyless live_hazards SQLite store (GDACS + NASA EONET + USGS) and /api/map/hazards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


@pytest.fixture()
def isolated_hazards_db(tmp_path):
    import datasources.indicators as ind

    db_file = tmp_path / "indicators_hazards.db"
    ind.configure(str(db_file))
    ind.reset_schema_cache()
    return db_file


def test_store_hazards_idempotent_severity_order_and_expiry_purge(isolated_hazards_db):
    from datasources.hazards import get_active_hazards, hazards_by_country, hazards_meta, store_hazards

    now = datetime.now(UTC)
    future = (now + timedelta(days=5)).isoformat()
    past = (now - timedelta(days=2)).isoformat()
    fetched = now.isoformat()

    rows = [
        {
            "event_key": "gdacs:flood:101",
            "source": "gdacs",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "flood",
            "severity": "Red",
            "country_iso3": "SDN",
            "country_name": "Sudan",
            "lat": 15.5,
            "lng": 32.5,
            "title": "Red flood alert in Sudan",
            "url": "https://gdacs.org/report/101",
            "event_date": "2026-12-05",
            "expires_at": future,
            "fetched_at": fetched,
        },
        {
            "event_key": "nasa_eonet:EONET_999",
            "source": "nasa_eonet",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "drought",
            "severity": "Orange",
            "country_iso3": "SOM",
            "country_name": "Somalia",
            "lat": 5.1,
            "lng": 46.2,
            "title": "Horn of Africa Drought Anomaly",
            "url": "https://eonet.gsfc.nasa.gov/api/v3/events/EONET_999",
            "event_date": "2026-12-04",
            "expires_at": future,
            "fetched_at": fetched,
        },
        {
            "event_key": "usgs:us7000expired",
            "source": "usgs",
            "source_tier": "tier_3_telemetry",
            "hazard_type": "earthquake",
            "severity": "Green",
            "country_iso3": "TUR",
            "country_name": "Turkey",
            "lat": 38.0,
            "lng": 37.0,
            "title": "Expired M5.1 quake",
            "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000expired",
            "event_date": "2026-11-01",
            "expires_at": past,
            "fetched_at": fetched,
        },
    ]

    stats = store_hazards(rows, purge_expired=True)
    assert stats["written"] == 3
    assert stats["purged"] == 1

    # Idempotent re-store of active rows does not duplicate
    store_hazards(rows[:2], purge_expired=True)
    active = get_active_hazards()
    assert len(active) == 2
    assert active[0]["severity"] == "Red"
    assert active[1]["severity"] == "Orange"

    grouped = hazards_by_country()
    assert "SDN" in grouped and "sudan" in grouped
    assert grouped["SDN"][0]["event_key"] == "gdacs:flood:101"

    meta = hazards_meta()
    assert meta["active_total"] == 2
    assert meta["by_source"] == {"gdacs": 1, "nasa_eonet": 1}
    assert meta["source_tier"] == "tier_3_telemetry"


def test_map_hazards_endpoint_reads_db_directly(isolated_hazards_db):
    import server
    from datasources.hazards import store_hazards

    now = datetime.now(UTC)
    store_hazards(
        [
            {
                "event_key": "usgs:us7000live",
                "source": "usgs",
                "source_tier": "tier_3_telemetry",
                "hazard_type": "earthquake",
                "severity": "Orange",
                "country_iso3": "AFG",
                "country_name": "Afghanistan",
                "lat": 34.5,
                "lng": 69.2,
                "title": "M5.8 earthquake near Kabul",
                "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000live",
                "event_date": "2026-12-06",
                "expires_at": (now + timedelta(days=5)).isoformat(),
                "fetched_at": now.isoformat(),
            }
        ]
    )

    client = server.app.test_client()
    resp = client.get("/api/map/hazards?country_iso3=AFG")
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["hazards"]) == 1
    assert body["hazards"][0]["source"] == "usgs"
    assert body["hazards"][0]["severity"] == "Orange"
    assert "tier_3_telemetry" in body["telemetry_note"]


def _fake_row(src: str, key: str):
    now = datetime.now(UTC)
    return {
        "event_key": f"{src}:{key}",
        "source": src,
        "source_tier": "tier_3_telemetry",
        "hazard_type": "flood",
        "severity": "Orange",
        "country_iso3": "SDN",
        "country_name": "Sudan",
        "lat": 15.5,
        "lng": 32.5,
        "title": "Flood",
        "url": "",
        "event_date": now.date().isoformat(),
        "expires_at": (now + timedelta(days=3)).isoformat(),
        "fetched_at": now.isoformat(),
    }


def test_refresh_records_each_feed_in_the_run_ledger(isolated_hazards_db, monkeypatch):
    from datasources import freshness, hazards, source_runs

    def _boom(now=None):
        raise hazards.HazardFetchError("NASA EONET fetch failed: ConnectError")

    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", lambda now=None: [_fake_row("gdacs", "1")])
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)

    result = hazards.refresh_all_hazards()
    assert result["ok"] is False
    assert result["by_source"] == {"gdacs": 1, "nasa_eonet": 0, "usgs": 0}
    assert "nasa_eonet" in result["failed"]

    gdacs = source_runs.source_state("gdacs")
    assert gdacs["last_attempt_status"] == "ok"
    assert gdacs["last_run"]["accepted"] == 1
    eonet = source_runs.source_state("eonet")
    assert eonet["last_attempt_status"] == "failed"
    assert eonet["last_error_class"] == "upstream"
    assert "ConnectError" in eonet["last_run"]["error_detail"]
    usgs = source_runs.source_state("usgs")
    assert usgs["last_attempt_status"] == "empty"
    assert usgs["last_success_at"]
    assert source_runs.source_state("nasa_firms") is None

    snap = freshness.source_freshness(corpus_db_path=str(isolated_hazards_db.parent / "none.db"))
    status = {e["source"]: e["status"] for e in snap["sources"]}
    assert status["gdacs"] == "fresh"
    assert status["eonet"] == "failing"


def test_empty_feed_stays_fresh_through_the_ledger(isolated_hazards_db, monkeypatch):
    from datasources import freshness, hazards

    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", lambda now=None: [])
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    hazards.refresh_all_hazards()
    snap = freshness.source_freshness(corpus_db_path=str(isolated_hazards_db.parent / "none.db"))
    status = {e["source"]: e["status"] for e in snap["sources"]}
    assert status["gdacs"] == "fresh"
    assert status["eonet"] == "fresh"


def test_cli_exit_code_only_fails_when_every_feed_fails(isolated_hazards_db, monkeypatch):
    from datasources import hazards

    def _boom(now=None):
        raise hazards.HazardFetchError("down")

    monkeypatch.setattr("config.FIRMS_MAP_KEY", "", raising=False)
    monkeypatch.setattr("sys.argv", ["hazards", "--refresh"])
    monkeypatch.setattr(hazards, "fetch_gdacs_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_eonet_hazards", _boom)
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", lambda now=None: [])
    assert hazards.main() == 0
    monkeypatch.setattr(hazards, "fetch_usgs_earthquakes", _boom)
    assert hazards.main() == 1
