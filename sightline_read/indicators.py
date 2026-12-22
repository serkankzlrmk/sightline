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


def _provenance_fields(block: dict) -> dict:
    """The provenance block minus `source` (already on the point)."""
    return {k: v for k, v in block.items() if k != "source"}


def series(query: SeriesQuery) -> dict:
    """Latest reading per indicator for a country (tier-labelled)."""
    from datasources import latest_indicators
    from datasources.provenance import provenance_block

    limit = max(1, min(int(query.limit or 50), 200))
    wanted = {i for i in query.indicators if i}
    if wanted:
        # Filter in SQL, per indicator: filtering after the newest-`limit` cut
        # hid any requested indicator that was older than the newest rows.
        rows = []
        for name in sorted(wanted):
            rows.extend(
                latest_indicators(
                    indicator=name,
                    country_iso3=query.country_iso3 or None,
                    tier=query.tier or None,
                    limit=limit,
                )
            )
    else:
        rows = latest_indicators(
            country_iso3=query.country_iso3 or None,
            tier=query.tier or None,
            limit=limit,
        )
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
                **_provenance_fields(provenance_block(row)),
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


def empty_reason(country_iso3: str, wanted: tuple[str, ...] = (), tier: str = "") -> str:
    """Say why a country read came back empty: no data at all, or filters that matched nothing."""
    if wanted or tier:
        available = series(SeriesQuery(country_iso3=country_iso3, limit=200))["points"]
        if available:
            names = sorted({p["indicator"] for p in available})
            tiers = sorted({p["tier"] for p in available})
            parts = []
            if wanted:
                parts.append(f"indicators_filter {','.join(wanted)!r} matched no indicator name")
            if tier:
                parts.append(f"tier {tier!r} has no rows")
            return (
                f"{country_iso3} has {len(available)} stored indicator rows, but "
                + " and ".join(parts)
                + ". indicators_filter takes exact indicator names. Available for this country: "
                + ", ".join(names)
                + f" (tiers: {', '.join(tiers)}). Retry without the filter or with one of these names."
            )
    return (
        "No stored indicator rows for this country yet. The store is filled by the "
        "daily ingest (OCHA FTS funding, IOM DTM displacement); use search_evidence "
        "for narrative evidence in the meantime."
    )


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
        "source_discrepancies": quality.get("source_discrepancy_count", 0),
        "tier_note": _TIER_NOTE,
    }


_FUNDING_FIELDS = {
    "hdx_funding_required_usd": "required_usd",
    "hdx_funding_received_usd": "received_usd",
    "hdx_funding_gap_usd": "gap_usd",
    "hdx_funding_coverage_pct": "coverage_pct",
}


def funding_by_appeal(points: list[dict]) -> list[dict]:
    """Group per-appeal funding points (round = appeal code) into one row per appeal.

    Appeals are never summed: a flash appeal and an HRP for one country can overlap.
    """
    appeals: dict[str, dict] = {}
    for p in points:
        field = _FUNDING_FIELDS.get(p.get("indicator") or "")
        if not field:
            continue
        code = p.get("round") or ""
        row = appeals.setdefault(code, {"appeal_code": code, "source": p.get("source"), "tier": p.get("tier")})
        row[field] = p.get("value")
        row["as_of_date"] = max(row.get("as_of_date") or "", p.get("as_of_date") or "")
    return sorted(appeals.values(), key=lambda r: -(r.get("required_usd") or 0))


def discrepancies(country_iso3: str) -> list[dict]:
    """Sources that disagree on the same quantity for one country (never resolved silently)."""
    import logging
    import sqlite3

    from datasources.indicators import source_discrepancies

    if not (country_iso3 or "").strip():
        return []
    try:
        return source_discrepancies(country_iso3=country_iso3)
    except sqlite3.Error as exc:  # the numbers still return; only the cross-check is skipped
        logging.getLogger(__name__).debug("source discrepancy check failed: %s", exc)
        return []


# ── A09 M3: Country Map verified indicator layer ─────────────────────────────

MAP_PILOT_LAYERS: dict[str, dict[str, str]] = {
    "dtm_idp_caseload": {
        "label": "Internally Displaced Persons (IOM DTM)",
        "expected_tier": "tier_1_core",
        "expected_unit": "people",
        "measure_type": "stock",
    },
    "fts_requirements_revised": {
        "label": "Humanitarian Funding Requirements (OCHA FTS)",
        "expected_tier": "tier_1_core",
        "expected_unit": "USD",
        "measure_type": "flow",
    },
    "hdx_refugees_total": {
        "label": "Refugees (UNHCR / HDX)",
        "expected_tier": "tier_1_core",
        "expected_unit": "people",
        "measure_type": "stock",
    },
    "ipc_phase3_plus_population": {
        "label": "Acute Food Insecurity — IPC Phase 3+ (HDX HAPI)",
        "expected_tier": "tier_1_core",
        "expected_unit": "people",
        "measure_type": "stock",
    },
}

_NO_OBS_NOTE = (
    "Countries with status='no_observation' have no stored reading for this layer; "
    "missing observations are NEVER zero (0 is explicitly marked status='observed')."
)


def country_layer_summary(
    layer: str = "dtm_idp_caseload",
    countries: list[tuple[str, str]] | None = None,
    limit: int = 100,
) -> dict:
    """Bounded country-level summary for one verified indicator layer.

    Uses national-level rows (`admin_pcode == ''`) from `datasources.latest_indicators`
    so sub-national rows are never double-counted, and explicitly distinguishes
    `no_observation` (`value=None`) from an observed zero (`value=0`).
    """
    from datasources import latest_indicators

    if layer not in MAP_PILOT_LAYERS:
        raise ValueError(f"Unsupported map layer {layer!r}; choose from {sorted(MAP_PILOT_LAYERS)}")

    meta = MAP_PILOT_LAYERS[layer]
    bounded_limit = max(1, min(int(limit or 100), 100))

    # Direct read from the authoritative indicator store (same source as MCP/agent).
    raw_rows = latest_indicators(indicator=layer, limit=500)
    by_iso: dict[str, dict] = {}
    for row in raw_rows:
        # National-level rows only — never mix admin1 sub-rows into country totals.
        if row.get("admin_pcode"):
            continue
        iso = (row.get("country_iso3") or "").strip().upper()
        if not iso:
            continue
        prev = by_iso.get(iso)
        if prev is None or (row.get("as_of_date") or "") > (prev.get("as_of_date") or ""):
            by_iso[iso] = row

    if countries is None:
        from sitrep.countries import _COUNTRY_TO_ISO3

        # Deduplicate by ISO3 keeping canonical display name, in map order.
        seen_iso: set[str] = set()
        all_countries: list[tuple[str, str]] = []
        for name, iso in _COUNTRY_TO_ISO3.items():
            iso_u = (iso or "").strip().upper()
            if len(iso_u) == 3 and iso_u not in seen_iso:
                seen_iso.add(iso_u)
                all_countries.append((name, iso_u))
        # Countries with a stored national reading come first, so the cut to
        # `bounded_limit` keeps them ahead of countries without data.
        with_reading = [c for c in all_countries if (by_iso.get(c[1]) or {}).get("value") is not None]
        without = [c for c in all_countries if c not in with_reading]
        countries = (with_reading + without)[:bounded_limit]
    else:
        countries = [(n, (c or "").strip().upper()) for n, c in countries[:bounded_limit] if c]

    entries: list[dict] = []
    observed_values: list[float] = []
    sources: set[str] = set()
    tiers: set[str] = set()
    units: set[str] = set()
    dates: list[str] = []

    for name, iso in countries:
        row = by_iso.get(iso)
        if row is not None and row.get("value") is not None:
            val = float(row["value"])
            observed_values.append(val)
            if row.get("source"):
                sources.add(row["source"])
            if row.get("source_tier"):
                tiers.add(row["source_tier"])
            if row.get("unit"):
                units.add(row["unit"])
            if row.get("as_of_date"):
                dates.append(row["as_of_date"])
            entries.append(
                {
                    "country": name,
                    "iso3": iso,
                    "status": "observed",
                    "value": val,
                    "unit": row.get("unit"),
                    "measure_type": row.get("measure_type"),
                    "source": row.get("source"),
                    "tier": row.get("source_tier"),
                    "as_of_date": row.get("as_of_date"),
                    "round": row.get("round") or None,
                }
            )
        else:
            entries.append(
                {
                    "country": name,
                    "iso3": iso,
                    "status": "no_observation",
                    "value": None,
                    "unit": None,
                    "measure_type": None,
                    "source": None,
                    "tier": None,
                    "as_of_date": None,
                    "round": None,
                }
            )

    # Sum only when all observed rows share one unit & one tier (never blend tiers/units).
    can_sum = bool(observed_values) and len(units) <= 1 and len(tiers) <= 1
    observed_total = round(sum(observed_values), 2) if can_sum else None

    return {
        "layer": layer,
        "label": meta["label"],
        "expected_tier": meta["expected_tier"],
        "expected_unit": meta["expected_unit"],
        "measure_type": meta["measure_type"],
        "countries": entries,
        "summary": {
            "total_countries": len(entries),
            "observed_count": len(observed_values),
            "no_observation_count": len(entries) - len(observed_values),
            "observed_total": observed_total,
            "sources": sorted(sources),
            "tiers": sorted(tiers),
            "units": sorted(units),
            "latest_as_of_date": max(dates) if dates else None,
        },
        "no_observation_note": _NO_OBS_NOTE,
        "tier_note": _TIER_NOTE,
    }
