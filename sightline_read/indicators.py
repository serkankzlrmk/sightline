"""
sightline_read.indicators — tier-aware number reads for the MCP surface.

Sightline's indicator store enforces three data-quality tiers
(docs/DATA_INTEGRATION_PLAN.md). This module never blends them: every returned
point keeps its tier and as-of date, and callers can filter explicitly.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from datasources.indicators import FTS_DONOR_INDICATOR

logger = logging.getLogger(__name__)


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
        rows = hide_donor_rows(rows)
    else:
        rows = hide_donor_rows(
            latest_indicators(
                country_iso3=query.country_iso3 or None,
                tier=query.tier or None,
                limit=1000,
            )
        )
        if query.country_iso3:
            # One appeal, one row: the FTS point replaces HDX's copy while it is fresh.
            rows = drop_shadowed_funding(rows, query.country_iso3)
        rows = rows[:limit]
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


# ── Funding per appeal (OCHA FTS primary, HDX HAPI fallback) ─────────────────

FUNDING_INDICATORS: tuple[str, ...] = (
    "hdx_funding_required_usd",
    "hdx_funding_received_usd",
    "hdx_funding_gap_usd",
    "hdx_funding_coverage_pct",
    "fts_funding_received_usd",
    "fts_funding_gap_usd",
    "fts_funding_pledged_usd",
    "fts_funding_coverage_pct",
    "fts_requirements_revised",
    "fts_requirements_original",
    FTS_DONOR_INDICATOR,
)
_FTS_FUNDING = (
    "fts_funding_received_usd",
    "fts_funding_gap_usd",
    "fts_funding_pledged_usd",
    "fts_funding_coverage_pct",
)
_FTS_REQUIREMENTS = ("fts_requirements_revised", "fts_requirements_original")
_FTS_NAMES = _FTS_FUNDING + _FTS_REQUIREMENTS + (FTS_DONOR_INDICATOR,)
# Reader windows in seconds (freshness target, hard max age). A closed plan year (before the
# current UTC year) and the donor breakdown stay usable for 10 days, with an 8-day target.
_EXTENDED_WINDOW_S = (8 * 86400, 10 * 86400)
_HDX_FUNDING = (
    "hdx_funding_required_usd",
    "hdx_funding_received_usd",
    "hdx_funding_gap_usd",
    "hdx_funding_coverage_pct",
)
_VALUE_KEYS = {
    "hdx_funding_required_usd": "required_usd",
    "hdx_funding_received_usd": "received_usd",
    "hdx_funding_gap_usd": "gap_usd",
    "hdx_funding_coverage_pct": "coverage_pct",
    "fts_funding_received_usd": "received_usd",
    "fts_funding_gap_usd": "gap_usd",
    "fts_funding_pledged_usd": "pledged_usd",
    "fts_funding_coverage_pct": "coverage_pct",
}
_SECTOR_CAP = 10
_DONOR_TOP_N = 10
_SECTOR_KEYS = ("sectors", "sectors_omitted", "sectors_shared_usd", "sectors_not_specified_usd")
_NOT_AVAILABLE = "received not available"


def _meta_of(row: dict) -> dict:
    try:
        meta = json.loads(row.get("meta") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _code_of(row: dict) -> str:
    """Appeal code: FTS rows carry it in meta (legacy rows have none); HDX rows use round."""
    if row.get("source") == "fts":
        return str(_meta_of(row).get("appeal_code") or "").strip()
    return str(row.get("round") or "").strip()


def _parse_ts(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _funding_window(source: str, indicator: str, year, now: datetime) -> tuple[int, int]:
    """(freshness target, hard max age) in seconds for one funding row.

    FTS donor rows and FTS rows of a plan year before the current UTC year use the
    extended window; everything else takes the registry values, as does an FTS row
    whose plan year cannot be read.
    """
    from datasources.registry import get_source

    spec = get_source(source or "")
    registry = (spec.freshness_ttl_s, spec.hard_max_age_s) if spec else (0, 0)
    if source != "fts":
        return registry
    if indicator == FTS_DONOR_INDICATOR:
        return _EXTENDED_WINDOW_S
    try:
        plan_year = int(year)
    except (TypeError, ValueError):
        return registry
    return _EXTENDED_WINDOW_S if plan_year < now.astimezone(UTC).year else registry


def _row_year(row: dict) -> int | None:
    try:
        return int(_ref_year(row))
    except (TypeError, ValueError):
        return None


def _fresh(row: dict, now: datetime) -> bool:
    """Inside the source's hard max age, measured from when the row was fetched."""
    from datasources.provenance import provenance_block

    _target, max_age = _funding_window(row.get("source") or "", row.get("indicator") or "", _row_year(row), now)
    if not max_age:
        return True
    fetched = _parse_ts(provenance_block(row).get("fetched_at"))
    return fetched is not None and (now - fetched).total_seconds() < max_age


def hide_donor_rows(rows: list[dict]) -> list[dict]:
    """Drop the FTS donor breakdown: donors are served only inside a funding answer, never as a figure."""
    return [r for r in rows if r.get("indicator") != FTS_DONOR_INDICATOR]


def _ref_year(row: dict) -> str:
    """Plan year of a stored funding row.

    HDX rows store no reference period of their own (it follows the as-of date),
    so their plan year comes from the plan period in ``meta``.
    """
    from datasources.provenance import provenance_block

    if row.get("source") == "hdx":
        meta = _meta_of(row)
        period = str(meta.get("period_end") or meta.get("period_start") or "")
        if period[:4].isdigit():
            return period[:4]
    return str(provenance_block(row)["reference_period"]["start"])[:4]


def _countries_of(row: dict) -> list[str]:
    countries = _meta_of(row).get("countries")
    return [str(c).upper() for c in countries] if isinstance(countries, list) else []


def _latest_for(names: tuple[str, ...], country_iso3: str) -> list[dict]:
    from datasources import latest_indicators

    rows: list[dict] = []
    for name in names:
        rows.extend(latest_indicators(indicator=name, country_iso3=country_iso3, limit=1000))
    return rows


def _regional_rows(country_iso3: str) -> list[dict]:
    """FTS regional plans (stored as REG) that list the country; every REG row for REG."""
    rows = _latest_for(_FTS_NAMES, "REG")
    if country_iso3 == "REG":
        return rows
    return [r for r in rows if country_iso3 in _countries_of(r)]


def _common(row: dict, *, code: str, name: str, kind: str) -> dict:
    from datasources.provenance import provenance_block

    prov = provenance_block(row)
    out = {
        "appeal_code": code,
        "appeal_name": name,
        "appeal_type": kind,
        "year": int(_ref_year(row)),
        "source": row.get("source"),
        "tier": row.get("source_tier"),
        "as_of_date": row.get("as_of_date"),
        "fetched_at": prov.get("fetched_at"),
        "source_url": prov.get("source_url"),
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def _mark_regional(row: dict, countries: list[str]) -> dict:
    for key in _SECTOR_KEYS:
        row.pop(key, None)
    row["country_specific"] = False
    row["countries"] = countries
    return row


def _is_amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _donor_block(point: dict) -> dict | None:
    """Compact donor breakdown of one FTS donor point.

    Shares are percentages of the donor point's own total (not of received), one
    decimal. Zero or null remainders are omitted; a negative shared amount is kept.
    """
    from datasources.provenance import provenance_block

    total = point.get("value")
    if not _is_amount(total) or total <= 0:
        return None
    meta = _meta_of(point)
    top = []
    for donor in (meta.get("donors") or [])[:_DONOR_TOP_N]:
        if not isinstance(donor, dict) or not _is_amount(donor.get("amount_usd")):
            continue
        amount = float(donor["amount_usd"])
        top.append(
            {"name": str(donor.get("name") or ""), "amount_usd": amount, "share_pct": round(amount / total * 100, 1)}
        )
    block: dict = {
        "total_usd": total,
        "as_of_date": point.get("as_of_date"),
        "fetched_at": provenance_block(point).get("fetched_at"),
        "top": top,
        "donor_count": meta.get("donor_count"),
    }
    for key in ("others_usd", "shared_usd", "not_specified_usd"):
        if _is_amount(meta.get(key)) and meta[key] != 0:
            block[key] = meta[key]
    return {k: v for k, v in block.items() if v not in (None, "")}


def _fts_funding_row(code: str, fts: dict, received: dict, regional: bool, iso: str) -> dict:
    meta = _meta_of(received)
    as_of = received.get("as_of_date")
    row = _common(received, code=code, name=str(meta.get("plan_name") or ""), kind=str(meta.get("plan_type") or ""))
    values: dict = {"required_usd": meta.get("required_usd"), "received_usd": received.get("value")}
    for name in _FTS_FUNDING:  # gap, coverage and pledged must share the received point's date
        point = fts.get(name)
        if point is not None and point.get("as_of_date") == as_of:
            values[_VALUE_KEYS[name]] = point.get("value")
    row.update({k: v for k, v in values.items() if v is not None})
    sectors = meta.get("sectors")
    if isinstance(sectors, list) and sectors:
        row["sectors"] = sectors[:_SECTOR_CAP]
        if len(sectors) > _SECTOR_CAP:
            row["sectors_omitted"] = len(sectors) - _SECTOR_CAP
    for key in ("sectors_shared_usd", "sectors_not_specified_usd"):
        if meta.get(key) is not None:
            row[key] = meta[key]
    donor = fts.get(FTS_DONOR_INDICATOR)
    donors = _donor_block(donor) if donor is not None else None
    if donors is not None:
        row["donors"] = donors
    return _mark_regional(row, _countries_of(received)) if regional else row


def _hdx_funding_row(code: str, hdx: dict, regional: bool, iso: str) -> dict:
    anchor = hdx.get("hdx_funding_received_usd") or hdx.get("hdx_funding_required_usd") or next(iter(hdx.values()))
    meta = _meta_of(anchor)
    row = _common(anchor, code=code, name=str(meta.get("appeal_name") or ""), kind=str(meta.get("appeal_type") or ""))
    for name in _HDX_FUNDING:
        point = hdx.get(name)
        if point is not None and point.get("as_of_date") == anchor.get("as_of_date") and point.get("value") is not None:
            row[_VALUE_KEYS[name]] = point["value"]
    return _mark_regional(row, [iso]) if regional else row


def _requirement_row(code: str, requirement: dict, regional: bool) -> dict:
    meta = _meta_of(requirement)
    row = _common(requirement, code=code, name=str(meta.get("plan_name") or ""), kind=str(meta.get("plan_type") or ""))
    row["required_usd"] = requirement.get("value")
    row["funding_status"] = _NOT_AVAILABLE
    return _mark_regional(row, _countries_of(requirement)) if regional else row


def _choose_appeal(code: str, slot: dict, regional: bool, iso: str) -> dict | None:
    """One row per appeal: FTS received, else HDX, else the FTS requirement alone."""
    fts, hdx = slot["fts"], slot["hdx"]
    received = fts.get("fts_funding_received_usd")
    if received is not None:
        return _fts_funding_row(code, fts, received, regional, iso)
    if hdx:
        return _hdx_funding_row(code, hdx, regional, iso)
    requirement = fts.get("fts_requirements_revised") or fts.get("fts_requirements_original")
    if requirement is not None and requirement.get("value") is not None:
        return _requirement_row(code, requirement, regional)
    return None


def _wanted_years(rows: list[dict], year: int | None, now: datetime) -> set[int]:
    """The plan years one scope reports, chosen across both sources.

    An explicit year is the only year. Otherwise the newest year up to the current
    one is shown, plus any later year already present (a source can list next year's
    appeals early, and that must not hide the running ones), plus the year before
    from January to March (UTC), when final figures are still being reported.
    """
    if year is not None:
        return {int(year)}
    years = {r["year"] for r in rows}
    if not years:
        return set()
    today = now.astimezone(UTC)
    wanted = {y for y in years if y > today.year}
    started = years - wanted
    if started:
        newest = max(started)
        wanted.add(newest)
        if today.month <= 3:
            wanted.add(newest - 1)
    return wanted


def appeal_funding(country_iso3: str, *, year: int | None = None, now: datetime | None = None) -> dict:
    """Funding per appeal for one country, OCHA FTS first and HDX HAPI as the fallback.

    Returns {"appeals": [...], "regional_appeals": [...]}. Each appeal is one row
    (never summed with another). Rows past their source's hard max age are dropped,
    as are FTS rows without an appeal code. Per appeal the FTS row wins over HDX
    before any year is chosen. Then the plan years are chosen once per scope
    (country or regional) across both sources; see _wanted_years. Rows carry their
    plan year and are sorted by year, newest first, then by requirement. Regional
    plans are listed only for the countries they cover; "REG" returns every regional
    plan. Amounts are never split: shared sector money and regional totals are not
    the country's share.
    """
    iso = (country_iso3 or "").strip().upper()
    if not iso:
        return {"appeals": [], "regional_appeals": []}
    now = now or datetime.now(UTC)
    regional = _regional_rows(iso)
    # HDX rows whose appeal code is a regional plan move to the regional list.
    regional_codes = {_code_of(r) for r in regional if _code_of(r)}
    tagged: list[tuple[str, dict]] = [("regional", r) for r in regional]
    if iso != "REG":
        for r in _latest_for(FUNDING_INDICATORS, iso):
            moved = r.get("source") != "fts" and _code_of(r) in regional_codes
            tagged.append(("regional" if moved else "country", r))
    tagged = [(scope, r) for scope, r in tagged if _code_of(r) and _fresh(r, now)]

    slots: dict[tuple[str, str], dict] = {}
    for scope, r in tagged:
        slot = slots.setdefault((scope, _code_of(r)), {"fts": {}, "hdx": {}})
        slot["fts" if r["source"] == "fts" else "hdx"][r["indicator"]] = r
    out: dict[str, list[dict]] = {"country": [], "regional": []}
    for (scope, code), slot in slots.items():
        row = _choose_appeal(code, slot, scope == "regional", iso)
        if row is not None:
            out[scope].append(row)
    for scope, rows in out.items():
        wanted = _wanted_years(rows, year, now)
        out[scope] = [r for r in rows if r["year"] in wanted]

    def newest_then_largest(row: dict) -> tuple[int, float]:
        return (-row["year"], -(row.get("required_usd") or 0))

    return {
        "appeals": sorted(out["country"], key=newest_then_largest),
        "regional_appeals": sorted(out["regional"], key=newest_then_largest),
    }


def drop_shadowed_funding(rows: list[dict], country_iso3: str, now: datetime | None = None) -> list[dict]:
    """Remove funding rows that a fresher FTS or HDX point already answers for the same appeal.

    A fresh FTS received point (country or regional plan) replaces the HDX HAPI
    funding rows of that appeal. When the FTS received point has expired and a
    fresh HDX row exists, the FTS funding rows of that appeal are removed. Other
    indicators are never touched.
    """
    rows = hide_donor_rows(rows)
    iso = (country_iso3 or "").strip().upper()
    if not iso:
        return list(rows)
    now = now or datetime.now(UTC)
    regional = _regional_rows(iso)
    fts_fresh = {
        _code_of(r)
        for r in [*rows, *regional]
        if r.get("source") == "fts"
        and r.get("indicator") == "fts_funding_received_usd"
        and _code_of(r)
        and _fresh(r, now)
    }
    hdx_fresh = {
        _code_of(r)
        for r in rows
        if r.get("source") == "hdx" and r.get("indicator") in _HDX_FUNDING and _code_of(r) and _fresh(r, now)
    }
    kept: list[dict] = []
    for r in rows:
        code = _code_of(r)
        if r.get("source") == "hdx" and r.get("indicator") in _HDX_FUNDING and code in fts_fresh:
            continue
        if (
            r.get("source") == "fts"
            and r.get("indicator") in _FTS_FUNDING
            and code not in fts_fresh
            and code in hdx_fresh
        ):
            continue
        kept.append(r)
    return kept


_SITREP_HIDDEN_KEYS = ("donors", "sectors", "sectors_omitted", "sectors_shared_usd", "sectors_not_specified_usd")


def _year_of(text) -> int | None:
    head = str(text or "")[:4]
    return int(head) if head.isdigit() else None


def _sitrep_row(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in _SITREP_HIDDEN_KEYS}


def _hdx_appeal_rows(iso: str, rows: list[dict], now: datetime) -> list[dict]:
    """Per-appeal rows from HDX HAPI funding rows, used when the store has no fresh appeal.

    Skipped: requirements of zero or less, plans starting after the current UTC year, and
    codes the store holds as regional plans. A row's plan year is its end year (else its
    start year), capped at the current year. Only the newest year is kept, one row per
    appeal, and the duplicate with the most funding reported wins.
    """
    current = now.astimezone(UTC).year
    today = now.astimezone(UTC).date().isoformat()
    try:
        regional = {_code_of(r) for r in _regional_rows(iso)}
    except Exception as exc:
        logger.warning("Appeal funding: regional plans unavailable for %s: %s", iso, exc)
        regional = set()
    candidates: list[dict] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        required = raw.get("requirements_usd")
        if not _is_amount(required) or required <= 0:
            continue
        start_year = _year_of(raw.get("reference_period_start"))
        if start_year is not None and start_year > current:
            continue
        end_text = str(raw.get("reference_period_end") or "")[:10]
        plan_year = _year_of(end_text) or start_year
        if plan_year is None:
            continue
        code = str(raw.get("appeal_code") or "").strip()
        if code and code in regional:
            continue
        funding = raw.get("funding_usd")
        received = max(0.0, float(funding)) if _is_amount(funding) else None
        year = min(plan_year, current)
        row = {
            "appeal_code": code,
            "appeal_name": str(raw.get("appeal_name") or ""),
            "appeal_type": str(raw.get("appeal_type") or ""),
            "year": year,
            "source": "hdx",
            "as_of_date": min(today, end_text or f"{year}-12-31"),
            "required_usd": required,
            "received_usd": received,
            "gap_usd": None if received is None else max(0.0, required - received),
            "coverage_pct": None if received is None else round(received / required * 100, 1),
        }
        candidates.append({k: v for k, v in row.items() if v not in (None, "")})
    if not candidates:
        return []
    newest = max(c["year"] for c in candidates)
    best: dict[str, dict] = {}
    for c in candidates:
        if c["year"] != newest:
            continue
        key = c.get("appeal_code") or c.get("appeal_name")
        if not key:
            continue
        prev = best.get(key)
        if prev is None or c.get("received_usd", -1.0) > prev.get("received_usd", -1.0):
            best[key] = c
    return sorted(best.values(), key=lambda r: -r["required_usd"])


def current_funding(country_iso3: str, hdx_rows: list[dict] | None = None, now: datetime | None = None) -> list[dict]:
    """Funding per appeal for a SITREP: one row per appeal, never summed.

    Country appeals come from appeal_funding (FTS first, HDX fallback) for plan years up
    to the current UTC year, without donor or sector detail. When the store has none,
    the HDX HAPI funding rows in ``hdx_rows`` stand in. A store error is logged and
    treated as an empty store.
    """
    iso = (country_iso3 or "").strip().upper()
    now = now or datetime.now(UTC)
    current = now.astimezone(UTC).year
    try:
        stored = appeal_funding(iso, now=now)["appeals"]
    except Exception as exc:
        logger.warning("Appeal funding: indicator store unavailable for %s: %s", iso, exc)
        stored = []
    appeals = [_sitrep_row(r) for r in stored if r["year"] <= current]
    if appeals or not hdx_rows:
        return appeals
    return _hdx_appeal_rows(iso, hdx_rows, now)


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


def newest_core_dates(country_iso3: str, names: tuple[str, ...] | list[str]) -> list[tuple[str, str, str]] | None:
    """(indicator, source, newest as_of_date) for tier-1 values of one country.

    Only `tier_1_core` rows with a value count. None when the indicator store
    cannot be read.
    """
    if not names:
        return []
    from datasources import indicators as store

    marks = ",".join("?" for _ in names)
    conn = None
    try:
        conn = store.connect()
        rows = conn.execute(
            "SELECT indicator, source, MAX(as_of_date) FROM indicator_points "
            "WHERE country_iso3 = ? AND source_tier = 'tier_1_core' AND value IS NOT NULL "
            f"AND indicator IN ({marks}) GROUP BY indicator, source",
            (country_iso3, *names),
        ).fetchall()
        return [(row[0], row[1], row[2]) for row in rows]
    except (sqlite3.Error, OSError):
        return None
    finally:
        if conn is not None:
            conn.close()
