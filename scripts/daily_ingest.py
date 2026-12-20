#!/usr/bin/env python3
"""
daily_ingest.py — Automated ReliefWeb ingestion + purge for Sightline.

Runs every morning at 06:00 UTC from scripts/daily_scheduler.sh:
  1. Lists every report ReliefWeb *posted* (``date.created``) since the last
     successful run's window end (the high-water mark, stored in the corpus DB)
     minus a small overlap, up to now. Late posts (original date days or weeks
     earlier) and runs that were missed or failed are therefore caught up on the
     next run. The "already in DB" check makes the overlap free.
  2. Retries reports whose ingest failed on an earlier run (``ingest_failures``
     table), up to a fixed number of attempts.
  3. Ingests new reports into SQLite (+ ChromaDB when enabled).
  4. Purges reports older than CORPUS_RETENTION_DAYS (default 180 days).
  5. Writes ingest_status.json (window, counts, coverage) for /api/ingest/status
     and scripts/alert_check.py, which alerts on a failed, stale or short run.

Usage:
  python scripts/daily_ingest.py                      # window since high-water mark + purge
  python scripts/daily_ingest.py --since 2026-12-01T00:00:00Z   # manual window (mark untouched)
  python scripts/daily_ingest.py --date 2026-05-27    # legacy: one *original* date (mark untouched)
  python scripts/daily_ingest.py --backfill           # resumable one-time backfill (by date.created)
  python scripts/daily_ingest.py --retry-gave-up      # re-arm reports that hit the retry limit
  python scripts/daily_ingest.py --no-purge           # skip purge step
  python scripts/daily_ingest.py --purge-only         # purge only, no ingest
  python scripts/daily_ingest.py --dry-run            # preview only, no writes (DB or state)
"""

import argparse
import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Suppress ONNX/TensorRT noise
os.environ.setdefault("ORT_LOGGING_LEVEL", "3")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
os.environ.setdefault("ORT_TENSORRT_ENGINE_CACHE_ENABLE", "0")

# Import ReliefWeb config directly (avoid __init__.py which imports heavy deps)
import importlib.util

from config import config

_spec = importlib.util.spec_from_file_location(
    "reliefweb_config",
    str(PROJECT_ROOT / "reliefweb_api" / "reliefweb_config.py"),
)
_rw_cfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_rw_cfg)
RELIEFWEB_REPORTS_API = _rw_cfg.RELIEFWEB_REPORTS_API
RELIEFWEB_APPNAME = _rw_cfg.RELIEFWEB_APPNAME
_ssl_verify = _rw_cfg._ssl_verify

# ── Logging ────────────────────────────────────────────────────────────────
# Ensure log directory exists (cron redirects to /var/log/sightline/)
_LOG_DIR = Path("/var/log/sightline")
try:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # May not have permissions — that's OK, cron will handle or skip

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("daily_ingest")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# ── Config ──────────────────────────────────────────────────────────────────
DB_PATH = str(config.DB_PATH)
CHROMA_DIR = str(config.CHROMA_DIR)
APPNAME = RELIEFWEB_APPNAME
PURGE_DAYS = config.CORPUS_RETENTION_DAYS
RELIEFWEB_API_URL = RELIEFWEB_REPORTS_API
PAGE_SIZE = 100  # max per request (ReliefWeb API limit)

# Window: [high-water mark - overlap, now]. The overlap absorbs reports whose
# date.created lands just before the previous window end but that the index
# only exposed after it (indexing lag).
WINDOW_OVERLAP_HOURS = _env_float("INGEST_WINDOW_OVERLAP_HOURS", 2)
# First run with no high-water mark yet: look back this far.
FIRST_RUN_LOOKBACK_HOURS = _env_float("INGEST_FIRST_RUN_LOOKBACK_HOURS", 72)
# Long windows are listed in slices so offset paging stays short and stable.
SLICE_HOURS = 24
# Per-report retry policy for the ingest_failures table.
MAX_ATTEMPTS = int(_env_float("INGEST_MAX_ATTEMPTS", 5))
RETRY_MIN_INTERVAL_HOURS = _env_float("INGEST_RETRY_MIN_INTERVAL_HOURS", 6)
# Shortfall alert: fewer than this share of listed reports present in the DB.
MIN_COVERAGE = _env_float("INGEST_MIN_COVERAGE", 0.8)
MIN_LISTED_FOR_COVERAGE = 20
# Backfill defaults: ReliefWeb's API allows ~1000 calls/day per appname, and the
# daily run needs ~100–200 of them, so one backfill pass stays well below that.
BACKFILL_MAX_REPORTS = int(_env_float("INGEST_BACKFILL_MAX_REPORTS", 400))
BACKFILL_SLEEP_S = _env_float("INGEST_BACKFILL_SLEEP_S", 1.0)


# ── Window logic (pure, unit-tested) ─────────────────────────────────────────


def compute_window(
    now: datetime,
    high_water: datetime | None,
    overlap_hours: float = WINDOW_OVERLAP_HOURS,
    first_run_lookback_hours: float = FIRST_RUN_LOOKBACK_HOURS,
    max_lookback_days: int = PURGE_DAYS,
) -> tuple[datetime, datetime]:
    """Return the ``date.created`` window ``(since, until)`` for a scheduled run.

    ``since`` is the previous window end minus the overlap, so however many runs
    were missed, the next one starts where the last success stopped. It is never
    earlier than the retention horizon (older reports would be purged anyway).
    """
    if high_water is None:
        since = now - timedelta(hours=first_run_lookback_hours)
    else:
        since = high_water - timedelta(hours=overlap_hours)
    floor = now - timedelta(days=max_lookback_days)
    since = max(since, floor)
    if since > now:  # clock skew / a mark in the future
        since = now - timedelta(hours=overlap_hours)
    return since, now


def split_window(since: datetime, until: datetime, slice_hours: float = SLICE_HOURS) -> list:
    """Split ``[since, until)`` into consecutive slices of at most ``slice_hours``."""
    slices = []
    step = timedelta(hours=slice_hours)
    cursor = since
    while cursor < until:
        end = min(cursor + step, until)
        slices.append((cursor, end))
        cursor = end
    return slices


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


# ── ReliefWeb listing ────────────────────────────────────────────────────────


def _list_reports(conditions: list, sort: list | None = None) -> list:
    """Page through the ReliefWeb reports listing; return ``[{"id", "original"}]``.

    Raises RuntimeError on any API failure: a failed listing must never be
    mistaken for an empty day.
    """
    from reliefweb_api.reliefweb_utils import retry_request

    out = []
    offset = 0
    url = RELIEFWEB_API_URL
    if APPNAME:
        url = f"{RELIEFWEB_API_URL}?appname={APPNAME}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}

    while True:
        payload = {
            "limit": PAGE_SIZE,
            "offset": offset,
            "fields": {"include": ["id", "date.original", "date.created"]},
            "filter": {"operator": "AND", "conditions": conditions},
        }
        if sort:
            payload["sort"] = sort
        else:
            payload["preset"] = "latest"

        try:
            resp = retry_request(
                "post",
                url,
                json=payload,
                headers=headers,
                timeout=30,
                verify=_ssl_verify(),
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            log.error("ReliefWeb API request failed (offset=%d): %s", offset, e)
            raise RuntimeError("ReliefWeb report listing failed") from e

        results = data.get("data", [])
        if not results:
            break

        for r in results:
            fields = r.get("fields", {}) or {}
            rid = r.get("id") or fields.get("id")
            if rid:
                date = fields.get("date") or {}
                out.append({"id": int(rid), "original": date.get("original") or ""})

        total_count = data.get("totalCount", 0)
        offset += PAGE_SIZE
        if offset >= total_count:
            break

    return out


def fetch_report_ids_for_date(target_date: str) -> list:
    """Legacy listing: report IDs whose *original* date is ``target_date`` (YYYY-MM-DD).

    Only used by the manual ``--date`` mode. Scheduled runs list by posting time
    (:func:`fetch_report_ids_created`), which also catches late posts.
    """
    rows = _list_reports(
        [
            {
                "field": "date.original",
                "value": {"from": f"{target_date}T00:00:00+00:00", "to": f"{target_date}T23:59:59+00:00"},
            }
        ]
    )
    return [r["id"] for r in rows]


def fetch_reports_created(since: datetime, until: datetime) -> list:
    """Reports *posted* on ReliefWeb (``date.created``) in ``[since, until]``.

    Sorted ascending with a fixed upper bound so offset paging is stable while
    new reports keep arriving. Long windows are listed one slice at a time.
    Returns ``[{"id", "original"}]`` without duplicates.
    """
    seen = set()
    out = []
    for start, end in split_window(since, until):
        rows = _list_reports(
            [{"field": "date.created", "value": {"from": _iso(start), "to": _iso(end)}}],
            sort=["date.created:asc", "id:asc"],
        )
        for row in rows:
            if row["id"] not in seen:
                seen.add(row["id"])
                out.append(row)
    return out


def fetch_report_ids_created(since: datetime, until: datetime) -> list:
    return [r["id"] for r in fetch_reports_created(since, until)]


def _within_retention(rows: list, now: datetime, days: int) -> tuple[list, int]:
    """Drop reports whose original date is past retention (the purge would delete them)."""
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    kept = [r for r in rows if not r.get("original") or str(r["original"])[:10] >= cutoff]
    return [r["id"] for r in kept], len(rows) - len(kept)


# ── Ingest ───────────────────────────────────────────────────────────────────


def ingest_reports(
    report_ids: list,
    dry_run: bool = False,
    state=None,
    require_pdf: bool = True,
    max_new: int | None = None,
    sleep_s: float = 0.0,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict:
    """Ingest a list of report IDs into SQLite + ChromaDB.

    ``require_pdf`` keeps the historical rule that a report stored without a PDF
    is fetched again (its PDF may have been unavailable the first time).
    With ``state`` (an IngestState), failures are recorded for later retries and
    a success clears an earlier failure. ``max_new`` caps ingest attempts (the
    backfill budget); ``sleep_s`` spaces API calls.

    Returns: {ingested, skipped, errors, attempted, budget_exhausted, error_details}
    """
    from reliefweb_api.ingest_pipeline import ingest_from_api, is_ingested, is_ingested_with_pdf

    ingested = 0
    skipped = 0
    errors = 0
    attempted = 0
    budget_exhausted = False
    error_details = []

    for i, rid in enumerate(report_ids):
        present = is_ingested(rid, DB_PATH)
        if present and (not require_pdf or is_ingested_with_pdf(rid, DB_PATH)):
            skipped += 1
            if state is not None and not dry_run:
                state.clear_failure(rid)
            log.debug("[%d/%d] Skipped %d (already in DB)", i + 1, len(report_ids), rid)
            continue

        if max_new is not None and attempted >= max_new:
            budget_exhausted = True
            break
        attempted += 1

        if dry_run:
            log.info("[%d/%d] Would ingest %d (dry run)", i + 1, len(report_ids), rid)
            ingested += 1
            continue

        if sleep_s and attempted > 1:
            time.sleep(sleep_s)

        try:
            result = ingest_from_api(rid, DB_PATH, CHROMA_DIR)
            ok = bool(result.get("success"))
            err = "" if ok else str(result.get("error", "unknown"))
        except Exception as e:  # noqa: BLE001 — one bad report must not stop the run
            ok = False
            err = f"{type(e).__name__}: {e}"

        if ok:
            ingested += 1
            if state is not None:
                state.clear_failure(rid)
            log.info("[%d/%d] Ingested %d", i + 1, len(report_ids), rid)
            continue

        if present:
            # A PDF refresh of a report we already hold failed: it is still in
            # the corpus, so it is not a gap and needs no retry entry.
            skipped += 1
            log.info("[%d/%d] Refresh of %d failed (kept existing copy): %s", i + 1, len(report_ids), rid, err)
            continue

        errors += 1
        error_details.append({"report_id": rid, "error": err})
        attempts = state.record_failure(rid, err, max_attempts, now=_now()) if state is not None else 0
        if attempts and attempts >= max_attempts:
            log.error("[%d/%d] Failed %d (attempt %d, giving up): %s", i + 1, len(report_ids), rid, attempts, err)
        else:
            log.warning("[%d/%d] Failed %d (attempt %d): %s", i + 1, len(report_ids), rid, attempts, err)

    return {
        "ingested": ingested,
        "skipped": skipped,
        "errors": errors,
        "attempted": attempted,
        "budget_exhausted": budget_exhausted,
        "error_details": error_details,
    }


def _blocked_ids(state, now: datetime) -> tuple[set, list]:
    """(ids not to attempt now, failed ids due for a retry now).

    A report that gave up, or failed less than RETRY_MIN_INTERVAL_HOURS ago, is
    not attempted again in this run even when the window lists it, so a run
    that is re-tried quickly cannot burn through the attempt budget.
    """
    import sqlite3

    cutoff = _iso(now - timedelta(hours=RETRY_MIN_INTERVAL_HOURS))
    conn = sqlite3.connect(state.db_path, timeout=30)
    try:
        rows = conn.execute("SELECT report_id, gave_up, last_failed_at FROM ingest_failures").fetchall()
    finally:
        conn.close()
    blocked = set()
    due = []
    for rid, gave_up, last_failed_at in rows:
        if gave_up or (last_failed_at or "") > cutoff:
            blocked.add(int(rid))
        else:
            due.append(int(rid))
    return blocked, sorted(due)


def coverage_of(listed: int, result: dict) -> float | None:
    """Share of listed reports present in the DB after the run (None if nothing listed)."""
    if listed <= 0:
        return None
    present = result.get("ingested", 0) + result.get("skipped", 0)
    return round(min(1.0, present / listed), 4)


def run_window_ingest(state, now: datetime, since: datetime, until: datetime, dry_run: bool) -> dict:
    """List ``date.created`` in the window, ingest new reports, retry due failures."""
    rows = fetch_reports_created(since, until)
    window_ids, out_of_retention = _within_retention(rows, now, PURGE_DAYS)
    if out_of_retention:
        log.info("Ignoring %d report(s) whose original date is past the %d-day retention", out_of_retention, PURGE_DAYS)

    blocked, due = _blocked_ids(state, now) if state is not None else (set(), [])
    attempt_ids = [rid for rid in window_ids if rid not in blocked]
    deferred = len(window_ids) - len(attempt_ids)
    if deferred:
        log.info("Deferring %d listed report(s) that failed recently or gave up", deferred)
    window_set = set(window_ids)
    retry_ids = [rid for rid in due if rid not in window_set]

    log.info(
        "Window lists %d report(s); ingesting, then %d earlier failure(s) to retry", len(window_ids), len(retry_ids)
    )
    result = ingest_reports(attempt_ids, dry_run=dry_run, state=None if dry_run else state)
    retry_result = {"ingested": 0, "skipped": 0, "errors": 0}
    if retry_ids:
        retry_result = ingest_reports(retry_ids, dry_run=dry_run, state=None if dry_run else state)
        log.info(
            "Retries: %d recovered, %d already present, %d still failing",
            retry_result["ingested"],
            retry_result["skipped"],
            retry_result["errors"],
        )

    return {
        "listed": len(window_ids),
        "out_of_retention": out_of_retention,
        "deferred": deferred,
        "window": result,
        "retries": {k: retry_result.get(k, 0) for k in ("ingested", "skipped", "errors")},
        "retried": len(retry_ids),
        "coverage": coverage_of(len(window_ids) - deferred, result),
    }


def run_backfill(state, now: datetime, days: int, max_reports: int, sleep_s: float, dry_run: bool) -> dict:
    """Resumable one-time backfill by ``date.created`` over the retention window.

    Walks day slices from the stored cursor (first run: ``now - days``) to a
    fixed end (first run: ``now``; later windows belong to the scheduled run).
    Stops after ``max_reports`` ingest attempts and saves the cursor at the
    start of the unfinished slice, so the next run resumes there. Reports
    already in the DB are skipped without an API call.
    """
    start = state.get_time("backfill_cursor") if state is not None else None
    end = state.get_time("backfill_end") if state is not None else None
    if end is None:
        end = now
        if not dry_run:
            state.set_time("backfill_end", end)
    if start is None:
        start = now - timedelta(days=days)
    start = max(start, now - timedelta(days=PURGE_DAYS))

    totals = {"listed": 0, "ingested": 0, "skipped": 0, "errors": 0, "attempted": 0}
    if start >= end:
        log.info("Backfill already complete (cursor %s >= end %s)", _iso(start), _iso(end))
        return {**totals, "complete": True, "cursor": _iso(start), "end": _iso(end)}

    log.info(
        "Backfill from %s to %s (budget %d reports, %.1fs between calls)", _iso(start), _iso(end), max_reports, sleep_s
    )
    cursor = start
    complete = True
    for slice_start, slice_end in split_window(start, end):
        rows = fetch_reports_created(slice_start, slice_end)
        ids, _ = _within_retention(rows, now, PURGE_DAYS)
        blocked = _blocked_ids(state, now)[0] if state is not None else set()
        ids = [rid for rid in ids if rid not in blocked]
        remaining = max_reports - totals["attempted"]
        result = ingest_reports(
            ids,
            dry_run=dry_run,
            state=None if dry_run else state,
            require_pdf=False,
            max_new=remaining,
            sleep_s=sleep_s,
        )
        totals["listed"] += len(ids)
        for key in ("ingested", "skipped", "errors", "attempted"):
            totals[key] += result[key]
        log.info(
            "Backfill slice %s: %d listed, %d ingested, %d present, %d failed",
            slice_start.date(),
            len(ids),
            result["ingested"],
            result["skipped"],
            result["errors"],
        )
        if result["budget_exhausted"]:
            complete = False
            break
        cursor = slice_end
        if not dry_run:
            state.set_time("backfill_cursor", cursor)

    log.info(
        "Backfill %s: cursor %s, %d ingested, %d failed (queued for retry)",
        "complete" if complete else "paused (budget reached)",
        _iso(cursor),
        totals["ingested"],
        totals["errors"],
    )
    return {**totals, "complete": complete, "cursor": _iso(cursor), "end": _iso(end)}


def purge_old_data(days: int = PURGE_DAYS, dry_run: bool = False) -> dict:
    """Purge reports older than `days` from SQLite + ChromaDB.

    Returns: {reports_purged: int, chunks_purged_chroma: int}
    """
    from reliefweb_api.db_manager import DatabaseManager
    from reliefweb_api.vector_store import VectorStore

    db = DatabaseManager(DB_PATH)

    # Get old report IDs before purging (for ChromaDB cleanup)
    old_ids = db.get_old_report_ids(days=days)

    if not old_ids:
        log.info("No reports older than %d days to purge", days)
        return {"reports_purged": 0, "chunks_purged_chroma": 0}

    log.info("Found %d reports older than %d days to purge", len(old_ids), days)

    if dry_run:
        log.info("Dry run: would purge %d reports", len(old_ids))
        return {"reports_purged": len(old_ids), "chunks_purged_chroma": 0}

    # Purge from SQLite first (authoritative source)
    sqlite_purged = db.purge_old_reports(days=days)
    log.info("Purged %d reports from SQLite", sqlite_purged)

    # Then purge from ChromaDB (derived index)
    vs = VectorStore(CHROMA_DIR)
    chroma_removed = vs.purge_by_report_ids(old_ids)
    log.info("Purged %d chunks from ChromaDB", chroma_removed)

    return {
        "reports_purged": sqlite_purged,
        "chunks_purged_chroma": chroma_removed,
    }


def wal_checkpoint(db_path: str = DB_PATH) -> bool:
    """Truncate the SQLite WAL after a purge so freed pages hit the main DB.

    Purges delete rows but the WAL keeps growing until a checkpoint; a
    TRUNCATE checkpoint right after the purge reclaims the space the daily
    scheduler actually cares about.
    """
    import sqlite3

    try:
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        log.info("WAL checkpoint (TRUNCATE) done for %s", db_path)
        return True
    except Exception as exc:  # noqa: BLE001 — a failed checkpoint must not fail the purge
        log.warning("WAL checkpoint failed for %s: %s", db_path, exc)
        return False


def _open_state():
    from reliefweb_api.ingest_state import IngestState

    return IngestState(DB_PATH)


def _write_status(payload: dict) -> None:
    try:
        from reliefweb_api.ingest_status import write_ingest_status

        write_ingest_status(payload)
    except Exception as exc:
        log.error("Could not write ingest status: %s", exc)


def _parse_since(raw: str) -> datetime:
    from reliefweb_api.ingest_state import parse_iso

    parsed = parse_iso(raw if "T" in raw else f"{raw}T00:00:00+00:00")
    if parsed is None:
        raise SystemExit(f"--since: not an ISO date/time: {raw!r}")
    return parsed


def _now() -> datetime:
    """Indirection so tests can pin the clock."""
    return datetime.now(UTC)


def main():
    parser = argparse.ArgumentParser(description="ReliefWeb report ingestion (by posting time) + purge")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--date",
        help="Manual: ingest reports whose ORIGINAL date is YYYY-MM-DD (legacy listing; high-water mark untouched)",
    )
    mode.add_argument(
        "--since",
        help="Manual: ingest reports POSTED since this ISO date/time up to now (high-water mark untouched)",
    )
    mode.add_argument(
        "--backfill",
        action="store_true",
        help="Resumable one-time backfill by posting time over the retention window (run repeatedly until complete)",
    )
    parser.add_argument("--backfill-days", type=int, default=PURGE_DAYS, help="Backfill horizon in days")
    parser.add_argument(
        "--backfill-max-reports",
        type=int,
        default=BACKFILL_MAX_REPORTS,
        help=f"Max ingest attempts per backfill run (default {BACKFILL_MAX_REPORTS}; respects ReliefWeb's daily API quota)",
    )
    parser.add_argument(
        "--backfill-sleep", type=float, default=BACKFILL_SLEEP_S, help="Seconds between backfill API calls"
    )
    parser.add_argument(
        "--retry-gave-up", action="store_true", help="Re-arm reports that reached the retry limit, then run"
    )
    parser.add_argument("--no-purge", action="store_true", help="Skip the purge step")
    parser.add_argument(
        "--purge-only",
        action="store_true",
        help=f"Run only the {PURGE_DAYS}-day purge (+ WAL checkpoint), no ingest",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview only, no writes")
    parser.add_argument(
        "--purge-days", type=int, default=PURGE_DAYS, help=f"Purge threshold in days (default: {PURGE_DAYS})"
    )
    args = parser.parse_args()

    # Purge-only mode: standalone maintenance step so the daily scheduler can
    # run ingest with --no-purge and still purge on a fixed schedule.
    if args.purge_only:
        log.info("=" * 60)
        log.info("Purge-only run (threshold: %d days)", args.purge_days)
        log.info("=" * 60)
        try:
            purge_result = purge_old_data(days=args.purge_days, dry_run=args.dry_run)
            if not args.dry_run:
                wal_checkpoint()
            log.info(
                "Purge-only complete: %d reports purged from SQLite, %d chunks from ChromaDB",
                purge_result["reports_purged"],
                purge_result["chunks_purged_chroma"],
            )
            return 0
        except Exception as exc:
            log.exception("Purge-only run failed: %s", exc)
            return 1

    now = _now()

    if args.backfill:
        try:
            state = _open_state()
            result = run_backfill(
                state,
                now,
                days=args.backfill_days,
                max_reports=args.backfill_max_reports,
                sleep_s=args.backfill_sleep,
                dry_run=args.dry_run,
            )
        except Exception as exc:
            log.exception("Backfill run failed (cursor kept; re-run to resume): %s", exc)
            return 1
        log.info("Backfill result: %s", {k: v for k, v in result.items()})
        return 0

    started_at = now.isoformat()
    purge_result = {"reports_purged": 0, "chunks_purged_chroma": 0}
    scheduled = not args.date and not args.since
    state = None
    window_from = window_to = ""
    target_date = args.date or ""

    log.info("=" * 60)
    if args.dry_run:
        log.info("DRY RUN — no writes will be made")

    try:
        state = _open_state()
        if args.retry_gave_up and not args.dry_run:
            log.info("Re-armed %d report(s) that had reached the retry limit", state.reset_gave_up())

        if args.date:
            log.info("Manual ingest — original date %s (legacy listing)", args.date)
            log.info("=" * 60)
            ids = fetch_report_ids_for_date(args.date)
            log.info("Found %d reports for %s", len(ids), args.date)
            res = ingest_reports(ids, dry_run=args.dry_run, state=None if args.dry_run else state)
            outcome = {
                "listed": len(ids),
                "out_of_retention": 0,
                "deferred": 0,
                "window": res,
                "retries": {"ingested": 0, "skipped": 0, "errors": 0},
                "retried": 0,
                "coverage": coverage_of(len(ids), res),
            }
        else:
            if args.since:
                since, until = _parse_since(args.since), now
            else:
                since, until = compute_window(now, state.get_time("high_water_mark"))
            window_from, window_to = _iso(since), _iso(until)
            target_date = until.strftime("%Y-%m-%d")
            log.info(
                "Ingest — reports posted %s → %s (%s)", window_from, window_to, "scheduled" if scheduled else "manual"
            )
            log.info("=" * 60)
            outcome = run_window_ingest(state, now, since, until, dry_run=args.dry_run)
            if scheduled and not args.dry_run:
                # The listing succeeded and every failed report is in
                # ingest_failures, so the window is done: advance the mark.
                state.set_time("high_water_mark", until)
                log.info("High-water mark advanced to %s", window_to)

        if not args.no_purge:
            log.info("Purging data older than %d days...", args.purge_days)
            purge_result = purge_old_data(days=args.purge_days, dry_run=args.dry_run)
            log.info(
                "Purge complete: %d reports removed from SQLite, %d chunks from ChromaDB",
                purge_result["reports_purged"],
                purge_result["chunks_purged_chroma"],
            )
    except Exception as exc:
        log.exception("Ingest run failed (high-water mark unchanged; next run catches up): %s", exc)
        if not args.dry_run:
            _write_status(
                {
                    "status": "failed",
                    "mode": "scheduled" if scheduled else "manual",
                    "target_date": target_date,
                    "window_from": window_from,
                    "window_to": window_to,
                    "started_at": started_at,
                    "completed_at": datetime.now(UTC).isoformat(),
                    "error_type": type(exc).__name__,
                }
            )
        return 1

    window = outcome["window"]
    retries = outcome["retries"]
    ingested = window["ingested"] + retries["ingested"]
    skipped = window["skipped"] + retries["skipped"]
    errors = window["errors"] + retries["errors"]
    coverage = outcome["coverage"]
    failure_counts = state.failure_counts() if state is not None else {"pending_retries": 0, "gave_up": 0}
    short = (
        coverage is not None
        and (outcome["listed"] - outcome["deferred"]) >= MIN_LISTED_FOR_COVERAGE
        and coverage < MIN_COVERAGE
    )

    status = "completed" if errors == 0 else "completed_with_errors"
    if not args.dry_run:
        _write_status(
            {
                "status": status,
                "mode": "scheduled" if scheduled else "manual",
                "target_date": target_date,
                "window_from": window_from,
                "window_to": window_to,
                "started_at": started_at,
                "completed_at": datetime.now(UTC).isoformat(),
                "fetched": outcome["listed"],
                "listed": outcome["listed"],
                "deferred": outcome["deferred"],
                "ingested": ingested,
                "skipped": skipped,
                "errors": errors,
                "retried": outcome["retried"],
                "retries_recovered": retries["ingested"],
                "coverage": coverage,
                "min_coverage": MIN_COVERAGE,
                "pending_retries": failure_counts["pending_retries"],
                "gave_up": failure_counts["gave_up"],
                "purged_sql": purge_result["reports_purged"],
                "purged_chroma": purge_result["chunks_purged_chroma"],
            }
        )

    log.info("=" * 60)
    log.info("SUMMARY")
    log.info("  Window:        %s → %s", window_from or target_date, window_to or target_date)
    log.info("  Listed:        %d (+%d deferred)", outcome["listed"] - outcome["deferred"], outcome["deferred"])
    log.info("  Ingested:      %d (of which %d retries)", ingested, retries["ingested"])
    log.info("  Present:       %d", skipped)
    log.info("  Errors:        %d (queued for retry: %d, gave up: %d)", errors, *failure_counts.values())
    log.info("  Coverage:      %s", "n/a" if coverage is None else f"{coverage:.0%}")
    log.info("  Purged (SQL):  %d", purge_result["reports_purged"])
    log.info("  Purged (Vec):  %d", purge_result["chunks_purged_chroma"])
    log.info("=" * 60)
    if short:
        log.error(
            "Ingest shortfall: only %.0f%% of %d listed reports are in the DB (threshold %.0f%%)",
            coverage * 100,
            outcome["listed"] - outcome["deferred"],
            MIN_COVERAGE * 100,
        )
    # Exit code policy: a single flaky report must not mark the whole run as
    # failed — the daily scheduler gates downstream steps on this exit code
    # (real prod incident 2026-11-29/30). Failed reports are retried by later
    # runs via ingest_failures. Only "nothing at all landed and several reports
    # failed" is treated as a systemic failure.
    if errors >= 3 and ingested == 0 and skipped == 0:
        log.error("Ingest produced 0 reports with %d error(s) — treating as failure", errors)
        return 1
    if errors > 0:
        log.warning("Ingest completed with %d error(s) — queued for retry (non-fatal)", errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
