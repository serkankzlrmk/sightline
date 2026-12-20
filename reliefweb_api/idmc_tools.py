"""IDMC GIDD displacement tool — official curated IDP figures (tier_1)."""

from __future__ import annotations

import json

from langchain_core.tools import tool

from reliefweb_api.idmc_client import get_idmc_client, init_idmc_client
from sightline_read.local_first import try_local

FIELDS = (
    ("conflict_idps", "IDPs (conflict/violence, end of year)"),
    ("conflict_new_displacements", "new displacements by conflict/violence"),
    ("disaster_idps", "IDPs (disasters, end of year)"),
    ("disaster_new_displacements", "new displacements by disasters"),
)


def latest_by_country(rows: list[dict], iso3: str = "", limit: int = 20) -> list[dict]:
    latest: dict[str, dict] = {}
    wanted = (iso3 or "").upper()
    for row in rows:
        code = str(row.get("iso3") or "").upper()
        if wanted and code != wanted:
            continue
        current = latest.get(code)
        if current is None or int(row.get("year") or 0) > int(current.get("year") or 0):
            latest[code] = row
    items = sorted(
        latest.values(),
        key=lambda r: (r.get("conflict_idps") or 0) + (r.get("disaster_idps") or 0),
        reverse=True,
    )[: max(1, min(int(limit or 20), 100))]
    return [
        {
            "iso3": r["iso3"],
            "country": r.get("country", ""),
            "year": r["year"],
            **{key: r.get(key) for key, _label in FIELDS},
        }
        for r in items
    ]


@tool
def idmc_displacement(iso3: str = "", limit: int = 20) -> str:
    """Official IDMC figures: IDPs and new displacements from conflict/violence and disasters.

    The Global Internal Displacement Database is the reference source for internal
    displacement (curated, annual). tier_1_core: quote as fact with the year. Use it
    as the authoritative IDP number and to cross-check DTM/HDX/UNHCR.

    Args:
        iso3: country ISO3 (e.g. "UKR"); empty returns the largest caseloads.
        limit: max countries when iso3 is empty (1-100, default 20).
    """
    local = try_local("idmc_displacement", "idmc.displacement", iso3, detail_hint=False)
    if local is not None:
        return local
    client = get_idmc_client()
    if client is None:
        return json.dumps({"ok": False, "error": "IDMC client not initialised"})
    result = client.fetch_rows()
    if not result.get("ok"):
        return json.dumps(result)
    items = latest_by_country(result["rows"], iso3, limit)
    return json.dumps(
        {
            "ok": True,
            "rows": items,
            "source": "IDMC Global Internal Displacement Database (GIDD)",
            "tier": "tier_1_core",
            "note": "Curated annual figures; disaster and conflict IDPs are separate totals.",
        },
        ensure_ascii=False,
    )


IDMC_TOOLS = [idmc_displacement]


def init_idmc_tools(**kwargs) -> bool:
    return init_idmc_client(**kwargs)
