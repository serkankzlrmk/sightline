"""UNHCR population tools — keyless displacement figures for any country."""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

from reliefweb_api.unhcr_population_client import (
    get_unhcr_population_client,
    init_unhcr_population_client,
)
from sightline_read.local_first import try_local

logger = logging.getLogger(__name__)

FIELDS = (
    "refugees",
    "asylum_seekers",
    "idps",
    "returned_refugees",
    "returned_idps",
    "stateless",
    "ooc",
    "others_of_concern",
)


def summarise_rows(rows: list[dict], key: str) -> dict:
    """Latest year per country, summed across the demographic rows of that year."""
    latest: dict[str, int] = {}
    values: dict[str, dict[str, float]] = {}
    for row in rows:
        code = str(row.get(key) or "").upper()
        if len(code) != 3 or code == "-":
            continue
        year = int(row.get("year") or 0)
        if year > latest.get(code, 0):
            latest[code] = year
            values[code] = {}
        if year != latest[code]:
            continue
        bucket = values[code]
        for field in FIELDS:
            try:
                bucket[field] = bucket.get(field, 0.0) + float(row.get(field) or 0)
            except (TypeError, ValueError):
                continue
    return {code: {"year": latest[code], **{k: int(v) for k, v in values[code].items() if v}} for code in values}


@tool
def unhcr_population(iso3: str = "", year: int = 0) -> str:
    """Official UNHCR displacement figures (refugees, asylum-seekers, IDPs, returns) for a country.

    Keyless public data. Use it to fill displacement gaps where IOM DTM or HDX do
    not report, and to cross-check totals. tier_1_core: quote as fact with the year.

    Args:
        iso3: country ISO3 code (e.g. "UKR"). Empty returns the global table page.
        year: 4-digit year; 0 uses the newest years available.
    """
    local = try_local(
        "unhcr_population",
        "unhcr.population",
        iso3,
        detail_hint=False,
        accept=lambda res: not year or all(p["as_of_date"][:4] == str(year) for p in res["points"] if p["as_of_date"]),
    )
    if local is not None:
        return local
    client = get_unhcr_population_client()
    if client is None:
        return json.dumps({"ok": False, "error": "UNHCR population client not initialised"})
    from datetime import UTC, datetime

    attempts = [year] if year else [datetime.now(UTC).year - 1 - offset for offset in range(3)]
    result = {"ok": False, "error": "no data"}
    used_year = 0
    for candidate in attempts:
        result = client.population(year=candidate, coo_iso=iso3, limit=500)
        if result.get("ok") and result.get("items"):
            used_year = candidate
            break
    if not result.get("ok"):
        return json.dumps(result)
    origin = summarise_rows(result["items"], "coo_iso")
    return json.dumps(
        {
            "ok": True,
            "iso3": (iso3 or "").upper(),
            "by_origin": origin,
            "year": used_year,
            "source": result["source"],
            "tier": result["tier"],
            "note": result["note"],
        },
        ensure_ascii=False,
    )


UNHCR_POPULATION_TOOLS = [unhcr_population]


def init_unhcr_population_tools(**kwargs) -> bool:
    return init_unhcr_population_client(**kwargs)
