"""Unified source adapters and the generic run-ledger runner.

Every indicator feed that writes into ``indicators.db`` is described here as a
:class:`SourceAdapter`: a registry key, a ledger scope and a ``fetch`` callable
that performs the network work and returns a :class:`FetchedPage`. The single
:func:`run_source` function then gives every feed the same operational contract
that OCHA FTS pioneered (``datasources/source_runs.py``):

* deterministic run key from source + scope + scheduled window;
* a lease, so overlapping schedules or a manual run cannot collide;
* bounded retries with backoff for retryable upstream errors;
* an atomic page commit (rows, counters, page record and cursor together);
* replay of a durable page from an earlier attempt of the same window without
  refetching (``force=True`` refetches);
* an explicit outcome: ``ok`` / ``empty`` / ``partial`` / ``failed`` /
  ``interrupted`` / ``blocked``.

Most fetchers in ``datasources/ingest.py`` swallow upstream errors and return
an empty list. An empty fetch from a feed that always has data is therefore
recorded as ``failed`` with error class ``no_data`` rather than as a quiet
success, so the freshness view and alarms can see it.

Adapters are looked up by name with :func:`get_adapter`; the CLI in
``datasources/ingest.py`` and the scheduler (``datasources/scheduler.py``) both
go through :func:`run_named`.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from datasources import source_runs
from datasources.indicators import IndicatorPoint

logger = logging.getLogger(__name__)


@dataclass
class FetchedPage:
    """One fetched page, already normalised into indicator points."""

    points: list[IndicatorPoint]
    rows_seen: int | None = None
    rejects: list[str] = field(default_factory=list)
    truncated: bool = False
    upstream_status: str = "200"
    payload_sha256: str = ""
    cursor: dict[str, Any] = field(default_factory=dict)
    # Upstream answered but legitimately had nothing to report (e.g. a new
    # plan year with no plans yet). Without this flag an empty page is failed.
    empty_ok: bool = False
    # Error class for a partial page whose rejects came from upstream calls
    # (e.g. a failed per-plan request); "" keeps the generic "validation".
    reject_class: str = ""


@dataclass(frozen=True)
class SourceAdapter:
    """A feed that the generic runner can execute.

    ``key`` is the registry key and the ledger source name, so the freshness
    view (``datasources/freshness.py``) overlays run outcomes on the stored
    rows of the same source. ``fetch`` receives the scheduled window
    (``YYYY-MM-DD``) and performs all network access.
    """

    key: str
    scope: str
    fetch: Callable[[str], FetchedPage]
    label: str = ""
    # Runs once right after the page is committed. A failure is logged and
    # never changes the run outcome (e.g. legacy-row cleanup).
    after_store: Callable[[], Any] | None = None


def _page_from_points(points: list[IndicatorPoint], *, rows_seen: int | None = None) -> FetchedPage:
    payload = [(p.source, p.indicator, p.country_iso3, p.as_of_date, p.round, p.admin_pcode, p.value) for p in points]
    return FetchedPage(
        points=points,
        rows_seen=len(points) if rows_seen is None else rows_seen,
        payload_sha256=source_runs.payload_sha256(payload),
        cursor={"points": len(points)},
    )


def _env_countries(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name, default) or default
    return tuple(code.strip().upper() for code in raw.split(",") if code.strip())


# ── Adapter factories ────────────────────────────────────────────────────────


# A plan-list rate limit asking for longer than this is not retried in-run.
FTS_MAX_RETRY_AFTER_S = 120.0


def _fts_previous_cursor(year: int) -> dict[str, Any]:
    """The last committed FTS cursor of this plan year; {} when unreadable."""
    from datasources import source_runs

    try:
        raw = (source_runs.source_state("fts", f"year={year}") or {}).get("cursor") or ""
        cursor = json.loads(raw) if raw else {}
    except (sqlite3.Error, TypeError, ValueError):
        logger.warning("FTS rotation: previous cursor unreadable; treating every plan as new", exc_info=True)
        return {}
    return cursor if isinstance(cursor, dict) else {}


def _fts_failed_at(previous: dict[str, Any], key: str, listed: set[str]) -> dict[str, str]:
    """Last failed attempts carried over for the plans that are still listed."""
    raw = previous.get(key)
    if not isinstance(raw, dict):
        return {}
    return {plan_id: str(when) for plan_id, when in raw.items() if plan_id in listed and when}


def fts_adapter(year: int | None = None, client=None, sleep=time.sleep, clock=time.monotonic) -> SourceAdapter:
    from datasources import ingest
    from datasources.indicators import FTS_DONOR_INDICATOR

    year = year or datetime.now(UTC).year

    def fetch(window: str) -> FetchedPage:
        # No retry loop here: run_source wraps fetch in call_with_retries.
        # Only the plan list may raise; per-plan flow and donor failures become rejects or counters.
        result = ingest._fetch_fts_page(year, client)
        error = source_runs.classify_result(result)
        if error is not None:
            if error.error_class == "rate_limit" and (error.retry_after or 0) > FTS_MAX_RETRY_AFTER_S:
                error.retryable = False
            raise error
        plans = result.get("data") or []
        previous = _fts_previous_cursor(year)
        now_iso = datetime.now(UTC).isoformat(timespec="seconds")
        listed = {str(plan.get("id")) for plan in plans if plan.get("id")}
        points, plan_rejects = ingest.fts_points_and_rejects(plans, year, anchor_date=window)
        all_candidates = ingest.fts_flow_candidates(plans, year, window)
        candidates = all_candidates
        closing = int(window[:4]) > year
        if closing:
            # Closing year: each plan's funding is refreshed on a weekly rotation, not every day.
            stored = ingest.fts_stored_fetch_times("fts_funding_received_usd")
            chosen = ingest.fts_rotation(all_candidates, stored, _fts_failed_at(previous, "flow_failed_at", listed))
            candidates = ingest.fts_flow_candidates([plan for plan, _fields in chosen], year, window)
        flow_total = len(candidates)
        started = clock()
        flow_points, flow_failures, flow_class = ingest.fts_flow_points(
            [plan for plan, _fields in candidates],
            year,
            anchor_date=window,
            client=client,
            sleep=sleep,
            clock=clock,
        )
        rate_limited = any(failure.endswith("flow rate_limit") for failure in flow_failures)
        failed = len(flow_failures)
        flow_found = {str(point.meta.get("plan_id") or "") for point in flow_points}

        donor_points: list[Any] = []
        donor_failed: list[Any] = []
        if not rate_limited:
            # Donors only for plans with an appeal code (the rotation key is the code).
            coded = [(plan, fields) for plan, fields in all_candidates if fields["meta"].get("appeal_code")]
            donor_stored = ingest.fts_stored_fetch_times(FTS_DONOR_INDICATOR)
            donor_chosen = ingest.fts_rotation(coded, donor_stored, _fts_failed_at(previous, "donor_failed_at", listed))
            donor_points, donor_failed = ingest.fts_donor_points(
                donor_chosen, started=started, client=client, sleep=sleep, clock=clock
            )

        points = points + flow_points + donor_points
        rejects = list(plan_rejects) + flow_failures
        reject_class = ""
        if failed:
            # Fewer than half failed: the rest of the country data is still good.
            kind = "country_skipped" if failed * 2 < flow_total else flow_class
            if not plan_rejects or failed * 2 >= flow_total:
                reject_class = kind

        donor_ok = {str(point.meta.get("plan_id") or "") for point in donor_points}
        donor_failed_ids = [str(plan_id) for plan_id in donor_failed]
        donor_failed_at = _fts_failed_at(previous, "donor_failed_at", listed)
        for plan_id in donor_ok:
            donor_failed_at.pop(plan_id, None)
        for plan_id in donor_failed_ids:
            donor_failed_at[plan_id] = now_iso
        flow_failed_at = _fts_failed_at(previous, "flow_failed_at", listed)
        for plan_id in flow_found:
            flow_failed_at.pop(plan_id, None)
        if closing and not rate_limited:
            for plan, _fields in candidates:
                plan_id = str(plan.get("id"))
                if plan_id not in flow_found:
                    flow_failed_at[plan_id] = now_iso

        sha = source_runs.payload_sha256(plans)
        truncated = bool(result.get("may_be_truncated"))
        return FetchedPage(
            points=points,
            rows_seen=len(plans),
            rejects=rejects,
            truncated=truncated,
            upstream_status=str(result.get("status_code") or "200"),
            payload_sha256=sha,
            cursor={
                "year": year,
                "page": 1,
                "limit": result.get("limit"),
                "plan_count": len(plans),
                "may_be_truncated": truncated,
                "payload_sha256": sha,
                "flow_ok": flow_total - failed,
                "flow_failed": failed,
                "donors_ok": len(donor_points),
                "donors_failed": len(donor_failed_ids),
                "flow_failed_at": flow_failed_at,
                "donor_failed_at": donor_failed_at,
            },
            empty_ok=True,
            reject_class=reject_class,
        )

    return SourceAdapter(
        key="fts",
        scope=f"year={year}",
        fetch=fetch,
        label="OCHA FTS plan requirements and funding",
        after_store=ingest.reconcile_fts_rounds,
    )


def hdx_displacement_adapter(countries: tuple[str, ...] | None = None, client=None) -> SourceAdapter:
    def fetch(_window: str) -> FetchedPage:
        from datasources import ingest

        return _page_from_points(ingest.hdx_displacement_points(client=client, countries=countries))

    return SourceAdapter(key="hdx", scope="displacement", fetch=fetch, label="HDX HAPI displacement")


def hdx_funding_adapter(countries: tuple[str, ...] | None = None, client=None) -> SourceAdapter:
    def fetch(window: str) -> FetchedPage:
        from datasources import ingest

        return _page_from_points(ingest.hdx_funding_points(client=client, countries=countries, anchor_date=window))

    return SourceAdapter(key="hdx", scope="funding", fetch=fetch, label="HDX HAPI funding")


def unhcr_adapter(countries: tuple[str, ...] | None = None, client=None) -> SourceAdapter:
    def fetch(_window: str) -> FetchedPage:
        from datasources import ingest

        return _page_from_points(ingest.unhcr_displacement_points(countries=countries, client=client))

    return SourceAdapter(key="unhcr_population", scope="global", fetch=fetch, label="UNHCR population")


def idmc_adapter(client=None) -> SourceAdapter:
    def fetch(_window: str) -> FetchedPage:
        from datasources import ingest

        return _page_from_points(ingest.idmc_displacement_points(client=client))

    return SourceAdapter(key="idmc", scope="global", fetch=fetch, label="IDMC GIDD")


DEFAULT_DTM_COUNTRIES = "AFG,SDN,SSD,UKR,SYR,YEM,COD,ETH,NGA,SOM,PAK,HTI,MLI,NER,TCD,KEN"


# After this many failed calls in a row the server counts as down and the rest of
# the sweep is not attempted: each call can take up to 120 s to time out.
DTM_MAX_CONSECUTIVE_FAILURES = 3


def _dtm_reply_error(payload: Any) -> source_runs.SourceFetchError | None:
    """Classify a DTM reply that carries an error as text instead of raising.

    ``mcp_integration`` returns ``"Error: ..."`` for a timeout or a failed call
    (the chat agent needs text), and the server answers a rejected request with
    "Invalid arguments for ...". Neither means that DTM has no data.
    """
    from datasources import ingest

    text = ingest._payload_text(payload).strip()
    if text.startswith("Invalid arguments for"):
        return source_runs.SourceFetchError("client", text[:300])
    if text.startswith("Error:"):
        error_class = "timeout" if "timed out" in text.lower() else "server"
        return source_runs.SourceFetchError(error_class, text[:300])
    return None


def dtm_adapter(countries: tuple[str, ...] | None = None, as_of: str = "", call_tool=None) -> SourceAdapter:
    codes = countries or _env_countries("DTM_INGEST_COUNTRIES", DEFAULT_DTM_COUNTRIES)

    def fetch(window: str) -> FetchedPage:
        from datasources import ingest

        tool = call_tool
        if tool is None:
            import mcp_integration

            by_name = ingest.wait_for_mcp_tool(mcp_integration, "get_current_caseload", timeout_s=120)
            if "get_current_caseload" not in by_name:
                raise source_runs.SourceFetchError(
                    "config", "IOM DTM MCP tool get_current_caseload not loaded after 120s", retryable=False
                )

            def tool(name, call_args):
                return by_name[name].invoke(call_args)

        failures: list[tuple[str, source_runs.SourceFetchError]] = []
        streak = 0

        def checked(name, call_args):
            """Call the tool, turn error replies into exceptions and remember them."""
            nonlocal streak
            code = call_args["admin0_pcode"]
            if streak >= DTM_MAX_CONSECUTIVE_FAILURES:
                error = failures[-1][1]
                failures.append((code, error))
                raise error
            try:
                payload = tool(name, call_args)
                error = _dtm_reply_error(payload)
            except Exception as exc:  # noqa: BLE001 — classified and re-raised below
                error = source_runs.classify_exception(exc)
            if error is None:
                streak = 0
                return payload
            streak += 1
            failures.append((code, error))
            raise error

        points = ingest.dtm_caseload_points(checked, list(codes), as_of or window)
        if failures and not points:
            code, error = failures[0]
            raise source_runs.SourceFetchError(
                error.error_class, f"{code}: {error.detail} ({len(failures)}/{len(codes)} countries failed)"
            )
        page = _page_from_points(points, rows_seen=len(codes))
        page.cursor["countries"] = len(codes)
        if failures:
            page.rejects = [f"{code}: {error}" for code, error in failures]
            # Fewer than half failed: the rest of the country data is still good.
            minority = len(failures) * 2 < len(codes)
            page.reject_class = "country_skipped" if minority else failures[0][1].error_class
        return page

    return SourceAdapter(key="iom_dtm", scope="global", fetch=fetch, label="IOM DTM caseload")


def ipc_adapter(countries: tuple[str, ...] | None = None, client=None) -> SourceAdapter:
    def fetch(_window: str) -> FetchedPage:
        import httpx

        from datasources import ipc_hapi

        codes = countries or ipc_hapi.DEFAULT_IPC_COUNTRIES
        points: list[IndicatorPoint] = []
        own = client is None
        http = client or httpx.Client(timeout=15.0)
        try:
            for iso in codes:
                point = ipc_hapi.fetch_country_ipc_phase3_plus(iso, client=http)
                if point is not None:
                    points.append(point)
        finally:
            if own:
                http.close()
        page = _page_from_points(points, rows_seen=len(codes))
        page.cursor["countries"] = len(codes)
        return page

    return SourceAdapter(key="ipc_hapi", scope="global", fetch=fetch, label="IPC Phase 3+ (HDX HAPI)")


# Name used on the command line / in the schedule -> adapter factory.
ADAPTERS: dict[str, Callable[..., SourceAdapter]] = {
    "fts": fts_adapter,
    "hdx": hdx_displacement_adapter,
    "hdx_funding": hdx_funding_adapter,
    "unhcr": unhcr_adapter,
    "idmc": idmc_adapter,
    "dtm": dtm_adapter,
    "ipc": ipc_adapter,
}


def get_adapter(name: str, **kwargs: Any) -> SourceAdapter:
    try:
        factory = ADAPTERS[name]
    except KeyError as exc:
        raise ValueError(f"unknown source adapter: {name}") from exc
    return factory(**kwargs)


# ── Generic runner ───────────────────────────────────────────────────────────


def _replay(adapter: SourceAdapter, run_key: str, attempt: int, prior: dict[str, Any]) -> dict[str, Any]:
    prior_rejected = int(prior.get("rejected", 0))
    prior_collisions = int(prior.get("collisions", 0))
    status = source_runs.STATUS_PARTIAL if (prior_rejected or prior_collisions) else source_runs.STATUS_OK
    error_class = "validation" if prior_rejected else ("identity_collision" if prior_collisions else "")
    if prior_rejected:
        detail = f"replayed a durable page that ended with {prior_rejected} rejected row(s)"
    elif prior_collisions:
        detail = f"replayed a durable page with {prior_collisions} identity collision(s)"
    else:
        detail = ""
    finished = source_runs.finish_run(
        run_key,
        attempt,
        status,
        error_class=error_class,
        error_detail=detail,
        pages=int(prior.get("page_index", 0)) + 1,
    )
    return {
        "source": adapter.key,
        "scope": adapter.scope,
        "status": status,
        "replayed": True,
        "run_key": run_key,
        "attempt": attempt,
        "pages": finished["pages"],
        "points": 0,
        "accepted": int(prior.get("accepted", 0)),
        "rejected": prior_rejected,
        "duplicates": int(prior.get("duplicates", 0)),
        "corrected": int(prior.get("corrected", 0)),
        "cursor_after": prior.get("cursor_after", ""),
        "retry_attempts": 0,
        "error_class": error_class,
    }


def _outcome(page: FetchedPage, counts: dict[str, Any]) -> tuple[str, str, str]:
    collisions = int(counts.get("collisions", 0))
    rejected = int(counts.get("rejected", 0))
    if not page.points:
        if rejected:
            return source_runs.STATUS_PARTIAL, "validation", f"no row passed validation ({rejected} rejected)"
        if page.empty_ok and not page.rows_seen:
            return source_runs.STATUS_EMPTY, "", ""
        if page.empty_ok:
            return source_runs.STATUS_PARTIAL, "no_data", "upstream rows produced no points"
        return source_runs.STATUS_FAILED, "no_data", "upstream returned no usable rows"
    if page.truncated:
        return source_runs.STATUS_PARTIAL, "truncated_page", "provider page reached the limit — rows may be truncated"
    if collisions:
        return (
            source_runs.STATUS_PARTIAL,
            "identity_collision",
            f"{collisions} provider row(s) collapsed onto an existing business key",
        )
    if rejected:
        sample = "; ".join(page.rejects[:3]) if page.rejects else "invalid point(s)"
        return (
            source_runs.STATUS_PARTIAL,
            page.reject_class or "validation",
            f"{rejected} provider row(s) rejected: {sample}",
        )
    return source_runs.STATUS_OK, "", ""


def run_source(
    adapter: SourceAdapter,
    *,
    scheduled_for: str = "",
    force: bool = False,
    max_attempts: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one adapter through the ledger and return the outcome dict."""
    window = scheduled_for or datetime.now(UTC).date().isoformat()
    state = source_runs.source_state(adapter.key, adapter.scope) or {}
    cursor_before = state.get("cursor", "") if state.get("scope") == adapter.scope else ""
    begin = source_runs.begin_run(adapter.key, adapter.scope, window, cursor_before=cursor_before)
    if begin.get("status") == source_runs.STATUS_BLOCKED:
        return {
            "source": adapter.key,
            "scope": adapter.scope,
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
    owner = begin["owner"]
    try:
        prior = source_runs.durable_page(run_key, before_attempt=attempt)
        if prior is not None and not force:
            return _replay(adapter, run_key, attempt, prior)

        def _fetch() -> dict[str, Any]:
            return {"ok": True, "page": adapter.fetch(window)}

        result, used_attempts = source_runs.call_with_retries(_fetch, attempts=max_attempts, sleep=sleep)
        page: FetchedPage = result["page"]
        cursor_after = json.dumps(page.cursor, sort_keys=True, default=str) if page.cursor else ""
        counts = source_runs.record_page(
            page.points,
            run_key=run_key,
            attempt=attempt,
            page_index=0,
            cursor_before=cursor_before,
            cursor_after=cursor_after,
            upstream_status=page.upstream_status,
            rows_seen=page.rows_seen,
            payload_sha256=page.payload_sha256,
            rejected_extra=len(page.rejects),
            rejected_extra_details=page.rejects,
        )
        if adapter.after_store is not None:
            try:
                adapter.after_store()
            except Exception:  # noqa: BLE001 — a hook must not change the run outcome
                logger.warning("source %s/%s after-store hook failed", adapter.key, adapter.scope, exc_info=True)
        status, error_class, error_detail = _outcome(page, counts)
        finished = source_runs.finish_run(
            run_key,
            attempt,
            status,
            error_class=error_class,
            error_detail=error_detail,
            upstream_status=page.upstream_status,
            pages=1,
        )
        return {
            "source": adapter.key,
            "scope": adapter.scope,
            "status": status,
            "run_key": run_key,
            "attempt": attempt,
            "pages": finished["pages"],
            "points": len(page.points),
            "rows_seen": page.rows_seen if page.rows_seen is not None else len(page.points),
            "status_code": page.upstream_status,
            "retry_attempts": used_attempts,
            "cursor_after": cursor_after,
            "error_class": error_class,
            **{key: counts[key] for key in ("accepted", "rejected", "duplicates", "corrected", "collisions")},
        }
    except source_runs.SourceFetchError as exc:
        source_runs.finish_run(
            run_key,
            attempt,
            source_runs.STATUS_FAILED,
            error_class=exc.error_class,
            error_detail=exc.detail,
            upstream_status=exc.upstream_status,
        )
        return {
            "source": adapter.key,
            "scope": adapter.scope,
            "status": source_runs.STATUS_FAILED,
            "run_key": run_key,
            "attempt": attempt,
            "error_class": exc.error_class,
            "error_detail": exc.detail,
            "upstream_status": exc.upstream_status,
            "retry_attempts": exc.attempts,
            "points": 0,
        }
    except Exception as exc:  # noqa: BLE001 — record the interrupted attempt, then surface
        error = source_runs.classify_exception(exc)
        logger.exception("source %s/%s interrupted", adapter.key, adapter.scope)
        source_runs.finish_run(
            run_key,
            attempt,
            source_runs.STATUS_INTERRUPTED,
            error_class=error.error_class,
            error_detail=error.detail,
        )
        return {
            "source": adapter.key,
            "scope": adapter.scope,
            "status": source_runs.STATUS_INTERRUPTED,
            "run_key": run_key,
            "attempt": attempt,
            "error_class": error.error_class,
            "error_detail": error.detail,
            "points": 0,
        }
    finally:
        source_runs.release_lease(adapter.key, adapter.scope, owner=owner)


SUCCESS_STATUSES = frozenset({source_runs.STATUS_OK, source_runs.STATUS_EMPTY, source_runs.STATUS_BLOCKED})


def run_named(name: str, *, scheduled_for: str = "", force: bool = False, max_attempts: int | None = None, **kwargs):
    """Build the named adapter and run it; ``kwargs`` go to the adapter factory."""
    return run_source(
        get_adapter(name, **kwargs),
        scheduled_for=scheduled_for,
        force=force,
        max_attempts=max_attempts,
    )
