"""Tests for the one-off chunk page backfill and the column-scoped FTS update trigger.

Network is never touched: the batch metadata lookup (``fetch_pdf_files``), the PDF
download (``download_pdf``) and PDF text extraction are monkeypatched. The corpus
and the run ledger live in tmp_path.
"""

from __future__ import annotations

import re
import sqlite3

import pytest

from datasources import indicators, source_runs
from reliefweb_api.db_manager import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    DatabaseManager,
    build_chunk_with_header,
    chunk_pdf_pages,
)
from reliefweb_api.ingest_state import IngestState
from scripts import backfill_chunk_pages as backfill
from sightline_read import corpus

PDF_URL = "https://reliefweb.int/files/{}.pdf"

PAGES_BY_URL = {
    PDF_URL.format(201): [(1, "First page about floods in Sudan."), (2, "   \n  "), (3, "Third page about cholera.")],
    PDF_URL.format(202): [(1, "Long text. " * 120), (2, "Second page. " * 90)],
    PDF_URL.format(203): [(1, "Report three about shelter needs.")],
}


def _meta(report_id: int) -> dict:
    return {
        "id": report_id,
        "title": f"Report {report_id}",
        "date": {"created": "2026-11-01T00:00:00+00:00"},
        "source": [{"shortname": "OCHA"}],
        "countries": [{"name": "Sudan"}],
        "themes": [],
        "format": [],
        "language": [],
        "url": f"https://reliefweb.int/report/{report_id}",
    }


def _add_report(db_path: str, report_id: int, *, pages_url: str | None = None) -> None:
    """Insert a report the way the pre-page ingest did: PDF chunks without page columns."""
    url = pages_url or PDF_URL.format(report_id)
    pages = PAGES_BY_URL[url]
    metadata = _meta(report_id)
    chunks = []
    if report_id == 201:
        chunks.append({"source_type": "html", "content": build_chunk_with_header("HTML body text.", metadata, "html")})
    for piece in chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP):
        chunks.append({"source_type": "pdf", "content": build_chunk_with_header(piece["text"], metadata, "pdf")})
    DatabaseManager(db_path).insert_report(metadata, chunks, has_pdf=True, pdf_pages=len(pages))


@pytest.fixture
def corpus_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "reliefweb.db")
    indicators_path = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(indicators_path))
    monkeypatch.setenv("SOURCE_RUN_BACKOFF_BASE_SECONDS", "0")
    indicators.configure(str(indicators_path))
    _add_report(db_path, 201)
    _add_report(db_path, 202)
    _add_report(db_path, 203)
    conn = sqlite3.connect(db_path)
    corpus.rebuild(conn)
    conn.close()
    yield db_path
    indicators.configure("")
    indicators.reset_schema_cache()


@pytest.fixture
def network(monkeypatch):
    """Fake the three network/extraction seams and record the calls."""
    calls = {"metadata": [], "download": []}
    failing: set[str] = set()

    def fake_fetch(report_ids):
        calls["metadata"].append(list(report_ids))
        return {
            rid: [{"mimetype": "application/pdf", "url": PDF_URL.format(rid), "filesize": 1000}]
            for rid in report_ids
            if PDF_URL.format(rid) in PAGES_BY_URL
        }

    def fake_download(url):
        calls["download"].append(url)
        if url in failing:
            raise ConnectionError("simulated upstream reset")
        return url.encode()

    def fake_extract(pdf_bytes):
        pages = PAGES_BY_URL[pdf_bytes.decode()]
        return pages, len(pages)

    monkeypatch.setattr(backfill, "fetch_pdf_files", fake_fetch)
    monkeypatch.setattr(backfill, "download_pdf", fake_download)
    monkeypatch.setattr(backfill, "_extract_pdf_pages_from_bytes", fake_extract)
    calls["failing"] = failing
    return calls


def _chunk_rows(db_path: str, report_id: int) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT id, chunk_index, source_type, content, page_start, page_end FROM chunks "
            "WHERE report_id = ? ORDER BY chunk_index",
            (report_id,),
        ).fetchall()
    finally:
        conn.close()


def _run(db_path, **kwargs):
    kwargs.setdefault("sleep", lambda _s: None)
    kwargs.setdefault("sleep_s", 0)
    return backfill.run_backfill(db_path, **kwargs)


# ── Trigger ────────────────────────────────────────────────────────────────


def test_fresh_fts_trigger_is_column_scoped(corpus_db):
    conn = sqlite3.connect(corpus_db)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='chunks_au'").fetchone()[0]
    conn.close()
    assert "UPDATE OF content, report_id, chunk_index" in sql


def test_old_trigger_is_upgraded_and_page_only_update_is_one_change(corpus_db):
    conn = sqlite3.connect(corpus_db)
    conn.executescript(
        """
        DROP TRIGGER chunks_au;
        CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
            DELETE FROM chunks_fts WHERE rowid = old.id;
            INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
            VALUES (new.id, new.content, new.report_id, new.chunk_index);
        END;
        """
    )
    assert corpus.ensure_fts_update_trigger(conn) is True
    assert corpus.fts_update_trigger_scoped(conn) is True
    assert corpus.ensure_fts_update_trigger(conn) is True  # idempotent

    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()[0]
    before = conn.total_changes
    conn.execute("UPDATE chunks SET page_start = 1, page_end = 1 WHERE id = ?", (chunk_id,))
    conn.commit()
    assert conn.total_changes - before == 1
    conn.close()


def test_content_update_still_syncs_fts_after_upgrade(corpus_db):
    conn = sqlite3.connect(corpus_db)
    chunk_id = conn.execute("SELECT id FROM chunks WHERE report_id = 203 LIMIT 1").fetchone()[0]
    conn.execute("UPDATE chunks SET content = 'zebra migration note' WHERE id = ?", (chunk_id,))
    conn.commit()
    hits = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'zebra'").fetchall()
    conn.close()
    assert [row[0] for row in hits] == [chunk_id]


def test_ensure_fts_update_trigger_without_index_is_noop(tmp_path):
    db_path = str(tmp_path / "empty.db")
    DatabaseManager(db_path)
    conn = sqlite3.connect(db_path)
    assert corpus.ensure_fts_update_trigger(conn) is False
    conn.close()


# ── Backfill ───────────────────────────────────────────────────────────────


def test_backfill_sets_pages_and_keeps_content_ids_and_fts(corpus_db, network):
    before = {rid: _chunk_rows(corpus_db, rid) for rid in (201, 202, 203)}
    fts_before = sqlite3.connect(corpus_db).execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]

    result = _run(corpus_db)

    assert result["status"] == "ok"
    assert result["updated_reports"] == 3
    after = {rid: _chunk_rows(corpus_db, rid) for rid in (201, 202, 203)}
    for rid in (201, 202, 203):
        assert [row[:4] for row in after[rid]] == [row[:4] for row in before[rid]]  # id, index, type, content
    # Report 201: whitespace-only page 2 is skipped, the single chunk spans pages 1 and 3.
    pdf_201 = [row for row in after[201] if row[2] == "pdf"]
    assert [(row[4], row[5]) for row in pdf_201] == [(1, 3)]
    assert [(row[4], row[5]) for row in after[201] if row[2] == "html"] == [(None, None)]
    # Report 202 pages match the pure helper output, one entry per chunk.
    expected = chunk_pdf_pages(PAGES_BY_URL[PDF_URL.format(202)], CHUNK_SIZE, CHUNK_OVERLAP)
    assert [(row[4], row[5]) for row in after[202]] == [(p["page_start"], p["page_end"]) for p in expected]

    conn = sqlite3.connect(corpus_db)
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == fts_before
    hits = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'cholera'").fetchall()
    conn.close()
    assert [row[0] for row in hits] == [after[201][1][0]]


def test_backfill_upgrades_old_trigger_before_writing(corpus_db, network):
    conn = sqlite3.connect(corpus_db)
    conn.executescript(
        """
        DROP TRIGGER chunks_au;
        CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
            DELETE FROM chunks_fts WHERE rowid = old.id;
            INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
            VALUES (new.id, new.content, new.report_id, new.chunk_index);
        END;
        """
    )
    conn.commit()
    conn.close()

    result = _run(corpus_db, max_reports=1)

    assert result["status"] == "ok"
    conn = sqlite3.connect(corpus_db)
    assert corpus.fts_update_trigger_scoped(conn) is True
    conn.close()


def test_mismatched_report_is_left_untouched_and_counted(corpus_db, network):
    conn = sqlite3.connect(corpus_db)
    conn.execute("UPDATE chunks SET content = content || ' edited' WHERE report_id = 203")
    conn.commit()
    conn.close()
    before = _chunk_rows(corpus_db, 203)

    result = _run(corpus_db)

    assert result["mismatch"] == 1
    assert result["updated_reports"] == 2
    assert _chunk_rows(corpus_db, 203) == before
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 203))


def test_dry_run_writes_nothing_and_leaves_trigger_and_cursor(corpus_db, network):
    conn = sqlite3.connect(corpus_db)
    conn.executescript(
        """
        DROP TRIGGER chunks_au;
        CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
            DELETE FROM chunks_fts WHERE rowid = old.id;
            INSERT INTO chunks_fts(rowid, content, report_id, chunk_index)
            VALUES (new.id, new.content, new.report_id, new.chunk_index);
        END;
        """
    )
    conn.commit()
    conn.close()

    result = _run(corpus_db, dry_run=True)

    assert result["status"] == "ok"
    assert result["updated_reports"] == 3  # would be updated
    for rid in (201, 202, 203):
        assert all(row[4] is None for row in _chunk_rows(corpus_db, rid) if row[2] == "pdf")
    assert IngestState(corpus_db).get(backfill.CURSOR_KEY) is None
    conn = sqlite3.connect(corpus_db)
    assert corpus.fts_update_trigger_scoped(conn) is False
    conn.close()
    scopes = [row["scope"] for row in source_runs.history(source=backfill.SOURCE_KEY)]
    assert scopes == [backfill.SCOPE_DRY]


def test_resumable_with_max_reports_processes_newest_first(corpus_db, network):
    first = _run(corpus_db, max_reports=1)
    assert first["examined"] == 1
    assert first["remaining"] == 2
    assert IngestState(corpus_db).get(backfill.CURSOR_KEY) == "203"
    assert all(row[4] is not None for row in _chunk_rows(corpus_db, 203) if row[2] == "pdf")
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 202) if row[2] == "pdf")

    second = _run(corpus_db, max_reports=1)
    assert second["examined"] == 1
    assert second["remaining"] == 1
    assert network["metadata"] == [[203], [202]]

    third = _run(corpus_db)
    assert third["remaining"] == 0
    assert third["examined"] == 1
    assert IngestState(corpus_db).get(backfill.CURSOR_KEY) == "201"


def test_rerun_after_completion_is_empty(corpus_db, network):
    _run(corpus_db)
    again = _run(corpus_db)
    assert again["status"] == "empty"
    assert again["examined"] == 0
    assert again["remaining"] == 0
    assert network["metadata"] == [[203, 202, 201]]


def test_from_start_clears_cursor(corpus_db, network):
    _run(corpus_db, max_reports=1)
    assert IngestState(corpus_db).get(backfill.CURSOR_KEY) == "203"
    result = _run(corpus_db, from_start=True, max_reports=1)
    assert result["examined"] == 1
    assert network["metadata"][-1] == [202]


def test_download_error_is_partial_and_run_continues(corpus_db, network):
    network["failing"].add(PDF_URL.format(202))

    result = _run(corpus_db)

    assert result["fetch_errors"] == 1
    assert result["updated_reports"] == 2
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 202) if row[2] == "pdf")
    assert [row["status"] for row in source_runs.history(source=backfill.SOURCE_KEY)][0] == "partial"


def test_all_downloads_failing_is_failed(corpus_db, network):
    for rid in (201, 202, 203):
        network["failing"].add(PDF_URL.format(rid))

    result = _run(corpus_db)

    assert result["status"] == "failed"
    assert result["updated_reports"] == 0
    assert source_runs.history(source=backfill.SOURCE_KEY)[0]["status"] == "failed"


def test_metadata_failure_stops_run_and_keeps_cursor(corpus_db, network, monkeypatch):
    def broken_fetch(report_ids):
        raise ConnectionError("reliefweb down")

    monkeypatch.setattr(backfill, "fetch_pdf_files", broken_fetch)

    result = _run(corpus_db)

    assert result["status"] == "failed"
    assert IngestState(corpus_db).get(backfill.CURSOR_KEY) is None
    assert source_runs.history(source=backfill.SOURCE_KEY)[0]["error_class"] == "network"


def test_blocked_run_writes_nothing(corpus_db, network):
    source_runs.begin_run(backfill.SOURCE_KEY, backfill.SCOPE_BACKFILL, backfill.today_window())

    result = _run(corpus_db)

    assert result["status"] == "blocked"
    assert network["metadata"] == []
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 201) if row[2] == "pdf")


def test_ledger_row_records_counts(corpus_db, network):
    _run(corpus_db)
    latest = source_runs.history(source=backfill.SOURCE_KEY)[0]
    assert latest["scope"] == backfill.SCOPE_BACKFILL
    assert latest["status"] == "ok"
    assert latest["accepted"] == sum(
        1 for rid in (201, 202, 203) for row in _chunk_rows(corpus_db, rid) if row[2] == "pdf"
    )


def test_status_counts_pdf_chunks_with_and_without_pages(corpus_db, network):
    before = backfill.pdf_status(corpus_db)
    assert before["pdf_reports_candidates"] == 3
    assert before["pdf_chunks_without_pages"] == before["pdf_chunks"]
    _run(corpus_db)
    after = backfill.pdf_status(corpus_db)
    assert after["pdf_chunks_without_pages"] == 0
    assert after["pdf_reports_candidates"] == 0


def test_report_changed_during_write_is_rolled_back(corpus_db, network, monkeypatch):
    original = backfill._plan_updates

    def racing_plan(conn, report_id, pieces):
        reason, updates = original(conn, report_id, pieces)
        if report_id == 203 and updates:
            # Simulate a re-ingest between the comparison and the write for the last chunk.
            chunk_id, page_start, page_end, stored = updates[-1]
            updates = [*updates[:-1], (chunk_id, page_start, page_end, stored + " changed")]
        return reason, updates

    monkeypatch.setattr(backfill, "_plan_updates", racing_plan)

    result = _run(corpus_db)

    assert result["mismatch"] == 1
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 203) if row[2] == "pdf")


def _set_date(db_path: str, report_id: int, value: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE reports SET date = ? WHERE report_id = ?", (value, report_id))
    conn.commit()
    conn.close()


def test_since_limits_run_to_recent_reports_then_wider_since_continues(corpus_db, network):
    _set_date(corpus_db, 203, "2026-12-18T09:00:00+00:00")
    _set_date(corpus_db, 202, "2026-11-30T09:00:00+00:00")
    _set_date(corpus_db, 201, "2026-09-01T09:00:00+00:00")

    week = _run(corpus_db, since="2026-12-14")
    assert week["examined"] == 1
    assert week["remaining"] == 0
    assert week["since"] == "2026-12-14"
    assert network["metadata"] == [[203]]
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 202) if row[2] == "pdf")

    month = _run(corpus_db, since="2026-11-21")
    assert month["examined"] == 1
    assert network["metadata"][-1] == [202]
    assert all(row[4] is None for row in _chunk_rows(corpus_db, 201) if row[2] == "pdf")


def test_since_must_be_an_iso_date(corpus_db, network):
    with pytest.raises(ValueError):
        _run(corpus_db, since="last week")
    assert network["metadata"] == []


# ── Extraction that differs in whitespace only ─────────────────────────────


def _store_as_older_extraction(db_path: str, report_id: int, pages: list[tuple[int, str]]) -> None:
    metadata = _meta(report_id)
    chunks = [
        {"source_type": "pdf", "content": build_chunk_with_header(piece["text"], metadata, "pdf")}
        for piece in chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP)
    ]
    DatabaseManager(db_path).insert_report(metadata, chunks, has_pdf=True, pdf_pages=len(pages))


def _numbered_page(page: int, words: int) -> str:
    return " ".join(f"p{page}w{i}." for i in range(words))


NEW_PAGES = [(1, _numbered_page(1, 300)), (2, ""), (3, _numbered_page(3, 40)), (4, _numbered_page(4, 500))]


def _respace(text: str) -> str:
    """The same characters with other spacing, as another pypdf release would return them."""
    return text.replace("7. ", "7.\n").replace("w1", "w 1").replace("3. ", "3.")


def _use_pages(monkeypatch, report_id: int, pages) -> None:
    monkeypatch.setitem(PAGES_BY_URL, PDF_URL.format(report_id), pages)


def test_whitespace_only_differences_still_get_the_right_pages(corpus_db, network, monkeypatch):
    _use_pages(monkeypatch, 204, NEW_PAGES)
    _store_as_older_extraction(corpus_db, 204, [(n, _respace(text)) for n, text in NEW_PAGES])
    before = _chunk_rows(corpus_db, 204)
    result = _run(corpus_db, max_reports=1)
    assert (result["updated_reports"], result["mismatch"]) == (1, 0)
    after = _chunk_rows(corpus_db, 204)
    assert [row[:4] for row in after] == [row[:4] for row in before]
    for row in after:
        mentioned = [int(n) for n in re.findall(r"p(\d)w", row[3])]
        assert row[4] <= min(mentioned) and row[5] >= max(mentioned)
        assert (row[4], row[5]) in {(1, 1), (1, 3), (1, 4), (3, 4), (4, 4)}


@pytest.mark.parametrize(
    "change",
    [
        lambda text: text.replace("p4w250.", "p4w999."),
        lambda text: text.replace("p4w250.", ""),
        lambda text: text + " extra",
        lambda text: text[: len(text) // 2],
    ],
)
def test_changed_text_is_still_a_mismatch(corpus_db, network, monkeypatch, change):
    _use_pages(monkeypatch, 204, NEW_PAGES)
    older = [(n, _respace(text)) for n, text in NEW_PAGES[:-1]] + [(4, change(_respace(NEW_PAGES[-1][1])))]
    _store_as_older_extraction(corpus_db, 204, older)
    result = _run(corpus_db, max_reports=1)
    assert (result["updated_reports"], result["mismatch"]) == (0, 1)
    assert all(row[4] is None and row[5] is None for row in _chunk_rows(corpus_db, 204))


def test_repeated_dot_leaders_do_not_break_the_match(corpus_db, network, monkeypatch):
    contents = "\n".join(f"Section {i} {'.' * 60} {i}" for i in range(40))
    pages = [(1, "." * 1200), (2, contents), (3, "Body text. " * 100)]
    _use_pages(monkeypatch, 204, pages)
    _store_as_older_extraction(corpus_db, 204, [(n, t.replace("." * 30, "." * 30 + " ")) for n, t in pages])
    result = _run(corpus_db, max_reports=1)
    assert (result["updated_reports"], result["mismatch"]) == (1, 0)
