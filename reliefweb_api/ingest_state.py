"""Durable state for the ReliefWeb corpus ingest (scripts/daily_ingest.py).

Two small tables in the corpus SQLite database (same file as ``reports``):

``ingest_state``
    Key/value rows. ``high_water_mark`` is the end of the last successful
    ``date.created`` window (ISO-8601 UTC). The next run starts from it minus an
    overlap, so a missed or failed run is caught up automatically.
    ``backfill_cursor`` / ``backfill_end`` track the resumable one-time backfill.

``ingest_failures``
    One row per report whose ingest failed. Later runs retry it until it
    succeeds (row deleted) or reaches the attempt limit (``gave_up = 1``; the row
    stays for inspection and can be re-armed with ``reset_gave_up``).

Both tables are created with ``CREATE TABLE IF NOT EXISTS`` on first use: the
migration is additive and needs no manual step.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

HIGH_WATER_KEY = "high_water_mark"
BACKFILL_CURSOR_KEY = "backfill_cursor"
BACKFILL_END_KEY = "backfill_end"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ingest_failures (
    report_id       INTEGER PRIMARY KEY,
    attempts        INTEGER NOT NULL DEFAULT 0,
    first_failed_at TEXT    NOT NULL,
    last_failed_at  TEXT    NOT NULL,
    last_error      TEXT,
    gave_up         INTEGER NOT NULL DEFAULT 0
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def to_iso(value: datetime) -> str:
    """UTC ISO-8601 with an explicit offset, as the ReliefWeb API expects."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class IngestState:
    """Thin wrapper; every call opens and closes its own connection (WAL)."""

    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    # ── key/value ──────────────────────────────────────────────────────────
    def get(self, key: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM ingest_state WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def set(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO ingest_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, _now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    def get_time(self, key: str) -> datetime | None:
        return parse_iso(self.get(key))

    def set_time(self, key: str, value: datetime) -> None:
        self.set(key, to_iso(value))

    # ── per-report failures ────────────────────────────────────────────────
    def record_failure(self, report_id: int, error: str, max_attempts: int, now: datetime | None = None) -> int:
        """Count one more failed attempt; return the new attempt count.

        ``now`` is the ingest run's clock, so the retry interval in
        ``daily_ingest._blocked_ids`` compares timestamps from the same clock.
        """
        now = to_iso(now) if now is not None else _now_iso()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO ingest_failures (report_id, attempts, first_failed_at, last_failed_at, last_error) "
                "VALUES (?, 1, ?, ?, ?) "
                "ON CONFLICT(report_id) DO UPDATE SET attempts = attempts + 1, "
                "last_failed_at = excluded.last_failed_at, last_error = excluded.last_error",
                (int(report_id), now, now, str(error)[:500]),
            )
            conn.execute(
                "UPDATE ingest_failures SET gave_up = 1 WHERE report_id = ? AND attempts >= ?",
                (int(report_id), int(max_attempts)),
            )
            conn.commit()
            row = conn.execute("SELECT attempts FROM ingest_failures WHERE report_id = ?", (int(report_id),)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def clear_failure(self, report_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM ingest_failures WHERE report_id = ?", (int(report_id),))
            conn.commit()
        finally:
            conn.close()

    def due_retries(self, limit: int = 500) -> list[int]:
        """Failed reports still under the attempt limit, oldest failure first."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT report_id FROM ingest_failures WHERE gave_up = 0 ORDER BY last_failed_at, report_id LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [int(r[0]) for r in rows]
        finally:
            conn.close()

    def failure(self, report_id: int) -> dict | None:
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM ingest_failures WHERE report_id = ?", (int(report_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def failure_counts(self) -> dict:
        conn = self._connect()
        try:
            pending, gave_up = conn.execute(
                "SELECT COALESCE(SUM(gave_up = 0), 0), COALESCE(SUM(gave_up = 1), 0) FROM ingest_failures"
            ).fetchone()
            return {"pending_retries": int(pending), "gave_up": int(gave_up)}
        finally:
            conn.close()

    def reset_gave_up(self) -> int:
        """Re-arm reports that hit the attempt limit (attempts back to 0)."""
        conn = self._connect()
        try:
            cur = conn.execute("UPDATE ingest_failures SET gave_up = 0, attempts = 0 WHERE gave_up = 1")
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
