"""
datasources/ipc_hapi.py — Official IPC / Cadre Harmonisé Phase 3+ food security via HDX HAPI.

Keyless / zero-extra-auth Tier-1 core food security indicator ingest:
  Endpoint: https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/food-security
  Filters:  admin_level=0 (national, avoids admin1 double-counting),
            ipc_type=current, ipc_phase=3+ (Phase 3 Crisis + Phase 4 Emergency + Phase 5 Famine)

Stores `ipc_phase3_plus_population` (people, stock, tier_1_core) into `indicators.db`
so the Country Map (`Layer: Food Security (IPC 3+)`), Chat agent, and MCP server
all read identical verified IPC numbers directly from SQLite.

CLI:
    python -m datasources.ipc_hapi --refresh
"""

from __future__ import annotations

import argparse
import base64
import logging
import os
from typing import Any

import httpx

from datasources.indicators import IndicatorPoint, store_points

logger = logging.getLogger(__name__)

_HAPI_FOOD_SEC_URL = "https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/food-security"

DEFAULT_IPC_COUNTRIES: tuple[str, ...] = (
    "SDN",
    "YEM",
    "SOM",
    "SSD",
    "ETH",
    "AFG",
    "COD",
    "HTI",
    "NGA",
    "PSE",
    "SYR",
    "MMR",
    "TCD",
    "MLI",
    "NER",
    "BFA",
    "CAF",
    "KEN",
    "MOZ",
    "MWI",
    "ZWE",
    "MDG",
    "BGD",
    "PAK",
)


def _app_identifier() -> str:
    env_id = os.getenv("HDX_APP_IDENTIFIER", "").strip()
    if env_id:
        return env_id
    return base64.b64encode(b"Sightline:info@sightlinehumanitarian.com").decode()


def fetch_country_ipc_phase3_plus(iso3: str, client: httpx.Client | None = None) -> IndicatorPoint | None:
    """Fetch the latest national-level IPC Phase 3+ (current) population for one ISO3 country."""
    iso_u = (iso3 or "").strip().upper()
    if len(iso_u) != 3:
        return None
    params = {
        "app_identifier": _app_identifier(),
        "location_code": iso_u,
        "admin_level": 0,
        "ipc_type": "current",
        "ipc_phase": "3+",
        "limit": 50,
    }
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(_HAPI_FOOD_SEC_URL, params=params)
        resp.raise_for_status()
        rows = resp.json().get("data", []) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("HDX HAPI IPC fetch failed for %s: %s", iso_u, exc)
        return None
    finally:
        if own_client:
            http.close()

    valid = [
        r
        for r in rows
        if r.get("population_in_phase") is not None
        and (r.get("reference_period_end") or r.get("reference_period_start"))
    ]
    if not valid:
        return None

    # Latest reference period end date wins
    valid.sort(key=lambda r: str(r.get("reference_period_end") or r.get("reference_period_start") or ""), reverse=True)
    latest = valid[0]
    as_of = str(latest.get("reference_period_end") or latest.get("reference_period_start"))[:10]
    period_start = str(latest.get("reference_period_start") or "")[:10]
    pop = float(latest["population_in_phase"])
    frac = latest.get("population_fraction_in_phase")
    source_url = "https://hapi.humdata.org/docs#/Food%20Security%2C%20Nutrition%20%26%20Poverty"
    note = f"IPC Phase 3+ current ({period_start}..{as_of})"
    if frac is not None:
        note += f", {round(float(frac) * 100, 1)}% of analysed population"

    return IndicatorPoint(
        source="ipc_hapi",
        source_tier="tier_1_core",
        indicator="ipc_phase3_plus_population",
        country_iso3=iso_u,
        admin_pcode="",
        value=pop,
        unit="people",
        measure_type="stock",
        as_of_date=as_of,
        round=f"{period_start}..{as_of}",
        meta={
            "note": note,
            "period_start": period_start,
            "period_end": as_of,
            "population_fraction_in_phase": frac,
            "source_url": source_url,
        },
        source_url=source_url,
        reference_period_start=period_start or as_of,
        reference_period_end=as_of,
    )


def run_ipc_hapi_source(countries: tuple[str, ...] = DEFAULT_IPC_COUNTRIES) -> dict[str, Any]:
    """Fetch latest IPC Phase 3+ national readings for `countries` and store in `indicators.db`."""
    points: list[IndicatorPoint] = []
    missing: list[str] = []
    with httpx.Client(timeout=15.0) as client:
        for iso in countries:
            pt = fetch_country_ipc_phase3_plus(iso, client=client)
            if pt is not None:
                points.append(pt)
            else:
                missing.append(iso)

    store_res = store_points(points) if points else {"inserted": 0, "updated": 0, "skipped": 0}
    return {
        "ok": True,
        "countries_requested": len(countries),
        "countries_with_data": len(points),
        "countries_without_data": missing,
        **store_res,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh official IPC Phase 3+ food security via HDX HAPI")
    parser.add_argument("--refresh", action="store_true", help="Fetch and store latest IPC Phase 3+ readings")
    parser.add_argument("--countries", default="", help="Optional comma-separated ISO3 codes")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if args.refresh:
        codes = (
            tuple(c.strip().upper() for c in args.countries.split(",") if c.strip())
            if args.countries
            else DEFAULT_IPC_COUNTRIES
        )
        # Through the run ledger, so the refresh shows in freshness and alarms.
        from datasources import adapters

        res = adapters.run_named("ipc", countries=codes)
        logger.info("IPC HAPI refresh complete: %s", res)
        return 0 if res.get("status") in adapters.SUCCESS_STATUSES else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
