"""Storage of the tables read from report PDFs (``report_tables``, ``table_scans``).

``table_scans`` holds one row per report that was looked at, so a report without tables
is not downloaded again. Statuses:

- ``read``: the PDF was read; ``tables`` says how many tables were stored.
- ``no_pdf``, ``too_large``, ``unreadable``: nothing to read; final.
- ``failed``: download error, crash or timeout; tried up to MAX_ATTEMPTS times, at least
  RETRY_AFTER_H hours apart, so that a short outage does not use up the attempts.

A report read by an older reader version is due again.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from reliefweb_api.pdf_tables import READER_VERSION

MAX_ATTEMPTS = 3
RETRY_AFTER_H = 6

READ = "read"
NO_PDF = "no_pdf"
TOO_LARGE = "too_large"
UNREADABLE = "unreadable"
FAILED = "failed"

_DUE = """
    FROM reports r LEFT JOIN table_scans s ON s.report_id = r.report_id AND s.reader_version = :version
    WHERE r.has_pdf = 1 AND r.url LIKE 'http%'
      AND substr(r.date, 1, 10) >= :since
      AND (s.report_id IS NULL OR (s.status = 'failed' AND s.attempts < :max_attempts AND s.scanned_at <= :retry_before))
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _params(since: str) -> dict:
    return {
        "version": READER_VERSION,
        "since": since,
        "max_attempts": MAX_ATTEMPTS,
        "retry_before": (datetime.now(UTC) - timedelta(hours=RETRY_AFTER_H)).isoformat(timespec="seconds"),
    }


def due_reports(db_path: str, since: str, limit: int) -> list[int]:
    """Reports whose tables were not read yet: untried ones first, each group newest first."""
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT r.report_id {_DUE} ORDER BY s.report_id IS NOT NULL, r.report_id DESC LIMIT :limit",
            {**_params(since), "limit": limit},
        )
        return [int(row[0]) for row in rows]


def count_due(db_path: str, since: str) -> int:
    with closing(_connect(db_path)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) {_DUE}", _params(since)).fetchone()[0])


def save_scan(db_path: str, report_id: int, status: str, result: dict | None = None) -> int:
    """Record one scan and replace the tables of the report; returns the number stored.

    Tables from an earlier read stay in place when this one failed. Nothing is written
    for a report that was purged in the meantime.
    """
    tables = (result or {}).get("tables") or []
    with closing(_connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM reports WHERE report_id = ?", (report_id,)).fetchone():
            return 0
        if status != FAILED:
            conn.execute("DELETE FROM report_tables WHERE report_id = ?", (report_id,))
            conn.executemany(
                "INSERT INTO report_tables (report_id, position, page, title, header, rows, row_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        report_id,
                        position,
                        table["page"],
                        table["title"],
                        json.dumps(table["header"], ensure_ascii=False),
                        json.dumps(table["rows"], ensure_ascii=False),
                        len(table["rows"]),
                    )
                    for position, table in enumerate(tables)
                ],
            )
        conn.execute(
            """
            INSERT INTO table_scans
                (report_id, status, reader_version, attempts, tables, rejected, skipped_pages, scanned_at)
            VALUES (:report_id, :status, :version, 1, :tables, :rejected, :skipped, :now)
            ON CONFLICT(report_id) DO UPDATE SET
                attempts = CASE WHEN reader_version = excluded.reader_version THEN attempts + 1 ELSE 1 END,
                status = excluded.status, reader_version = excluded.reader_version, tables = excluded.tables,
                rejected = excluded.rejected, skipped_pages = excluded.skipped_pages, scanned_at = excluded.scanned_at
            """,
            {
                "report_id": report_id,
                "status": status,
                "version": READER_VERSION,
                "tables": len(tables),
                "rejected": json.dumps((result or {}).get("rejected") or {}, sort_keys=True),
                "skipped": len((result or {}).get("skipped_pages") or []),
                "now": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        )
    return len(tables)


def summary(db_path: str) -> dict:
    """Scan and table counts for ``ingest_tables.py --status``."""
    with closing(_connect(db_path)) as conn:
        scans = {row[0]: row[1] for row in conn.execute("SELECT status, COUNT(*) FROM table_scans GROUP BY status")}
        tables, reports = conn.execute("SELECT COUNT(*), COUNT(DISTINCT report_id) FROM report_tables").fetchone()
    return {"scans": scans, "tables": int(tables), "reports_with_tables": int(reports)}
