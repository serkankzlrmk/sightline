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
