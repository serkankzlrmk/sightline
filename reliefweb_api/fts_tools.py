"""
FTS Tools: LangChain @tool definitions for OCHA FTS appeal funding.

2 tools:
  1. fts_get_funding_plan     - per-appeal funding for one country and year
                                (received, gap, pledged, sector breakdown)
  2. fts_get_funding_gap      - per-appeal requirement and funding gap for one country and year

OCHA FTS is the primary funding source. Stored figures answer first (funding_local);
the live path reads the year's plan list and the flow of at most FLOW_CALL_CAP plans.
A plan without flow figures still returns its requirement. HDX HAPI (hdx_get_funding)
is the fallback for appeals FTS does not answer.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from langchain.tools import tool

from reliefweb_api.fts_client import get_fts_client, summarise_flow
from reliefweb_api.reliefweb_utils import format_error, format_response
from sightline_read.local_first import funding_local

logger = logging.getLogger(__name__)

FLOW_CALL_CAP = 5
SECTOR_CAP = 10
_NOT_AVAILABLE = "received not available"


def _plan_year(year: Any) -> int:
    """The requested plan year; 0 or an unreadable value means the current year."""
    try:
        value = int(year or 0)
    except (TypeError, ValueError):
        value = 0
    return value or datetime.now(UTC).year


def _requirement(plan: dict) -> float | None:
    """Revised requirement, else original; None when missing or not positive."""
    value = plan.get("revised_requirements")
    if value is None:
        value = plan.get("orig_requirements")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return float(value)


def _appeal_row(plan: dict, flow: dict | None, *, year: int, fetched_at: str, today: str) -> dict:
    """One appeal in the shared funding shape (the same keys the stored answer uses)."""
    countries = [str(c) for c in plan.get("countries") or []]
    regional = len(countries) > 1
    row: dict[str, Any] = {
        "appeal_code": str(plan.get("appeal_code") or f"plan-{plan.get('id')}"),
        "appeal_name": str(plan.get("name") or ""),
        "appeal_type": str(plan.get("category") or ""),
        "source": "fts",
        "tier": "tier_1_core",
        "year": year,
        "as_of_date": today,
        "fetched_at": fetched_at,
        "country_specific": not regional,
    }
    if plan.get("id"):
        row["source_url"] = f"https://fts.unocha.org/plans/{plan['id']}/summary"
    if regional:
        row["countries"] = countries
    required = _requirement(plan)
    if required is not None:
        row["required_usd"] = required
    if flow is None:
        row["funding_status"] = _NOT_AVAILABLE
        return row
    received = flow["received_usd"]
    if received is not None:
        row["received_usd"] = received
    if flow["pledged_usd"] is not None:
        row["pledged_usd"] = flow["pledged_usd"]
    if required is not None and received is not None:
        row["gap_usd"] = max(0.0, required - received)
        row["coverage_pct"] = round(received / required * 100, 1)
    if not regional:
        sectors = flow["sectors"]
        if sectors:
            row["sectors"] = sectors[:SECTOR_CAP]
            if len(sectors) > SECTOR_CAP:
                row["sectors_omitted"] = len(sectors) - SECTOR_CAP
        for key in ("sectors_shared_usd", "sectors_not_specified_usd"):
            if flow[key] is not None:
                row[key] = flow[key]
    return row


def _live_funding(client: Any, country: str, year: int) -> dict:
    """Plan list plus flows for one country: single-country plans first, at most FLOW_CALL_CAP flow calls.

    A rate limit stops every further flow call; plans not reached keep their requirement only.
    """
    res = client.get_country_plans(iso3=country, year=year, wait=False)
    if not res.get("ok"):
        return {"error": res.get("error", "FTS request failed")}
    plans = sorted(res.get("data", []), key=lambda p: len(p.get("countries") or []) > 1)
    now = datetime.now(UTC)
    fetched_at, today = now.isoformat(timespec="seconds"), now.date().isoformat()
    appeals: list[dict] = []
    regional: list[dict] = []
    warnings: list[str] = []
    rate_limited = False
    for index, plan in enumerate(plans):
        flow = None
        if plan.get("id") is not None and index < FLOW_CALL_CAP and not rate_limited:
            outcome = client.get_plan_flow(plan["id"], wait=False)
            if outcome.get("ok"):
                flow = summarise_flow(outcome["data"])
            elif outcome.get("error_class") == "rate_limit":
                rate_limited = True
                warnings.append("OCHA FTS rate limit reached: the remaining plans show requirements only.")
            else:
                warnings.append(f"OCHA FTS flow for plan {plan.get('id')} is unavailable: requirement only.")
        row = _appeal_row(plan, flow, year=year, fetched_at=fetched_at, today=today)
        (regional if len(plan.get("countries") or []) > 1 else appeals).append(row)
    if len(plans) > FLOW_CALL_CAP and not rate_limited:
        warnings.append(f"Flow figures are fetched for at most {FLOW_CALL_CAP} plans; the others show requirements.")
    return {"appeals": appeals, "regional_appeals": regional, "warnings": warnings}


def _funding_answer(tool_name: str, country_code: str, year: Any) -> str:
    """Stored answer when LOCAL_FIRST_TOOLS allows it, else the live FTS plans and flows."""
    plan_year = _plan_year(year)
    code = (country_code or "").strip().upper()
    local = funding_local(tool_name, code, year=plan_year)
    if local is not None:
        return local
    client = get_fts_client()
    if not client:
        return format_error("FTSUnavailable", "FTS client is not initialised")
    live = _live_funding(client, code, plan_year)
    if "error" in live:
        return format_error("FTSError", live["error"])
    return format_response(
        {
            "success": True,
            "tool": tool_name,
            "scope": "per_appeal",
            "source": "fts",
            "country_iso3": code,
            "year": plan_year,
            **live,
        }
    )


@tool
def fts_get_funding_plan(country_code: str, year: int = 0) -> str:
    """Get OCHA FTS appeal funding for a country: received, gap, pledged and sectors per appeal.

    Stored figures are served when fresh; otherwise the live FTS plan list and plan
    flows are read. Appeals are never added together, and regional plans are not the
    country's share.

    Args:
        country_code: ISO3 country code (e.g., 'SDN', 'COL', 'UKR').
        year: plan year; 0 (default) means the current year.

    Returns:
        Per appeal: requirement (USD), received (paid plus commitments), pledged,
        gap, coverage and sector breakdown. Appeals FTS has not reported on carry
        their requirement with funding_status "received not available".
    """
    return _funding_answer("fts_get_funding_plan", country_code, year)


@tool
def fts_get_funding_gap(country_code: str, year: int = 0) -> str:
    """Get the OCHA FTS funding gap per appeal for a country (requirement minus received).

    Stored figures are served when fresh; otherwise the live FTS plan list and plan
    flows are read. Gaps are reported per appeal and are never summed across appeals.

    Args:
        country_code: ISO3 country code (e.g., 'SDN', 'COL', 'UKR').
        year: plan year; 0 (default) means the current year.

    Returns:
        Per appeal: requirement, received, gap and coverage (USD and percent).
        Use hdx_get_funding for the HDX view of the same appeals.
    """
    return _funding_answer("fts_get_funding_gap", country_code, year)


FTS_TOOLS = [fts_get_funding_plan, fts_get_funding_gap]


def init_fts_tools(base_url: str = "", **kwargs) -> bool:
    """Called from server.py. Keyless, so always True."""
    from reliefweb_api.fts_client import init_fts_client

    return init_fts_client(base_url=base_url, **kwargs)
