"""
sightline_read.indicators — tier-aware number reads for the MCP surface.

Sightline's indicator store enforces three data-quality tiers
(docs/DATA_INTEGRATION_PLAN.md). This module never blends them: every returned
point keeps its tier and as-of date, and callers can filter explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SeriesQuery:
    country_iso3: str = ""
    indicators: tuple[str, ...] = ()
    tier: str = ""
    limit: int = 50


_PREFERRED = (
    "dtm_idp_caseload",
    "fts_requirements_revised",
    "fts_requirements_original",
    "hdx_refugees_total",
    "hdx_idps_total",
)


def series(query: SeriesQuery) -> dict:
    """Latest reading per indicator for a country (tier-labelled)."""
    from datasources import latest_indicators

    rows = latest_indicators(
        country_iso3=query.country_iso3 or None,
        tier=query.tier or None,
        limit=max(1, min(int(query.limit or 50), 200)),
    )
    wanted = {i for i in query.indicators if i}
    points = []
    for row in rows:
        if wanted and row["indicator"] not in wanted:
            continue
        points.append(
            {
                "indicator": row["indicator"],
                "country_iso3": row["country_iso3"],
                "admin_pcode": row["admin_pcode"] or None,
                "value": row["value"],
                "unit": row["unit"],
                "measure_type": row["measure_type"],
                "tier": row["source_tier"],
                "as_of_date": row["as_of_date"],
                "round": row["round"] or None,
                "source": row["source"],
            }
        )
    points.sort(key=lambda p: (p["tier"], p["indicator"]))
    tiers = {p["tier"] for p in points}
    return {
        "points": points,
        "tiers": sorted(tiers),
        "mixed_tiers": len(tiers) > 1,
        "tier_note": _TIER_NOTE,
    }


_TIER_NOTE = (
    "tier_1_core values are official/standardized and may be quoted as facts. "
    "tier_2_context values are analytical context. tier_3_telemetry values are "
    "unverified early-warning signals: always present them separately as "
    "'live operational signals' with field verification pending, and never mix "
    "them into the same total as tier_1 numbers."
)


def available() -> dict:
    from datasources import indicator_quality_report, indicator_summary

    summary = indicator_summary() or {}
    quality = indicator_quality_report() or {}
    return {
        "points": summary.get("points", 0),
        "countries": summary.get("countries", 0),
        "by_tier": summary.get("by_tier", {}),
        "by_source": summary.get("by_source", []),
        "stale_sources": quality.get("stale_sources", []),
        "tier_conflicts": quality.get("tier_conflict_count", 0),
        "tier_note": _TIER_NOTE,
    }
