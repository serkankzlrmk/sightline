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

from langchain.tools import tool

from reliefweb_api.hdx_client import HDXClient
from reliefweb_api.reliefweb_utils import format_error, format_response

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


def _hdx_result_to_json(result) -> str:
    """Convert HDXResult to JSON string for agent tool response.

    If the result is a dict (from get_country_overview), convert each value.
    Otherwise, convert the single HDXResult.
    """
    if result is None:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")

    if isinstance(result, dict):
        # Country overview returns dict of category → HDXResult
        out = {}
        for key, val in result.items():
            if hasattr(val, "to_dict"):
                out[key] = val.to_dict()
            else:
                out[key] = val
        return format_response(out)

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
        result = hdx.get_country_overview_sync(country_code.upper())
        return _hdx_result_to_json(result)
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
def hdx_get_refugees(country_code: str, limit: int = 10) -> str:
    """Get refugee and persons of concern data from HDX for a specific country.

    Returns refugee counts, demographics, and origin/destination breakdowns
    from UNHCR data. Use for questions about refugee numbers, displacement,
    and persons of concern.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'TUR', 'AFG')
        limit: Maximum number of records to return (default 10, max 50)
    """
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
def hdx_get_idps(country_code: str, limit: int = 10) -> str:
    """Get internally displaced persons (IDP) data from HDX for a specific country.

    Returns IDP counts, locations, and displacement patterns. Use for questions
    about internal displacement, displacement figures, and IDP demographics.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SYR', 'UKR', 'SDN')
        limit: Maximum number of records to return (default 10, max 50)
    """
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
def hdx_get_ipc_phases(country_code: str, limit: int = 10) -> str:
    """Get food security IPC phases data from HDX for a specific country.

    Returns IPC phase classifications (1=Minimal, 2=Stress, 3=Crisis,
    4=Emergency, 5=Famine), affected populations per phase, and report dates.
    Use for questions about food security crises, famine risk, and hunger
    levels.

    Args:
        country_code: ISO 3166-1 alpha-3 country code (e.g., 'SDN', 'SOM', 'YEM')
        limit: Maximum number of records to return (default 10, max 50)
    """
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

    hdx = get_hdx_client()
    if not hdx:
        return format_error("ServiceUnavailable", "HDX client is not initialized. Set HDX_APP_IDENTIFIER in .env")
    try:
        iso3 = country_code.upper()
        # HDX HAPI returns rows in ascending date order; a single capped country
        # request (limit=10000) is required to reach the latest reference period.
        result = hdx.get_food_prices_sync(location_code=iso3, limit=10000)
        if not result.success:
            return _hdx_result_to_json(result)
        rows = [r for r in (result.data if isinstance(result.data, list) else []) if isinstance(r, dict)]
        if commodity:
            needle = commodity.strip().lower()
            rows = [
                r
                for r in rows
                if needle in str(r.get("commodity_name") or "").lower()
                or needle in str(r.get("commodity_category") or "").lower()
            ]
        latest_end = max((str(r.get("reference_period_end") or "")[:10] for r in rows), default="")
        latest_rows = (
            [r for r in rows if str(r.get("reference_period_end") or "")[:10] == latest_end] if latest_end else rows
        )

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
            key = (
                str(r.get("commodity_name") or "").strip(),
                str(r.get("currency_code") or "LOCAL").strip().upper(),
                str(r.get("unit") or "unit").strip(),
            )
            grouped.setdefault(key, []).append(r)

        series_summary = []
        for (comm, cur, unit), grp in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            prices = [float(x["price"]) for x in grp]
            markets = sorted({str(x.get("market_name") or "").strip() for x in grp if x.get("market_name")})
            starts = sorted(
                {str(x.get("reference_period_start") or "")[:10] for x in grp if x.get("reference_period_start")}
            )
            res_ids = sorted({str(x.get("resource_hdx_id") or "").strip() for x in grp if x.get("resource_hdx_id")})
            series_summary.append(
                {
                    "commodity": comm,
                    "currency": cur,
                    "unit": unit,
                    "aggregation": "median_across_markets",
                    "median_price": round(float(median(prices)), 4),
                    "min_price": round(min(prices), 4),
                    "max_price": round(max(prices), 4),
                    "period_start": starts[0] if starts else latest_end,
                    "period_end": latest_end,
                    "price_types": sorted({str(x.get("price_type") or "").strip() for x in grp if x.get("price_type")}),
                    "markets_reporting": len(markets),
                    "markets": markets[:15],
                    "observations": len(prices),
                    "resource_hdx_id": res_ids[0] if res_ids else "",
                }
            )

        out_rows = latest_rows[: min(max(limit, 1), 100)]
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
