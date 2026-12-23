#!/usr/bin/env python3
"""
scripts/ingest_tables.py — read the tables of recent report PDFs into the corpus DB.

Takes the newest reports of the last --days days whose tables were not read yet,
downloads each PDF, reads its tables with reliefweb_api/pdf_tables.py and stores them in
report_tables. No model is used. PDFs are never stored: they are read in a child process
that has a time and memory limit and is started without the environment of this one.

A growing --days therefore works as a backfill, and a killed run continues where it
stopped. Every run is recorded in the source run ledger (source reliefweb_tables).

Usage:
    python scripts/ingest_tables.py                       # TABLES_DAYS, TABLES_MAX_REPORTS
    python scripts/ingest_tables.py --days 30 --max-reports 500
    python scripts/ingest_tables.py --status

Exit code 1 only when the run ledger records the run as failed.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import resource
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from datasources import source_runs
from reliefweb_api import table_store
from reliefweb_api.db_manager import DatabaseManager
from reliefweb_api.ingest_pipeline import select_pdf_file
from reliefweb_api.reliefweb_config import PDF_SIZE_LIMIT
from scripts.backfill_chunk_pages import MAX_BATCH, download_pdf, fetch_pdf_files

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ingest_tables")

SOURCE_KEY = "reliefweb_tables"
SCOPE = "ingest"
READER = PROJECT_ROOT / "reliefweb_api" / "pdf_tables.py"
LEASE_TTL_S = 1800  # longer than one report can take, with every retry of its download
READ_TIMEOUT_S = 300
READ_CPU_S = 240
READ_MEMORY_BYTES = 1_500_000_000
UNREADABLE_EXIT = 2
# So many failures in a row mean that ReliefWeb or this host has a problem, not the reports.
MAX_FAILURES_IN_A_ROW = 5


class UnreadablePdf(ValueError):
    """The file is not a PDF that can be opened."""


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        log.warning("ignoring invalid %s", name)
        return default


def _limit_child() -> None:
    os.nice(10)
    resource.setrlimit(resource.RLIMIT_AS, (READ_MEMORY_BYTES, READ_MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (READ_CPU_S, READ_CPU_S))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def read_tables(pdf: bytes) -> dict:
    """Tables of a PDF, read in a limited child process."""
    done = subprocess.run(
        [sys.executable, "-I", str(READER)],
        input=pdf,
        capture_output=True,
        timeout=READ_TIMEOUT_S,
        env={"PATH": os.defpath},
        preexec_fn=_limit_child,
        check=False,
    )
    if done.returncode == UNREADABLE_EXIT:
        raise UnreadablePdf
    if done.returncode != 0:
        reason = done.stderr.decode("utf-8", "replace").strip().rsplit("\n", 1)[-1][:200]
        raise RuntimeError(f"table reader stopped with exit code {done.returncode}: {reason}")
    return json.loads(done.stdout)


def _process_report(report_id: int, files: list[dict], *, sleep, sleep_s: float) -> tuple[str, dict | None]:
    """(scan status, reader result) of one report; raises when it should be tried again."""
    pdf = select_pdf_file(files)
    if pdf is None or not pdf.get("url"):
        return table_store.NO_PDF, None
    if int(pdf.get("filesize") or 0) > PDF_SIZE_LIMIT:
        return table_store.TOO_LARGE, None
    content = download_pdf(pdf["url"])
    sleep(sleep_s)
    try:
        return table_store.READ, read_tables(content)
    except UnreadablePdf:
        log.warning("report %s: unreadable PDF", report_id)
        return table_store.UNREADABLE, None


def run_ingest(db_path: str, *, days: int, max_reports: int, sleep_s: float = 1.5, sleep=time.sleep) -> dict:
    """Read the tables of up to max_reports reports and record the run in the ledger."""
    now = datetime.now(UTC)
    since = (now - timedelta(days=days)).date().isoformat()
    DatabaseManager(db_path)  # creates the tables on an existing DB

    begin = source_runs.begin_run(SOURCE_KEY, SCOPE, now.strftime("%Y-%m-%dT%H"), ttl_seconds=LEASE_TTL_S)
    if begin.get("status") != source_runs.STATUS_RUNNING:
        log.warning("table ingest already running: %s", begin.get("holder"))
        return {"status": begin.get("status"), "examined": 0}

    counters = {"examined": 0, "read": 0, "tables": 0, "rejected": 0, "failed": 0}
    remaining: int | None = None  # unknown when the run stops early
    error: Exception | None = None
    last_failure: Exception | None = None
    in_a_row = 0
    try:
        due = table_store.due_reports(db_path, since, max_reports)
        for start in range(0, len(due), MAX_BATCH):
            batch = due[start : start + MAX_BATCH]
            files = fetch_pdf_files(batch)
            for report_id in batch:
                counters["examined"] += 1
                try:
                    if report_id not in files:
                        raise LookupError("report missing from the ReliefWeb answer")
                    status, result = _process_report(report_id, files[report_id], sleep=sleep, sleep_s=sleep_s)
                    counters["tables"] += table_store.save_scan(db_path, report_id, status, result)
                except sqlite3.OperationalError:
                    raise  # the DB is locked or full: no report can be saved
                except Exception as exc:  # noqa: BLE001 — one report must not stop the run
                    last_failure = exc
                    counters["failed"] += 1
                    in_a_row += 1
                    # The message of a timeout repeats the whole command; its type says enough.
                    log.warning("report %s: %s: %s", report_id, type(exc).__name__, str(exc)[:200])
                    table_store.save_scan(db_path, report_id, table_store.FAILED)
                    if in_a_row >= MAX_FAILURES_IN_A_ROW:
                        raise
                else:
                    in_a_row = 0
                    counters["read"] += status == table_store.READ
                    counters["rejected"] += sum(((result or {}).get("rejected") or {}).values())
                source_runs.renew_lease(SOURCE_KEY, SCOPE, owner=begin["owner"], ttl_seconds=LEASE_TTL_S)
        remaining = table_store.count_due(db_path, since)
    except Exception as exc:  # noqa: BLE001 — recorded in the ledger below
        error = exc
        log.error("table ingest stopped: %s", type(exc).__name__)

    if error is not None:
        status = source_runs.STATUS_FAILED
    elif counters["failed"]:
        status = source_runs.STATUS_PARTIAL if counters["failed"] < counters["examined"] else source_runs.STATUS_FAILED
    else:
        status = source_runs.STATUS_OK if counters["examined"] else source_runs.STATUS_EMPTY
    cause = error or last_failure
    source_runs.finish_run(
        begin["run_key"],
        begin["attempt"],
        status,
        error_class=source_runs.classify_exception(cause).error_class if cause else "",
        error_detail=json.dumps({**counters, "remaining": remaining}, sort_keys=True),
        accepted=counters["tables"],
    )
    return {"status": status, "since": since, **counters, "remaining": remaining}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(config.DB_PATH), help="corpus SQLite DB (default: config.DB_PATH)")
    parser.add_argument("--days", type=int, default=_env_int("TABLES_DAYS", 7), help="reports of the last N days")
    parser.add_argument("--max-reports", type=int, default=_env_int("TABLES_MAX_REPORTS", 100))
    parser.add_argument("--sleep", type=float, default=1.5, help="seconds between PDF downloads")
    parser.add_argument("--status", action="store_true", help="print counts and exit")
    args = parser.parse_args(argv)

    if args.status:
        DatabaseManager(args.db)
        print(json.dumps(table_store.summary(args.db), indent=2, sort_keys=True))
        return 0
    result = run_ingest(args.db, days=max(1, args.days), max_reports=max(1, args.max_reports), sleep_s=args.sleep)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] == source_runs.STATUS_FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
