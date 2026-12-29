"""
datasources/ingest.py — adapters that turn source payloads into tiered points.

Each adapter is transport-agnostic: it accepts already-fetched payloads (or an
injected tool callable for MCP sources) and yields `IndicatorPoint`s. That keeps
them unit-testable without network access and lets the same code run locally
(fixtures) and on production (live clients).

Adapters in this file:
    fts_plan_points(year, client=None)      OCHA FTS plan requirements (plan list)
    fts_flow_points(plans, year, client=None)  OCHA FTS per-plan funding (flow endpoint)
    hdx_funding_points(client=None)         appeal requirements vs. funds received (HDX HAPI)
    dtm_caseload_points(call_tool, iso3s)   IOM DTM IDP caseload (MCP)

Honesty rules baked in (see docs/DATA_INTEGRATION_PLAN.md):
* FTS requirements are PLAN-level amounts: a single-country plan lands on that
  ISO3; a multi-country plan lands on `REG` with the country list in meta —
  splitting a plan amount across countries would invent numbers.
* DTM caseload is a `stock` in `individuals`; survey rounds stay in `round`
  and are never summed.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from functools import partial

from datasources.indicators import FLOW_RETURN_INDICATORS, FTS_DONOR_INDICATOR, IndicatorPoint

logger = logging.getLogger(__name__)


def _as_float(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


# ── OCHA FTS ───────────────────────────────────────────────────────────────


FTS_FLOW_BUDGET_S = 420.0  # wall-clock budget for one run's per-plan flow calls
FTS_FLOW_PAUSE_S = 0.5  # pause between flow calls, well under the hourly cap
FTS_FLOW_NOTE = "paid + commitments; pledges excluded"
_FTS_RETRYABLE_FLOW_CLASSES = frozenset({"server", "network", "timeout"})
FTS_ROTATION_DAYS = 7  # donors, and all funding of a closing year, are refreshed about once a week per plan
FTS_RETRY_DELAY = timedelta(days=2)  # how far a failed call pushes a plan back while its stored row is usable
FTS_ROTATED_ROW_LIFE = timedelta(days=10)  # readers drop rotated rows after this


def _fts_plan_fields(plan: dict, year: int, anchor: str) -> dict | None:
    """Fields shared by every FTS point of one plan; None when it has no location.

    ``round`` is the appeal code (planVersion.code), the same value HDX uses
    for its funding rows of that appeal. A plan without a code falls back to
    ``plan-<id>``; a plain string planVersion is kept as it is.
    """
    from reliefweb_api.fts_client import plan_type_name

    plan_id = str(plan.get("id") or "")
    iso3s = sorted({str(loc.get("iso3") or "").upper() for loc in plan.get("locations") or [] if loc.get("iso3")})
    if not iso3s:
        return None
    # FTS has no per-plan observation date: the honest anchor is the plan
    # period end, capped by the scheduled window (see module docs).
    period_end = f"{year}-12-31"
    version = plan.get("planVersion")
    version_obj = version if isinstance(version, dict) else {}
    code = str(version_obj.get("code") or "").strip()
    if isinstance(version, str) and version.strip():
        round_value = version.strip()
    else:
        round_value = code or (f"plan-{plan_id}" if plan_id else "")
    meta: dict = {
        "plan_id": plan_id,
        "plan_name": str(version_obj.get("name") or plan.get("name") or ""),
        "plan_type": plan_type_name(plan) or str(plan.get("plan_type") or ""),
        "countries": iso3s,
    }
    if code:
        meta["appeal_code"] = code
    period_start = str(version_obj.get("startDate") or "")[:10]
    plan_end = str(version_obj.get("endDate") or "")[:10]
    if period_start:
        meta["period_start"] = period_start
    if plan_end:
        meta["period_end"] = plan_end
    return {
        "country_iso3": iso3s[0] if len(iso3s) == 1 else "REG",  # multi-country plans are never split
        "as_of_date": min(anchor, period_end),
        "round": round_value,
        "meta": meta,
        # Plan page when the id is known; otherwise the registry citation.
        "source_url": f"https://fts.unocha.org/plans/{plan_id}/summary" if plan_id else "",
        "reference_period_start": f"{year}-01-01",
        "reference_period_end": period_end,
    }


def _fts_point(
    indicator: str, value: float, fields: dict, *, unit: str, measure_type: str, meta: dict
) -> IndicatorPoint:
    return IndicatorPoint(
        source="fts",
        indicator=indicator,
        value=value,
        unit=unit,
        measure_type=measure_type,
        source_tier="tier_1_core",
        **{**fields, "meta": meta},
    )


def fts_points_and_rejects(
    plans: list, year: int, anchor_date: str | None = None
) -> tuple[list[IndicatorPoint], list[str]]:
    """Build FTS requirement points and report plan-level rejects (structural/malformed rows).

    ``rows_seen`` in the run ledger counts provider plans; points are the
    requirement rows derived from them. A plan without usable locations or with
    no numeric requirement is a rejected provider row (recorded in the page/run
    counters and surfaced as a partial run), never a silent drop.
    """
    anchor = anchor_date or datetime.now().date().isoformat()
    points: list[IndicatorPoint] = []
    rejected: list[str] = []
    multi = 0
    for plan in plans or []:
        plan_id = str(plan.get("id") or "")
        fields = _fts_plan_fields(plan, year, anchor)
        if fields is None:
            rejected.append(f"plan {plan_id or '?'}: no locations")
            continue
        if fields["country_iso3"] == "REG":
            multi += 1
        plan_points = 0
        for kind, key in (
            ("fts_requirements_revised", "revisedRequirements"),
            ("fts_requirements_original", "origRequirements"),
        ):
            amount = _as_float(plan.get(key))
            if amount is None:
                continue
            plan_points += 1
            points.append(_fts_point(kind, amount, fields, unit="USD", measure_type="flow", meta=dict(fields["meta"])))
        if plan_points == 0:
            rejected.append(f"plan {plan_id or '?'}: no numeric requirement")
    if multi:
        logger.info("FTS: %d multi-country plans stored as REG (not split)", multi)
    logger.info("FTS: %d indicator points for %s (%d plan(s) rejected)", len(points), year, len(rejected))
    return points, rejected


def fts_plan_points_from_plans(plans: list, year: int, anchor_date: str | None = None) -> list[IndicatorPoint]:
    """Compatibility wrapper: return only the points (rejects are counted by the runner)."""
    points, _rejected = fts_points_and_rejects(plans, year, anchor_date=anchor_date)
    return points


def fts_plan_points(year: int, client=None, anchor_date: str | None = None) -> list[IndicatorPoint]:
    """Fetch the plan page (keyless) and build tier_1 requirement points."""
    if client is None:
        from reliefweb_api.fts_client import init_fts_client

        if not init_fts_client():
            logger.warning("FTS client unavailable — no funding indicators")
            return []
        from reliefweb_api.fts_client import get_fts_client

        client = get_fts_client()

    result = client.get_plans(year)
    if not result.get("ok"):
        logger.warning("FTS plans fetch failed (%s): %s", result.get("error_class", ""), result.get("error"))
        return []
    return fts_plan_points_from_plans(result.get("data") or [], year, anchor_date=anchor_date)


# ── FTS run orchestration (A04 pilot) ──────────────────────────────────────


def _fts_fetcher(client=None):
    """The injected client, else the shared FTS client (created on first use)."""
    if client is not None:
        return client
    from reliefweb_api.fts_client import get_fts_client, init_fts_client

    fetcher = get_fts_client()
    if fetcher is None and init_fts_client():
        fetcher = get_fts_client()
    return fetcher


def _fts_unavailable() -> dict:
    return {
        "ok": False,
        "error": "FTS client unavailable",
        "status_code": "",
        "error_class": "config",
        "retry_after": None,
    }


def _fetch_fts_page(year: int, client=None) -> dict:
    """One classified FTS page fetch; injectable client for tests."""
    fetcher = _fts_fetcher(client)
    if fetcher is None:
        return _fts_unavailable()
    return fetcher.get_plans(year)


def _fetch_fts_flow(plan_id, client=None) -> dict:
    """One classified per-plan funding fetch; injectable client for tests."""
    fetcher = _fts_fetcher(client)
    if fetcher is None:
        return _fts_unavailable()
    return fetcher.get_plan_flow(plan_id)


def _fetch_fts_donors(plan_id, client=None) -> dict:
    """One classified per-plan donor fetch; injectable client for tests."""
    fetcher = _fts_fetcher(client)
    if fetcher is None:
        return _fts_unavailable()
    return fetcher.get_plan_donors(plan_id)


def fts_flow_candidates(plans: list, year: int, anchor_date: str | None = None) -> list[tuple[dict, dict]]:
    """(plan, shared fields) for every plan that has an id and a location."""
    anchor = anchor_date or datetime.now().date().isoformat()
    out: list[tuple[dict, dict]] = []
    for plan in plans or []:
        if not plan.get("id"):
            continue
        fields = _fts_plan_fields(plan, year, anchor)
        if fields is not None:
            out.append((plan, fields))
    return out


def _fts_requirement(plan: dict) -> float | None:
    """Revised requirement when numeric, else the original one."""
    revised = _as_float(plan.get("revisedRequirements"))
    return revised if revised is not None else _as_float(plan.get("origRequirements"))


def _fts_flow_points(plan: dict, fields: dict, summary: dict) -> list[IndicatorPoint]:
    """Funding indicators of one plan: received (with sector detail), pledged, gap and coverage."""
    requirement = _fts_requirement(plan)
    received = float(summary["received_usd"])
    pledged = summary.get("pledged_usd")
    plan_meta = dict(fields["meta"])
    received_meta = dict(plan_meta)
    if requirement is not None:
        received_meta["required_usd"] = requirement
    received_meta.update(
        sectors=summary.get("sectors") or [],
        sectors_shared_usd=summary.get("sectors_shared_usd"),
        sectors_not_specified_usd=summary.get("sectors_not_specified_usd"),
        note=FTS_FLOW_NOTE,
    )
    points = [
        _fts_point("fts_funding_received_usd", received, fields, unit="USD", measure_type="flow", meta=received_meta)
    ]
    if pledged is not None:
        points.append(
            _fts_point(
                "fts_funding_pledged_usd", float(pledged), fields, unit="USD", measure_type="flow", meta=dict(plan_meta)
            )
        )
    if requirement is not None and requirement > 0:
        points.append(
            _fts_point(
                "fts_funding_gap_usd",
                max(0.0, requirement - received),
                fields,
                unit="USD",
                measure_type="flow",
                meta=dict(plan_meta),
            )
        )
        points.append(
            _fts_point(
                "fts_funding_coverage_pct",
                round(received / requirement * 100, 1),
                fields,
                unit="percent",
                measure_type="rate",
                meta=dict(plan_meta),
            )
        )
    return points


def fts_flow_points(
    plans: list,
    year: int,
    anchor_date: str | None = None,
    client=None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> tuple[list[IndicatorPoint], list[str], str]:
    """Per-plan funding from the FTS flow endpoint. Never raises.

    Returns ``(points, failures, error_class)``. Each failure reads
    ``plan <id>: flow <error_class>``; ``error_class`` is the first failure's
    class or "". A rate limit stops every further call, and the wall-clock
    budget stops them with class "timeout". Server, network and timeout
    failures are retried once at the end while the budget lasts.
    """
    from reliefweb_api.fts_client import summarise_flow

    anchor = anchor_date or datetime.now(UTC).date().isoformat()
    entries = [
        {"plan": plan, "fields": fields, "error_class": ""} for plan, fields in fts_flow_candidates(plans, year, anchor)
    ]
    points: list[IndicatorPoint] = []
    started = clock()
    state = {"stop": "", "calls": 0}

    def fetch_one(entry: dict) -> str:
        """One plan's flow call; returns "" on success or the failure class."""
        if state["stop"]:
            return state["stop"]
        if clock() - started >= FTS_FLOW_BUDGET_S:
            state["stop"] = "timeout"
            return "timeout"
        if state["calls"]:
            sleep(FTS_FLOW_PAUSE_S)
        state["calls"] += 1
        plan_id = entry["plan"]["id"]
        try:
            result = _fetch_fts_flow(plan_id, client)
        except Exception:  # noqa: BLE001 — one broken call is one failed plan
            logger.warning("FTS flow call for plan %s raised", plan_id, exc_info=True)
            return "unknown"
        if not result.get("ok"):
            error_class = str(result.get("error_class") or "unknown")
            if error_class == "rate_limit":
                state["stop"] = error_class
            return error_class
        summary = summarise_flow(result.get("data") or {})
        if summary.get("received_usd") is None:
            return "parse"
        points.extend(_fts_flow_points(entry["plan"], entry["fields"], summary))
        return ""

    pending: list[dict] = []
    for entry in entries:
        entry["error_class"] = fetch_one(entry)
        if entry["error_class"] in _FTS_RETRYABLE_FLOW_CLASSES:
            pending.append(entry)
    for entry in pending:
        entry["error_class"] = fetch_one(entry)

    failed = [entry for entry in entries if entry["error_class"]]
    failures = [f"plan {entry['plan']['id']}: flow {entry['error_class']}" for entry in failed]
    error_class = failed[0]["error_class"] if failed else ""
    if failures:
        logger.warning("FTS: %d of %d plan flow(s) failed (%s)", len(failures), len(entries), error_class)
    return points, failures, error_class


def _fts_moment(text) -> datetime:
    """A stored or failed-attempt timestamp as an aware UTC datetime; the minimum when missing or unreadable."""
    raw = str(text or "").strip()
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        moment = None
    if moment is None:
        return datetime.min.replace(tzinfo=UTC)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def fts_stored_fetch_times(indicator: str) -> dict[str, str]:
    """Newest stored fetch time per FTS round (appeal code) of one indicator. Never raises."""
    try:
        from datasources.indicators import connect

        conn = connect()
        try:
            rows = conn.execute(
                "SELECT round, MAX(COALESCE(NULLIF(fetched_at, ''), ingested_at)) AS last "
                "FROM indicator_points WHERE source = 'fts' AND indicator = ? GROUP BY round",
                (indicator,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        logger.warning("FTS rotation: stored fetch times unavailable for %s", indicator, exc_info=True)
        return {}
    return {str(row["round"]): str(row["last"] or "") for row in rows}


def fts_rotation(candidates: list[tuple[dict, dict]], stored: dict[str, str], failed_at: dict[str, str]) -> list:
    """The plans refreshed in this run (donors or closing-year funding): ceil(n / FTS_ROTATION_DAYS), oldest first.

    The order key is the plan's last stored fetch (``stored``, keyed by appeal code).
    A later failed attempt (``failed_at``, keyed by plan id) moves the plan back by at
    most FTS_RETRY_DELAY while its stored row is still usable, so it is retried before
    the row expires; after that, or with nothing stored, the failure time counts in
    full and a plan that always fails cannot block the others. Plans with neither come
    first; ties break by the integer plan id.
    """

    def order(candidate: tuple[dict, dict]) -> tuple[datetime, int]:
        plan, fields = candidate
        plan_id = str(plan.get("id") or "")
        last = _fts_moment(stored.get(fields["round"]))
        failed = _fts_moment(failed_at.get(plan_id))
        if failed > last:
            known = bool(stored.get(fields["round"]))
            usable = known and failed - last < FTS_ROTATED_ROW_LIFE
            last = min(failed, last + FTS_RETRY_DELAY) if usable else failed
        return (last, int(plan_id) if plan_id.isdigit() else 0)

    ranked = sorted(candidates, key=order)
    return ranked[: math.ceil(len(ranked) / FTS_ROTATION_DAYS)]


def fts_donor_points(
    candidates: list[tuple[dict, dict]],
    *,
    started: float,
    client=None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> tuple[list[IndicatorPoint], list]:
    """Donor points for the chosen plans. Never raises.

    One call per plan with a pause before each, no retries. Stops when the run's
    wall-clock budget (counted from ``started``) is spent or on a rate limit; the
    rate-limited plan is not counted as failed. Returns ``(points, failed plan ids)``.
    Zero totals are stored too, so the rotation moves on.
    """
    from reliefweb_api.fts_client import summarise_donors

    points: list[IndicatorPoint] = []
    failed: list = []
    for plan, fields in candidates:
        plan_id = plan.get("id")
        if clock() - started >= FTS_FLOW_BUDGET_S:
            break
        sleep(FTS_FLOW_PAUSE_S)
        try:
            result = _fetch_fts_donors(plan_id, client)
        except Exception:  # noqa: BLE001 - one broken donor call is one failed plan
            logger.warning("FTS donor call for plan %s raised", plan_id, exc_info=True)
            failed.append(plan_id)
            continue
        if not result.get("ok"):
            error_class = str(result.get("error_class") or "unknown")
            if error_class == "rate_limit":
                break
            failed.append(plan_id)
            continue
        summary = summarise_donors(result.get("data") or {})
        total = summary.get("total_usd")
        if total is None:
            failed.append(plan_id)
            continue
        meta = {**fields["meta"], **{key: value for key, value in summary.items() if key != "total_usd"}}
        points.append(_fts_point(FTS_DONOR_INDICATOR, float(total), fields, unit="USD", measure_type="flow", meta=meta))
    if failed:
        logger.warning("FTS: %d plan donor call(s) failed; the rest of the run is unaffected", len(failed))
    return points, failed


def reconcile_fts_rounds(conn=None) -> int:
    """Remove legacy FTS rows that are keyed by plan id instead of the appeal code.

    A row without ``meta.appeal_code`` is legacy when another row of the same
    plan carries one. Plans with no coded row keep their rows. Returns the
    number of rows removed.
    """
    from datasources.indicators import _connect

    owns_conn = conn is None
    conn = conn or _connect()
    doomed: list[int] = []
    try:
        rows = conn.execute("SELECT id, meta FROM indicator_points WHERE source = 'fts'").fetchall()
        coded_plans: set[str] = set()
        legacy: list[tuple[int, str]] = []
        for row in rows:
            try:
                meta = json.loads(row["meta"] or "{}")
            except ValueError:
                meta = {}
            plan_id = str(meta.get("plan_id") or "") if isinstance(meta, dict) else ""
            if not plan_id:
                continue
            if meta.get("appeal_code"):
                coded_plans.add(plan_id)
            else:
                legacy.append((row["id"], plan_id))
        doomed = [row_id for row_id, plan_id in legacy if plan_id in coded_plans]
        if doomed:
            with conn:
                conn.executemany("DELETE FROM indicator_points WHERE id = ?", [(row_id,) for row_id in doomed])
    finally:
        if owns_conn:
            conn.close()
    return len(doomed)


def run_fts_source(
    *,
    year: int | None = None,
    scheduled_for: str = "",
    client=None,
    force: bool = False,
    max_attempts: int | None = None,
    sleep=time.sleep,
) -> dict:
    """Run the FTS feed through the run ledger (A04 pilot).

    Contract: deterministic run key from source+scope+scheduled window, lease,
    bounded retries, atomic page/cursor commit, explicit ok/empty/partial/failed
    outcome, replay of a durable page without refetching, and a persisted run
    history that the quality report can read. The mechanics live in the generic
    runner (``datasources.adapters.run_source``) shared by every indicator feed.
    """
    from datasources import adapters

    return adapters.run_source(
        adapters.fts_adapter(year=year, client=client, sleep=sleep),
        scheduled_for=scheduled_for,
        force=force,
        max_attempts=max_attempts,
        sleep=sleep,
    )


# ── IOM DTM (MCP) ──────────────────────────────────────────────────────────


def unhcr_displacement_points(
    countries: tuple[str, ...] | None = None,
    client=None,
    year_offset: int = 1,
) -> list[IndicatorPoint]:
    """Official UNHCR displacement figures as tier_1 points (keyless population API).

    Populations (refugees, IDPs, stateless...) are end-of-year stocks; returned
    refugees and returned IDPs are returns during the year, stored as `flow`.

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
                    # Returns are counted within the year (flow); the rest are
                    # end-of-year populations (stock).
                    measure_type="flow" if indicator in FLOW_RETURN_INDICATORS else "stock",
                    value=value,
                    unit="individuals",
                    source_tier="tier_1_core",
                    as_of_date=f"{used_year}-12-31",
                    meta={"note": "UNHCR Refugee Data Finder (public population API)", "year": used_year},
                    source_url=f"https://api.unhcr.org/population/v1/population/?year={used_year}&coo_iso={code}",
                    reference_period_start=f"{used_year}-01-01",
                    reference_period_end=f"{used_year}-12-31",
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
                    # Dataset-level source: the registry citation_url is the citation.
                    reference_period_start=f"{year}-01-01" if year else "",
                    reference_period_end=f"{year}-12-31" if year else "",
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


_ALL_SLICE = ("all", "")


def _is_all(value) -> bool:
    return str(value if value is not None else "").strip().lower() in _ALL_SLICE


def _non_overlapping_rows(rows: list[dict]) -> list[dict]:
    """Keep one disaggregation level per population group, so nothing is counted twice.

    HDX HAPI can publish a group's headline row (gender='all', age_range='all')
    next to its gender and/or age breakdowns. Summing every row then counts the
    same people two or three times. Per population group the coarsest level that
    is present wins: the all/all total, else one breakdown axis, else the full
    gender x age grid. A "group" is the population group within one
    origin/asylum pair, so a total for one origin never hides another origin's
    breakdown. Rows without demographic fields are a single level.
    """
    by_group: dict[tuple[str, str, str], list[dict]] = {}
    for r in rows:
        key = (
            str(r.get("population_group") or ""),
            str(r.get("origin_location_code") or ""),
            str(r.get("asylum_location_code") or ""),
        )
        by_group.setdefault(key, []).append(r)
    kept: list[dict] = []
    for group_rows in by_group.values():
        levels: dict[tuple[bool, bool], list[dict]] = {}
        for r in group_rows:
            levels.setdefault((_is_all(r.get("gender")), _is_all(r.get("age_range"))), []).append(r)
        # Coarsest first: total, then age-only or gender-only breakdowns, then the full grid.
        for level in ((True, True), (True, False), (False, True), (False, False)):
            if level in levels:
                kept.extend(levels[level])
                break
    return kept


def _hdx_latest_totals(call, code: str) -> tuple[str, float, int]:
    """Compatibility wrapper around `_hdx_latest_breakdown` (date, total, rows)."""
    latest, total, count, _by_group, _start = _hdx_latest_breakdown(call, code)
    return (latest, total, count)


def _hdx_latest_breakdown(call, code: str) -> tuple[str, float, int, dict[str, float], str]:
    """Newest-period total for one country filter from HDX HAPI.

    HDX HAPI caps a response at 10,000 rows and — in practice — its `offset`
    paging drops the country filter, so paging would mix other countries into the
    total (observed: UKR refugees 5.8M -> 14.2M). A single capped request per
    country contains the latest period and is the correct unit of work.

    Rows are demographic slices; the newest reference period is summed, country
    level only (admin1/admin2 breakdowns would double count).

    Returns (period_end, total, rows, period_start); empty result ("", 0.0, 0, "").
    """
    result = call(code, limit=10000)
    if not getattr(result, "success", False):
        return ("", 0.0, 0, {}, "")
    data = result.data or []
    rows = data if isinstance(data, list) else data.get("data") or []
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return ("", 0.0, 0, {}, "")

    latest = max((str(r.get("reference_period_end") or "")[:10] for r in rows), default="")
    if not latest:
        return ("", 0.0, 0, {}, "")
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
        return ("", 0.0, 0, {}, "")
    # One resource per (country, newest period): two resources covering the
    # same caseload would otherwise both be summed. Deterministically pick the
    # resource with the most rows; ties break on the resource id.
    by_resource: dict[str, list[dict]] = {}
    for r in scoped:
        by_resource.setdefault(str(r.get("resource_hdx_id") or ""), []).append(r)
    resource_id, chosen = min(by_resource.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    chosen = _non_overlapping_rows(chosen)
    starts = sorted(str(r.get("reference_period_start") or "")[:10] for r in chosen if r.get("reference_period_start"))
    period_start = starts[0] if starts else ""
    seen: set[tuple] = set()
    total = 0.0
    count = 0
    by_group: dict[str, float] = {}
    for row in chosen:
        key = (
            row.get("population_group"),
            row.get("origin_location_code"),
            row.get("asylum_location_code"),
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
            value = float(row.get("population") or 0)
        except (TypeError, ValueError):
            continue
        total += value
        count += 1
        group = str(row.get("population_group") or "")
        if group:
            by_group[group] = by_group.get(group, 0.0) + value
    logger.debug("HDX %s: resource %s contributes %d rows", latest, resource_id, count)
    return (latest, total, count, by_group, period_start)


def _wait_out_rate_limit(client) -> None:
    """Make a batch HDX client wait for its rate-limit window instead of failing fast.

    The client fails fast once a request would wait more than a few seconds.
    Interactive callers want that; a batch over many countries does not: every
    request past the limit came back as a silent failure. Only the client this
    module built for a batch is changed, never an injected one.
    """
    client.max_rate_limit_wait = max(
        float(getattr(client, "max_rate_limit_wait", 0) or 0),
        float(getattr(client, "rate_limit_period", 60.0) or 60.0) + 5.0,
    )


def hdx_displacement_points(client=None, countries: tuple[str, ...] | None = None) -> list[IndicatorPoint]:
    """Displacement population from HDX HAPI (UNHCR/IOM curated) as tier_1 points.

    Per country (curated list, env-tunable), four indicators in individuals:
      hdx_idps_total        IDPs present in the country (stock)
      hdx_refugees_hosted   refugees/persons of concern hosted by the country (stock)
      hdx_refugees_origin   persons of concern originating from the country (stock;
                            fills gaps for hosts that do not report, e.g. UKR)
      hdx_returnees_total   people who RETURNED during the reference period (flow).
                            UNHCR returnee figures count returns within a year;
                            they are not a population present at a date, so they
                            are never labelled `stock` and never added to stocks.
                            meta.by_population_group splits returned refugees from
                            returned IDPs.

    HDX HAPI returns demographic slices; the newest reference period per country
    is summed at one disaggregation level per group (`_non_overlapping_rows`).
    """
    if client is None:
        from reliefweb_api.hdx_client import HDXClient

        try:
            client = HDXClient.from_env()
        except Exception as exc:  # noqa: BLE001 — missing key is a normal deployment state
            logger.warning("HDX client unavailable: %s", exc)
            return []
        _wait_out_rate_limit(client)

    if countries is None:
        raw = os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())

    points: list[IndicatorPoint] = []
    # (indicator, call, note, measure type, HAPI endpoint path, country filter parameter).
    # The citation URL names the public endpoint + country filter only — never
    # the app identifier (datasources/provenance.py rejects credential params).
    jobs = (
        (
            "hdx_idps_total",
            lambda c, **kw: client.get_idps_sync(location_code=c, **kw),
            "IDPs present",
            "stock",
            "idps",
            "location_code",
        ),
        (
            "hdx_refugees_hosted",
            lambda c, **kw: client.get_refugees_sync(asylum_location_code=c, **kw),
            "refugees/persons of concern hosted",
            "stock",
            "refugees-persons-of-concern",
            "asylum_location_code",
        ),
        (
            "hdx_refugees_origin",
            lambda c, **kw: client.get_refugees_sync(origin_location_code=c, **kw),
            "persons of concern originating from the country",
            "stock",
            "refugees-persons-of-concern",
            "origin_location_code",
        ),
        (
            "hdx_returnees_total",
            lambda c, **kw: client.get_returnees_sync(origin_location_code=c, **kw),
            "people who returned to the country during the reference period "
            "(annual flow, not a population present at a date)",
            "flow",
            "returnees",
            "origin_location_code",
        ),
    )
    for code in countries:
        for indicator, call, note, measure_type, endpoint, param in jobs:
            latest, total, rows, by_group, period_start = _hdx_latest_breakdown(call, code)
            if not latest or total <= 0 or rows == 0:
                continue
            meta = {
                "note": f"HDX HAPI {note}; newest period, one demographic level per group",
                "confidence": "reported",
                "rows": rows,
            }
            if by_group:
                meta["by_population_group"] = by_group
            if measure_type == "flow" and period_start:
                meta["period_start"] = period_start
            points.append(
                IndicatorPoint(
                    source="hdx",
                    indicator=indicator,
                    country_iso3=code,
                    measure_type=measure_type,
                    value=total,
                    unit="individuals",
                    source_tier="tier_1_core",
                    as_of_date=latest,
                    meta=meta,
                    source_url=f"https://hapi.humdata.org/api/v2/affected-people/{endpoint}?{param}={code}",
                    reference_period_start=period_start or latest,
                    reference_period_end=latest,
                )
            )
    logger.info("HDX displacement: %d points for %d countries", len(points), len(countries))
    return points


# Appeal funding (requirements vs. funds received) from HDX HAPI. This is the
# fallback for the OCHA FTS flow: the reader prefers fts_funding_* rows and uses
# these only when the FTS figures are missing or past their maximum age.
FUNDING_INDICATORS = (
    "hdx_funding_required_usd",
    "hdx_funding_received_usd",
    "hdx_funding_gap_usd",
    "hdx_funding_coverage_pct",
)


def hdx_funding_points(
    client=None,
    countries: tuple[str, ...] | None = None,
    anchor_date: str | None = None,
) -> list[IndicatorPoint]:
    """Per-appeal funding for the newest plan year, as tier_1 points.

    One set of points per appeal (round = appeal code), never summed across
    appeals: a country can have an HRP, a flash appeal and a regional refugee
    plan whose amounts overlap. For each appeal:

      hdx_funding_required_usd   requirements (flow, USD)
      hdx_funding_received_usd   funds received to date (flow, USD)
      hdx_funding_gap_usd        required - received, floored at 0 (flow, USD)
      hdx_funding_coverage_pct   received / required x 100 (rate, percent)

    The as-of date is the ingest date capped at the plan period end: funding is
    "received to date", and a plan's period end (often 31 December) lies in the
    future while the plan runs.
    """
    if client is None:
        from reliefweb_api.hdx_client import HDXClient

        try:
            client = HDXClient.from_env()
        except Exception as exc:  # noqa: BLE001 — missing key is a normal deployment state
            logger.warning("HDX client unavailable: %s", exc)
            return []
        _wait_out_rate_limit(client)

    if countries is None:
        raw = os.getenv("HDX_FUNDING_COUNTRIES", os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES))
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())
    anchor = anchor_date or datetime.now(UTC).date().isoformat()

    points: list[IndicatorPoint] = []
    skipped: dict[str, str] = {}
    for code in countries:
        result = client.get_funding_sync(location_code=code, limit=1000)
        if not getattr(result, "success", False):
            skipped[code] = f"request failed: {getattr(result, 'error', '') or 'no error text'}"
            logger.warning("HDX funding %s: %s", code, skipped[code])
            continue
        data = result.data or []
        rows = data if isinstance(data, list) else data.get("data") or []
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            skipped[code] = "no funding rows returned"
            logger.info("HDX funding %s: %s", code, skipped[code])
            continue
        with_requirements = [r for r in rows if _as_float(r.get("requirements_usd"))]
        if not with_requirements:
            skipped[code] = f"{len(rows)} rows, none with requirements_usd"
            logger.warning("HDX funding %s: %s", code, skipped[code])
            continue
        rows = with_requirements
        # A null reference_period_end (allowed by HAPI) on every row used to
        # drop the whole country; _plan_year falls back to the period start.
        newest_year = max(_plan_year(r) for r in rows)
        if not newest_year:
            skipped[code] = f"{len(rows)} rows, none with a reference period"
            logger.warning("HDX funding %s: %s", code, skipped[code])
            continue
        by_appeal: dict[str, dict] = {}
        for r in rows:
            if _plan_year(r) != newest_year:
                continue
            appeal = str(r.get("appeal_code") or "").strip()
            if not appeal:
                continue
            prev = by_appeal.get(appeal)
            # Duplicate rows for one appeal: keep the one with the most funding reported.
            if prev is None or (_as_float(r.get("funding_usd")) or 0) > (_as_float(prev.get("funding_usd")) or 0):
                by_appeal[appeal] = r
        for appeal, r in sorted(by_appeal.items()):
            required = _as_float(r.get("requirements_usd")) or 0.0
            if required <= 0:
                continue
            received = max(0.0, _as_float(r.get("funding_usd")) or 0.0)
            period_end = str(r.get("reference_period_end") or "")[:10] or f"{newest_year}-12-31"
            as_of = min(anchor, period_end)
            meta = {
                "appeal_code": appeal,
                "appeal_name": r.get("appeal_name") or "",
                "appeal_type": r.get("appeal_type") or "",
                "period_start": str(r.get("reference_period_start") or "")[:10],
                "period_end": period_end,
                "note": "HDX HAPI coordination-context/funding (source: OCHA FTS); received = funds to date",
            }
            values = (
                ("hdx_funding_required_usd", required, "USD", "flow"),
                ("hdx_funding_received_usd", received, "USD", "flow"),
                ("hdx_funding_gap_usd", max(0.0, required - received), "USD", "flow"),
                ("hdx_funding_coverage_pct", round(received / required * 100, 1), "percent", "rate"),
            )
            for indicator, value, unit, measure_type in values:
                points.append(
                    IndicatorPoint(
                        source="hdx",
                        indicator=indicator,
                        country_iso3=code,
                        measure_type=measure_type,
                        value=value,
                        unit=unit,
                        source_tier="tier_1_core",
                        as_of_date=as_of,
                        round=appeal,
                        meta=meta,
                    )
                )
    logger.info(
        "HDX funding: %d points for %d countries (%d skipped%s)",
        len(points),
        len(countries),
        len(skipped),
        ": " + "; ".join(f"{c} {why}" for c, why in sorted(skipped.items())) if skipped else "",
    )
    return points


def _plan_year(row: dict) -> str:
    """Plan year of a HAPI funding row: period end, else period start ("" if neither).

    The end year keeps a running multi-year plan current; the start is the
    fallback because HAPI declares reference_period_end nullable.
    """
    for key in ("reference_period_end", "reference_period_start"):
        year = str(row.get(key) or "")[:4]
        if year.isdigit():
            return year
    return ""


def _slugify_commodity(name: str) -> str:
    import re

    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug[:40] or "commodity"


def _slugify_unit_token(text: str, max_len: int = 20) -> str:
    import re

    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug[:max_len] or "unit"


def wfp_price_indicator_key(commodity: str, currency: str, unit: str) -> str:
    """Canonical series key including commodity, currency, and unit.

    `indicator_points` enforces UNIQUE(source, indicator, country_iso3, admin_pcode,
    round, as_of_date) without `unit`, so currency and unit must be part of the
    indicator identity to prevent SDG/KG and USD/KG (or 3 KG and 90 KG) from
    overwriting each other.
    """
    c_slug = _slugify_commodity(commodity)
    cur_slug = _slugify_unit_token(currency or "local", max_len=10)
    u_slug = _slugify_unit_token(unit or "unit", max_len=20)
    return f"wfp_price_{c_slug}_{cur_slug}_{u_slug}"


def reconcile_wfp_price_series(conn=None) -> dict:
    """Migrate legacy `wfp_vam` rows whose indicator key omitted currency/unit.

    Idempotent: rows already using `wfp_price_<commodity>_<currency>_<unit>` are
    untouched. If a canonical row already exists for the same key/date, the stale
    legacy row is removed without overwriting the newer canonical observation.
    """
    import json as _json

    from datasources.indicators import _connect

    owns_conn = conn is None
    conn = conn or _connect()
    migrated = 0
    deduped = 0
    try:
        rows = conn.execute(
            "SELECT id, indicator, country_iso3, admin_pcode, round, as_of_date, unit, meta "
            "FROM indicator_points WHERE source = 'wfp_vam'"
        ).fetchall()
        with conn:
            for r in rows:
                try:
                    meta = _json.loads(r["meta"] or "{}")
                except ValueError:
                    meta = {}
                commodity = str(meta.get("commodity") or "").strip()
                currency = str(meta.get("currency") or "").strip()
                unit = str(meta.get("unit") or "").strip()
                if (not currency or not unit) and "/" in str(r["unit"] or ""):
                    cur_part, unit_part = str(r["unit"]).split("/", 1)
                    currency = currency or cur_part.strip()
                    unit = unit or unit_part.strip()
                if not commodity and str(r["indicator"]).startswith("wfp_price_"):
                    commodity = str(r["indicator"])[len("wfp_price_") :]
                if not (commodity and currency and unit):
                    continue
                canonical = wfp_price_indicator_key(commodity, currency, unit)
                if r["indicator"] == canonical:
                    continue
                existing = conn.execute(
                    "SELECT id FROM indicator_points "
                    "WHERE source = 'wfp_vam' AND indicator = ? AND country_iso3 = ? "
                    "AND admin_pcode = ? AND round = ? AND as_of_date = ?",
                    (canonical, r["country_iso3"], r["admin_pcode"], r["round"], r["as_of_date"]),
                ).fetchone()
                if existing is not None:
                    conn.execute("DELETE FROM indicator_points WHERE id = ?", (r["id"],))
                    deduped += 1
                else:
                    conn.execute(
                        "UPDATE indicator_points SET indicator = ? WHERE id = ?",
                        (canonical, r["id"]),
                    )
                    migrated += 1
    finally:
        if owns_conn:
            conn.close()
    return {"migrated": migrated, "deduped": deduped}


def wfp_food_price_points(
    countries: tuple[str, ...] | None = None,
    client=None,
    max_commodities: int = 10,
) -> list[IndicatorPoint]:
    """WFP VAM staple food prices from HDX HAPI as tier_1 `index` points.

    Select the newest complete country period and aggregate by commodity, currency and unit.
    """
    from reliefweb_api import wfp_prices

    if client is None:
        from reliefweb_api.hdx_client import HDXClient

        try:
            client = HDXClient.from_env()
        except Exception as exc:  # noqa: BLE001 — missing key is a normal deployment state
            logger.warning("HDX client unavailable for WFP food prices: %s", exc)
            return []
        _wait_out_rate_limit(client)

    if countries is None:
        raw = os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())

    start = wfp_prices.window_start(wfp_prices.INGEST_WINDOW_DAYS)
    points: list[IndicatorPoint] = []
    for code in countries:
        period = wfp_prices.latest_period(partial(wfp_prices.fetch_page, client, code, start_date=start))
        if period["ok"]:
            points.extend(_wfp_period_points(code, period["data"], max_commodities))
        else:
            logger.warning("Incomplete WFP prices for %s: %s", code, period["error"])
    return points


def _wfp_period_points(code: str, rows: list[dict], max_commodities: int) -> list[IndicatorPoint]:
    from statistics import median

    from reliefweb_api import wfp_prices

    if not rows:
        return []
    points = []
    priced: list[dict] = []
    ends_by_group: dict[tuple[str, str, str], str] = {}
    grouped: dict[tuple[str, str, str], list[float]] = {}
    markets_by_group: dict[tuple[str, str, str], set[str]] = {}
    starts_by_group: dict[tuple[str, str, str], set[str]] = {}
    price_types_by_group: dict[tuple[str, str, str], set[str]] = {}
    resources_by_group: dict[tuple[str, str, str], set[str]] = {}

    for r in rows:
        price = _as_float(r.get("price"))
        commodity = str(r.get("commodity_name") or "").strip()
        if price is None or price <= 0 or not commodity:
            continue
        key = wfp_prices.series_key(r)
        priced.append(r)
        grouped.setdefault(key, []).append(price)
        p_end = str(r.get("reference_period_end") or "")[:10]
        if p_end > ends_by_group.get(key, ""):
            ends_by_group[key] = p_end
        market = str(r.get("market_name") or "").strip()
        if market:
            markets_by_group.setdefault(key, set()).add(market)
        p_start = str(r.get("reference_period_start") or "")[:10]
        if p_start:
            starts_by_group.setdefault(key, set()).add(p_start)
        p_type = str(r.get("price_type") or "").strip()
        if p_type:
            price_types_by_group.setdefault(key, set()).add(p_type)
        res_id = str(r.get("resource_hdx_id") or "").strip()
        if res_id:
            resources_by_group.setdefault(key, set()).add(res_id)

    for key in wfp_prices.select_series(priced, max_commodities):
        values = grouped[key]
        commodity, currency, unit = key
        markets = sorted(markets_by_group.get(key, ()))
        starts = sorted(starts_by_group.get(key, ()))
        res_ids = sorted(resources_by_group.get(key, ()))
        latest = ends_by_group.get(key, "")
        source_url = (
            f"https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/food-prices-market-monitor"
            f"?location_code={code}"
        )
        points.append(
            IndicatorPoint(
                source="wfp_vam",
                indicator=wfp_price_indicator_key(commodity, currency, unit),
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
                    "aggregation": "median_across_markets",
                    "period_start": starts[0] if starts else latest,
                    "period_end": latest,
                    "price_types": sorted(price_types_by_group.get(key, ())),
                    "markets_reporting": len(markets),
                    "markets": markets[:15],
                    "observations": len(values),
                    "resource_hdx_id": res_ids[0] if res_ids else "",
                    "source_url": source_url,
                    "note": "WFP VAM Market Monitor median price via HDX HAPI",
                },
                source_url=source_url,
                reference_period_start=starts[0] if starts else latest,
                reference_period_end=latest,
            )
        )
    return points


def run_wfp_prices_source(
    *,
    countries: tuple[str, ...] | None = None,
    scheduled_for: str = "",
    client=None,
    force: bool = False,
    max_attempts: int | None = None,
    max_commodities: int = 10,
    sleep=time.sleep,
) -> dict:
    """Run WFP VAM food prices (via HDX HAPI) through the A04 run ledger.

    Provides deterministic run key, lease protection, durable-page replay
    without refetching, bounded retries on retryable upstream errors, legacy
    series reconciliation, and preservation of the last good observation on
    provider outage or missing credentials.
    """
    from datasources import source_runs, wfp_markets
    from reliefweb_api import wfp_prices

    if countries is None:
        raw = os.getenv("HDX_DISPLACEMENT_COUNTRIES", DEFAULT_HDX_COUNTRIES)
        countries = tuple(c.strip().upper() for c in raw.split(",") if c.strip())
    else:
        countries = tuple(c.strip().upper() for c in countries if c and c.strip())

    start_date = wfp_prices.window_start(wfp_prices.INGEST_WINDOW_DAYS)
    window = scheduled_for or datetime.now(UTC).date().isoformat()
    scope = f"countries={','.join(sorted(countries))[:120]}" if countries else "countries=default"
    state = source_runs.source_state("wfp_vam", scope) or {}
    cursor_before = state.get("cursor", "")
    begin = source_runs.begin_run("wfp_vam", scope, window, cursor_before=cursor_before)
    if begin.get("status") == source_runs.STATUS_BLOCKED:
        return {
            "source": "wfp_vam",
            "status": source_runs.STATUS_BLOCKED,
            "run_key": begin.get("run_key"),
            "attempt": begin.get("attempt"),
            "holder": begin.get("holder"),
            "lease_expires_at": begin.get("lease_expires_at"),
            "error_class": "lease_held",
            "points": 0,
        }
    run_key = begin["run_key"]
    attempt = begin["attempt"]
    incomplete = False
    try:
        prior = source_runs.durable_page(run_key, before_attempt=attempt)
        if prior is not None and not force:
            prior_rejected = int(prior.get("rejected", 0))
            prior_collisions = int(prior.get("collisions", 0))
            replay_status = (
                source_runs.STATUS_PARTIAL if (prior_rejected or prior_collisions) else source_runs.STATUS_OK
            )
            replay_error = "validation" if prior_rejected else ("identity_collision" if prior_collisions else "")
            finished = source_runs.finish_run(
                run_key,
                attempt,
                replay_status,
                error_class=replay_error,
                pages=int(prior.get("page_index", 0)) + 1,
            )
            return {
                "source": "wfp_vam",
                "status": replay_status,
                "replayed": True,
                "run_key": run_key,
                "attempt": attempt,
                "pages": finished["pages"],
                "points": 0,
                "accepted": int(prior.get("accepted", 0)),
                "rejected": int(prior.get("rejected", 0)),
                "duplicates": int(prior.get("duplicates", 0)),
                "corrected": int(prior.get("corrected", 0)),
                "cursor_after": prior.get("cursor_after", ""),
                "retry_attempts": 0,
                "error_class": replay_error,
            }

        if client is None:
            from reliefweb_api.hdx_client import HDXClient

            try:
                client = HDXClient.from_env()
            except Exception as exc:  # noqa: BLE001
                raise source_runs.SourceFetchError(
                    "config",
                    f"HDX client unavailable (set HDX_APP_IDENTIFIER): {exc}",
                    retryable=False,
                ) from exc
            _wait_out_rate_limit(client)

        reconcile_wfp_price_series()

        all_points: list[IndicatorPoint] = []
        rows_seen = 0
        used_attempts = 0
        last_status_code = "200"
        period_hashes = {}

        def read_page(code: str, offset: int) -> dict:
            nonlocal used_attempts, incomplete
            try:
                page, attempts = source_runs.call_with_retries(
                    lambda: wfp_prices.fetch_page(client, code, offset, start_date=start_date),
                    attempts=max_attempts,
                    sleep=sleep,
                )
            except source_runs.SourceFetchError:
                incomplete = offset > 0 or rows_seen > 0
                raise
            used_attempts += attempts
            return page

        market_rows_stored = 0
        # One country's upstream failure (e.g. an HDX 500 on a malformed row) must not
        # abort the others: record it, keep going, and mark the run partial.
        failed: dict[str, source_runs.SourceFetchError] = {}
        for code in countries:
            try:
                window_rows = wfp_prices.all_rows(partial(read_page, code))
                if not window_rows["ok"]:
                    raise source_runs.SourceFetchError(
                        window_rows.get("error_class", "network"),
                        f"WFP prices for {code}: {window_rows.get('error', '')}",
                        retryable=False,
                    )
            except source_runs.SourceFetchError as exc:
                logger.warning("WFP prices skipped %s: %s", code, exc.detail)
                failed[code] = exc
                continue
            rows_seen += window_rows["rows_seen"]
            last_status_code = window_rows["status_code"]
            latest = wfp_prices.latest_rows(window_rows["data"])
            period_hashes[code] = source_runs.payload_sha256(latest)
            all_points.extend(_wfp_period_points(code, latest, max_commodities))
            # Market-level rows for the chat tool's local-first read (12-month window).
            market_rows_stored += wfp_markets.replace_country(code, window_rows["data"])
        if failed and len(failed) == len(countries):
            raise next(reversed(failed.values()))
        wfp_markets.purge()

        page_sha = source_runs.payload_sha256(period_hashes)
        cursor_after = json.dumps(
            {
                "countries": list(countries),
                "rows_seen": rows_seen,
                "points": len(all_points),
                "payload_sha256": page_sha,
            },
            sort_keys=True,
        )
        counts = source_runs.record_page(
            all_points,
            run_key=run_key,
            attempt=attempt,
            page_index=0,
            cursor_before=cursor_before,
            cursor_after=cursor_after,
            upstream_status=last_status_code,
            rows_seen=rows_seen,
            payload_sha256=page_sha,
        )
        collision_count = int(counts.get("collisions", 0))
        rejected_count = int(counts.get("rejected", 0))
        if failed:
            status = source_runs.STATUS_PARTIAL
        elif rows_seen == 0:
            status = source_runs.STATUS_EMPTY
        elif not all_points or collision_count or rejected_count:
            status = source_runs.STATUS_PARTIAL
        else:
            status = source_runs.STATUS_OK
        error_class = "identity_collision" if collision_count else ("validation" if rejected_count else "")
        if failed and not error_class:
            error_class = "country_skipped"
        failed_detail = "; ".join(f"{code}: {exc.error_class}" for code, exc in failed.items())
        finished = source_runs.finish_run(
            run_key,
            attempt,
            status,
            error_class=error_class,
            error_detail=f"countries failed: {failed_detail}" if failed else "",
            upstream_status=last_status_code,
            pages=1,
        )
        return {
            "source": "wfp_vam",
            "status": status,
            "replayed": False,
            "run_key": run_key,
            "attempt": attempt,
            "pages": finished["pages"],
            "points": len(all_points),
            "rows_seen": rows_seen,
            "status_code": last_status_code,
            "retry_attempts": used_attempts,
            "market_rows_stored": market_rows_stored,
            "failed_countries": sorted(failed),
            "cursor_after": cursor_after,
            **{key: counts[key] for key in ("accepted", "rejected", "duplicates", "corrected", "collisions")},
        }
    except source_runs.SourceFetchError as exc:
        status = source_runs.STATUS_PARTIAL if incomplete else source_runs.STATUS_FAILED
        source_runs.finish_run(
            run_key,
            attempt,
            status,
            error_class=exc.error_class,
            error_detail=exc.detail,
            upstream_status=exc.upstream_status,
        )
        return {
            "source": "wfp_vam",
            "status": status,
            "run_key": run_key,
            "attempt": attempt,
            "error_class": exc.error_class,
            "error_detail": exc.detail,
            "upstream_status": exc.upstream_status,
            "retry_attempts": exc.attempts,
            "points": 0,
        }
    except Exception as exc:  # noqa: BLE001
        error = source_runs.classify_exception(exc)
        source_runs.finish_run(
            run_key,
            attempt,
            source_runs.STATUS_INTERRUPTED,
            error_class=error.error_class,
            error_detail=error.detail,
        )
        return {
            "source": "wfp_vam",
            "status": source_runs.STATUS_INTERRUPTED,
            "run_key": run_key,
            "attempt": attempt,
            "error_class": error.error_class,
            "error_detail": error.detail,
            "points": 0,
        }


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
                # Remote-MCP source without a record URL: registry citation_url applies.
                reference_period_start=as_of,
                reference_period_end=as_of,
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

    parser = argparse.ArgumentParser(description="Ingest tiered indicators")
    parser.add_argument(
        "--source", required=True, choices=["fts", "dtm", "hdx", "hdx_funding", "unhcr", "idmc", "wfp_prices"]
    )
    parser.add_argument("--year", type=int, default=None)
    parser.add_argument(
        "--countries", default="", help="comma-separated ISO3 (dtm, hdx, hdx_funding, unhcr, wfp_prices)"
    )
    parser.add_argument("--as-of", default="", help="YYYY-MM-DD for dtm")
    parser.add_argument(
        "--scheduled-for",
        default="",
        help="run window date (YYYY-MM-DD) for the deterministic run key; default: today UTC",
    )
    parser.add_argument("--force", action="store_true", help="refetch even when a durable page exists for this run")
    parser.add_argument("--json", action="store_true", help="machine-readable result")
    parser.add_argument("--status", action="store_true", help="print run history/state for the source and exit")
    parser.add_argument("--max-attempts", type=int, default=None, help="bounded fetch attempts (default from env)")
    args = parser.parse_args(argv)

    if args.status:
        from datasources import source_runs

        summary = source_runs.summary(sources=[args.source], limit=10)
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        else:
            state = summary["sources"].get(args.source, {})
            print(
                f"{args.source}: {state.get('status_label', 'missing')} "
                f"fetch={state.get('fetch_status')} last_success={state.get('last_success_at') or 'never'} "
                f"last_attempt={state.get('last_attempt_at') or 'never'}"
            )
            for run in state.get("recent_runs", [])[:5]:
                print(
                    f"  {run.get('run_key')} attempt={run.get('attempt')} status={run.get('status')} "
                    f"accepted={run.get('accepted')} rejected={run.get('rejected')} "
                    f"duplicates={run.get('duplicates')} corrected={run.get('corrected')} "
                    f"error={run.get('error_class') or ''}"
                )
        return 0

    if args.source == "wfp_prices":
        countries = tuple(c.strip().upper() for c in args.countries.split(",") if c.strip()) or None
        result = run_wfp_prices_source(
            countries=countries,
            scheduled_for=args.scheduled_for,
            force=args.force,
            max_attempts=args.max_attempts,
        )
    else:
        from datasources import adapters

        kwargs: dict = {}
        if args.source == "fts":
            kwargs["year"] = args.year
        countries = tuple(c.strip().upper() for c in args.countries.split(",") if c.strip())
        if countries and args.source in {"dtm", "hdx", "hdx_funding", "unhcr"}:
            kwargs["countries"] = countries
        if args.source == "dtm" and args.as_of:
            kwargs["as_of"] = args.as_of
        result = adapters.run_named(
            args.source,
            scheduled_for=args.scheduled_for,
            force=args.force,
            max_attempts=args.max_attempts,
            **kwargs,
        )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(result)
    return 0 if result.get("status") in {"ok", "empty", "blocked"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
