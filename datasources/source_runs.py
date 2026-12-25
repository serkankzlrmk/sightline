"""Restartable ingest runs, leases, cursors and outcome visibility (A04).

The indicator store (``datasources/indicators.py``) owns the schema and the
upsert; this module owns the *operational* state of a source run:

* a deterministic **run key** from provider + scope + scheduled window, with
  monotonically numbered attempts so a replay is a new attempt of the same run;
* a **lease** so an overlapping schedule (or a manually triggered run) cannot
  process the same source/scope concurrently, with expiry so a killed worker
  can be recovered instead of wedging the feed forever;
* an atomic **page commit**: rows, classification counters, the page record and
  the advanced cursor are written in one SQLite transaction, so a crash never
  leaves a cursor ahead of the data or data without its checkpoint;
* distinct facts for **last attempted run**, **last successful fetch**, the
  **latest durable cursor** and the **observation date** of the stored data;
* bounded retries with backoff for retryable upstream errors (rate limit,
  5xx, network/timeout) and no retry for permanent errors (4xx, parse,
  validation);
* a bounded run-history/status summary for the quality report and admin views.

The first instrumented feed is OCHA FTS (``--source fts``): one keyless page per
scheduled daily window. The same primitives support paged feeds later (page index
and cursor are first-class) without schema changes.

See ``audit/A04/A04-ingest.md`` for the acceptance contract and
``docs/SCHEMA_OWNERSHIP_A03.md`` for the additive-schema rules.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from datasources import indicators

logger = logging.getLogger("datasources.source_runs")

# Run status values.
STATUS_RUNNING = "running"
STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"
STATUS_INTERRUPTED = "interrupted"
FINAL_STATUSES = frozenset({STATUS_OK, STATUS_EMPTY, STATUS_PARTIAL, STATUS_FAILED, STATUS_INTERRUPTED})
# Status labels from summary()/source_state() that must fail a quality gate.
# `running` is pass-but-noted; a completely empty ledger is handled by the
# consumer (first-run grace) because no source has had a chance to run yet.
FAILING_STATUS_LABELS = frozenset({"failed", "partial", "missing", "interrupted", "fetch_stale"})

# Error classes: retryable vs permanent (outbound call failures).
RETRYABLE_ERROR_CLASSES = frozenset({"rate_limit", "server", "network", "timeout"})
PERMANENT_ERROR_CLASSES = frozenset({"client", "parse", "validation", "config", "no_data", "unknown"})
ERROR_CLASSES = (
    RETRYABLE_ERROR_CLASSES
    | PERMANENT_ERROR_CLASSES
    | {
        "lease_expired",
        "identity_collision",
        "truncated_page",
    }
)

# The pilot feed(s) with full run instrumentation. Adding a feed here is the
# explicit switch that makes the quality gate evaluate it.
DEFAULT_INSTRUMENTED_SOURCES = ("fts",)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def instrumented_sources() -> tuple[str, ...]:
    raw = os.getenv("SOURCE_RUN_INSTRUMENTED", "").strip()
    if raw:
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    return DEFAULT_INSTRUMENTED_SOURCES


def lease_ttl_seconds() -> int:
    return max(30, _env_int("SOURCE_RUN_LEASE_TTL_SECONDS", 900))


def max_fetch_attempts() -> int:
    return max(1, _env_int("SOURCE_RUN_MAX_ATTEMPTS", 3))


def backoff_base_seconds() -> float:
    return max(0.0, _env_float("SOURCE_RUN_BACKOFF_BASE_SECONDS", 1.0))


def stale_after_hours() -> float:
    return max(1.0, _env_float("SOURCE_RUN_STALE_AFTER_HOURS", 30.0))


class SourceFetchError(RuntimeError):
    """A classified upstream fetch failure (retryable or permanent)."""

    def __init__(
        self,
        error_class: str,
        detail: str,
        *,
        upstream_status: str = "",
        retryable: bool | None = None,
        attempts: int = 1,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{error_class}: {detail}")
        self.error_class = error_class if error_class in ERROR_CLASSES else "unknown"
        self.detail = detail
        self.upstream_status = upstream_status
        self.retryable = self.error_class in RETRYABLE_ERROR_CLASSES if retryable is None else retryable
        self.attempts = attempts
        self.retry_after = retry_after


class SourceRunBlocked(RuntimeError):
    """Another live lease holds this source/scope (overlapping schedule)."""

    def __init__(self, source: str, scope: str, holder: str, expires_at: str) -> None:
        super().__init__(f"{source}/{scope} is leased by {holder} until {expires_at}")
        self.source = source
        self.scope = scope
        self.holder = holder
        self.expires_at = expires_at


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime | None = None) -> str:
    return (moment or utcnow()).isoformat(timespec="seconds")


def run_key(source: str, scope: str, window: str) -> str:
    """Deterministic run identity: provider + scope + scheduled window."""
    return f"{source}:{scope}:{window}"


def owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@contextmanager
def _transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE transaction (lease/run/page writes must serialize)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _open() -> sqlite3.Connection:
    return indicators.connect()


# ── Runs / leases ───────────────────────────────────────────────────────────


def begin_run(
    source: str,
    scope: str,
    window: str,
    *,
    cursor_before: str = "",
    ttl_seconds: int | None = None,
    owner: str | None = None,
) -> dict[str, Any]:
    """Start attempt N+1 of a run, or report an active overlapping run.

    Returns ``{"status": "running"|"blocked", ...}``. Blocked means another live
    lease owns this source/scope; the caller must not fetch or write anything.
    A stale lease (expired) is reclaimed, and the interrupted attempt is marked
    ``interrupted`` so the history shows what happened.
    """
    key = run_key(source, scope, window)
    owner = owner or owner_id()
    now = utcnow()
    now_iso = iso(now)
    expires = iso(now + timedelta(seconds=ttl_seconds or lease_ttl_seconds()))
    conn = _open()
    try:
        with _transaction(conn):
            conn.execute(
                "UPDATE source_runs SET status=?, finished_at=?, error_class=?, error_detail=? "
                "WHERE source=? AND status=? AND lease_expires_at<>'' AND lease_expires_at < ?",
                (
                    STATUS_INTERRUPTED,
                    now_iso,
                    "lease_expired",
                    "lease expired before the attempt finished (worker restarted or hung)",
                    source,
                    STATUS_RUNNING,
                    now_iso,
                ),
            )
            lease = conn.execute(
                "SELECT owner, run_key, expires_at FROM source_leases WHERE source=? AND scope=?",
                (source, scope),
            ).fetchone()
            if lease is not None and lease["expires_at"] > now_iso and lease["owner"] != owner:
                blocked_attempt = _next_attempt(conn, key)
                conn.execute(
                    "INSERT INTO source_runs(run_key, attempt, source, scope, window, status, started_at, "
                    "finished_at, cursor_before, error_class, error_detail, lease_owner, lease_expires_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        blocked_attempt,
                        source,
                        scope,
                        window,
                        STATUS_BLOCKED,
                        now_iso,
                        now_iso,
                        cursor_before,
                        "lease_held",
                        f"overlapping run holds the lease until {lease['expires_at']}",
                        lease["owner"],
                        lease["expires_at"],
                    ),
                )
                return {
                    "status": STATUS_BLOCKED,
                    "run_key": key,
                    "attempt": blocked_attempt,
                    "holder": lease["owner"],
                    "lease_run_key": lease["run_key"],
                    "lease_expires_at": lease["expires_at"],
                }
            conn.execute(
                "INSERT INTO source_leases(source, scope, owner, run_key, acquired_at, renewed_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(source, scope) DO UPDATE SET "
                "owner=excluded.owner, run_key=excluded.run_key, acquired_at=excluded.acquired_at, "
                "renewed_at=excluded.renewed_at, expires_at=excluded.expires_at",
                (source, scope, owner, key, now_iso, now_iso, expires),
            )
            conn.execute(
                "UPDATE source_runs SET status=?, finished_at=?, error_class=?, error_detail=? "
                "WHERE run_key=? AND status=?",
                (
                    STATUS_INTERRUPTED,
                    now_iso,
                    "lease_expired",
                    "the same run was restarted before this attempt finished",
                    key,
                    STATUS_RUNNING,
                ),
            )
            attempt = _next_attempt(conn, key)
            conn.execute(
                "INSERT INTO source_runs(run_key, attempt, source, scope, window, status, started_at, "
                "cursor_before, lease_owner, lease_expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, attempt, source, scope, window, STATUS_RUNNING, now_iso, cursor_before, owner, expires),
            )
        return {
            "status": STATUS_RUNNING,
            "run_key": key,
            "attempt": attempt,
            "source": source,
            "scope": scope,
            "window": window,
            "cursor_before": cursor_before,
            "owner": owner,
            "lease_expires_at": expires,
            "started_at": now_iso,
        }
    finally:
        conn.close()


def _next_attempt(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute("SELECT MAX(attempt) AS m FROM source_runs WHERE run_key=?", (key,)).fetchone()
    return int(row["m"] or 0) + 1


def renew_lease(source: str, scope: str, *, owner: str, ttl_seconds: int | None = None) -> str:
    now = utcnow()
    expires = iso(now + timedelta(seconds=ttl_seconds or lease_ttl_seconds()))
    conn = _open()
    try:
        with _transaction(conn):
            conn.execute(
                "UPDATE source_leases SET renewed_at=?, expires_at=? WHERE source=? AND scope=? AND owner=?",
                (iso(now), expires, source, scope, owner),
            )
            conn.execute(
                "UPDATE source_runs SET lease_expires_at=? WHERE source=? AND scope=? AND status=? AND lease_owner=?",
                (expires, source, scope, STATUS_RUNNING, owner),
            )
        return expires
    finally:
        conn.close()


def release_lease(source: str, scope: str, *, owner: str) -> None:
    conn = _open()
    try:
        with _transaction(conn):
            conn.execute(
                "DELETE FROM source_leases WHERE source=? AND scope=? AND owner=?",
                (source, scope, owner),
            )
    finally:
        conn.close()


def durable_page(run_key_value: str, *, before_attempt: int | None = None) -> dict[str, Any] | None:
    """Latest durable page of a run key (used to resume/replay deterministically)."""
    conn = _open()
    try:
        where = "run_key=? AND status=?"
        params: list[Any] = [run_key_value, STATUS_OK]
        if before_attempt is not None:
            where += " AND attempt < ?"
            params.append(before_attempt)
        row = conn.execute(
            f"SELECT * FROM source_run_pages WHERE {where} ORDER BY attempt DESC, page_index DESC LIMIT 1",
            params,
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def record_page(
    points: list[Any],
    *,
    run_key: str,
    attempt: int,
    page_index: int = 0,
    cursor_before: str = "",
    cursor_after: str = "",
    upstream_status: str = "",
    rows_seen: int | None = None,
    payload_sha256: str = "",
    observation_max: str = "",
    rejected_extra: int = 0,
    rejected_extra_details: list[str] | None = None,
) -> dict[str, Any]:
    """Atomically persist a page: classify+upsert rows, page record, cursor.

    The caller's transaction is this function's; any exception rolls everything
    back, so the cursor can never advance past rows that did not land.
    """
    now = iso()
    conn = _open()
    try:
        with _transaction(conn):
            run = conn.execute("SELECT * FROM source_runs WHERE run_key=? AND attempt=?", (run_key, attempt)).fetchone()
            if run is None:
                raise ValueError(f"unknown run {run_key} attempt {attempt}")
            existing_page = conn.execute(
                "SELECT 1 FROM source_run_pages WHERE run_key=? AND attempt=? AND page_index=?",
                (run_key, attempt, page_index),
            ).fetchone()
            if existing_page is not None:
                raise ValueError(f"page {page_index} of {run_key} attempt {attempt} was already recorded")
            counts = indicators.store_points_with_ledger(conn, points, now)
            extra_rejected = max(0, int(rejected_extra or 0))
            if extra_rejected:
                counts["rejected"] = int(counts["rejected"]) + extra_rejected
                counts["rejected_details"] = [
                    *(counts.get("rejected_details") or []),
                    *[str(item) for item in (rejected_extra_details or [])],
                ]
            configured_observation = observation_max or _max_as_of(points)
            conn.execute(
                "INSERT INTO source_run_pages("
                "run_key, attempt, page_index, status, cursor_before, cursor_after, upstream_status, "
                "rows_seen, accepted, rejected, duplicates, corrected, collisions, payload_sha256, fetched_at, durable_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_key,
                    attempt,
                    page_index,
                    STATUS_OK,
                    cursor_before,
                    cursor_after,
                    upstream_status,
                    len(points) if rows_seen is None else int(rows_seen),
                    counts["accepted"],
                    counts["rejected"],
                    counts["duplicates"],
                    counts["corrected"],
                    counts["collisions"],
                    payload_sha256,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE source_runs SET pages=pages+1, accepted=accepted+?, rejected=rejected+?, "
                "duplicates=duplicates+?, corrected=corrected+?, collisions=collisions+?, "
                "cursor_before=CASE WHEN pages=0 THEN ? ELSE cursor_before END, "
                "cursor_after=?, upstream_status=?, lease_expires_at=? WHERE run_key=? AND attempt=?",
                (
                    counts["accepted"],
                    counts["rejected"],
                    counts["duplicates"],
                    counts["corrected"],
                    counts["collisions"],
                    cursor_before,
                    cursor_after,
                    upstream_status,
                    iso(utcnow() + timedelta(seconds=lease_ttl_seconds())),
                    run_key,
                    attempt,
                ),
            )
            conn.execute(
                "INSERT INTO source_cursors(source, scope, cursor, run_key, updated_at, observation_max) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(source, scope) DO UPDATE SET "
                "cursor=excluded.cursor, run_key=excluded.run_key, updated_at=excluded.updated_at, "
                "observation_max=CASE WHEN excluded.observation_max > source_cursors.observation_max "
                "THEN excluded.observation_max ELSE source_cursors.observation_max END",
                (run["source"], run["scope"], cursor_after, run_key, now, configured_observation),
            )
            return {
                "page_index": page_index,
                "rows_seen": len(points) if rows_seen is None else int(rows_seen),
                "cursor_after": cursor_after,
                **counts,
            }
    finally:
        conn.close()


def _max_as_of(points: Iterable[Any]) -> str:
    dates = [str(getattr(point, "as_of_date", "") or "") for point in points]
    return max(dates) if dates else ""


def finish_run(
    run_key: str,
    attempt: int,
    status: str,
    *,
    error_class: str = "",
    error_detail: str = "",
    upstream_status: str = "",
    pages: int | None = None,
    owner: str = "",
    accepted: int | None = None,
) -> dict[str, Any]:
    """Finalize an attempt; a successful/empty finish advances last_success_at.

    ``accepted`` is for sources that do not write through ``record_page``
    (live hazards) and report their stored row count directly.
    """
    if status not in FINAL_STATUSES:
        raise ValueError(f"invalid final status: {status}")
    now = iso()
    conn = _open()
    try:
        with _transaction(conn):
            run = conn.execute("SELECT * FROM source_runs WHERE run_key=? AND attempt=?", (run_key, attempt)).fetchone()
            if run is None:
                raise ValueError(f"unknown run {run_key} attempt {attempt}")
            fields = ["status=?", "finished_at=?", "error_class=?", "error_detail=?"]
            params: list[Any] = [status, now, error_class, error_detail]
            if pages is not None:
                fields.append("pages=?")
                params.append(pages)
            if accepted is not None:
                fields.append("accepted=?")
                params.append(int(accepted))
            if upstream_status:
                fields.append("upstream_status=?")
                params.append(upstream_status)
            params.extend([run_key, attempt])
            conn.execute(f"UPDATE source_runs SET {', '.join(fields)} WHERE run_key=? AND attempt=?", params)
            conn.execute(
                "DELETE FROM source_leases WHERE source=? AND scope=? AND run_key=?",
                (run["source"], run["scope"], run_key),
            )
            cursor_row = conn.execute(
                "SELECT observation_max FROM source_cursors WHERE source=? AND scope=?",
                (run["source"], run["scope"]),
            ).fetchone()
            observation_max = cursor_row["observation_max"] if cursor_row else ""
            success = status in {STATUS_OK, STATUS_EMPTY}
            conn.execute(
                "INSERT INTO source_cursors(source, scope, cursor, run_key, updated_at, observation_max, "
                "last_success_at, last_attempt_at, last_attempt_status, last_error_class) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source, scope) DO UPDATE SET "
                "cursor=CASE WHEN excluded.cursor <> '' THEN excluded.cursor ELSE source_cursors.cursor END, "
                "run_key=CASE WHEN excluded.cursor <> '' THEN excluded.run_key ELSE source_cursors.run_key END, "
                "updated_at=excluded.updated_at, "
                "last_attempt_at=excluded.last_attempt_at, last_attempt_status=excluded.last_attempt_status, "
                "last_error_class=excluded.last_error_class, "
                "last_success_at=CASE WHEN excluded.last_success_at <> '' THEN excluded.last_success_at "
                "ELSE source_cursors.last_success_at END",
                (
                    run["source"],
                    run["scope"],
                    run["cursor_after"],
                    run_key,
                    now,
                    observation_max,
                    now if success else "",
                    now,
                    status,
                    error_class,
                ),
            )
            return {
                "run_key": run_key,
                "attempt": attempt,
                "status": status,
                "finished_at": now,
                "accepted": run["accepted"],
                "rejected": run["rejected"],
                "duplicates": run["duplicates"],
                "corrected": run["corrected"],
                "collisions": run["collisions"],
                "pages": pages if pages is not None else run["pages"],
                "error_class": error_class,
            }
    finally:
        conn.close()


# ── Reads / summaries ───────────────────────────────────────────────────────


def delivered_rows(run: Mapping[str, Any] | None) -> int:
    """Rows a run stored or confirmed: new (accepted), unchanged (duplicates) and corrected.

    ``accepted`` counts only rows that were new to the store, so a re-run of an
    unchanged dataset (an annual series fetched weekly) has ``accepted == 0``
    while it still delivered current data. Health checks use this total.
    """
    if not run:
        return 0
    return sum(int(run.get(key) or 0) for key in ("accepted", "duplicates", "corrected"))


def history(source: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    conn = _open()
    try:
        if source:
            rows = conn.execute(
                "SELECT * FROM source_runs WHERE source=? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (source, max(1, min(limit, 200))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM source_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def health_scope(source: str, now: datetime | None = None) -> str | None:
    """The ledger scope that describes a source's health now.

    FTS keeps one scope per plan year, so the current UTC year's scope is the health
    scope and the closing year's scope is not. Other sources have no per-year scope.
    """
    if source != "fts":
        return None
    return f"year={(now or utcnow()).astimezone(UTC).year}"


def source_state(
    source: str,
    scope: str | None = None,
    *,
    fallback_to_any_scope: bool = False,
) -> dict[str, Any] | None:
    """Last attempted run + last successful run + durable cursor for a source.

    With ``scope`` the cursor and both runs are taken from that scope only. With
    ``fallback_to_any_scope`` a scope that has no state yet (first hours of a new
    plan year) reads the newest state of any scope instead.
    """
    state = _source_state(source, scope)
    if state is None and scope and fallback_to_any_scope:
        return _source_state(source, None)
    return state


def _source_state(source: str, scope: str | None) -> dict[str, Any] | None:
    conn = _open()
    try:
        cursor_where = "source=?"
        cursor_params: list[Any] = [source]
        run_where = "source=?"
        run_params: list[Any] = [source]
        if scope:
            cursor_where += " AND scope=?"
            cursor_params.append(scope)
            run_where += " AND scope=?"
            run_params.append(scope)
        cursor = conn.execute(
            f"SELECT * FROM source_cursors WHERE {cursor_where} ORDER BY updated_at DESC LIMIT 1",
            cursor_params,
        ).fetchone()
        last_run = conn.execute(
            f"SELECT * FROM source_runs WHERE {run_where} ORDER BY started_at DESC, rowid DESC LIMIT 1",
            run_params,
        ).fetchone()
        last_success = conn.execute(
            f"SELECT * FROM source_runs WHERE {run_where} AND status IN (?,?) "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (*run_params, STATUS_OK, STATUS_EMPTY),
        ).fetchone()
        if cursor is None and last_run is None:
            return None
        return {
            "source": source,
            "scope": cursor["scope"] if cursor else (last_run["scope"] if last_run else ""),
            "cursor": cursor["cursor"] if cursor else "",
            "observation_max": cursor["observation_max"] if cursor else "",
            "last_success_at": cursor["last_success_at"] if cursor else "",
            "last_attempt_at": cursor["last_attempt_at"] if cursor else "",
            "last_attempt_status": cursor["last_attempt_status"] if cursor else "",
            "last_error_class": cursor["last_error_class"] if cursor else "",
            "last_run": dict(last_run) if last_run else None,
            "last_success_run": dict(last_success) if last_success else None,
            "lease": dict(conn.execute("SELECT * FROM source_leases WHERE source=?", (source,)).fetchone() or {}),
        }
    finally:
        conn.close()


def last_delivered_at(source: str, scope: str) -> str:
    """Finish (else start) time of the newest run in one scope that stored or confirmed rows; "" when none."""
    conn = _open()
    try:
        row = conn.execute(
            "SELECT started_at, finished_at FROM source_runs WHERE source=? AND scope=? "
            "AND (COALESCE(accepted, 0) + COALESCE(duplicates, 0) + COALESCE(corrected, 0)) > 0 "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (source, scope),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return ""
    return row["finished_at"] or row["started_at"] or ""


def observation_dates(sources: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
    """Latest stored observation per source (separate from fetch health)."""
    conn = _open()
    try:
        rows = conn.execute(
            "SELECT source, MAX(as_of_date) AS latest, COUNT(*) AS count FROM indicator_points GROUP BY source"
        ).fetchall()
        wanted = set(sources) if sources else None
        out: dict[str, dict[str, Any]] = {}
        today = utcnow().date()
        for row in rows:
            source = row["source"]
            if wanted is not None and source not in wanted:
                continue
            latest = row["latest"] or ""
            age_days: int | None = None
            try:
                age_days = max(0, (today - datetime.fromisoformat(latest).date()).days)
            except ValueError:
                age_days = None
            out[source] = {"latest": latest, "age_days": age_days, "count": int(row["count"])}
        return out
    finally:
        conn.close()


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _status_label(state: dict[str, Any] | None, now: datetime, max_age_hours: float) -> str:
    if state is None:
        return "missing"
    last_status = state.get("last_attempt_status") or ""
    if last_status == STATUS_FAILED:
        return "failed"
    if last_status == STATUS_PARTIAL:
        return "partial"
    if last_status in {STATUS_RUNNING, STATUS_BLOCKED}:
        lease = state.get("lease") or {}
        expires = _parse_iso(lease.get("expires_at", "") or "")
        if expires is not None and expires < now:
            return "interrupted"
        return "running"
    last_success = _parse_iso(state.get("last_success_at", "") or "")
    if last_success is None:
        return "missing"
    age_hours = (now - last_success).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return "fetch_stale"
    return "healthy"


def summary(sources: Iterable[str] | None = None, *, now: datetime | None = None, limit: int = 10) -> dict[str, Any]:
    """Outcome visibility for the quality report/admin surfaces.

    Separates the three facts operators confuse:
      * ``fetch_status`` — did the last *download* succeed? (run ledger)
      * ``last_success_at`` — when did the last complete fetch succeed?
      * ``observation`` — how old is the *data* stored in the indicator table?
    ``status_label`` combines them: healthy / failed / partial / missing /
    running / interrupted / fetch_stale. A stale observation with a healthy
    fetch is labelled ``healthy`` here (the store is being refreshed) and is
    surfaced separately by the data-freshness checks.
    """
    measured_at = now or utcnow()
    wanted = tuple(sources) if sources else instrumented_sources()
    observations = observation_dates(wanted)
    out: dict[str, Any] = {}
    for source in wanted:
        state = source_state(source, health_scope(source, measured_at), fallback_to_any_scope=True)
        label = _status_label(state, measured_at, stale_after_hours())
        last_success = _parse_iso((state or {}).get("last_success_at", "") or "")
        last_attempt = _parse_iso((state or {}).get("last_attempt_at", "") or "")
        out[source] = {
            "status_label": label,
            "fetch_status": (state or {}).get("last_attempt_status") or "missing",
            "last_attempt_at": (state or {}).get("last_attempt_at", ""),
            "last_attempt_age_hours": round((measured_at - last_attempt).total_seconds() / 3600.0, 1)
            if last_attempt
            else None,
            "last_success_at": (state or {}).get("last_success_at", ""),
            "last_success_age_hours": round((measured_at - last_success).total_seconds() / 3600.0, 1)
            if last_success
            else None,
            "last_error_class": (state or {}).get("last_error_class", ""),
            "cursor": (state or {}).get("cursor", ""),
            "observation": observations.get(source, {"latest": "", "age_days": None, "count": 0}),
            "recent_runs": history(source=source, limit=limit),
        }
    return {
        "generated_at": iso(measured_at),
        "instrumented_sources": list(wanted),
        "max_age_hours": stale_after_hours(),
        "sources": out,
        "run_history": history(limit=max(10, limit * 3)),
    }


# ── Fetch retries / error classification ────────────────────────────────────


def classify_exception(exc: BaseException) -> SourceFetchError:
    if isinstance(exc, SourceFetchError):
        return exc
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return SourceFetchError("timeout", str(exc)[:300] or name)
    if isinstance(exc, (ConnectionError, OSError)):
        return SourceFetchError("network", str(exc)[:300] or name)
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return SourceFetchError("parse", str(exc)[:300] or name)
    return SourceFetchError("unknown", f"{type(exc).__name__}: {exc}"[:300])


def classify_result(result: Mapping[str, Any]) -> SourceFetchError | None:
    """Turn an adapter result (``{"ok": False, ...}``) into a classified error."""
    if result.get("ok") is not False:
        return None
    status_code = str(result.get("status_code") or "")
    error_class = str(result.get("error_class") or "")
    detail = str(result.get("error") or result.get("detail") or "upstream fetch failed")[:300]
    if not error_class:
        if status_code == "429":
            error_class = "rate_limit"
        elif status_code.startswith("5"):
            error_class = "server"
        elif status_code.startswith("4"):
            error_class = "client"
        else:
            error_class = "unknown"
    return SourceFetchError(
        error_class,
        detail,
        upstream_status=status_code,
        retry_after=_as_float(result.get("retry_after")),
    )


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def call_with_retries(
    fetch: Callable[[], Mapping[str, Any]],
    *,
    attempts: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, SourceFetchError], None] | None = None,
) -> tuple[Mapping[str, Any], int]:
    """Run ``fetch`` with bounded retries/backoff for retryable failures.

    Returns ``(result, attempts_used)``; raises ``SourceFetchError`` after the
    final attempt (with ``attempts`` set) or immediately for a permanent error.
    """
    total = attempts if attempts is not None else max_fetch_attempts()
    delay = backoff_base_seconds()
    last_error: SourceFetchError | None = None
    for attempt in range(1, total + 1):
        try:
            result = fetch()
        except BaseException as exc:  # noqa: BLE001 — classified below
            error = classify_exception(exc)
        else:
            error = classify_result(result)
            if error is None:
                return result, attempt
        error.attempts = attempt
        last_error = error
        if not error.retryable or attempt >= total:
            raise error
        if on_retry is not None:
            on_retry(attempt, error)
        wait = error.retry_after if error.retry_after is not None else delay
        sleep(max(0.0, wait))
        delay = max(delay * 2, 0.1)
    raise last_error or SourceFetchError("unknown", "retry loop ended without a result")


def payload_sha256(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
