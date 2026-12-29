"""Local-first funding (OCHA FTS primary, HDX fallback) and hazard (GDACS, EONET) chat tools."""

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


def _refresh_fetched_at(source=None, fetched_at=None):
    conn = indicators.connect()
    try:
        stamp = fetched_at or _now_iso()
        if source:
            conn.execute("UPDATE indicator_points SET fetched_at=? WHERE source=?", (stamp, source))
        else:
            conn.execute("UPDATE indicator_points SET fetched_at=?", (stamp,))
        conn.commit()
    finally:
        conn.close()


def _seed_funding(years=(2025, 2026)):
    """HSDN is an FTS appeal (received, gap, pledged, sectors); FSDN is an HDX-only appeal."""
    pts = []
    for year in years:
        yy = str(year)[2:]
        hrp, flash = f"HSDN{yy}", f"FSDN{yy}"
        fts_meta = {
            "plan_id": "1514",
            "plan_name": f"Sudan HRP {year}",
            "plan_type": "HRP",
            "appeal_code": hrp,
            "required_usd": 1000.0,
            "sectors": [{"name": "Food Security", "required_usd": 600.0, "received_usd": 300.0, "coverage_pct": 50.0}],
            "sectors_shared_usd": 20.0,
            "sectors_not_specified_usd": 5.0,
        }
        pts += [
            _point("fts", "fts_funding_received_usd", 400.0, year, hrp, fts_meta),
            _point("fts", "fts_funding_gap_usd", 600.0, year, hrp, fts_meta),
            _point("fts", "fts_funding_pledged_usd", 50.0, year, hrp, fts_meta),
            _point("fts", "fts_funding_coverage_pct", 40.0, year, hrp, fts_meta, unit="percent", measure="rate"),
            _point("fts", "fts_requirements_revised", 1000.0, year, hrp, {"plan_id": "1514", "appeal_code": hrp}),
        ]
        hdx_meta = {"appeal_code": flash, "appeal_name": f"Sudan Flash Appeal {year}", "appeal_type": "Flash Appeal"}
        pts += [
            _point("hdx", "hdx_funding_required_usd", 500.0, year, flash, hdx_meta),
            _point("hdx", "hdx_funding_received_usd", 100.0, year, flash, hdx_meta),
            _point("hdx", "hdx_funding_coverage_pct", 20.0, year, flash, hdx_meta, unit="percent", measure="rate"),
        ]
    indicators.store_points(pts)
    _refresh_fetched_at()


def test_funding_local_is_none_without_stored_rows(store):
    assert local_first.funding_local("hdx_get_funding", "SDN") is None


def test_all_three_funding_tools_serve_fts_appeals_locally(store, monkeypatch):
    _seed_funding()
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: pytest.fail("live HDX called"))
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: pytest.fail("live FTS called"))
    hdx = json.loads(hdx_tools.hdx_get_funding.invoke({"country_code": "SDN"}))
    assert hdx["served_from"] == "local" and hdx["scope"] == "per_appeal"
    hrp = next(a for a in hdx["appeals"] if a["appeal_code"] == "HSDN26")
    assert hrp["source"] == "fts"
    assert (hrp["received_usd"], hrp["gap_usd"], hrp["pledged_usd"]) == (400.0, 600.0, 50.0)
    assert hrp["sectors"][0]["name"] == "Food Security"
    assert (hrp["sectors_shared_usd"], hrp["sectors_not_specified_usd"]) == (20.0, 5.0)
    flash = next(a for a in hdx["appeals"] if a["appeal_code"] == "FSDN26")
    assert flash["source"] == "hdx" and flash["received_usd"] == 100.0
    for tool in (fts_tools.fts_get_funding_plan, fts_tools.fts_get_funding_gap):
        body = json.loads(tool.invoke({"country_code": "SDN", "year": 2026}))
        assert body["served_from"] == "local" and body["tool"] == tool.name
        assert {a["appeal_code"] for a in body["appeals"]} == {"HSDN26", "FSDN26"}
        assert "closing year" in body["note"] and "must not be added" in body["note"]


def test_hdx_answers_an_appeal_when_its_fts_received_point_is_expired(store, monkeypatch):
    year = datetime.now(UTC).year  # the current plan year: its FTS window is 72 hours
    code = f"HSDN{str(year)[2:]}"
    _seed_funding(years=(year,))
    indicators.store_points([_point("hdx", "hdx_funding_received_usd", 250.0, year, code, {"appeal_code": code})])
    _refresh_fetched_at()
    stale = (datetime.now(UTC) - timedelta(hours=73)).isoformat(timespec="seconds")
    _refresh_fetched_at(source="fts", fetched_at=stale)
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: None)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": year}))
    assert body["served_from"] == "local"
    hrp = next(a for a in body["appeals"] if a["appeal_code"] == code)
    assert hrp["source"] == "hdx" and hrp["received_usd"] == 250.0


def test_closing_year_fts_row_five_days_old_is_served_locally(store, monkeypatch):
    closed = datetime.now(UTC).year - 1  # a closed plan year keeps its FTS rows for 10 days
    code = f"HSDN{str(closed)[2:]}"
    indicators.store_points(
        [_point("fts", "fts_funding_received_usd", 400.0, closed, code, {"appeal_code": code, "required_usd": 1000.0})]
    )
    five_days = (datetime.now(UTC) - timedelta(days=5)).isoformat(timespec="seconds")
    _refresh_fetched_at(source="fts", fetched_at=five_days)
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: pytest.fail("live FTS called"))
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": closed}))
    assert body["served_from"] == "local"
    assert body["warnings"] == []
    assert body["freshness"]["ttl_s"] == 8 * 86400
    assert body["freshness"]["hard_max_age_s"] == 10 * 86400


def test_requirement_only_appeal_is_marked_as_received_not_available(store, monkeypatch):
    indicators.store_points(
        [
            _point(
                "fts",
                "fts_requirements_revised",
                900.0,
                2026,
                "HNEW26",
                {"plan_id": "1600", "plan_name": "Sudan Anticipatory 2026", "appeal_code": "HNEW26"},
            )
        ]
    )
    _refresh_fetched_at()
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: pytest.fail("live FTS called"))
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    (row,) = body["appeals"]
    assert row["required_usd"] == 900.0
    assert row["funding_status"] == "received not available"
    assert "received_usd" not in row


def test_fts_year_zero_means_the_current_year(store, monkeypatch):
    current = datetime.now(UTC).year
    _seed_funding(years=(2025, current))
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: pytest.fail("live FTS called"))
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN"}))
    assert body["served_from"] == "local"
    assert body["appeals"] and all(a["appeal_code"].endswith(str(current)[2:]) for a in body["appeals"])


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


def test_flag_off_sends_fts_tools_to_the_live_plan_list(store, monkeypatch):
    _seed_funding()
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_funding")
    fake = _FakeFTS([_plan(1, ["SDN"])])
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: fake)
    body = json.loads(fts_tools.fts_get_funding_gap.invoke({"country_code": "SDN", "year": 2026}))
    assert "served_from" not in body and body["source"] == "fts"
    assert fake.flow_calls == [1]


def test_fts_tools_stay_live_for_a_year_without_stored_rows(store, monkeypatch):
    _seed_funding()
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: None)
    live = fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2024})
    assert "served_from" not in live


class _FakeFTS:
    """Stands in for FTSClient: a plan list plus per-plan flow results; records every flow call."""

    def __init__(self, plans, errors=None):
        self.plans = plans
        self.errors = errors or {}
        self.flow_calls = []
        self.waits = []  # wait flag of every call, chat callers must pass False

    def get_country_plans(self, iso3, year, wait=True):
        self.waits.append(wait)
        return {"ok": True, "data": self.plans}

    def get_plan_flow(self, plan_id, wait=True):
        self.waits.append(wait)
        self.flow_calls.append(plan_id)
        if plan_id in self.errors:
            return self.errors[plan_id]
        return {"ok": True, "data": _flow(total=100.0)}


def _flow(total):
    return {
        "requirements": {"objects": [{"name": "Food Security", "objectType": "Cluster", "origRequirements": 1000.0}]},
        "report3": {
            "fundingTotals": {
                "total": total,
                "objects": [
                    {
                        "type": "Cluster",
                        "direction": "destination",
                        "singleFundingObjects": [{"name": "Food Security", "totalFunding": total}],
                    }
                ],
            },
            "pledgeTotals": {"total": 0, "objects": []},
        },
    }


def _plan(plan_id, countries):
    return {
        "id": plan_id,
        "name": f"Plan {plan_id}",
        "category": "HRP",
        "orig_requirements": 900.0,
        "revised_requirements": 1000.0,
        "emergencies": [],
        "appeal_code": f"HSDN{plan_id:02d}",
        "countries": countries,
    }


def test_live_fts_is_single_country_first_and_fetches_at_most_five_flows(store, monkeypatch):
    plans = [_plan(i, ["SDN"]) for i in range(1, 7)] + [_plan(7, ["SDN", "ETH"])]
    fake = _FakeFTS(plans)
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: fake)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    assert "served_from" not in body and body["source"] == "fts"
    assert fake.flow_calls == [1, 2, 3, 4, 5]
    assert len(body["appeals"]) == 6 and len(body["regional_appeals"]) == 1
    first = body["appeals"][0]
    assert first["received_usd"] == 100.0 and first["required_usd"] == 1000.0
    assert first["gap_usd"] == 900.0 and first["coverage_pct"] == 10.0
    assert first["country_specific"] is True and first["source"] == "fts"
    assert body["appeals"][5]["funding_status"] == "received not available"
    (regional,) = body["regional_appeals"]
    assert regional["country_specific"] is False and regional["countries"] == ["SDN", "ETH"]
    assert "received_usd" not in regional


def test_live_fts_never_waits_and_rows_carry_the_plan_year(store, monkeypatch):
    plans = [_plan(1, ["SDN"]), _plan(2, ["SDN", "ETH"])]
    fake = _FakeFTS(plans)
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: fake)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    assert fake.waits and all(wait is False for wait in fake.waits)
    assert [row["year"] for row in body["appeals"] + body["regional_appeals"]] == [2026, 2026]


def test_live_fts_stops_calling_after_a_rate_limit(store, monkeypatch):
    plans = [_plan(1, ["SDN"]), _plan(2, ["SDN"]), _plan(3, ["SDN"])]
    limited = {"ok": False, "error": "FTS rate limited", "status_code": 429, "error_class": "rate_limit"}
    fake = _FakeFTS(plans, errors={2: limited})
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: fake)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    assert fake.flow_calls == [1, 2]
    assert ["received_usd" in row for row in body["appeals"]] == [True, False, False]
    assert body["appeals"][2]["funding_status"] == "received not available"
    assert any("rate limit" in warning.lower() for warning in body["warnings"])


def test_live_fts_keeps_going_after_a_server_error_on_one_plan(store, monkeypatch):
    plans = [_plan(1, ["SDN"]), _plan(2, ["SDN"]), _plan(3, ["SDN"])]
    broken = {"ok": False, "error": "FTS HTTP 500", "status_code": 500, "error_class": "server"}
    fake = _FakeFTS(plans, errors={2: broken})
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: fake)
    body = json.loads(fts_tools.fts_get_funding_plan.invoke({"country_code": "SDN", "year": 2026}))
    assert fake.flow_calls == [1, 2, 3]
    assert ["received_usd" in row for row in body["appeals"]] == [True, False, True]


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


def test_donors_are_in_the_stored_answer_without_a_live_call(store, monkeypatch):
    _seed_funding()
    donor_meta = {"appeal_code": "HSDN26", "donors": [{"name": "Donor A", "amount_usd": 200.0}], "donor_count": 1}
    indicators.store_points([_point("fts", indicators.FTS_DONOR_INDICATOR, 400.0, 2026, "HSDN26", donor_meta)])
    _refresh_fetched_at()
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: pytest.fail("live HDX called"))
    monkeypatch.setattr(fts_tools, "get_fts_client", lambda: pytest.fail("live FTS called"))
    hdx = json.loads(hdx_tools.hdx_get_funding.invoke({"country_code": "SDN"}))
    hrp = next(a for a in hdx["appeals"] if a["appeal_code"] == "HSDN26")
    assert hrp["donors"]["total_usd"] == 400.0
    assert hrp["donors"]["top"] == [{"name": "Donor A", "amount_usd": 200.0, "share_pct": 50.0}]
    assert "own date" in hdx["note"] and "whole plan" in hdx["note"]
