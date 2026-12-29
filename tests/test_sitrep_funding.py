"""SITREP appeal funding: one row per appeal, never summed across appeals or plan years.

Covers the reader (current_funding), the HDX fallback, the HDX client context,
every SITREP formatter (each names its source and plan year), old saved reports,
and the bulletin refresh that drops the summed figures from cached summaries.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime

import pytest

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
FRESH = "2026-12-28T09:00:00+00:00"

APPEAL_FTS = {
    "appeal_code": "HSDN26",
    "appeal_name": "Sudan HRP 2026",
    "appeal_type": "HRP",
    "year": 2026,
    "source": "fts",
    "as_of_date": "2026-12-28",
    "fetched_at": FRESH,
    "required_usd": 2_870_000_000.0,
    "received_usd": 1_572_000_000.0,
    "gap_usd": 1_298_000_000.0,
    "coverage_pct": 54.8,
}
APPEAL_HDX = {
    "appeal_code": "HSDN25",
    "appeal_name": "Sudan HRP 2025",
    "year": 2025,
    "source": "hdx",
    "as_of_date": "2025-12-31",
    "required_usd": 1000.0,
    "received_usd": 250.0,
    "gap_usd": 750.0,
    "coverage_pct": 25.0,
}
APPEAL_REQUIREMENT_ONLY = {
    "appeal_code": "HSYR26",
    "appeal_name": "Syria; plan",
    "year": 2026,
    "source": "fts",
    "as_of_date": "2026-12-28",
    "required_usd": 500.0,
    "funding_status": "received not available",
}


@pytest.fixture()
def funding_store(tmp_path):
    from datasources import indicators as store

    store.configure(str(tmp_path / "indicators.db"))
    store.reset_schema_cache()
    yield store
    store.configure("")
    store.reset_schema_cache()


def _store_fts(store, *, code, year, received, required, name="", countries=("SDN",), sectors=None):
    meta = {
        "plan_id": code,
        "plan_name": name or f"{code} plan",
        "plan_type": "Humanitarian response plan",
        "appeal_code": code,
        "countries": list(countries),
        "required_usd": required,
    }
    if sectors is not None:
        meta["sectors"] = sectors
    store.store_points(
        [
            store.IndicatorPoint(
                source="fts",
                indicator="fts_funding_received_usd",
                country_iso3=countries[0] if len(countries) == 1 else "REG",
                value=received,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date=f"{year}-12-28",
                round=code,
                meta=meta,
                fetched_at=FRESH,
                reference_period_start=f"{year}-01-01",
                reference_period_end=f"{year}-12-31",
            )
        ]
    )


def _regional_syria(iso):
    """One stored regional plan (RSYR26) that lists the country."""
    return [{"source": "fts", "indicator": "fts_funding_received_usd", "meta": json.dumps({"appeal_code": "RSYR26"})}]


def _hdx_fund_rows():
    return [
        {
            "appeal_code": "HSDN26",
            "appeal_name": "Sudan HRP 2026",
            "requirements_usd": 2_870_000_000,
            "funding_usd": 1_572_000_000,
            "reference_period_start": "2026-01-01T00:00:00",
            "reference_period_end": "2026-12-31T00:00:00",
        },
        {
            "appeal_code": "HSDN25",
            "appeal_name": "Sudan HRP 2025",
            "requirements_usd": 1000,
            "funding_usd": 500,
            "reference_period_start": "2025-01-01T00:00:00",
            "reference_period_end": "2025-12-31T00:00:00",
        },
        {
            "appeal_code": "RSYR26",
            "appeal_name": "Regional Syria 2026",
            "requirements_usd": 900,
            "funding_usd": 100,
            "reference_period_start": "2026-01-01T00:00:00",
            "reference_period_end": "2026-12-31T00:00:00",
        },
        {
            "appeal_code": "HSDN27",
            "appeal_name": "Sudan HRP 2027",
            "requirements_usd": 3000,
            "funding_usd": 0,
            "reference_period_start": "2027-01-01T00:00:00",
            "reference_period_end": "2027-12-31T00:00:00",
        },
        {
            "appeal_code": "HSDN24",
            "appeal_name": "Sudan HRP 2024 (no requirement)",
            "requirements_usd": 0,
            "funding_usd": 0,
            "reference_period_start": "2024-01-01T00:00:00",
            "reference_period_end": "2024-12-31T00:00:00",
        },
    ]


# ── Reader: current_funding ─────────────────────────────────────────────────


def test_two_appeals_in_the_same_year_are_listed_separately(funding_store):
    from sightline_read import indicators

    _store_fts(funding_store, code="HSDN26", year=2026, received=1000.0, required=2000.0)
    _store_fts(funding_store, code="HSDN26B", year=2026, received=300.0, required=700.0, name="Sudan flash appeal")

    rows = indicators.current_funding("SDN", now=NOW)

    assert sorted(r["appeal_code"] for r in rows) == ["HSDN26", "HSDN26B"]
    by_code = {r["appeal_code"]: r for r in rows}
    assert by_code["HSDN26"]["received_usd"] == 1000.0
    assert by_code["HSDN26B"]["received_usd"] == 300.0
    assert all("total_usd" not in r and "total" not in r for r in rows)


def test_plan_year_after_the_current_year_is_left_out(funding_store):
    from sightline_read import indicators

    _store_fts(funding_store, code="HSDN26", year=2026, received=1000.0, required=2000.0)
    _store_fts(funding_store, code="HSDN27", year=2027, received=0.0, required=3000.0)

    rows = indicators.current_funding("SDN", now=NOW)

    assert [r["appeal_code"] for r in rows] == ["HSDN26"]
    assert all(r["year"] <= 2026 for r in rows)


def test_donor_and_sector_detail_is_not_part_of_the_sitrep_rows(funding_store):
    from datasources.indicators import FTS_DONOR_INDICATOR
    from sightline_read import indicators

    _store_fts(
        funding_store,
        code="HSDN26",
        year=2026,
        received=1000.0,
        required=2000.0,
        sectors=[{"name": "WASH", "required_usd": 500.0, "received_usd": 100.0, "coverage_pct": 20.0}],
    )
    funding_store.store_points(
        [
            funding_store.IndicatorPoint(
                source="fts",
                indicator=FTS_DONOR_INDICATOR,
                country_iso3="SDN",
                value=1000.0,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-12-28",
                round="HSDN26",
                meta={
                    "appeal_code": "HSDN26",
                    "donors": [{"name": "Donor A", "amount_usd": 600.0}],
                    "donor_count": 1,
                },
                fetched_at=FRESH,
                reference_period_start="2026-01-01",
                reference_period_end="2026-12-31",
            )
        ]
    )

    (row,) = indicators.current_funding("SDN", now=NOW)

    assert row["received_usd"] == 1000.0
    assert "donors" not in row
    assert not {"sectors", "sectors_omitted", "sectors_shared_usd", "sectors_not_specified_usd"} & set(row)


def test_empty_store_and_no_hdx_rows_gives_nothing(funding_store):
    from sightline_read import indicators

    assert indicators.current_funding("SDN", now=NOW) == []


def test_store_error_falls_back_to_hdx_rows(monkeypatch):
    from sightline_read import indicators

    def _broken(*args, **kwargs):
        raise sqlite3.OperationalError("indicator store unavailable")

    monkeypatch.setattr(indicators, "appeal_funding", _broken)
    monkeypatch.setattr(indicators, "_regional_rows", _regional_syria)

    rows = indicators.current_funding("SDN", hdx_rows=_hdx_fund_rows(), now=NOW)

    assert [r["appeal_code"] for r in rows] == ["HSDN26"]


def test_hdx_fallback_keeps_newest_started_year_and_skips_regional_and_future_plans(monkeypatch):
    from sightline_read import indicators

    monkeypatch.setattr(indicators, "appeal_funding", lambda *a, **k: {"appeals": [], "regional_appeals": []})
    monkeypatch.setattr(indicators, "_regional_rows", _regional_syria)

    rows = indicators.current_funding("SDN", hdx_rows=_hdx_fund_rows(), now=NOW)

    assert [r["appeal_code"] for r in rows] == ["HSDN26"]
    (row,) = rows
    assert row["year"] == 2026
    assert row["source"] == "hdx"
    assert row["required_usd"] == 2_870_000_000
    assert row["received_usd"] == 1_572_000_000
    assert row["coverage_pct"] == 54.8
    assert row["as_of_date"] == "2026-12-28"


def test_hdx_fallback_duplicates_keep_the_highest_funding(monkeypatch):
    from sightline_read import indicators

    monkeypatch.setattr(indicators, "appeal_funding", lambda *a, **k: {"appeals": [], "regional_appeals": []})
    monkeypatch.setattr(indicators, "_regional_rows", lambda iso: [])
    rows = [
        {
            "appeal_code": "HSDN26",
            "appeal_name": "A",
            "requirements_usd": 100,
            "funding_usd": 10,
            "reference_period_start": "2026-01-01",
            "reference_period_end": "2026-12-31",
        },
        {
            "appeal_code": "HSDN26",
            "appeal_name": "A",
            "requirements_usd": 100,
            "funding_usd": 40,
            "reference_period_start": "2026-01-01",
            "reference_period_end": "2026-12-31",
        },
    ]

    (row,) = indicators.current_funding("SDN", hdx_rows=rows, now=NOW)

    assert row["received_usd"] == 40


# ── Formatters: every line names its source and plan year ───────────────────


def test_funding_line_format_for_fts_row():
    from sitrep.hdx_enrichment import funding_lines

    (line,) = funding_lines([APPEAL_FTS])

    assert line == (
        "Sudan HRP 2026 (HSDN26, plan year 2026): $1,572,000,000 received of $2,870,000,000 required "
        "(54.8%), source OCHA FTS, as of 2026-12-28, retrieved 2026-12-28"
    )


def test_funding_line_names_hdx_source_and_semicolons_in_names_become_commas():
    from sitrep.hdx_enrichment import funding_lines

    hdx_line, req_line = funding_lines([APPEAL_HDX, APPEAL_REQUIREMENT_ONLY])

    assert "source HDX HAPI" in hdx_line
    assert "plan year 2025" in hdx_line
    assert "received not available" in req_line
    assert "Syria, plan" in req_line
    assert "Syria;" not in req_line


@pytest.fixture()
def two_appeals_context():
    return {
        "country": "Sudan",
        "country_code": "SDN",
        "summary": {},
        "data_sources": {},
        "funding_appeals": [APPEAL_FTS, APPEAL_HDX],
    }


def test_prompt_summary_prints_funding_lines_without_summing(two_appeals_context):
    from sitrep.hdx_enrichment import format_hdx_summary_for_prompt

    text = format_hdx_summary_for_prompt(two_appeals_context)

    assert "OCHA FTS" in text and "HDX HAPI" in text
    assert "plan year 2026" in text and "plan year 2025" in text
    assert "1,572,250,000" not in text and "2,871,000,000" not in text
    assert "Do not add up appeals or plan years" in text


def test_rag_context_prints_funding_when_only_funding_exists(two_appeals_context):
    from sitrep.hdx_enrichment import format_hdx_for_rag_context

    text = format_hdx_for_rag_context(two_appeals_context)

    assert "OCHA FTS" in text and "plan year 2026" in text
    assert "1,572,250,000" not in text


def test_narrative_prints_funding_lines_without_summing(two_appeals_context):
    from sitrep.hdx_enrichment import format_hdx_for_narrative

    text = format_hdx_for_narrative(two_appeals_context)

    assert "OCHA FTS" in text and "HDX HAPI" in text
    assert "plan year 2026" in text
    assert "1,572,250,000" not in text and "2,871,000,000" not in text


def test_bulletin_gives_one_key_figure_per_appeal_and_text_line(two_appeals_context):
    from sitrep.hdx_enrichment import format_hdx_for_bulletin

    result = format_hdx_for_bulletin({**two_appeals_context, "summary": {"risk_class": "High", "global_rank": 3}})

    funding = [kf for kf in result["key_figures"] if kf["label"].startswith("Funding")]
    assert [kf["label"] for kf in funding] == ["Funding 2026 HSDN26 (OCHA FTS)", "Funding 2025 HSDN25 (HDX HAPI)"]
    assert funding[0]["value"] == "55% funded"
    assert result["funding_appeals"] == [APPEAL_FTS, APPEAL_HDX]
    assert result["context_text"].startswith("HDX data: INFORM risk class: High")
    assert " Appeal funding: Sudan HRP 2026 (HSDN26, plan year 2026)" in result["context_text"]
    assert "Humanitarian funding" not in result["context_text"]


def test_bulletin_shows_at_most_three_funding_key_figures():
    from sitrep.hdx_enrichment import format_hdx_for_bulletin

    appeals = [dict(APPEAL_FTS, appeal_code=f"HSDN2{i}", year=2026) for i in range(5)]
    result = format_hdx_for_bulletin({"funding_appeals": appeals})

    assert len([kf for kf in result["key_figures"] if kf["label"].startswith("Funding")]) == 3


def test_fetch_hdx_context_keeps_a_context_with_only_funding(monkeypatch):
    from reliefweb_api import hdx_tools
    from sitrep import hdx_enrichment

    class _Client:
        def get_sitrep_context_sync(self, iso3):
            return {"summary": {}, "data_sources": {}, "funding_appeals": [APPEAL_FTS]}

    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: _Client())

    context = hdx_enrichment.fetch_hdx_context("Sudan")

    assert context is not None
    assert context["funding_appeals"] == [APPEAL_FTS]


# ── Client: funding_appeals replaces the summed totals ──────────────────────


def test_sitrep_context_uses_current_funding_and_drops_the_summed_keys(monkeypatch):
    from reliefweb_api.hdx_client import HDXClient, HDXResult
    from sightline_read import indicators

    seen = {}

    def _fake_current_funding(iso3, hdx_rows=None, now=None):
        seen["iso3"] = iso3
        seen["hdx_rows"] = hdx_rows
        return [APPEAL_FTS]

    monkeypatch.setattr(indicators, "current_funding", _fake_current_funding)
    client = HDXClient(app_identifier="test")
    hdx_funding = [{"appeal_code": "HSDN26", "requirements_usd": 1, "funding_usd": 1}]

    async def _overview(code):
        out = {}
        for key in ("availability", "refugees", "idps", "conflict", "national_risk", "operational_presence"):
            out[key] = HDXResult(success=False, tool=key, error="not in this test")
        out["funding"] = HDXResult(success=True, tool="funding", data=hdx_funding, count=1)
        return out

    client.get_country_overview = _overview
    context = asyncio.run(client.get_sitrep_context("SDN"))

    assert context["funding_appeals"] == [APPEAL_FTS]
    assert seen == {"iso3": "SDN", "hdx_rows": hdx_funding}
    assert "funding_required_usd" not in context["summary"]
    assert "funding_funded_usd" not in context["summary"]
    assert "funding" not in context["data_sources"]


def test_sitrep_context_passes_no_hdx_rows_when_the_funding_call_failed(monkeypatch):
    from reliefweb_api.hdx_client import HDXClient, HDXResult
    from sightline_read import indicators

    seen = {}

    def _fake_current_funding(iso3, hdx_rows=None, now=None):
        seen["hdx_rows"] = hdx_rows
        return []

    monkeypatch.setattr(indicators, "current_funding", _fake_current_funding)
    client = HDXClient(app_identifier="test")

    async def _overview(code):
        return {
            key: HDXResult(success=False, tool=key, error="down")
            for key in (
                "availability",
                "refugees",
                "idps",
                "funding",
                "conflict",
                "national_risk",
                "operational_presence",
            )
        }

    client.get_country_overview = _overview
    context = asyncio.run(client.get_sitrep_context("SDN"))

    assert context["funding_appeals"] == []
    assert seen["hdx_rows"] is None


# ── Saved reports and cached bulletins ──────────────────────────────────────


def test_old_saved_report_with_summed_keys_still_renders():
    from sitrep.report_assembly import generate_markdown

    report = {
        "file_name": "Sudan",
        "summary": "Summary text.",
        "hdx_data": {"summary": {"funding_required_usd": 2000.0, "funding_funded_usd": 1000.0}},
    }

    md = generate_markdown(report)

    assert "**Funding**: $1,000 of $2,000 (50.0%)" in md
    assert "## Appeal funding" not in md


def test_new_report_prints_appeal_lines_and_no_sum_even_without_a_summary():
    from sitrep.report_assembly import generate_markdown

    report = {
        "file_name": "Sudan",
        "summary": "Summary text.",
        "hdx_data": {"summary": {}, "funding_appeals": [APPEAL_FTS, APPEAL_HDX]},
    }

    md = generate_markdown(report)

    assert "## Appeal funding" in md
    assert "$1,572,000,000 received of $2,870,000,000 required (54.8%), source OCHA FTS" in md
    assert "source HDX HAPI" in md
    assert "1,572,250,000" not in md


def test_refresh_bulletin_funding_drops_the_summed_figure_from_a_cached_summary(monkeypatch):
    from sightline_read import indicators
    from sitrep.hdx_enrichment import refresh_bulletin_funding

    monkeypatch.setattr(indicators, "current_funding", lambda iso3, **k: [APPEAL_FTS])
    cached = {
        "key_figures": [
            {"label": "Refugees", "value": "100", "icon": "people"},
            {"label": "Funding", "value": "50% funded", "icon": "attach_money"},
            {"label": "Risk Level", "value": "High (#3)", "icon": "warning"},
        ],
        "context_text": (
            "HDX data: 100 refugees; Humanitarian funding: $1.0M funded of $2.0M required (50%); "
            "INFORM risk class: High, global rank: 3."
        ),
        "data_sources": {"funding": {"record_count": 1}, "refugees": {"record_count": 1}},
        "funding_appeals": [],
    }

    out = refresh_bulletin_funding(cached, "SDN")

    labels = [kf["label"] for kf in out["key_figures"]]
    assert labels == ["Refugees", "Funding 2026 HSDN26 (OCHA FTS)", "Risk Level"]
    assert out["key_figures"][1]["value"] == "55% funded"
    assert "$1.0M" not in out["context_text"]
    assert "Humanitarian funding" not in out["context_text"]
    assert out["context_text"].count("Appeal funding:") == 1
    assert "funding" not in out["data_sources"]
    assert "refugees" in out["data_sources"]
    assert out["funding_appeals"] == [APPEAL_FTS]


def test_refresh_bulletin_funding_uses_cached_appeals_when_the_store_has_none(monkeypatch):
    from sightline_read import indicators
    from sitrep.hdx_enrichment import refresh_bulletin_funding

    monkeypatch.setattr(indicators, "current_funding", lambda iso3, **k: [])
    cached = {"key_figures": [], "context_text": "", "data_sources": {}, "funding_appeals": [APPEAL_HDX]}

    out = refresh_bulletin_funding(cached, "SDN")

    assert [kf["label"] for kf in out["key_figures"]] == ["Funding 2025 HSDN25 (HDX HAPI)"]
    assert out["context_text"].startswith("Appeal funding: ")


def test_refresh_bulletin_funding_without_any_appeal_adds_nothing(monkeypatch):
    from sightline_read import indicators
    from sitrep.hdx_enrichment import refresh_bulletin_funding

    monkeypatch.setattr(indicators, "current_funding", lambda iso3, **k: [])
    cached = {
        "key_figures": [{"label": "Funding", "value": "50% funded", "icon": "attach_money"}],
        "context_text": "HDX data: Humanitarian funding: $1.0M funded of $2.0M required (50%).",
        "data_sources": {},
        "funding_appeals": [],
    }

    out = refresh_bulletin_funding(cached, "SDN")

    assert out["key_figures"] == []
    assert "Humanitarian funding" not in out["context_text"]
    assert "Appeal funding" not in out["context_text"]


def test_refresh_bulletin_funding_leaves_an_empty_dict_unchanged():
    from sitrep.hdx_enrichment import refresh_bulletin_funding

    assert refresh_bulletin_funding({}, "SDN") == {}


def test_hdx_fallback_without_a_funding_value_is_not_reported_as_zero(monkeypatch):
    from sightline_read import indicators
    from sitrep.hdx_enrichment import funding_lines

    monkeypatch.setattr(indicators, "appeal_funding", lambda *_a, **_k: {"appeals": [], "regional_appeals": []})
    monkeypatch.setattr(indicators, "_regional_rows", lambda _iso: [])
    year = datetime.now(UTC).year
    raw = {
        "appeal_code": "HSDN",
        "appeal_name": "Sudan plan",
        "requirements_usd": 100,
        "funding_usd": None,
        "reference_period_start": f"{year}-01-01",
        "reference_period_end": f"{year}-12-31",
    }
    (row,) = indicators.current_funding("SDN", hdx_rows=[raw])
    assert "received_usd" not in row and "coverage_pct" not in row
    assert "received not available" in funding_lines([row])[0]
