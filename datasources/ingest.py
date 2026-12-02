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
        as_of = f"{year}-12-31"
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
        raw = nums[-1].replace(",", "").replace(".", "")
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
    parser.add_argument("--source", required=True, choices=["fts", "dtm"])
    parser.add_argument("--year", type=int, default=None)
    parser.add_argument("--countries", default="", help="comma-separated ISO3 for dtm")
    parser.add_argument("--as-of", default="", help="YYYY-MM-DD for dtm")
    args = parser.parse_args(argv)

    if args.source == "fts":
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
