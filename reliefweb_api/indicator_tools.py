"""
Indicator tools — the agent's read path into the tiered indicator store.

The store (datasources/indicators.py) holds typed, dated, place-anchored
numbers with a mandatory data-quality tier. This tool is deliberately
tier-aware: the agent can read tier_1 facts as facts, and must label tier_3
telemetry as unverified when it uses it.

See docs/DATA_INTEGRATION_PLAN.md for the tier contract.
"""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

logger = logging.getLogger(__name__)

_MAX_ROWS = 50


_META_PROVENANCE_KEYS = (
    "commodity",
    "currency",
    "aggregation",
    "period_start",
    "period_end",
    "markets_reporting",
    "markets",
    "observations",
    "resource_hdx_id",
    "source_url",
)


def _compact(rows: list[dict]) -> list[dict]:
    from datasources.provenance import provenance_block

    out = []
    for r in rows:
        item = {
            "source": r.get("source"),
            "indicator": r.get("indicator"),
            "country_iso3": r.get("country_iso3"),
            "admin_pcode": r.get("admin_pcode") or None,
            "tier": r.get("source_tier"),
            "measure_type": r.get("measure_type"),
            "as_of_date": r.get("as_of_date"),
            "round": r.get("round") or None,
            "value": r.get("value"),
            "unit": r.get("unit"),
            **{k: v for k, v in provenance_block(r).items() if k != "source"},
        }
        raw_meta = r.get("meta")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        if isinstance(raw_meta, str) and raw_meta.strip().startswith("{"):
            try:
                meta = json.loads(raw_meta)
            except ValueError:
                meta = {}
        prov = {k: meta[k] for k in _META_PROVENANCE_KEYS if meta.get(k) not in (None, "", [])}
        if prov:
            item["provenance"] = prov
        out.append(item)
    return out


@tool
def query_indicators(
    indicator: str = "",
    country_iso3: str = "",
    tier: str = "",
    limit: int = 20,
) -> str:
    """Read authoritative numbers (population, funding, damage, prices) from Sightline's indicator store.

    Use this for quantities instead of estimating from report text. Every row carries its
    data-quality tier and an `as_of_date`:
    - tier_1_core: official/standardized figures — safe to quote as facts.
    - tier_2_context: analytical context (indices, projections) — say it is contextual.
    - tier_3_telemetry: unverified early-warning signals — ALWAYS present these in a
      separate "Live operational signals" note and state that field verification is pending.

    Args:
        indicator: optional indicator name filter (e.g. "dtm_idp_caseload", "fts_requirements_revised").
        country_iso3: optional ISO3 country code (e.g. "SDN"); "REG" for regional aggregates.
        tier: optional tier filter: tier_1_core | tier_2_context | tier_3_telemetry.
        limit: max rows (default 20, capped at 50).

    Returns JSON: {"ok": true, "count": n, "points": [...]}.
    Never mixes tiers into one number; if tiers differ, rows show it explicitly.
    """
    from datasources import IndicatorValidationError, latest_indicators

    cap = max(1, min(int(limit or 20), _MAX_ROWS))
    # A country read without an indicator filter drops shadowed funding rows (one row per appeal).
    country_read = bool(country_iso3.strip()) and not indicator.strip()
    try:
        from sightline_read.indicators import drop_shadowed_funding, hide_donor_rows

        rows = latest_indicators(
            indicator=indicator.strip() or None,
            country_iso3=country_iso3.strip() or None,
            tier=tier.strip() or None,
            limit=cap if indicator.strip() else 1000,
        )
        # Donor breakdowns are never raw figures: hide them before the cap is applied.
        rows = hide_donor_rows(rows)
        if country_read:
            rows = drop_shadowed_funding(rows, country_iso3.strip())
        rows = rows[:cap]
    except IndicatorValidationError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001 — a tool must never crash the agent turn
        logger.warning("query_indicators failed: %s", exc)
        return json.dumps({"ok": False, "error": "indicator store unavailable"})

    points = _compact(rows)
    payload: dict = {"ok": True, "count": len(points), "points": points}
    if country_iso3.strip():
        from datasources.indicators import source_discrepancies

        try:
            found = source_discrepancies(country_iso3=country_iso3)
        except Exception as exc:  # noqa: BLE001 — never fail the read for the check
            logger.debug("source discrepancy check failed: %s", exc)
            found = []
        if found:
            payload["source_discrepancies"] = found
    tiers = {p["tier"] for p in points}
    if len(tiers) > 1:
        payload["warning"] = (
            "Rows span multiple data-quality tiers; do not aggregate across tiers. "
            "Quote tier_1_core as facts and label tier_3_telemetry as unverified signals."
        )
    return json.dumps(payload)


@tool
def indicator_availability() -> str:
    """Show which indicators exist in the store, with volume, freshness and tier breakdown.

    Use this before answering "what data do we have for X?" or when a query returns
    nothing — it tells you which indicators/countries are actually populated.
    """
    from datasources import indicator_quality_report, indicator_summary

    summary = indicator_summary() or {}
    quality = indicator_quality_report() or {}
    return json.dumps(
        {
            "ok": True,
            "points": summary.get("points", 0),
            "countries": summary.get("countries", 0),
            "by_tier": summary.get("by_tier", {}),
            "by_measure_type": summary.get("by_measure_type", {}),
            "by_source": summary.get("by_source", []),
            "stale_sources": quality.get("stale_sources", []),
            "tier_conflicts": quality.get("tier_conflict_count", 0),
            "source_discrepancies": quality.get("source_discrepancy_count", 0),
        }
    )


INDICATOR_TOOLS = [query_indicators, indicator_availability]
