"""Per-source ingest scheduler: run each indicator feed when it is due.

Before this module every indicator feed ran from fixed slots in
``scripts/daily_scheduler.sh`` (daily at 06:00 UTC, weekly on Sundays). A feed
that failed on Sunday stayed stale for a week, and a new deploy after 06:00
had to wait for the next day. Here each feed has its own cadence and the run
ledger (``datasources/source_runs.py``) is the clock:

* a feed is **due** when its last successful run is older than its cadence
  (minus a small slack, so a daily job does not drift later every day);
* a feed whose last attempt failed is retried with exponential backoff
  (``SYNC_RETRY_BASE_MINUTES`` doubling per consecutive failure, capped at the
  cadence), instead of waiting for the next fixed slot;
* a feed with no ledger history is due at once;
* a partial run that still stored rows counts as a success for scheduling
  (the freshness view keeps its error class visible).

``python -m datasources.scheduler run-due`` runs the due feeds one after
another (a process lock keeps two schedulers from overlapping; leases in the
ledger protect each feed as well). ``status`` prints every feed's next due
time. The background loop in ``scripts/daily_scheduler.sh`` calls ``run-due``
every ``SYNC_INTERVAL_S`` seconds.

Cadence overrides: ``SYNC_CADENCE_HOURS_<NAME>`` (e.g. ``SYNC_CADENCE_HOURS_HDX=72``).
Disable feeds with ``SYNC_DISABLED=dtm,ipc``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from datasources import budget, source_runs

logger = logging.getLogger("datasources.scheduler")

HOUR_H = 1.0
DAY_H = 24.0
WEEK_H = 7 * 24.0

DEFAULT_WFP_COUNTRIES = "SDN,YEM,SSD,ETH,AFG,SYR,COD,NGA,HTI"


@dataclass(frozen=True)
class Job:
    """One schedulable feed."""

    name: str  # CLI / adapter name
    source: str  # ledger source key
    scope: str | None  # ledger scope; None = newest scope of the source
    cadence_h: float
    run: Callable[[], dict[str, Any]]


def _run_adapter(name: str) -> Callable[[], dict[str, Any]]:
    def run() -> dict[str, Any]:
        from datasources import adapters

        return adapters.run_named(name, force=True)

    return run


def _run_wfp() -> dict[str, Any]:
    from datasources import ingest

    raw = os.getenv("WFP_PRICES_INGEST_COUNTRIES", DEFAULT_WFP_COUNTRIES) or DEFAULT_WFP_COUNTRIES
    countries = tuple(code.strip().upper() for code in raw.split(",") if code.strip())
    return ingest.run_wfp_prices_source(countries=countries, force=True)


def _run_gdelt() -> dict[str, Any]:
    from datasources import gdelt

    return gdelt.refresh()


def _fts_scope(year: int) -> str:
    return f"year={year}"


def _run_fts_year(year: int) -> Callable[[], dict[str, Any]]:
    def run() -> dict[str, Any]:
        from datasources import ingest

        return ingest.run_fts_source(year=year, force=True)

    return run


def jobs(now: datetime | None = None) -> list[Job]:
    """The feed schedule, with env overrides applied and disabled feeds removed.

    ``now`` (UTC) picks the current plan year; tests pass a fixed date.
    """
    current = now or datetime.now(UTC)
    base = [
        Job("fts", "fts", _fts_scope(current.year), DAY_H, _run_adapter("fts")),
    ]
    if current.month <= 3:
        # Final figures of the closing year keep arriving in January to March.
        previous = current.year - 1
        base.append(Job("fts_previous_year", "fts", _fts_scope(previous), DAY_H, _run_fts_year(previous)))
    base += [
        Job("hdx_funding", "hdx", "funding", DAY_H, _run_adapter("hdx_funding")),
        Job("hdx", "hdx", "displacement", WEEK_H, _run_adapter("hdx")),
        Job("unhcr", "unhcr_population", "global", WEEK_H, _run_adapter("unhcr")),
        Job("idmc", "idmc", "global", WEEK_H, _run_adapter("idmc")),
        Job("dtm", "iom_dtm", "global", WEEK_H, _run_adapter("dtm")),
        Job("ipc", "ipc_hapi", "global", WEEK_H, _run_adapter("ipc")),
        Job("wfp_prices", "wfp_vam", None, WEEK_H, _run_wfp),
        Job("gdelt", "gdelt", "global", HOUR_H, _run_gdelt),
    ]
    disabled = {part.strip() for part in os.getenv("SYNC_DISABLED", "").split(",") if part.strip()}
    out = []
    for job in base:
        if job.name in disabled:
            continue
        override = os.getenv(f"SYNC_CADENCE_HOURS_{job.name.upper()}", "").strip()
        if override:
            try:
                hours = float(override)
            except ValueError:
                logger.warning("ignoring invalid SYNC_CADENCE_HOURS_%s=%r", job.name.upper(), override)
            else:
                if hours > 0:
                    job = Job(job.name, job.source, job.scope, hours, job.run)
        out.append(job)
    return out


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def retry_base_minutes() -> float:
    return max(1.0, _env_float("SYNC_RETRY_BASE_MINUTES", 60.0))


def slack_hours() -> float:
    return max(0.0, _env_float("SYNC_SLACK_HOURS", 1.0))


def _parse(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _consecutive_failures(source: str, scope: str | None) -> int:
    """Failed/partial/interrupted attempts since the newest success (blocked runs ignored)."""
    count = 0
    for run in source_runs.history(source=source, limit=50):
        if scope is not None and run.get("scope") != scope:
            continue
        status = run.get("status")
        if status in {source_runs.STATUS_BLOCKED, source_runs.STATUS_RUNNING}:
            continue
        if status in {source_runs.STATUS_OK, source_runs.STATUS_EMPTY}:
            break
        if status == source_runs.STATUS_PARTIAL and source_runs.delivered_rows(run) > 0:
            break
        count += 1
    return count


def _last_run(source: str, scope: str | None) -> dict[str, Any]:
    for run in source_runs.history(source=source, limit=20):
        if scope is not None and run.get("scope") != scope:
            continue
        if run.get("status") in {source_runs.STATUS_BLOCKED, source_runs.STATUS_RUNNING}:
            continue
        return run
    return {}


def job_state(job: Job, now: datetime | None = None) -> dict[str, Any]:
    """When the job last succeeded / was tried, and when it is next due."""
    now = now or datetime.now(UTC)
    try:
        state = source_runs.source_state(job.source, job.scope) or {}
    except sqlite3.Error as exc:
        logger.warning("ledger unavailable for %s: %s", job.name, exc)
        state = {}
    if job.scope is not None and state.get("scope") not in (None, job.scope):
        state = {}
    last_success = _parse(state.get("last_success_at", ""))
    last_attempt = _parse(state.get("last_attempt_at", ""))
    status = state.get("last_attempt_status") or ""
    last_run = _last_run(job.source, job.scope)
    if (
        status == source_runs.STATUS_PARTIAL
        and source_runs.delivered_rows(last_run) > 0
        and last_attempt
        and (last_success is None or last_attempt > last_success)
    ):
        last_success = last_attempt  # stored rows: fresh enough for scheduling
        status = "partial_ok"

    cadence = timedelta(hours=job.cadence_h)
    slack = min(timedelta(hours=slack_hours()), cadence / 4)
    failures = 0
    if last_attempt is None and last_success is None:
        due_at = now
        reason = "never run"
    else:
        # Never succeeded but tried: only the retry backoff below decides.
        due_at = last_success + cadence - slack if last_success else now
        reason = "cadence"
        failed_last = status in {
            source_runs.STATUS_FAILED,
            source_runs.STATUS_PARTIAL,
            source_runs.STATUS_INTERRUPTED,
        } and (last_success is None or (last_attempt and last_attempt > last_success))
        if failed_last and last_attempt is not None:
            failures = max(1, _consecutive_failures(job.source, job.scope))
            delay = min(timedelta(minutes=retry_base_minutes() * (2 ** (failures - 1))), cadence)
            retry_at = last_attempt + delay
            due_at = min(due_at, retry_at) if last_success else retry_at
            reason = f"retry after {failures} failure(s)"
    return {
        "name": job.name,
        "source": job.source,
        "scope": job.scope or state.get("scope", ""),
        "cadence_h": job.cadence_h,
        "last_success_at": last_success.isoformat(timespec="seconds") if last_success else "",
        "last_attempt_at": last_attempt.isoformat(timespec="seconds") if last_attempt else "",
        "last_attempt_status": status,
        "consecutive_failures": failures,
        "due_at": due_at.isoformat(timespec="seconds"),
        "due": due_at <= now,
        "reason": reason,
    }


def due_jobs(now: datetime | None = None) -> list[tuple[Job, dict[str, Any]]]:
    now = now or datetime.now(UTC)
    out = []
    for job in jobs():
        state = job_state(job, now)
        if state["due"]:
            out.append((job, state))
    # Oldest due first, so a backlog drains fairly; the closing year never delays the running one.
    out.sort(key=lambda item: (item[0].name == "fts_previous_year", item[1]["due_at"]))
    return out


@contextlib.contextmanager
def _process_lock(path: str, wait: bool):
    """Exclusive flock; yields False when not waiting and another scheduler holds it."""
    import fcntl

    handle = open(path, "a+")  # noqa: SIM115 — held for the duration of the lock
    try:
        flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def lock_path() -> str:
    return os.getenv("SYNC_LOCK_PATH", "/tmp/sightline-sync.lock")


def run_due(
    *,
    only: set[str] | None = None,
    dry_run: bool = False,
    max_runtime_s: float = 0.0,
    wait: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run every due job (optionally only the named ones); returns a summary."""
    started = clock()
    with _process_lock(lock_path(), wait) as acquired:
        if not acquired:
            return {"status": "busy", "ran": [], "skipped": []}
        selected = [(job, state) for job, state in due_jobs() if not only or job.name in only]
        ran: list[dict[str, Any]] = []
        skipped: list[str] = []
        for job, state in selected:
            if dry_run:
                ran.append({"name": job.name, "status": "due", "reason": state["reason"]})
                continue
            if max_runtime_s and clock() - started >= max_runtime_s:
                skipped.append(job.name)
                continue
            logger.info("running %s (%s)", job.name, state["reason"])
            job_started = clock()
            try:
                with budget.lane("sync"):
                    result = job.run()
            except Exception as exc:  # noqa: BLE001 — one feed must never stop the others
                logger.exception("job %s crashed", job.name)
                result = {"status": "interrupted", "error_class": type(exc).__name__}
            ran.append(
                {
                    "name": job.name,
                    "status": result.get("status"),
                    "error_class": result.get("error_class", ""),
                    "accepted": result.get("accepted"),
                    "duration_s": round(clock() - job_started, 1),
                    "reason": state["reason"],
                }
            )
        failed = [item["name"] for item in ran if item["status"] not in {"ok", "empty", "blocked", "due"}]
        return {"status": "failed" if failed else "ok", "ran": ran, "skipped": skipped, "failed": failed}


def status(now: datetime | None = None) -> list[dict[str, Any]]:
    return [job_state(job, now) for job in jobs()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run indicator feeds when they are due")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run-due", help="run every due feed")
    run_p.add_argument("--only", default="", help="comma-separated job names")
    run_p.add_argument("--dry-run", action="store_true", help="list due feeds without running them")
    run_p.add_argument("--max-runtime", type=float, default=0.0, help="stop starting jobs after N seconds")
    run_p.add_argument("--wait", action="store_true", help="wait for another scheduler instead of skipping")
    run_p.add_argument("--json", action="store_true")
    status_p = sub.add_parser("status", help="print each feed's schedule state")
    status_p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    if args.command == "status":
        rows = status()
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(
                    f"{row['name']:<12} due={'yes' if row['due'] else 'no ':<3} at {row['due_at']} "
                    f"({row['reason']}) last_success={row['last_success_at'] or 'never'} "
                    f"last={row['last_attempt_status'] or '-'}"
                )
        return 0

    only = {part.strip() for part in args.only.split(",") if part.strip()} or None
    summary = run_due(only=only, dry_run=args.dry_run, max_runtime_s=args.max_runtime, wait=args.wait)
    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    else:
        print(summary)
    return 1 if summary["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
