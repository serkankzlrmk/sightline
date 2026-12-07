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


def test_query_indicators_returns_provenance(store):
    from reliefweb_api.indicator_tools import query_indicators

    payload = json.loads(query_indicators.invoke({"country_iso3": "SDN"}))
    assert payload["points"]
    for item in payload["points"]:
        assert {"source_url", "reference_period", "fetched_at", "provenance_complete"} <= set(item)
        assert item["source_url"].startswith("https://")
