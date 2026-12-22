#!/usr/bin/env python3
"""
scripts/backfill_chunk_pages.py — one-off backfill of PDF page ranges on chunks.

Chunks ingested before the page columns existed have page_start / page_end NULL.
This script re-downloads the PDF of each such report from ReliefWeb, extracts the
text per page, and checks that the stored PDF chunks are exactly what the ingest
would have produced (same chunk count, same body text after the "[REPORT: ...]"
header). A newer pypdf can place spaces and line breaks differently, which also
shifts the chunk borders; such a report is accepted when the stored chunks cover
the whole extracted text in order once whitespace is ignored. Only then are
page_start / page_end written. Chunk content, ids and the
FTS index are never changed: the chunks_au trigger is column-scoped, so a
page-only UPDATE does not touch the index.

Reports are processed newest first. The position is stored in ingest_state
(key chunk_pages_backfill_cursor), so a killed or redeployed run resumes where it
stopped. Every run is recorded in the source run ledger (source reliefweb_pages).

Usage:
    python scripts/backfill_chunk_pages.py --status
    python scripts/backfill_chunk_pages.py --dry-run --max-reports 200
    python scripts/backfill_chunk_pages.py --max-reports 3000
    python scripts/backfill_chunk_pages.py --from-start   # forget the cursor

Exit code 1 only when the run ledger records the run as failed.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
from bisect import bisect_right
from datetime import UTC, date, datetime

import config
from datasources import budget, source_runs
from reliefweb_api.db_manager import CHUNK_OVERLAP, CHUNK_SIZE, DatabaseManager, chunk_pdf_pages
from reliefweb_api.ingest_pipeline import _extract_pdf_pages_from_bytes, select_pdf_file
from reliefweb_api.ingest_state import IngestState
from reliefweb_api.reliefweb_config import (
    API_TIMEOUT_LONG,
    PDF_DOWNLOAD_TIMEOUT,
    PDF_SIZE_LIMIT,
    RELIEFWEB_APPNAME,
    RELIEFWEB_REPORTS_API,
    _ssl_verify,
)
from reliefweb_api.reliefweb_utils import retry_request
from sightline_read import corpus

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("backfill_chunk_pages")

SOURCE_KEY = "reliefweb_pages"
SCOPE_BACKFILL = "backfill"
SCOPE_DRY = "backfill-dry-run"
CURSOR_KEY = "chunk_pages_backfill_cursor"
MAX_BATCH = 100  # ReliefWeb API limit for one filtered request

# Ingest header written by build_chunk_with_header(): "[REPORT: ... ]\n" before the body.
HEADER_RE = re.compile(r"\[REPORT: [^\n]*\| TYPE: PDF\]\n")


class _ReportChanged(Exception):
    """Raised inside the write transaction to roll back a partially matched report."""


_CANDIDATE_WHERE = """
    r.has_pdf = 1 AND r.url LIKE 'http%'
    AND (? IS NULL OR r.report_id < ?)
    AND (? IS NULL OR substr(r.date, 1, 10) >= ?)
    AND EXISTS (
        SELECT 1 FROM chunks c
        WHERE c.report_id = r.report_id AND c.source_type = 'pdf' AND c.page_start IS NULL
    )
"""
CANDIDATE_SQL = f"SELECT r.report_id FROM reports r WHERE {_CANDIDATE_WHERE} ORDER BY r.report_id DESC LIMIT ?"
REMAINING_SQL = f"SELECT COUNT(*) FROM reports r WHERE {_CANDIDATE_WHERE}"


def today_window() -> str:
    return datetime.now(UTC).date().isoformat()


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _has_fts(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'").fetchone() is not None
    )


# ── Network seams (monkeypatched in tests) ──────────────────────────────────


def fetch_pdf_files(report_ids: list[int]) -> dict[int, list[dict]]:
    """Return {report_id: file entries} for a batch, with one filtered API request."""
    body = {
        "filter": {"field": "id", "value": list(report_ids)},
        "fields": {"include": ["file"]},
        "limit": len(report_ids),
    }
    url = f"{RELIEFWEB_REPORTS_API}?appname={RELIEFWEB_APPNAME}"
    with budget.lane("sync"):
        response = retry_request("post", url, json=body, timeout=API_TIMEOUT_LONG, verify=_ssl_verify())
    response.raise_for_status()
    files: dict[int, list[dict]] = {}
    for item in response.json().get("data") or []:
        try:
            report_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        files[report_id] = (item.get("fields") or {}).get("file") or []
    return files


def download_pdf(url: str) -> bytes:
    response = retry_request("get", url, timeout=PDF_DOWNLOAD_TIMEOUT, verify=_ssl_verify())
    response.raise_for_status()
    return response.content


# ── Matching ────────────────────────────────────────────────────────────────


def _plan_updates(conn: sqlite3.Connection, report_id: int, pieces: list[dict]) -> tuple[str, list[tuple]]:
    """Compare stored PDF chunks with the freshly extracted pieces.

    Returns (reason, updates). An empty reason means every stored chunk is the
    expected header plus the piece's text, in the same order and count; updates
    then holds (chunk_id, page_start, page_end, stored_content) per chunk.
    """
    rows = conn.execute(
        "SELECT id, content FROM chunks WHERE report_id = ? AND source_type = 'pdf' ORDER BY chunk_index",
        (report_id,),
    ).fetchall()
    if not rows:
        return "no_pdf_chunks", []
    if len(rows) != len(pieces):
        return "chunk_count", []
    updates = []
    for row, piece in zip(rows, pieces, strict=True):
        stored = row["content"] or ""
        body = piece["text"]
        if not stored.endswith(body):
            return "content", []
        if not HEADER_RE.fullmatch(stored[: len(stored) - len(body)]):
            return "header", []
        updates.append((row["id"], piece["page_start"], piece["page_end"], stored))
    return "", updates


def _compact(text: str) -> str:
    return "".join(text.split())


def _plan_updates_ignoring_whitespace(
    conn: sqlite3.Connection, report_id: int, pages: list[tuple[int, str]]
) -> tuple[str, list[tuple]]:
    """Locate the stored PDF chunks in the extracted text with all whitespace removed.

    The chunks must cover the text from its first to its last character: each one starts
    inside (or right after) the previous one and extends past or up to its end. Anything
    else, such as a changed, missing or reordered word, is a mismatch. Same return value
    as _plan_updates().
    """
    numbers: list[int] = []
    starts: list[int] = []
    parts: list[str] = []
    length = 0
    for number, page_text in pages:
        compact = _compact(page_text)
        if compact:
            numbers.append(number)
            starts.append(length)
            parts.append(compact)
            length += len(compact)
    text = "".join(parts)

    rows = conn.execute(
        "SELECT id, content FROM chunks WHERE report_id = ? AND source_type = 'pdf' ORDER BY chunk_index",
        (report_id,),
    ).fetchall()
    updates = []
    prev_start, prev_end, expected = 0, 0, 0
    for index, row in enumerate(rows):
        stored = row["content"] or ""
        header = HEADER_RE.match(stored)
        if header is None:
            return "header", []
        body = stored[header.end() :]
        compact = _compact(body)
        if not compact:
            return f"empty chunk {index + 1}/{len(rows)}", []
        # Repetitive text (dot leaders, table rules) can fit at several places in the
        # overlap: take the one nearest to where the chunker starts the next chunk.
        candidates = []
        at = text.find(compact, prev_start, prev_end + len(compact))
        while at != -1:
            candidates.append(at)
            at = text.find(compact, at + 1, prev_end + len(compact))
        candidates = [c for c in candidates if c + len(compact) >= prev_end]
        if not candidates:
            return f"content at chunk {index + 1}/{len(rows)}", []
        start = min(candidates, key=lambda c: (abs(c - expected), c))
        end = start + len(compact)
        page_start = numbers[bisect_right(starts, start) - 1]
        page_end = numbers[bisect_right(starts, end - 1) - 1]
        updates.append((row["id"], page_start, page_end, stored))
        prev_start, prev_end = start, end
        expected = end - len(_compact(body[-CHUNK_OVERLAP:]))
    if not updates:
        return "no_pdf_chunks", []
    if prev_end != length:
        return "stored text ends before the PDF text", []
    return "", updates


def _process_report(
    conn: sqlite3.Connection,
    report_id: int,
    file_items: list[dict] | None,
    *,
    dry_run: bool,
    sleep,
    sleep_s: float,
) -> tuple[str, int, bool]:
    """Return (outcome, chunks, downloaded) for one report.

    Outcome is "updated" (or "would_update" in dry-run), "no_pdf_upstream",
    "too_large", "extract_empty" or "mismatch".
    """
    pdf = select_pdf_file(file_items or [])
    if pdf is None or not pdf.get("url"):
        return "no_pdf_upstream", 0, False
    if int(pdf.get("filesize") or 0) > PDF_SIZE_LIMIT:
        return "too_large", 0, False
    pdf_bytes = download_pdf(pdf["url"])
    sleep(sleep_s)
    pages, _ = _extract_pdf_pages_from_bytes(pdf_bytes)
    pieces = chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP) if any(text for _, text in pages) else []
    if not pieces:
        return "extract_empty", 0, True
    reason, updates = _plan_updates(conn, report_id, pieces)
    if reason in ("chunk_count", "content", "header"):
        reason, updates = _plan_updates_ignoring_whitespace(conn, report_id, pages)
    if reason:
        log.warning("report %s: page backfill skipped (%s)", report_id, reason)
        return "mismatch", 0, True
    if dry_run:
        return "would_update", len(updates), True
    changed = 0
    try:
        with conn:
            for chunk_id, page_start, page_end, stored in updates:
                cur = conn.execute(
                    "UPDATE chunks SET page_start = ?, page_end = ? WHERE id = ? AND page_start IS NULL AND content = ?",
                    (page_start, page_end, chunk_id, stored),
                )
                changed += cur.rowcount
            if changed != len(updates):
                # The report changed between the comparison and the write: keep it all-or-nothing.
                raise _ReportChanged
    except _ReportChanged:
        log.warning("report %s: page backfill skipped (chunks changed during the run)", report_id)
        return "mismatch", 0, True
    return "updated", changed, True


_OUTCOME_COUNTERS = {
    "updated": "updated_reports",
    "would_update": "updated_reports",
    "no_pdf_upstream": "no_pdf_upstream",
    "too_large": "too_large",
    "extract_empty": "extract_empty",
    "mismatch": "mismatch",
}


def _count_remaining(db_path: str, position: int | None, since: str | None = None) -> int:
    conn = _connect(db_path)
    try:
        return int(conn.execute(REMAINING_SQL, (position, position, since, since)).fetchone()[0])
    finally:
        conn.close()


def _parse_since(value: str) -> str:
    """Validate a YYYY-MM-DD date and return it in that form."""
    return date.fromisoformat(str(value).strip()).isoformat()


# ── Run ─────────────────────────────────────────────────────────────────────


def run_backfill(
    db_path: str,
    *,
    max_reports: int = 500,
    batch_size: int = 50,
    sleep_s: float = 1.5,
    dry_run: bool = False,
    from_start: bool = False,
    since: str | None = None,
    sleep=time.sleep,
) -> dict:
    """Backfill up to max_reports reports and record the run in the ledger.

    since (YYYY-MM-DD) limits the run to reports published on or after that date.
    """
    if since is not None:
        since = _parse_since(since)
    max_reports = max(1, int(max_reports))
    batch_size = max(1, min(int(batch_size), MAX_BATCH))
    scope = SCOPE_DRY if dry_run else SCOPE_BACKFILL

    DatabaseManager(db_path)  # additive migration: chunks.page_start / page_end
    state = IngestState(db_path)
    persisted = state.get(CURSOR_KEY) or None
    position = None if from_start else (int(persisted) if persisted else None)

    begin = source_runs.begin_run(SOURCE_KEY, scope, today_window())
    if begin.get("status") != source_runs.STATUS_RUNNING:
        log.warning("page backfill already running: %s", begin.get("holder"))
        return {"status": begin.get("status"), "scope": scope, "examined": 0}
    if from_start and not dry_run:
        state.set(CURSOR_KEY, "")

    counters = {
        "examined": 0,
        "downloaded": 0,
        "updated_reports": 0,
        "updated_chunks": 0,
        "mismatch": 0,
        "no_pdf_upstream": 0,
        "too_large": 0,
        "extract_empty": 0,
        "fetch_errors": 0,
    }
    error: BaseException | None = None
    last_fetch_error: BaseException | None = None
    try:
        if not dry_run:
            conn = _connect(db_path)
            try:
                if _has_fts(conn):
                    corpus.ensure_fts_update_trigger(conn)
                    if not corpus.fts_update_trigger_scoped(conn):
                        raise RuntimeError("chunks_au trigger is not column-scoped; refusing to backfill")
            finally:
                conn.close()

        while counters["examined"] < max_reports:
            want = min(batch_size, max_reports - counters["examined"])
            conn = _connect(db_path)
            try:
                ids = [
                    int(row[0])
                    for row in conn.execute(CANDIDATE_SQL, (position, position, since, since, want)).fetchall()
                ]
            finally:
                conn.close()
            if not ids:
                break

            files = fetch_pdf_files(ids)
            conn = _connect(db_path)
            try:
                for report_id in ids:
                    counters["examined"] += 1
                    try:
                        outcome, chunks, downloaded = _process_report(
                            conn,
                            report_id,
                            files.get(report_id),
                            dry_run=dry_run,
                            sleep=sleep,
                            sleep_s=sleep_s,
                        )
                    except Exception as exc:  # noqa: BLE001 — one report must not stop the run
                        counters["fetch_errors"] += 1
                        last_fetch_error = exc
                        log.warning("report %s: page backfill failed: %s", report_id, exc)
                    else:
                        counters[_OUTCOME_COUNTERS[outcome]] += 1
                        counters["updated_chunks"] += chunks
                        counters["downloaded"] += int(downloaded)
                    position = report_id
                    if not dry_run:
                        state.set(CURSOR_KEY, str(report_id))
            finally:
                conn.close()
            try:
                source_runs.renew_lease(SOURCE_KEY, scope, owner=begin["owner"])
            except Exception as exc:  # noqa: BLE001 — the lease is advisory for a one-off run
                log.warning("lease renewal failed: %s", exc)
    except Exception as exc:  # noqa: BLE001 — recorded in the ledger below
        error = exc
        log.error("page backfill stopped: %s", exc)

    remaining = _count_remaining(db_path, position, since)
    if error is not None:
        status, error_class, detail = (
            source_runs.STATUS_FAILED,
            source_runs.classify_exception(error).error_class,
            str(error),
        )
    elif counters["examined"] == 0:
        status, error_class, detail = source_runs.STATUS_EMPTY, "", ""
    elif counters["fetch_errors"] and not counters["downloaded"]:
        status = source_runs.STATUS_FAILED
        error_class = source_runs.classify_exception(last_fetch_error).error_class if last_fetch_error else "unknown"
        detail = "no PDF could be downloaded"
    elif counters["fetch_errors"]:
        status, error_class, detail = source_runs.STATUS_PARTIAL, "", "some PDF downloads failed"
    else:
        status, error_class, detail = source_runs.STATUS_OK, "", ""

    counters_text = json.dumps(counters, sort_keys=True)
    source_runs.finish_run(
        begin["run_key"],
        begin["attempt"],
        status,
        error_class=error_class,
        error_detail=(f"{detail} | {counters_text}" if detail else counters_text)[:500],
        accepted=counters["updated_chunks"],
    )
    return {
        "status": status,
        "scope": scope,
        "dry_run": dry_run,
        "since": since or "",
        **counters,
        "remaining": remaining,
        "cursor": str(position) if position is not None else "",
    }


def pdf_status(db_path: str) -> dict:
    """Counts of PDF chunks with and without pages (read-only apart from the migration)."""
    DatabaseManager(db_path)
    conn = _connect(db_path)
    try:
        chunks = conn.execute(
            "SELECT COUNT(*) AS total, COUNT(page_start) AS with_pages FROM chunks WHERE source_type = 'pdf'"
        ).fetchone()
        reports = conn.execute("SELECT COUNT(*) FROM reports WHERE has_pdf = 1").fetchone()[0]
        candidates = conn.execute(REMAINING_SQL, (None, None, None, None)).fetchone()[0]
    finally:
        conn.close()
    cursor = IngestState(db_path).get(CURSOR_KEY) or ""
    return {
        "pdf_reports": int(reports),
        "pdf_reports_candidates": int(candidates),
        "pdf_chunks": int(chunks["total"]),
        "pdf_chunks_with_pages": int(chunks["with_pages"]),
        "pdf_chunks_without_pages": int(chunks["total"] - chunks["with_pages"]),
        "cursor": cursor,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(config.DB_PATH), help="corpus SQLite DB (default: config.DB_PATH)")
    parser.add_argument("--max-reports", type=int, default=500, help="reports to examine in this run")
    parser.add_argument("--batch-size", type=int, default=50, help=f"reports per metadata request (max {MAX_BATCH})")
    parser.add_argument("--sleep", type=float, default=1.5, help="seconds between PDF downloads")
    parser.add_argument("--dry-run", action="store_true", help="download and compare, write nothing")
    parser.add_argument("--from-start", action="store_true", help="ignore the saved cursor")
    parser.add_argument("--since", default=None, help="only reports published on or after YYYY-MM-DD")
    parser.add_argument("--status", action="store_true", help="print page coverage and exit")
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(pdf_status(args.db), indent=2, sort_keys=True))
        return 0
    result = run_backfill(
        args.db,
        max_reports=args.max_reports,
        batch_size=args.batch_size,
        sleep_s=args.sleep,
        dry_run=args.dry_run,
        from_start=args.from_start,
        since=args.since,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result["status"] == source_runs.STATUS_FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
