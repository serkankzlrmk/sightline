"""Local-first funding (HDX, FTS) and hazard (GDACS, EONET) chat tools."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from datasources import hazards, indicators
from reliefweb_api import eonet_tools, fts_tools, gdacs_tools, hdx_tools
from sightline_read import local_first


@pytest.fixture
def store(tmp_path, monkeypatch):
    indicators.configure(str(tmp_path / "ind.db"))
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    yield
    indicators.configure("")
    indicators.reset_schema_cache()


def _now_iso():
    return datetime.now(UTC).isoformat(timespec="seconds")


def _point(source, indicator, value, year, round_, meta, unit="USD", measure="flow", country="SDN"):
    return indicators.IndicatorPoint(
        source=source,
        indicator=indicator,
        country_iso3=country,
        value=value,
        unit=unit,
        measure_type=measure,
        as_of_date=f"{year}-06-30",
        round=round_,
        meta=meta,
        reference_period_start=f"{year}-01-01",
        reference_period_end=f"{year}-12-31",
    )


def _refresh_fetched_at():
    conn = indicators.connect()
    try:
        conn.execute("UPDATE indicator_points SET fetched_at=?", (_now_iso(),))
        conn.commit()
    finally:
        conn.close()


def _seed_funding():
    pts = []
    for year in (2025, 2026):
        yy = str(year)[2:]
        for appeal, name in ((f"HSDN{yy}", "Sudan HRP"), (f"FSDN{yy}", "Sudan Flash Appeal")):
            meta = {"appeal_code": appeal, "appeal_name": f"{name} {year}"}
            pts += [
                _point("hdx", "hdx_funding_required_usd", 1000.0, year, appeal, meta),
                _point("hdx", "hdx_funding_received_usd", 400.0, year, appeal, meta),
                _point("hdx", "hdx_funding_coverage_pct", 40.0, year, appeal, meta, unit="percent", measure="rate"),
            ]
    pts.append(
        _point(
            "fts",
            "fts_requirements_revised",
            2_000_000.0,
            2026,
            "3",
            {"plan_id": "1001", "plan_name": "Sudan HRP 2026"},
        )
    )
    indicators.store_points(pts)
    _refresh_fetched_at()


def test_funding_keeps_every_appeal_of_the_newest_year(store):
    _seed_funding()
    res = local_first.resolve("hdx.funding", "SDN")
    assert res["served_from"] == "local"
    rounds = {p["round"] for p in res["points"]}
    assert rounds == {"HSDN26", "FSDN26"}
    assert all(p["label"].endswith("2026") for p in res["points"])
    assert len(res["points"]) == 6
    older = local_first.resolve("hdx.funding", "SDN", year=2025)
    assert {p["label"] for p in older["points"]} == {"Sudan HRP 2025", "Sudan Flash Appeal 2025"}


def test_hdx_get_funding_serves_local_without_calling_hdx(store, monkeypatch):
    _seed_funding()
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: pytest.fail("live HDX called"))
    body = json.loads(hdx_tools.hdx_get_funding.invoke({"country_code": "SDN"}))
    assert body["served_from"] == "local"
    assert body["scope"] == "per_appeal"


def test_fts_tools_serve_local_only_for_a_stored_year(store, monkeypatch):
    _seed_funding()
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: None)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    assert body["served_from"] == "local"
    assert body["points"][0]["plan_id"] == "1001"
    gap = json.loads(fts_tools.fts_get_funding_gap.invoke({"country_code": "SDN", "year": 2026}))
    assert gap["tool"] == "fts_get_funding_gap"
    # No stored 2024 plans: the live path runs (here: unavailable client error).
    live = fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2024})
    assert "served_from" not in live


def test_flag_off_keeps_live_path(store, monkeypatch):
    _seed_funding()
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "0")
    calls = []

    class Stub:
        def get_funding_sync(self, **kw):
            calls.append(kw)

            class R:
                def to_dict(self):
                    return {"live": True}

            return R()

    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: Stub())
    hdx_tools.hdx_get_funding.invoke({"country_code": "SDN"})
    assert calls


def _seed_hazards(fetched_at=None):
    fetched = fetched_at or _now_iso()
    rows = [
        {
            "event_key": "gdacs:EQ:1",
            "source": "gdacs",
            "hazard_type": "earthquake",
            "severity": "Red",
            "country_iso3": "TUR",
            "country_name": "Türkiye",
            "title": "M6.8 earthquake",
            "event_date": _now_iso(),
            "fetched_at": fetched,
        },
        {
            "event_key": "gdacs:FL:2",
            "source": "gdacs",
            "hazard_type": "flood",
            "severity": "Orange",
            "country_iso3": "PAK",
            "country_name": "Pakistan",
            "title": "Flood",
            "event_date": _now_iso(),
            "fetched_at": fetched,
        },
        {
            "event_key": "eonet:1",
            "source": "nasa_eonet",
            "hazard_type": "wildfire",
            "severity": "Green",
            "title": "Wildfire",
            "event_date": (datetime.now(UTC) - timedelta(days=20)).isoformat(),
            "fetched_at": fetched,
        },
    ]
    conn = indicators.connect()
    try:
        hazards._ensure_hazards_schema(conn)
        for r in rows:
            conn.execute(
                "INSERT INTO live_hazards(event_key, source, hazard_type, severity, country_iso3, country_name, "
                "title, event_date, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    r["event_key"],
                    r["source"],
                    r["hazard_type"],
                    r["severity"],
                    r.get("country_iso3", ""),
                    r.get("country_name", ""),
                    r["title"],
                    r["event_date"],
                    r["fetched_at"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_gdacs_alerts_from_store_with_filters(store, monkeypatch):
    _seed_hazards()
    monkeypatch.setattr(gdacs_tools, "get_gdacs_client", lambda: pytest.fail("live GDACS called"))
    body = json.loads(gdacs_tools.gdacs_get_alerts.invoke({"event_type": "EQ"}))
    assert body["served_from"] == "local"
    assert [e["event_key"] for e in body["events"]] == ["gdacs:EQ:1"]
    by_level = json.loads(gdacs_tools.gdacs_get_alerts.invoke({"alert_level": "Orange"}))
    assert [e["country_iso3"] for e in by_level["events"]] == ["PAK"]
    none = json.loads(gdacs_tools.gdacs_get_alerts.invoke({"country_iso3": "JPN"}))
    assert none["count"] == 0  # fresh store, no matching event: a valid answer


def test_stale_hazard_store_falls_back_to_live(store, monkeypatch):
    _seed_hazards(fetched_at=(datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds"))
    assert local_first.hazards_local("gdacs_get_alerts") is None


def test_eonet_days_filter(store, monkeypatch):
    _seed_hazards()
    monkeypatch.setattr(eonet_tools, "get_eonet_client", lambda: None)
    body = json.loads(eonet_tools.eonet_events.invoke({"days": 7}))
    assert body["served_from"] == "local" and body["count"] == 0
    body = json.loads(eonet_tools.eonet_events.invoke({"days": 30, "category": "wildfires"}))
    assert body["count"] == 1
