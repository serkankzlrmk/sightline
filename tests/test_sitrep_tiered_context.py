"""SITREP tier discipline: tier-1 figures only; tier-3 telemetry kept apart.

Contract: docs/DATA_INTEGRATION_PLAN.md §1 — only tier_1_core supplies exact
figures; tier_3_telemetry (and live hazards) appear in a separate "live
operational signals" block marked as awaiting field verification.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


@pytest.fixture()
def store(tmp_path):
    import datasources.indicators as ind

    ind.configure(str(tmp_path / "indicators.db"))
    ind.reset_schema_cache()
    yield ind
    ind.configure("")
    ind.reset_schema_cache()


def _point(ind, **kw):
    base = dict(
        source="iom_dtm",
        indicator="dtm_idp_caseload",
        country_iso3="SDN",
        measure_type="stock",
        source_tier="tier_1_core",
        as_of_date="2026-10-31",
        unit="individuals",
        value=100.0,
    )
    base.update(kw)
    return ind.IndicatorPoint(**base)


def _seed(ind):
    from datasources.hazards import store_hazards

    result = ind.store_points(
        [
            _point(ind, value=11_000_000, as_of_date="2026-09-30", round="20"),
            _point(ind, value=11_500_000, as_of_date="2026-10-31", round="21"),
            _point(
                ind, source="fts", indicator="fts_requirements_revised", measure_type="flow", unit="USD", value=4.2e9
            ),
            # Sub-national tier-1 point: not a national headline figure.
            _point(ind, admin_pcode="SD01", value=900_000),
            # Tier 2 context must never appear as a figure.
            _point(
                ind, source="imf", indicator="inflation", measure_type="rate", unit="%", source_tier="tier_2_context"
            ),
            # Tier 3 telemetry goes to live signals only.
            _point(
                ind,
                source="ioda",
                indicator="internet_outage_score",
                measure_type="signal",
                unit="index",
                value=0.73,
                source_tier="tier_3_telemetry",
            ),
        ]
    )
    assert result.get("rejected", 0) == 0, result
    now = datetime.now(UTC)
    store_hazards(
        [
            {
                "event_key": "gdacs:flood:1",
                "source": "gdacs",
                "source_tier": "tier_3_telemetry",
                "hazard_type": "flood",
                "severity": "Red",
                "country_iso3": "SDN",
                "country_name": "Sudan",
                "lat": 15.5,
                "lng": 32.5,
                "title": "Red flood alert in Sudan",
                "url": "https://gdacs.org/report/1",
                "event_date": "2026-12-05",
                "expires_at": (now + timedelta(days=3)).isoformat(),
                "fetched_at": now.isoformat(),
            }
        ],
        purge_expired=False,
    )


def test_figures_are_tier1_national_newest_only(store):
    from sitrep.tiered_context import fetch_tiered_context

    _seed(store)
    ctx = fetch_tiered_context("Sudan")
    assert ctx and ctx["country_iso3"] == "SDN"

    figures = {(f["source"], f["indicator"]): f for f in ctx["verified_figures"]}
    assert set(figures) == {("iom_dtm", "dtm_idp_caseload"), ("fts", "fts_requirements_revised")}
    assert figures[("iom_dtm", "dtm_idp_caseload")]["value"] == 11_500_000
    assert figures[("iom_dtm", "dtm_idp_caseload")]["round"] == "21"

    sources = {s["source"] for s in ctx["live_signals"]}
    assert sources == {"gdacs", "ioda"}


def test_prompt_keeps_signals_out_of_figures(store):
    from sitrep.tiered_context import (
        LIVE_SIGNALS_HEADING,
        VERIFIED_HEADING,
        fetch_tiered_context,
        format_tiered_for_prompt,
    )

    _seed(store)
    text = format_tiered_for_prompt(fetch_tiered_context("Sudan"))
    figures_part, signals_part = text.split(f"## {LIVE_SIGNALS_HEADING}")

    assert f"## {VERIFIED_HEADING}" in figures_part
    assert "11,500,000 individuals" in figures_part
    assert "Red flood alert" not in figures_part
    assert "internet_outage_score" not in figures_part
    assert "inflation" not in text

    assert "Red flood alert in Sudan" in signals_part
    assert "Do NOT use these as figures" in signals_part


def test_markdown_sections_and_report_assembly(store):
    from sitrep.report_assembly import assemble_report, generate_markdown
    from sitrep.tiered_context import LIVE_SIGNALS_HEADING, VERIFIED_HEADING, fetch_tiered_context

    _seed(store)
    ctx = fetch_tiered_context("Sudan")
    report = assemble_report(
        country="Sudan",
        event="test",
        clusters={},
        filtered_questions={},
        postprocessed_answers=[],
        cluster_summaries={},
        exec_summary={"summary": "s", "cited_paragraphs": {}, "cited_paragraphs_meta": {}, "full_paragraphs": []},
        tiered_context=ctx,
    )
    assert report["tiered_data"]["country_iso3"] == "SDN"
    md = generate_markdown(report)
    assert md.index(f"## {VERIFIED_HEADING}") < md.index(f"## {LIVE_SIGNALS_HEADING}")
    assert "Not used as figures" in md


def test_unknown_country_or_empty_store_returns_none(store):
    from sitrep.tiered_context import fetch_tiered_context, format_tiered_for_prompt, format_tiered_markdown

    assert fetch_tiered_context("Atlantis") is None
    assert fetch_tiered_context("Sudan") is None
    assert format_tiered_for_prompt(None) == ""
    assert format_tiered_markdown(None) == ""


def test_verified_figures_keep_displacement_and_drop_shadowed_hdx_funding(store):
    from sitrep.tiered_context import _verified_figures

    store.store_points(
        [
            _point(store, value=3_000_000),
            _point(
                store,
                source="fts",
                indicator="fts_funding_received_usd",
                measure_type="flow",
                unit="USD",
                value=1000.0,
                round="HSDN26",
                meta={"appeal_code": "HSDN26", "required_usd": 2000.0},
            ),
            _point(
                store,
                source="hdx",
                indicator="hdx_funding_received_usd",
                measure_type="flow",
                unit="USD",
                value=400.0,
                round="HSDN26",
                meta={"appeal_code": "HSDN26"},
            ),
        ]
    )
    names = {(f["source"], f["indicator"]) for f in _verified_figures("SDN", 20)}
    assert ("iom_dtm", "dtm_idp_caseload") in names
    assert ("fts", "fts_funding_received_usd") in names
    assert ("hdx", "hdx_funding_received_usd") not in names


def test_exclude_funding_drops_appeal_funding_and_keeps_displacement(store):
    from sitrep.tiered_context import _verified_figures, format_tiered_for_prompt

    store.store_points(
        [
            _point(store, value=3_000_000),
            _point(
                store,
                source="fts",
                indicator="fts_funding_received_usd",
                measure_type="flow",
                unit="USD",
                value=1000.0,
                round="HSDN26",
                meta={"appeal_code": "HSDN26", "required_usd": 2000.0},
            ),
        ]
    )
    names = {(f["source"], f["indicator"]) for f in _verified_figures("SDN", 20, exclude_funding=True)}
    assert ("iom_dtm", "dtm_idp_caseload") in names
    assert ("fts", "fts_funding_received_usd") not in names

    prompt = format_tiered_for_prompt(
        {
            "verified_figures": [
                {
                    "source": "iom_dtm",
                    "indicator": "dtm_idp_caseload",
                    "value": 3e6,
                    "unit": "individuals",
                    "measure_type": "stock",
                    "as_of_date": "2026-10-31",
                    "round": "",
                }
            ],
            "live_signals": [],
        }
    )
    assert "Together with any appeal funding lines above, these are the ONLY figures" in prompt
