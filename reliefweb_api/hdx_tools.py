"""
HDX Tools — LangChain @tool definitions for Sightline.

These tools give the agent access to HDX (Humanitarian Data Exchange) data
via the HDXClient direct API client. No MCP server dependency.

6 tools:
  1. hdx_get_country_overview  — Comprehensive humanitarian data overview (9 parallel endpoints)
  2. hdx_get_data_availability — Check what data categories exist for a country
  3. hdx_get_refugees          — Refugee/persons of concern data (UNHCR)
  4. hdx_get_idps              — Internally displaced persons data
  5. hdx_get_funding           — Humanitarian funding (requirements vs. received)
  6. hdx_get_conflict_events   — Conflict events data (ACLED)

Usage:
  The agent automatically uses these tools when the user asks about
  quantitative humanitarian data (refugee counts, IDP numbers, funding figures,
  conflict statistics). ReliefWeb tools are used for qualitative reports.
"""

import json
import logging
from itertools import zip_longest

from langchain.tools import tool

from reliefweb_api import wfp_prices
from reliefweb_api.hdx_client import HDXClient
from reliefweb_api.reliefweb_utils import format_error, format_response
from sightline_read.local_first import funding_local, try_local

logger = logging.getLogger(__name__)

# ── Global HDX client singleton ──────────────────────────────────────────────
# Initialized in server.py after config is loaded.
_hdx_client: HDXClient | None = None


def init_hdx_tools(
    app_identifier: str = "",
    base_url: str = "",
    timeout: float = 30.0,
    rate_limit_requests: int = 10,
    rate_limit_period: float = 60.0,
) -> bool:
    """Initialize the global HDX client singleton.

    Called from server.py at startup. Returns True if initialized successfully,
    False if HDX_APP_IDENTIFIER is not set (tools will return error messages).
    """
    global _hdx_client
    try:
        _hdx_client = HDXClient(
            app_identifier=app_identifier,
            base_url=base_url or "https://hapi.humdata.org/api/v2",
            timeout=timeout,
            rate_limit_requests=rate_limit_requests,
            rate_limit_period=rate_limit_period,
        )
        logger.info("HDX client initialized successfully")
        return True
    except Exception as e:
        logger.warning(f"HDX client initialization failed: {e}")
        _hdx_client = None
        return False


def get_hdx_client() -> HDXClient | None:
    """Get the global HDX client singleton."""
    return _hdx_client


# ── Helper ───────────────────────────────────────────────────────────────────

MAX_OVERVIEW_CHARS = 7500

# Fields that add bloat without citation/analytical value in overview previews
_OVERVIEW_DROP_FIELDS = {
    "location_ref",
    "origin_location_ref",
    "asylum_location_ref",
    "admin1_ref",
    "admin2_ref",
    "provider_admin1_name",
    "provider_admin2_name",
    "lat",
    "lon",
    "admin1_is_unspecified",
    "admin2_is_unspecified",
}


def _compact_row(row: dict) -> dict:
    """Return a compact copy of an HDX record preserving numbers, orgs, dates, and IDs."""
    out = {}
    for k, v in row.items():
        if k in _OVERVIEW_DROP_FIELDS or v is None or v == "":
            continue
        if isinstance(v, str) and len(v) > 160:
            v = v[:157] + "..."
        out[k] = v
    return out


def _latest_period_rows(rows: list[dict]) -> tuple[str, list[dict]]:
    """Filter rows to the latest reference_period_start (avoiding multi-year double-counting)."""
    if not rows:
        return "", []
    latest = max((str(r.get("reference_period_start") or "") for r in rows), default="")
    if not latest:
        return "", rows
    latest_rows = [r for r in rows if str(r.get("reference_period_start") or "") == latest]
    return latest[:10], latest_rows or rows


def _format_country_overview(
    country_code: str,
    overview: dict,
    max_chars: int = MAX_OVERVIEW_CHARS,
) -> str:
    """Serialize a get_country_overview dict into compact, citation-preserving JSON (<8K chars)."""
    iso3 = (country_code or "").strip().upper()
    summary: dict = {}
    categories: dict = {}
    raw_rows_by_cat: dict[str, list[dict]] = {}

    default_row_caps = {
        "refugees": 5,
        "idps": 5,
        "funding": 5,
        "conflict": 5,
        "food_security": 5,
        "operational_presence": 5,
        "population": 3,
        "national_risk": 3,
    }

    total_checked = 0
    failed_count = 0

    for key, val in overview.items():
        if not hasattr(val, "success"):
            categories[key] = val
            continue
        if key == "funding":
            # Per appeal, never summed; also when the HDX funding call failed (the store may still answer)
            from sightline_read.indicators import current_funding

            appeals = current_funding(iso3, hdx_rows=val.data if val.success else None)
            if appeals:
                summary["funding_by_appeal"] = appeals[:5]
                if len(appeals) > 5:
                    summary["funding_appeals_omitted"] = len(appeals) - 5
        total_checked += 1
        if not val.success:
            failed_count += 1
            categories[key] = {"status": "error", "error": str(val.error or "unknown error")[:200]}
            continue

        rows = val.data or []
        if key == "availability":
            by_cat: dict[str, list[str]] = {}
            for item in rows:
                cat = str(item.get("category") or "unknown")
                sub = str(item.get("subcategory") or "unknown")
                bucket = by_cat.setdefault(cat, [])
                if sub not in bucket:
                    bucket.append(sub)
            summary["available_categories"] = sorted(by_cat.keys())
            categories[key] = {
                "success": True,
                "record_count": val.count,
                "by_category": by_cat,
            }
            continue

        selected = rows
        if key == "funding":
            selected = []  # listed per appeal in summary["funding_by_appeal"]
        if key == "refugees" and rows:
            period, latest_rows = _latest_period_rows(rows)
            summary["refugees_total"] = sum(r.get("population") or 0 for r in latest_rows)
            if period:
                summary["refugees_period"] = period
            selected = sorted(latest_rows, key=lambda r: r.get("population") or 0, reverse=True)
        elif key == "idps" and rows:
            period, latest_rows = _latest_period_rows(rows)
            summary["idps_total"] = sum(r.get("population") or 0 for r in latest_rows)
            if period:
                summary["idps_period"] = period
            selected = sorted(latest_rows, key=lambda r: r.get("population") or 0, reverse=True)
        elif key == "conflict" and rows:
            summary["conflict_events_total"] = sum(r.get("events") or 0 for r in rows)
            summary["conflict_fatalities_total"] = sum(r.get("fatalities") or 0 for r in rows)
            selected = sorted(
                rows,
                key=lambda r: (r.get("fatalities") or 0, r.get("events") or 0),
                reverse=True,
            )
        elif key == "national_risk" and rows:
            top_risk = rows[0]
            summary["risk_class"] = top_risk.get("risk_class")
            summary["global_rank"] = top_risk.get("global_rank")
            summary["overall_risk"] = top_risk.get("overall_risk")

        cap = default_row_caps.get(key, 5)
        compact_rows = [_compact_row(r) for r in selected[:cap] if isinstance(r, dict)]
        raw_rows_by_cat[key] = compact_rows

        cat_entry: dict = {
            "success": True,
            "record_count": val.count,
            "rows": compact_rows,
        }
        if key == "funding":
            cat_entry["note"] = "Per-appeal funding is in summary.funding_by_appeal (OCHA FTS, or HDX HAPI)."
        if key == "operational_presence" and rows:
            orgs = sorted(
                {
                    str(r.get("org_acronym") or r.get("org_name") or "").strip()
                    for r in rows
                    if r.get("org_acronym") or r.get("org_name")
                }
            )
            sectors = sorted({str(r.get("sector_name") or "").strip() for r in rows if r.get("sector_name")})
            if orgs:
                cat_entry["orgs"] = orgs[:10]
            if sectors:
                cat_entry["sectors"] = sectors[:10]
        categories[key] = cat_entry

    payload: dict = {
        "source": "HDX HAPI (Humanitarian Data Exchange)",
        "source_url": f"https://hapi.humdata.org/api/v2/metadata/data-availability?location_code={iso3}",
        "country_code": iso3,
        "summary": summary,
        "categories": categories,
    }
    if total_checked > 0 and failed_count == total_checked:
        payload["success"] = False
        payload["error"] = f"All {total_checked} HDX overview categories failed for {iso3}"

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded) <= max_chars:
        return encoded

    # Progressively trim preview rows to stay strictly under max_chars while keeping valid JSON + summary/citations
    for row_limit in (3, 2, 1, 0):
        for key, compact_rows in raw_rows_by_cat.items():
            if key in categories and isinstance(categories[key], dict):
                categories[key]["rows"] = compact_rows[:row_limit]
        payload["truncated"] = True
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(encoded) <= max_chars:
            return encoded

    # Final fallback: drop availability subcategory detail if still above ceiling
    if "availability" in categories and isinstance(categories["availability"], dict):
        categories["availability"].pop("by_category", None)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _hdx_result_to_json(result, country_code: str = "") -> str:
    """Convert HDXResult to JSON string for agent tool response.

    If the result is a dict (from get_country_overview), serialize a compact,
    citation-preserving summary instead of raw indented records.
    Otherwise, convert the single HDXResult.
    """
    if result is None:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")

    if isinstance(result, dict):
        return _format_country_overview(country_code, result)

    if hasattr(result, "to_dict"):
        return format_response(result.to_dict())

    return format_response(result)


# ══════════════════════════════════════════════════════════════════════════════
# HDX Tool Definitions
# ══════════════════════════════════════════════════════════════════════════════


@tool
def hdx_get_country_overview(country_code: str) -> str:
    """Get a comprehensive humanitarian data overview for a country from HDX (Humanitarian Data Exchange).

    This fetches data from multiple HDX endpoints in parallel: refugee counts, IDP numbers,
    funding status, conflict events, food security, national risk, and data availability.
    Use this when the user asks for a broad humanitarian overview of a country.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR' for Syria, 'TUR' for Turkey,
                      'AFG' for Afghanistan, 'UKR' for Ukraine, 'YEM' for Yemen, 'SDN' for Sudan)
    """
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        iso3 = country_code.upper()
        result = hdx.get_country_overview_sync(iso3)
        return _hdx_result_to_json(result, country_code=iso3)
    except Exception as e:
        logger.error(f"HDX country overview error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get country overview for {country_code}: {str(e)}")


@tool
def hdx_get_data_availability(country_code: str) -> str:
    """Check what humanitarian data categories are available for a country on HDX.

    Use this BEFORE querying specific data to verify data exists. Returns a list of
    available data categories (refugees, IDPs, funding, conflict, food security, etc.)
    with record counts.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'TUR', 'AFG', 'UKR')
    """
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_data_availability_sync(location_code=country_code.upper())
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX data availability error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get data availability for {country_code}: {str(e)}")


@tool
def hdx_get_refugees(country_code: str, limit: int = 10, detail: bool = False) -> str:
    """Get refugee and persons of concern data from HDX for a specific country.

    Returns refugee counts, demographics, and origin/destination breakdowns
    from UNHCR data. Use for questions about refugee numbers, displacement,
    and persons of concern.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'TUR', 'AFG')
        limit: Maximum number of records to return (default 10, max 50)
        detail: Set detail=true for breakdowns (admin areas, demographics, per-phase rows); by default country totals may be served from Sightline's local store.
    """
    if not detail:
        local = try_local("hdx_get_refugees", "hdx.refugees", country_code, detail_hint=True)
        if local is not None:
            return local
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_refugees_sync(location_code=country_code.upper(), limit=min(limit, 50))
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX refugees error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get refugee data for {country_code}: {str(e)}")


@tool
def hdx_get_idps(country_code: str, limit: int = 10, detail: bool = False) -> str:
    """Get internally displaced persons (IDP) data from HDX for a specific country.

    Returns IDP counts, locations, and displacement patterns. Use for questions
    about internal displacement, displacement figures, and IDP demographics.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'UKR', 'SDN')
        limit: Maximum number of records to return (default 10, max 50)
        detail: Set detail=true for breakdowns (admin areas, demographics, per-phase rows); by default country totals may be served from Sightline's local store.
    """
    if not detail:
        local = try_local("hdx_get_idps", "hdx.idps", country_code, detail_hint=True)
        if local is not None:
            return local
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_idps_sync(location_code=country_code.upper(), limit=min(limit, 50))
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX IDPs error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get IDP data for {country_code}: {str(e)}")


@tool
def hdx_get_ipc_phases(country_code: str, limit: int = 10, detail: bool = False) -> str:
    """Get food security IPC phases data from HDX for a specific country.

    Returns IPC phase classifications (1=Minimal, 2=Stress, 3=Crisis,
    4=Emergency, 5=Famine), affected populations per phase, and report dates.
    Use for questions about food security crises, famine risk, and hunger
    levels.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SDN', 'SOM', 'YEM')
        limit: Maximum number of records to return (default 10, max 50)
        detail: Set detail=true for breakdowns (admin areas, demographics, per-phase rows); by default country totals may be served from Sightline's local store.
    """
    if not detail:
        local = try_local("hdx_get_ipc_phases", "ipc.phase3plus", country_code, detail_hint=True)
        if local is not None:
            return local
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_food_security_sync(location_code=country_code.upper(), limit=min(limit, 50))
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX food security (IPC) error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get IPC phase data for {country_code}: {str(e)}")


@tool
def hdx_get_funding(country_code: str, limit: int = 10) -> str:
    """Get humanitarian funding data (requirements vs. funding received) from HDX for a country.

    Returns funding requirements, funded amounts, funding percentages, and
    organization-level breakdowns. Use for questions about humanitarian financing,
    funding gaps, and resource allocation.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'UKR', 'ETH')
        limit: Maximum number of records to return (default 10, max 50)
    """
    local = funding_local("hdx_get_funding", country_code)
    if local is not None:
        return local
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_funding_sync(location_code=country_code.upper(), limit=min(limit, 50))
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX funding error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get funding data for {country_code}: {str(e)}")


@tool
def hdx_get_conflict_events(country_code: str, limit: int = 10) -> str:
    """Get conflict event data (ACLED) from HDX for a specific country.

    Returns conflict event counts, types, actors, and geographic distribution.
    Use for questions about conflict intensity, violence patterns, and
    security incidents.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'UKR', 'SDN', 'AFG')
        limit: Maximum number of records to return (default 10, max 50)
    """
    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        result = hdx.get_conflict_events_sync(location_code=country_code.upper(), limit=min(limit, 50))
        return _hdx_result_to_json(result)
    except Exception as e:
        logger.error(f"HDX conflict events error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get conflict events for {country_code}: {str(e)}")


@tool
def hdx_get_wfp_food_prices(country_code: str, commodity: str = "", limit: int = 20) -> str:
    """Get WFP VAM market food prices from HDX HAPI for a specific country.

    Returns the latest reported period's market-level commodity prices (local
    currency and/or USD), units, market coverage, median/min/max summary per
    (commodity, currency, unit) series, and verifiable HDX HAPI / WFP citations.
    Use for food security, inflation, MEB, and CVA market feasibility analysis.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SDN', 'YEM', 'SYR', 'AFG')
        commodity: Optional commodity name filter (e.g., 'wheat', 'sorghum', 'rice', 'oil')
        limit: Maximum number of raw market rows to return (default 20, max 100)
    """
    from statistics import median

    iso3 = (country_code or "").strip().upper()
    served_from = "local"
    fetched_at = ""
    # Local-first: the weekly WFP ingest keeps 12 months of market rows in our DB.
    try:
        from datasources import wfp_markets

        stored = wfp_markets.country_rows(iso3)
    except Exception as exc:  # noqa: BLE001 — a broken local store falls back to live
        logger.warning("WFP local store unavailable for %s: %s", iso3, exc)
        stored = None
    if stored is not None:
        fetched_at = stored["fetched_at"]
        latest_rows = wfp_prices.latest_rows(stored["rows"], commodity)
    else:
        hdx = get_hdx_client()
        if not hdx:
            return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
        served_from = "live"
        try:
            start = wfp_prices.window_start(wfp_prices.LIVE_WINDOW_DAYS)
            period = wfp_prices.latest_period(
                lambda offset: wfp_prices.fetch_page(hdx, iso3, offset, start_date=start),
                commodity,
                max_pages=wfp_prices.LIVE_MAX_PAGES,
            )
        except Exception as e:
            logger.error(f"HDX WFP food prices error for {country_code}: {e}")
            return format_error("HDXError", f"Failed to get WFP food prices for {country_code}: {str(e)}")
        if not period["ok"]:
            return format_error("HDXError", period["error"], {"partial": period["rows_seen"] > 0})
        latest_rows = period["data"]
    try:
        latest_end = max((str(r.get("reference_period_end") or "")[:10] for r in latest_rows), default="")

        # Build per-(commodity, currency, unit) summary without mixing currencies/units.
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for r in latest_rows:
            price = r.get("price")
            if price is None:
                continue
            try:
                p_val = float(price)
            except (TypeError, ValueError):
                continue
            if p_val <= 0:
                continue
            grouped.setdefault(wfp_prices.series_key(r), []).append(r)

        series_summary = []
        for (comm, cur, unit), grp in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            prices = [float(x["price"]) for x in grp]
            markets = sorted({str(x.get("market_name") or "").strip() for x in grp if x.get("market_name")})
            starts = sorted(
                {str(x.get("reference_period_start") or "")[:10] for x in grp if x.get("reference_period_start")}
            )
            res_ids = sorted({str(x.get("resource_hdx_id") or "").strip() for x in grp if x.get("resource_hdx_id")})
            series_end = max((str(x.get("reference_period_end") or "")[:10] for x in grp), default=latest_end)
            series_summary.append(
                {
                    "commodity": comm,
                    "currency": cur,
                    "unit": unit,
                    "aggregation": "median_across_markets",
                    "median_price": round(float(median(prices)), 4),
                    "min_price": round(min(prices), 4),
                    "max_price": round(max(prices), 4),
                    "period_start": starts[0] if starts else series_end,
                    "period_end": series_end,
                    "price_types": sorted({str(x.get("price_type") or "").strip() for x in grp if x.get("price_type")}),
                    "markets_reporting": len(markets),
                    "markets": markets[:15],
                    "observations": len(prices),
                    "resource_hdx_id": res_ids[0] if res_ids else "",
                }
            )

        # Raw rows are taken from each series in turn, so one series cannot fill the list.
        by_series = [sorted(grp, key=lambda x: str(x.get("market_name") or "")) for _, grp in sorted(grouped.items())]
        interleaved = [row for batch in zip_longest(*by_series) for row in batch if row is not None]
        out_rows = interleaved[: min(max(limit, 1), 100)]
        return json.dumps(
            {
                "source": "WFP VAM Market Monitor (via HDX HAPI)",
                "source_url": (
                    f"https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/food-prices-market-monitor"
                    f"?location_code={iso3}"
                ),
                "tier": "tier_1_core",
                "country_code": iso3,
                "commodity_filter": commodity or None,
                "latest_period_end": latest_end or None,
                "served_from": served_from,
                "local_fetched_at": fetched_at or None,
                "note": (
                    None
                    if latest_rows
                    else f"No recent WFP market prices for {iso3}" + (f" matching '{commodity}'." if commodity else ".")
                ),
                "series_summary": series_summary,
                "count": len(out_rows),
                "data": out_rows,
            },
            ensure_ascii=False,
            default=str,
        )
    except Exception as e:
        logger.error(f"HDX WFP food prices error for {country_code}: {e}")
        return format_error("HDXError", f"Failed to get WFP food prices for {country_code}: {str(e)}")


# ── Tool list for agent registration ─────────────────────────────────────────

HDX_TOOLS = [
    hdx_get_country_overview,
    hdx_get_data_availability,
    hdx_get_refugees,
    hdx_get_idps,
    hdx_get_ipc_phases,
    hdx_get_funding,
    hdx_get_conflict_events,
    hdx_get_wfp_food_prices,
]
