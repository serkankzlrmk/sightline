"""Table ingest: selection, storage, retries, the limited reader process and the ledger.

ReliefWeb is never contacted: the metadata lookup and the PDF download are monkeypatched.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from reportlab.pdfgen import canvas

from datasources import indicators, source_runs
from reliefweb_api import pdf_tables, table_store
from reliefweb_api.db_manager import DatabaseManager
from scripts import ingest_tables

ROWS = [["Sector", "Target", "Reached"], ["Health", "1,200", "900"], ["Water", "800", "640"], ["Food", "500", "410"]]
TABLE = {"page": 2, "title": "Reach", "header": ROWS[0], "rows": ROWS[1:]}


def _pdf() -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=(595, 842))
    for r, row in enumerate(ROWS):
        for x, text in zip((60, 260, 340), row, strict=True):
            c.drawString(x, 700 - 20 * r, text)
    c.save()
    return buffer.getvalue()


def _day(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).date().isoformat()


def _add(
    db_path: str, report_id: int, *, days_ago: int = 1, has_pdf: bool = True, url: str = "https://x.int/r"
) -> None:
    metadata = {"id": report_id, "title": f"Report {report_id}", "date": {"created": _day(days_ago)}, "url": url}
    DatabaseManager(db_path).insert_report(metadata, [], has_pdf=has_pdf)


def _rows(db_path: str, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "reliefweb.db")
    monkeypatch.setenv("INDICATORS_DB_PATH", str(tmp_path / "indicators.db"))
    indicators.configure(str(tmp_path / "indicators.db"))
    DatabaseManager(path)
    monkeypatch.setattr(
        ingest_tables,
        "fetch_pdf_files",
        lambda ids: {
            i: [{"mimetype": "application/pdf", "url": f"https://x.int/{i}.pdf", "filesize": 10}] for i in ids
        },
    )
    monkeypatch.setattr(ingest_tables, "download_pdf", lambda url: b"pdf")
    monkeypatch.setattr(
        ingest_tables, "read_tables", lambda pdf: {"tables": [TABLE], "rejected": {"why": 2}, "skipped_pages": [4]}
    )
    yield path
    indicators.configure(None)


def _run(path: str, **kwargs) -> dict:
    return ingest_tables.run_ingest(path, **{"days": 7, "max_reports": 10, "sleep": lambda s: None, **kwargs})


def test_recent_reports_are_read_once_newest_first(db, monkeypatch):
    seen = []
    monkeypatch.setattr(ingest_tables, "download_pdf", lambda url: seen.append(url) or b"pdf")
    _add(db, 1)
    _add(db, 2)
    _add(db, 3, days_ago=20)
    _add(db, 4, has_pdf=False)
    _add(db, 5, url="manual://upload")

    first = _run(db)
    assert seen == ["https://x.int/2.pdf", "https://x.int/1.pdf"]
    assert (first["status"], first["read"], first["tables"], first["rejected"], first["remaining"]) == (
        "ok",
        2,
        2,
        4,
        0,
    )
    assert _run(db)["status"] == "empty"
    assert len(seen) == 2

    # A longer window picks up the older report only.
    assert _run(db, days=30)["examined"] == 1
    stored = _rows(db, "SELECT report_id, position, page, title, header, rows, row_count FROM report_tables")
    assert stored[0] == (2, 0, 2, "Reach", json.dumps(ROWS[0]), json.dumps(ROWS[1:]), 3)
    assert _rows(db, "SELECT status, tables, rejected, skipped_pages FROM table_scans WHERE report_id = 2") == [
        ("read", 1, '{"why": 2}', 1)
    ]


def test_run_stops_at_the_report_limit(db):
    for report_id in (1, 2, 3):
        _add(db, report_id)
    result = _run(db, max_reports=2)
    assert (result["examined"], result["remaining"]) == (2, 1)


def test_failed_report_is_tried_again_after_new_ones_and_then_given_up(db, monkeypatch):
    def broken(url):
        raise RuntimeError("download failed")

    _add(db, 9)
    monkeypatch.setattr(ingest_tables, "download_pdf", broken)
    assert _run(db)["status"] == "failed"
    _add(db, 5)
    assert table_store.due_reports(db, _day(7), 10) == [5], "a retry waits for some hours"
    monkeypatch.setattr(table_store, "RETRY_AFTER_H", 0)
    assert table_store.due_reports(db, _day(7), 10) == [5, 9]
    for _ in range(table_store.MAX_ATTEMPTS - 1):
        _run(db)
    assert 9 not in table_store.due_reports(db, _day(7), 10)
    assert _rows(db, "SELECT COUNT(*) FROM report_tables") == [(0,)]


def test_one_bad_report_does_not_stop_the_others(db, monkeypatch):
    def download(url):
        if url.endswith("/2.pdf"):
            raise RuntimeError("download failed")
        return b"pdf"

    for report_id in (1, 2, 3):
        _add(db, report_id)
    monkeypatch.setattr(ingest_tables, "download_pdf", download)
    result = _run(db)
    assert (result["status"], result["read"], result["failed"]) == ("partial", 2, 1)


def test_run_stops_when_every_download_fails(db, monkeypatch):
    def broken(url):
        raise ConnectionError("no route")

    for report_id in range(1, 10):
        _add(db, report_id)
    monkeypatch.setattr(ingest_tables, "download_pdf", broken)
    result = _run(db)
    assert (result["status"], result["examined"]) == ("failed", ingest_tables.MAX_FAILURES_IN_A_ROW)
    assert len(table_store.due_reports(db, _day(7), 10)) == 9 - ingest_tables.MAX_FAILURES_IN_A_ROW


def test_report_missing_from_the_answer_is_a_failure_not_a_missing_pdf(db, monkeypatch):
    _add(db, 1)
    monkeypatch.setattr(ingest_tables, "fetch_pdf_files", lambda ids: {})
    assert _run(db)["status"] == "failed"
    assert _rows(db, "SELECT status FROM table_scans") == [("failed",)]


def test_metadata_outage_fails_the_run_without_using_attempts(db, monkeypatch):
    def broken(ids):
        raise ConnectionError("no route")

    _add(db, 1)
    monkeypatch.setattr(ingest_tables, "fetch_pdf_files", broken)
    result = _run(db)
    assert (result["status"], result["remaining"]) == ("failed", None)
    assert _rows(db, "SELECT COUNT(*) FROM table_scans") == [(0,)]
    assert source_runs.history(ingest_tables.SOURCE_KEY, limit=1)[0]["status"] == "failed"


def test_report_that_cannot_be_saved_does_not_block_the_others(db, monkeypatch):
    good = {"tables": [TABLE], "rejected": {}, "skipped_pages": []}
    unsaveable = {**good, "tables": [{**TABLE, "title": "\ud800"}]}
    monkeypatch.setattr(ingest_tables, "download_pdf", lambda url: url.encode())
    monkeypatch.setattr(ingest_tables, "read_tables", lambda pdf: unsaveable if pdf.endswith(b"/2.pdf") else good)
    _add(db, 1)
    _add(db, 2)
    result = _run(db)
    assert (result["status"], result["read"], result["failed"]) == ("partial", 1, 1)
    assert _rows(db, "SELECT report_id, status FROM table_scans ORDER BY 1") == [(1, "read"), (2, "failed")]


def test_locked_database_stops_the_run(db, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    _add(db, 1)
    _add(db, 2)
    monkeypatch.setattr(table_store, "save_scan", locked)
    result = _run(db)
    assert (result["status"], result["examined"]) == ("failed", 1)


def test_main_prints_the_result_and_the_status(db, capsys):
    _add(db, 1)
    assert ingest_tables.main(["--db", db, "--sleep", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["read"] == 1
    assert ingest_tables.main(["--db", db, "--status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"scans": {"read": 1}, "tables": 1, "reports_with_tables": 1}


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ([], "no_pdf"),
        ([{"mimetype": "application/pdf", "url": "https://x.int/1.pdf", "filesize": 10**9}], "too_large"),
    ],
)
def test_reports_without_a_usable_pdf_are_not_tried_again(db, monkeypatch, files, status):
    _add(db, 1)
    monkeypatch.setattr(ingest_tables, "fetch_pdf_files", lambda ids: {1: files})
    assert _run(db)["status"] == "ok"
    assert _rows(db, "SELECT status FROM table_scans") == [(status,)]
    assert table_store.count_due(db, _day(7)) == 0


def test_new_reader_version_reads_again_and_replaces_the_tables(db, monkeypatch):
    _add(db, 1)
    _run(db)
    monkeypatch.setattr(table_store, "READER_VERSION", 99)
    monkeypatch.setattr(
        ingest_tables,
        "read_tables",
        lambda pdf: {"tables": [{**TABLE, "title": "New"}], "rejected": {}, "skipped_pages": []},
    )
    assert _run(db)["read"] == 1
    assert _rows(db, "SELECT title FROM report_tables") == [("New",)]
    assert _rows(db, "SELECT reader_version, attempts FROM table_scans") == [(99, 1)]


def test_failed_read_keeps_the_earlier_tables(db):
    _add(db, 1)
    _run(db)
    table_store.save_scan(db, 1, table_store.FAILED)
    assert _rows(db, "SELECT COUNT(*) FROM report_tables") == [(1,)]


def test_purge_and_delete_remove_tables_and_scans(db):
    _add(db, 1, days_ago=300)
    _add(db, 2)
    _run(db, days=400)
    manager = DatabaseManager(db)
    manager.purge_old_reports(days=180)
    assert _rows(db, "SELECT report_id FROM report_tables") == [(2,)]
    assert _rows(db, "SELECT report_id FROM table_scans") == [(2,)]
    manager.delete_report(2)
    assert _rows(db, "SELECT COUNT(*) FROM report_tables") == [(0,)]
    assert table_store.save_scan(db, 2, table_store.READ, {"tables": [TABLE]}) == 0
    assert _rows(db, "SELECT COUNT(*) FROM table_scans") == [(0,)]


def test_run_is_recorded_in_the_ledger_and_does_not_overlap(db):
    _add(db, 1)
    window = datetime.now(UTC).strftime("%Y-%m-%dT%H")
    held = source_runs.begin_run(ingest_tables.SOURCE_KEY, ingest_tables.SCOPE, window, owner="other")
    assert _run(db)["status"] == source_runs.STATUS_BLOCKED
    source_runs.finish_run(held["run_key"], held["attempt"], source_runs.STATUS_OK)
    _run(db)
    last = source_runs.history(ingest_tables.SOURCE_KEY, limit=1)[0]
    assert (last["status"], last["accepted"]) == ("ok", 1)


# ── The reader process ──────────────────────────────────────────────────────


def test_reader_process_reads_a_pdf():
    result = ingest_tables.read_tables(_pdf())
    assert [(t["page"], t["header"], t["rows"]) for t in result["tables"]] == [(1, ROWS[0], ROWS[1:])]


def test_reader_process_reports_an_unreadable_file():
    with pytest.raises(ingest_tables.UnreadablePdf):
        ingest_tables.read_tables(b"not a pdf")


def test_reader_process_has_limits_and_no_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "do-not-pass-on")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os, resource\n"
        "print(json.dumps({'env': sorted(os.environ), 'memory': resource.getrlimit(resource.RLIMIT_AS)[0],"
        " 'cpu': resource.getrlimit(resource.RLIMIT_CPU)[0]}))\n"
    )
    monkeypatch.setattr(ingest_tables, "READER", probe)
    seen = ingest_tables.read_tables(b"")
    assert "SECRET_KEY" not in seen["env"]
    assert (seen["memory"], seen["cpu"]) == (ingest_tables.READ_MEMORY_BYTES, ingest_tables.READ_CPU_S)


def test_crashed_reader_process_is_an_error(monkeypatch, tmp_path):
    noisy = tmp_path / "noisy.py"
    noisy.write_text("import sys, os\nsys.stderr.write('first\\nlast line\\n')\nos._exit(7)\n")
    monkeypatch.setattr(ingest_tables, "READER", noisy)
    with pytest.raises(RuntimeError, match="exit code 7: last line"):
        ingest_tables.read_tables(b"")


def test_reader_process_that_hangs_is_stopped(monkeypatch, tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(ingest_tables, "READER", probe)
    monkeypatch.setattr(ingest_tables, "READ_TIMEOUT_S", 0.5)
    with pytest.raises(subprocess.TimeoutExpired):
        ingest_tables.read_tables(b"")


def test_half_characters_are_replaced_before_storage():
    assert pdf_tables._storable("\ud800ealth\0") == "?ealth"
