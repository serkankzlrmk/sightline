"""
datasources/ingest.py — adapters that turn source payloads into tiered points.

Each adapter is transport-agnostic: it accepts already-fetched payloads (or an
injected tool callable for MCP sources) and yields `IndicatorPoint`s. That keeps
them unit-testable without network access and lets the same code run locally
(fixtures) and on production (live clients).

Adapters in this file:
    fts_plan_points(year, client=None)      OCHA FTS funding requirements
    dtm_caseload_points(call_tool, iso3s)   IOM DTM IDP caseload (MCP)

Honesty rules baked in (see docs/DATA_INTEGRATION_PLAN.md):
* FTS requirements are PLAN-level amounts: a single-country plan lands on that
  ISO3; a multi-country plan lands on `REG` with the country list in meta —
  splitting a plan amount across countries would invent numbers.
* DTM caseload is a `stock` in `individuals`; survey rounds stay in `round`
  and are never summed.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime

from datasources.indicators import IndicatorPoint

logger = logging.getLogger(__name__)


def _as_float(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


# ── OCHA FTS ───────────────────────────────────────────────────────────────


def fts_plan_points(year: int, client=None) -> list[IndicatorPoint]:
    """Funding requirements from FTS plans as tier_1 `flow` points (USD).

    Requires the plan list from the FTS public API (`/v2/public/plan?year=…`),
    which is keyless. `client` is injectable for tests.
    """
    if client is None:
        from reliefweb_api.fts_client import init_fts_client

        if not init_fts_client():
            logger.warning("FTS client unavailable — no funding indicators")
            return []
        from reliefweb_api.fts_client import get_fts_client

        client = get_fts_client()

    result = client.get_plans(year)
    if not result.get("ok"):
        logger.warning("FTS plans fetch failed: %s", result.get("error"))
        return []

    points: list[IndicatorPoint] = []
    multi = 0
    for plan in result.get("data") or []:
        plan_id = str(plan.get("id") or "")
        locations = plan.get("locations") or []
        iso3s = sorted({str(loc.get("iso3") or "").upper() for loc in locations if loc.get("iso3")})
        if not iso3s:
            continue
        if len(iso3s) == 1:
            country = iso3s[0]
        else:
            # Regional/multi-country plan: never split the amount per country.
            country = "REG"
            multi += 1

        # FTS has no per-plan observation date: the honest anchor is the plan
        # period end. `years[].updatedAt` is a record-edit timestamp (often the
        # plan's creation year) and must not be presented as an as-of date.
        # For the current year the period end (-12-31) still lies in the
        # future; anchoring there would make every freshness gate vacuous
        # (the point can never age), so cap at today.
        period_end = f"{year}-12-31"
        today = datetime.now().date().isoformat()
        as_of = min(today, period_end)
        plan_version = plan.get("planVersion")
        if isinstance(plan_version, dict):
            plan_version = plan_version.get("version") or plan_version.get("id") or ""
        round_value = str(plan_version or "").strip()
        meta = {
            "plan_id": plan_id,
            "plan_name": plan.get("name") or "",
            "plan_type": plan.get("plan_type") or "",
            "countries": iso3s,
        }
        for kind, key in (
            ("fts_requirements_revised", "revisedRequirements"),
            ("fts_requirements_original", "origRequirements"),
        ):
            amount = _as_float(plan.get(key))
            if amount is None:
                continue
            points.append(
                IndicatorPoint(
                    source="fts",
                    indicator=kind,
                    country_iso3=country,
                    value=amount,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date=as_of,
                    round=round_value,
                    meta=meta,
                )
            )

    if multi:
        logger.info("FTS: %d multi-country plans stored as REG (not split)", multi)
    logger.info("FTS: %d indicator points for %s", len(points), year)
    return points


# ── IOM DTM (MCP) ──────────────────────────────────────────────────────────


def unhcr_displacement_points(
    countries: tuple[str, ...] | None = None,
    client=None,
    year_offset: int = 1,
) -> list[IndicatorPoint]:
    """Official UNHCR displacement figures as tier_1 stock (keyless population API).

    Pages through the newest year with data for each country. Fields stored:
    refugees, asylum-seekers, IDPs, returned refugees, returned IDPs, stateless
    and others of concern. This is the authoritative series; HDX/DTM remain the
    operational feeds and their differences are visible (not merged).
    """
    from datetime import UTC, datetime

    if client is None:
        from reliefweb_api.unhcr_population_client import UNHCRPopulationClient

        try:
            client = UNHCRPopulationClient()
        except Exception as exc:  # noqa: BLE001
            logger.warning("UNHCR population client unavailable: %s", exc)
            return []

    if countries is None:
        raw = os.getenv("UNHCR_POPULATION_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())

    base_year = datetime.now(UTC).year - max(0, int(year_offset))
    field_map = {
        "refugees": "unhcr_refugees_origin",
        "asylum_seekers": "unhcr_asylum_seekers_origin",
        "idps": "unhcr_idps",
        "returned_refugees": "unhcr_returned_refugees",
        "returned_idps": "unhcr_returned_idps",
        "stateless": "unhcr_stateless",
        "ooc": "unhcr_ooc",
    }
    points: list[IndicatorPoint] = []
    for code in countries:
        rows: list[dict] = []
        used_year = 0
        for candidate in (base_year, base_year - 1, base_year - 2):
            first = client.population(year=candidate, coo_iso=code, limit=100)
            if not (first.get("ok") and first.get("items")):
                continue
            # Page through the whole result set: `limit=100` returns page 1
            # only and `max_pages` reports the real depth — summing just page 1
            # truncates countries with more rows (origin totals too low).
            rows = list(first["items"])
            used_year = candidate
            try:
                max_pages = int(first.get("max_pages") or 1)
            except (TypeError, ValueError):
                max_pages = 1
            # Hard cap so a misbehaving payload cannot loop unbounded.
            for page in range(2, min(max_pages, 20) + 1):
                more = client.population(year=candidate, coo_iso=code, limit=100, page=page)
                if not (more.get("ok") and more.get("items")):
                    break
                rows.extend(more["items"])
            break
        if not rows:
            continue
        totals: dict[str, float] = {}
        for row in rows:
            for field in field_map:
                try:
                    totals[field] = totals.get(field, 0.0) + float(row.get(field) or 0)
                except (TypeError, ValueError):
                    continue
        for field, indicator in field_map.items():
            value = totals.get(field, 0.0)
            if value <= 0:
                continue
            points.append(
                IndicatorPoint(
                    source="unhcr_population",
                    indicator=indicator,
                    country_iso3=code,
                    measure_type="stock",
                    value=value,
                    unit="individuals",
                    source_tier="tier_1_core",
                    as_of_date=f"{used_year}-12-31",
                    meta={"note": "UNHCR Refugee Data Finder (public population API)", "year": used_year},
                )
            )
    logger.info("UNHCR population: %d points for %d countries", len(points), len(countries))
    return points


def idmc_displacement_points(client=None) -> list[IndicatorPoint]:
    """Official IDMC GIDD figures as tier_1 points (latest year per country).

    Indicators: conflict/disaster IDP stocks and new-displacement flows. IDMC is
    the reference IDP dataset; DTM/HDX/UNHCR remain the operational feeds and are
    not merged into these numbers.
    """
    if client is None:
        from reliefweb_api.idmc_client import IDMCClient

        try:
            client = IDMCClient()
        except Exception as exc:  # noqa: BLE001
            logger.warning("IDMC client unavailable: %s", exc)
            return []

    result = client.fetch_rows()
    if not result.get("ok"):
        logger.warning("IDMC fetch failed: %s", result.get("error"))
        return []

    latest: dict[str, dict] = {}
    for row in result.get("rows") or []:
        code = row.get("iso3") or ""
        if len(code) != 3:
            continue
        current = latest.get(code)
        if current is None or int(row.get("year") or 0) > int(current.get("year") or 0):
            latest[code] = row

    mapping = (
        ("conflict_idps", "idmc_idps_conflict", "stock"),
        ("conflict_new_displacements", "idmc_new_displacements_conflict", "flow"),
        ("disaster_idps", "idmc_idps_disaster", "stock"),
        ("disaster_new_displacements", "idmc_new_displacements_disaster", "flow"),
    )
    points: list[IndicatorPoint] = []
    for code, row in latest.items():
        year = int(row.get("year") or 0)
        for source_key, indicator, measure in mapping:
            value = row.get(source_key)
            if value is None or value <= 0:
                continue
            points.append(
                IndicatorPoint(
                    source="idmc",
                    indicator=indicator,
                    country_iso3=code,
                    measure_type=measure,
                    value=float(value),
                    unit="individuals",
                    source_tier="tier_1_core",
                    as_of_date=f"{year}-12-31" if year else "",
                    meta={"note": "IDMC GIDD curated annual figures", "year": year},
                )
            )
    logger.info("IDMC: %d points for %d countries", len(points), len(latest))
    return points


def wait_for_mcp_tool(module, tool_name: str, timeout_s: float = 120.0) -> dict:
    """Wait for a remote MCP tool, reading the module attribute each poll.

    `mcp_integration` rebinds its `MCP_TOOLS` list when the background init
    finishes, so an imported reference stays empty forever. Returns {name: tool}.
    """
    import time

    module.init_mcp_tools()
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    by_name: dict = {}
    while time.monotonic() < deadline:
        by_name = {t.name: t for t in getattr(module, "MCP_TOOLS", [])}
        if tool_name in by_name:
            return by_name
        time.sleep(0.2 if timeout_s < 10 else 2)
    return by_name


# HDX HAPI rate-limits to 10 requests/minute, so the default keeps the weekly
# run to ~6 minutes: 18 highest-caseload countries x 3 endpoints = 54 requests.
DEFAULT_HDX_COUNTRIES = (
    "AFG,SDN,SSD,UKR,SYR,YEM,COD,ETH,NGA,SOM,PAK,PSE,MMR,HTI,MLI,NER,TCD,KEN,"
    "LBY,IRQ,JOR,LBN,TUR,POL,DEU,UGA,EGY,COL,VEN,HND"
)


def _hdx_latest_totals(call, code: str) -> tuple[str, float, int]:
    """Newest-period total for one country filter from HDX HAPI.

    HDX HAPI caps a response at 10,000 rows and — in practice — its `offset`
    paging drops the country filter, so paging would mix other countries into the
    total (observed: UKR refugees 5.8M -> 14.2M). A single capped request per
    country contains the latest period and is the correct unit of work.

    Rows are demographic slices; the newest reference period is summed, country
    level only (admin1/admin2 breakdowns would double count).
    """
    result = call(code, limit=10000)
    if not getattr(result, "success", False):
        return ("", 0.0, 0)
    data = result.data or []
    rows = data if isinstance(data, list) else data.get("data") or []
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return ("", 0.0, 0)

    latest = max((str(r.get("reference_period_end") or "")[:10] for r in rows), default="")
    if not latest:
        return ("", 0.0, 0)
    # Country level only (admin1/admin2 breakdowns would double count). There
    # is no fallback to sub-national rows: a fallback that drops the
    # admin_level=0 filter silently switches to a different (incompatible)
    # aggregation, so an empty scoped set stays empty.
    scoped = [
        r
        for r in rows
        if str(r.get("reference_period_end") or "")[:10] == latest
        and str(r.get("admin_level", "0")) in ("0", "", "None")
    ]
    if not scoped:
        return ("", 0.0, 0)
    # One resource per (country, newest period): two resources covering the
    # same caseload would otherwise both be summed. Deterministically pick the
    # resource with the most rows; ties break on the resource id.
    by_resource: dict[str, list[dict]] = {}
    for r in scoped:
        by_resource.setdefault(str(r.get("resource_hdx_id") or ""), []).append(r)
    resource_id, chosen = min(by_resource.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    seen: set[tuple] = set()
    total = 0.0
    count = 0
    for row in chosen:
        key = (
            row.get("population_group"),
            row.get("gender"),
            row.get("age_range"),
            row.get("admin1_code"),
            row.get("admin2_code"),
            row.get("population"),
        )
        if key in seen:
            continue
        seen.add(key)
        try:
            total += float(row.get("population") or 0)
            count += 1
        except (TypeError, ValueError):
            continue
    logger.debug("HDX %s: resource %s contributes %d rows", latest, resource_id, count)
    return (latest, total, count)


def hdx_displacement_points(client=None, countries: tuple[str, ...] | None = None) -> list[IndicatorPoint]:
    """Displacement population from HDX HAPI (UNHCR/IOM curated) as tier_1 stock.

    Per country (curated list, env-tunable), three indicators in individuals:
      hdx_idps_total        IDPs present in the country
      hdx_refugees_hosted   refugees/persons of concern hosted by the country
      hdx_refugees_origin   persons of concern originating from the country
                            (fills gaps for hosts that do not report, e.g. UKR)

    HDX HAPI returns demographic slices and paginates; the newest reference
    period per country is summed (refugees + asylum-seekers groups).
    """
    if client is None:
        from reliefweb_api.hdx_client import HDXClient

        try:
            client = HDXClient.from_env()
        except Exception as exc:  # noqa: BLE001 — missing key is a normal deployment state
            logger.warning("HDX client unavailable: %s", exc)
            return []

    if countries is None:
        raw = os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())

    points: list[IndicatorPoint] = []
    jobs = (
        (
            "hdx_idps_total",
            lambda c, **kw: client.get_idps_sync(location_code=c, **kw),
            "IDPs present",
        ),
        (
            "hdx_refugees_hosted",
            lambda c, **kw: client.get_refugees_sync(asylum_location_code=c, **kw),
            "refugees/persons of concern hosted",
        ),
        (
            "hdx_refugees_origin",
            lambda c, **kw: client.get_refugees_sync(origin_location_code=c, **kw),
            "persons of concern originating from the country",
        ),
        (
            "hdx_returnees_total",
            lambda c, **kw: client.get_returnees_sync(origin_location_code=c, **kw),
            "returnees whose origin is the country",
        ),
    )
    for code in countries:
        for indicator, call, note in jobs:
            latest, total, rows = _hdx_latest_totals(call, code)
            if not latest or total <= 0 or rows == 0:
                continue
            points.append(
                IndicatorPoint(
                    source="hdx",
                    indicator=indicator,
                    country_iso3=code,
                    measure_type="stock",
                    value=total,
                    unit="individuals",
                    source_tier="tier_1_core",
                    as_of_date=latest,
                    meta={
                        "note": f"HDX HAPI {note}; newest period summed across demographic rows",
                        "confidence": "reported",
                        "rows": rows,
                    },
                )
            )
    logger.info("HDX displacement: %d points for %d countries", len(points), len(countries))
    return points


def _slugify_commodity(name: str) -> str:
    import re

    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug[:40] or "commodity"


def wfp_food_price_points(
    countries: tuple[str, ...] | None = None,
    client=None,
    max_commodities: int = 10,
) -> list[IndicatorPoint]:
    """WFP VAM staple food prices from HDX HAPI as tier_1 `index` points.

    Takes the newest `reference_period_end` per country, groups market rows by
    `(commodity_name, currency_code, unit)` so currencies/units are never mixed,
    and records the median price across reporting markets.
    """
    from statistics import median

    if client is None:
        from reliefweb_api.hdx_client import HDXClient

        try:
            client = HDXClient.from_env()
        except Exception as exc:  # noqa: BLE001 — missing key is a normal deployment state
            logger.warning("HDX client unavailable for WFP food prices: %s", exc)
            return []

    if countries is None:
        raw = os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())

    points: list[IndicatorPoint] = []
    for code in countries:
        result = client.get_food_prices_sync(location_code=code, limit=1000)
        if not getattr(result, "success", False):
            continue
        raw_data = result.data or []
        rows = raw_data if isinstance(raw_data, list) else raw_data.get("data") or []
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            continue

        latest = max((str(r.get("reference_period_end") or "")[:10] for r in rows), default="")
        if not latest:
            continue

        grouped: dict[tuple[str, str, str], list[float]] = {}
        markets_by_group: dict[tuple[str, str, str], set[str]] = {}
        for r in rows:
            if str(r.get("reference_period_end") or "")[:10] != latest:
                continue
            price = _as_float(r.get("price"))
            commodity = str(r.get("commodity_name") or "").strip()
            currency = str(r.get("currency_code") or "LOCAL").strip().upper()
            unit = str(r.get("unit") or "unit").strip()
            if price is None or price <= 0 or not commodity:
                continue
            key = (commodity, currency, unit)
            grouped.setdefault(key, []).append(price)
            market = str(r.get("market_name") or "").strip()
            if market:
                markets_by_group.setdefault(key, set()).add(market)

        # Keep the most widely monitored commodities first (highest market count).
        ranked = sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0][0]))[:max_commodities]
        for (commodity, currency, unit), values in ranked:
            points.append(
                IndicatorPoint(
                    source="wfp_vam",
                    indicator=f"wfp_price_{_slugify_commodity(commodity)}",
                    country_iso3=code,
                    measure_type="index",
                    value=round(float(median(values)), 4),
                    unit=f"{currency}/{unit}",
                    source_tier="tier_1_core",
                    as_of_date=latest,
                    meta={
                        "commodity": commodity,
                        "currency": currency,
                        "unit": unit,
                        "markets_reporting": len(markets_by_group.get((commodity, currency, unit), ())),
                        "observations": len(values),
                        "source_url": "https://hapi.humdata.org/docs",
                        "note": "WFP VAM Market Monitor median price via HDX HAPI",
                    },
                )
            )
    logger.info("WFP VAM food prices: %d points for %d countries", len(points), len(countries))
    return points


def dtm_caseload_points(call_tool, iso3s: list[str], as_of_date: str) -> list[IndicatorPoint]:
    """IDP caseload per country via the DTM MCP `get_current_caseload` tool.

    `call_tool(name, args) -> dict` is injected (the MCP wrapper in production,
    a fake in tests). Returned rows are stored as tier_1 `stock` in
    `individuals`; DTM rounds are preserved in `round`.
    """
    points: list[IndicatorPoint] = []
    for iso3 in iso3s:
        try:
            payload = call_tool("get_current_caseload", {"admin0_pcode": iso3.upper()})
        except Exception as exc:  # noqa: BLE001 — one country must not stop the sweep
            logger.warning("DTM %s caseload call failed: %s", iso3, exc)
            continue
        total, round_id = _extract_dtm_total(payload)
        if total is None:
            logger.info("DTM %s: no caseload in response", iso3)
            continue
        # Prefer the observation date stated in the payload ("as of ...");
        # the caller-supplied date is only a fallback.
        as_of = _extract_dtm_as_of(payload) or as_of_date
        points.append(
            IndicatorPoint(
                source="iom_dtm",
                indicator="dtm_idp_caseload",
                country_iso3=iso3.upper(),
                value=total,
                unit="individuals",
                measure_type="stock",
                source_tier="tier_1_core",
                as_of_date=as_of,
                round=str(round_id or ""),
                meta={"tool": "get_current_caseload"},
            )
        )
    logger.info("DTM: %d caseload points", len(points))
    return points


def _payload_text(payload) -> str:
    """Normalize an MCP tool result to text.

    MCP wrappers hand back a list of content blocks ([{"type":"text","text":…}]),
    a JSON string, or a dict. All three shapes occur in practice.
    """
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list):
        parts = []
        for block in payload:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p)
    if isinstance(payload, dict):
        if payload.get("text"):
            return str(payload["text"])
        import json as _json

        return _json.dumps(payload, default=str)
    return str(payload)


def _extract_dtm_as_of(payload) -> str:
    """Pull the observation date out of a DTM payload ("as of 31 January 2026")."""
    import re

    text = _payload_text(payload)
    m = re.search(r"as of (\d{1,2} \w+ \d{4})", text, re.IGNORECASE)
    if not m:
        return ""
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(m.group(1), fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _extract_dtm_total(payload) -> tuple[float | None, str]:
    """Best-effort extraction of (total individuals, round) from a DTM payload.

    Handles the shapes the remote server actually returns: MCP content-block
    lists, JSON text with a `value`/`total` field, and prose with a
    "Total ...: 2,345,678 individuals" line. Unknown shapes yield (None, "")
    rather than a guessed number.
    """
    if payload is None:
        return None, ""
    # 1) Structured dict payloads (direct keys or a rows/data list).
    if isinstance(payload, dict):
        for key in ("value", "total", "total_individuals", "idp_total", "caseload"):
            val = _as_float(payload.get(key))
            if val is not None:
                round_id = str(payload.get("round") or payload.get("round_id") or "")
                if not round_id:
                    import re

                    rm = re.search(r"round[ _-]?(\d{1,3})", _payload_text(payload), re.IGNORECASE)
                    round_id = rm.group(1) if rm else ""
                return val, round_id
        rows = payload.get("rows") or payload.get("data") or payload.get("results")
        if isinstance(rows, list) and rows:
            total = 0.0
            found = False
            round_id = ""
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if not round_id and (row.get("round") or row.get("round_id")):
                    round_id = str(row.get("round") or row.get("round_id"))
                for key in ("total", "individuals", "idp_individuals", "value"):
                    val = _as_float(row.get(key))
                    if val is not None:
                        total += val
                        found = True
                        break
            if found:
                return total, round_id
    text = _payload_text(payload).strip()
    if not text:
        return None, ""
    # 2) JSON text (the caseload tool returns JSON inside the text block).
    if text.startswith("{"):
        import json as _json

        try:
            data = _json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            for key in ("value", "total", "total_individuals", "idp_total", "caseload"):
                val = _as_float(data.get(key))
                if val is not None:
                    round_id = str(data.get("round") or data.get("round_id") or "")
                    if not round_id:
                        import re

                        rm = re.search(r"round[ _-]?(\d{1,3})", text, re.IGNORECASE)
                        round_id = rm.group(1) if rm else ""
                    return val, round_id
            return _extract_total_from_text(text)
    return _extract_total_from_text(text)


def _extract_total_from_text(text: str) -> tuple[float | None, str]:
    import re

    round_match = re.search(r"\bround[ _-]?(\d{1,3})\b", text, re.IGNORECASE)
    round_id = round_match.group(1) if round_match else ""
    for line in text.splitlines():
        if "total" not in line.lower():
            continue
        nums = re.findall(r"\d[\d,\.]*", line)
        if not nums:
            continue
        # `,` is a thousands separator (strip it); `.` is ambiguous (decimal
        # point in English, thousands in European prose). A wrong tier-1
        # caseload is worse than a missing one, so anything ambiguous is
        # rejected instead of guessed: "2,345,678.50" must NOT become
        # 234,567,850 (the old code stripped the dot too). The only accepted
        # dot form is a single dot followed by exactly 3 digits with a 1-3
        # digit head — the European thousands style ("1.234" -> 1234).
        raw = nums[-1].replace(",", "")
        if "." in raw:
            head, _, tail = raw.rpartition(".")
            if not (raw.count(".") == 1 and head.isdigit() and tail.isdigit() and len(tail) == 3 and len(head) <= 3):
                return None, round_id
            raw = head + tail
        try:
            return float(raw), round_id
        except ValueError:
            continue
    return None, round_id


# ── CLI ────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    """python -m datasources.ingest --source fts --year 2026"""
    import argparse

    from datasources.indicators import store_points

    parser = argparse.ArgumentParser(description="Ingest tiered indicators")
    parser.add_argument("--source", required=True, choices=["fts", "dtm", "hdx", "unhcr", "idmc", "wfp_prices"])
    parser.add_argument("--year", type=int, default=None)
    parser.add_argument("--countries", default="", help="comma-separated ISO3 for dtm")
    parser.add_argument("--as-of", default="", help="YYYY-MM-DD for dtm")
    args = parser.parse_args(argv)

    if args.source == "hdx":
        points = hdx_displacement_points()
    elif args.source == "wfp_prices":
        countries = tuple(c.strip().upper() for c in args.countries.split(",") if c.strip()) or None
        points = wfp_food_price_points(countries=countries)
    elif args.source == "unhcr":
        points = unhcr_displacement_points()
    elif args.source == "idmc":
        points = idmc_displacement_points()
    elif args.source == "fts":
        from datetime import datetime

        year = args.year or datetime.now().year
        points = fts_plan_points(year)
    else:
        from datetime import date

        countries = [c.strip() for c in args.countries.split(",") if c.strip()]
        if not countries:
            print("dtm: --countries required")
            return 2
        import mcp_integration

        by_name = wait_for_mcp_tool(mcp_integration, "get_current_caseload", timeout_s=120)
        if "get_current_caseload" not in by_name:
            print("dtm: get_current_caseload tool not loaded (MCP not ready after 120s)")
            return 2

        def call_tool(name, call_args):
            return by_name[name].invoke(call_args)

        points = dtm_caseload_points(call_tool, countries, args.as_of or date.today().isoformat())

    res = store_points(points)
    print({"points": len(points), **res})
    return 0 if res["stored"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
