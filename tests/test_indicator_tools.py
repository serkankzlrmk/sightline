"""Tests for the agent's read path into the tiered indicator store."""

import json

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """Isolated indicator DB with a couple of points from two tiers."""
    from datasources import indicators

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()

    indicators.store_points(
        [
            indicators.IndicatorPoint(
                source="iom_dtm",
                indicator="dtm_idp_caseload",
                country_iso3="SDN",
                value=2345678,
                unit="individuals",
                measure_type="stock",
                source_tier="tier_1_core",
                as_of_date="2026-11-30",
                round="12",
            ),
            indicators.IndicatorPoint(
                source="fts",
                indicator="fts_requirements_revised",
                country_iso3="SDN",
                value=1200000,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-12-31",
                round="3",
            ),
            indicators.IndicatorPoint(
                source="gdelt",
                indicator="news_tone",
                country_iso3="SDN",
                value=-3.2,
                unit="",
                measure_type="signal",
                source_tier="tier_3_telemetry",
                as_of_date="2026-11-30",
            ),
        ]
    )
    yield indicators
    indicators.reset_schema_cache()


def _run(tool_fn, **kwargs) -> dict:
    return json.loads(tool_fn.invoke(kwargs))


def test_query_indicators_reads_store(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, country_iso3="SDN")
    assert data["ok"] is True
    assert data["count"] == 3
    names = {p["indicator"] for p in data["points"]}
    assert names == {"dtm_idp_caseload", "fts_requirements_revised", "news_tone"}
    # multi-tier result must warn instead of blending
    assert "warning" in data


def test_query_indicators_tier_filter(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, country_iso3="SDN", tier="tier_1_core")
    assert data["count"] == 2
    assert {p["tier"] for p in data["points"]} == {"tier_1_core"}
    assert "warning" not in data


def test_query_indicators_indicator_filter(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, indicator="dtm_idp_caseload")
    assert data["count"] == 1
    assert data["points"][0]["value"] == 2345678
    assert data["points"][0]["unit"] == "individuals"
    assert data["points"][0]["as_of_date"] == "2026-11-30"


def test_query_indicators_invalid_tier_is_reported_not_raised(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, tier="tier_9")
    assert data["ok"] is False
    assert "tier" in data["error"]


def test_query_indicators_empty_store_is_ok(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, country_iso3="UKR")
    assert data == {"ok": True, "count": 0, "points": []}


def test_query_indicators_caps_limit(store):
    from reliefweb_api.indicator_tools import query_indicators

    data = _run(query_indicators, limit=5000)
    assert data["count"] <= 50


def test_indicator_availability_reports_volume(store):
    from reliefweb_api.indicator_tools import indicator_availability

    data = _run(indicator_availability)
    assert data["ok"] is True
    assert data["points"] == 3
    assert data["by_tier"]["tier_1_core"] == 2
    assert data["tier_conflicts"] == 0


def test_indicator_tools_registered_in_agent():
    """Both tools must reach the agent registry (role/mode filtering + obs)."""
    import agent.relief_agent as ra

    assert "query_indicators" in ra.tools_by_name
    assert "indicator_availability" in ra.tools_by_name
    assert ra.TOOL_GROUP_MAP["query_indicators"] == "Indicators"
    assert any(t.name == "query_indicators" for t in ra.all_tools)


# ── Cross-source discrepancies: same quantity, different official figures ──


def _idp_point(indicators, source, indicator, value, as_of):
    return indicators.IndicatorPoint(
        source=source,
        indicator=indicator,
        country_iso3="SDN",
        value=value,
        unit="individuals",
        measure_type="stock",
        source_tier="tier_1_core",
        as_of_date=as_of,
    )


def test_source_discrepancies_flags_disagreeing_idp_figures(store):
    indicators = store
    indicators.store_points(
        [
            _idp_point(indicators, "hdx", "hdx_idps_total", 6_794_467, "2026-09-30"),
            # IDMC publishes conflict and disaster stocks: the comparable figure is the sum.
            _idp_point(indicators, "idmc", "idmc_idps_conflict", 9_117_000, "2025-12-31"),
            _idp_point(indicators, "idmc", "idmc_idps_disaster", 50_000, "2025-12-31"),
        ]
    )
    (found,) = indicators.source_discrepancies(country_iso3="SDN")
    assert found["measure"] == "idps"
    by_indicator = {r["indicator"]: r for r in found["readings"]}
    # The fixture's DTM caseload (2.35M) is a third reading.
    assert set(by_indicator) == {"dtm_idp_caseload", "hdx_idps_total", "idmc_idps_total"}
    assert by_indicator["idmc_idps_total"]["value"] == 9_167_000
    assert by_indicator["idmc_idps_total"]["components"] == ["idmc_idps_conflict", "idmc_idps_disaster"]
    assert by_indicator["hdx_idps_total"]["as_of_date"] == "2026-09-30"
    assert found["spread_pct"] > 15
    assert "do not average" in found["guidance"]


def test_source_discrepancies_ignores_close_figures(store):
    indicators = store
    indicators.store_points([_idp_point(indicators, "hdx", "hdx_idps_total", 2_400_000, "2026-09-30")])
    # 2.35M (DTM) vs 2.40M (HDX) is a 2% spread: no discrepancy.
    assert indicators.source_discrepancies(country_iso3="SDN") == []
    assert indicators.source_discrepancies(country_iso3="SDN", threshold_pct=1.0)


def test_quality_report_and_agent_tools_surface_discrepancies(store):
    from reliefweb_api.indicator_tools import indicator_availability, query_indicators

    indicators = store
    indicators.store_points([_idp_point(indicators, "hdx", "hdx_idps_total", 6_794_467, "2026-09-30")])
    report = indicators.quality_report()
    assert report["source_discrepancy_count"] == 1
    assert report["source_discrepancies"][0]["country_iso3"] == "SDN"

    assert _run(indicator_availability)["source_discrepancies"] == 1
    data = _run(query_indicators, country_iso3="SDN")
    assert data["source_discrepancies"][0]["measure"] == "idps"
    # A query without a country never pays for the check.
    assert "source_discrepancies" not in _run(query_indicators, indicator="dtm_idp_caseload")


def test_query_indicators_returns_provenance(store):
    from reliefweb_api.indicator_tools import query_indicators

    payload = json.loads(query_indicators.invoke({"country_iso3": "SDN"}))
    assert payload["points"]
    for item in payload["points"]:
        assert {"source_url", "reference_period", "fetched_at", "provenance_complete"} <= set(item)
        assert item["source_url"].startswith("https://")


def test_query_indicators_country_read_keeps_one_row_per_appeal(store):
    from datetime import UTC, datetime

    from reliefweb_api.indicator_tools import query_indicators

    indicators = store
    just_now = datetime.now(UTC).isoformat(timespec="seconds")
    indicators.store_points(
        [
            indicators.IndicatorPoint(
                source="fts",
                indicator="fts_funding_received_usd",
                country_iso3="SDN",
                value=1000.0,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-12-12",
                round="HSDN26",
                meta={"appeal_code": "HSDN26", "required_usd": 2000.0},
                fetched_at=just_now,
            ),
            indicators.IndicatorPoint(
                source="hdx",
                indicator="hdx_funding_received_usd",
                country_iso3="SDN",
                value=400.0,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-12-12",
                round="HSDN26",
                meta={"appeal_code": "HSDN26"},
                fetched_at=just_now,
            ),
        ]
    )
    payload = _run(query_indicators, country_iso3="SDN")
    funding = [p for p in payload["points"] if p["indicator"].endswith("_funding_received_usd")]
    assert [(p["source"], p["value"]) for p in funding] == [("fts", 1000.0)]
    # An explicit indicator filter still returns exactly what was asked.
    explicit = _run(query_indicators, indicator="hdx_funding_received_usd", country_iso3="SDN")
    assert [p["source"] for p in explicit["points"]] == ["hdx"]


def _donor_point(indicators, as_of: str, round_: str = "HSDN26"):
    return indicators.IndicatorPoint(
        source="fts",
        indicator=indicators.FTS_DONOR_INDICATOR,
        country_iso3="SDN",
        value=1000.0,
        unit="USD",
        measure_type="flow",
        source_tier="tier_1_core",
        as_of_date=as_of,
        round=round_,
        meta={"appeal_code": round_, "donors": [{"name": "UK", "amount_usd": 1000.0}]},
    )


def test_query_indicators_never_returns_the_donor_breakdown_as_a_figure(store):
    from reliefweb_api.indicator_tools import query_indicators

    store.store_points([_donor_point(store, "2026-12-20")])

    country = _run(query_indicators, country_iso3="SDN")
    assert all(p["indicator"] != store.FTS_DONOR_INDICATOR for p in country["points"])
    filtered = _run(query_indicators, indicator=store.FTS_DONOR_INDICATOR)
    assert filtered["ok"] is True and filtered["points"] == []
    everything = _run(query_indicators)
    assert all(p["indicator"] != store.FTS_DONOR_INDICATOR for p in everything["points"])


def test_query_indicators_hides_donors_before_applying_the_cap(store):
    from reliefweb_api.indicator_tools import query_indicators

    store.store_points([_donor_point(store, f"2026-12-{day:02d}", round_=f"HC{day:02d}") for day in range(1, 26)])

    data = _run(query_indicators, limit=5)
    assert data["ok"] is True
    assert all(p["indicator"] != store.FTS_DONOR_INDICATOR for p in data["points"])
    assert "dtm_idp_caseload" in {p["indicator"] for p in data["points"]}
    assert len(data["points"]) <= 5
