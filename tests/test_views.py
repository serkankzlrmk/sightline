"""
Tests for curated views/indexes and the corpus prepare task (roadmap Phase 1/2).

Consumers must be able to read named views without touching raw tables; the
prepare script must be idempotent and its --check mode must gate CI/ops.
"""

import sqlite3
import subprocess
import sys

import pytest

from sightline_read import views

SCHEMA = """
CREATE TABLE reports (
    report_id INTEGER PRIMARY KEY, title TEXT NOT NULL, date TEXT, source TEXT, url TEXT,
    countries TEXT, themes TEXT, format_type TEXT, language TEXT,
    has_pdf INTEGER DEFAULT 0, has_content INTEGER DEFAULT 0, pdf_pages INTEGER DEFAULT 0,
    total_chunks INTEGER DEFAULT 0, ingested_at TEXT NOT NULL
);
CREATE TABLE chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL, chunk_index INTEGER NOT NULL,
    source_type TEXT NOT NULL, content TEXT NOT NULL, char_count INTEGER,
    UNIQUE (report_id, chunk_index)
);
"""


@pytest.fixture()
def corpus_db(tmp_path):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    rows = [
        (
            1,
            "Sudan update",
            "2026-11-20",
            "OCHA",
            "https://rw.test/1",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            0,
            1,
            0,
            2,
            "2026-11-21T00:00:00",
        ),
        (
            2,
            "Sudan displacement",
            "2026-11-10",
            "UNHCR",
            "https://rw.test/2",
            '["Sudan"]',
            '["Displacement"]',
            "PDF",
            "English",
            1,
            1,
            12,
            1,
            "2026-11-11T00:00:00",
        ),
        (
            3,
            "Yemen food",
            "2026-10-05",
            "ACAPS",
            "",
            '["Yemen"]',
            '["Food"]',
            "HTML",
            "English",
            0,
            0,
            0,
            0,
            "2026-10-06T00:00:00",
        ),
    ]
    conn.executemany(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.executemany(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)",
        [(1, 0, "html", "a" * 100, 100), (1, 1, "html", "b" * 50, 50), (2, 0, "pdf", "c" * 30, 30)],
    )
    conn.commit()
    yield path, conn
    conn.close()


def test_prepare_creates_views_and_indexes(corpus_db):
    _path, conn = corpus_db
    result = views.prepare(conn)
    for name in views.view_names():
        assert name in result["views"], result
    assert "idx_reports_date_source" in result["indexes"]
    assert result["missing_views"] == [] and result["missing_indexes"] == []


def test_prepare_is_idempotent(corpus_db):
    _path, conn = corpus_db
    first = views.prepare(conn)
    second = views.prepare(conn)
    assert first["views"] == second["views"]
    assert second["missing_views"] == []


def test_dashboard_view_exposes_flags(corpus_db):
    _path, conn = corpus_db
    views.prepare(conn)
    rows = conn.execute("SELECT * FROM v_reports_dashboard ORDER BY report_id").fetchall()
    assert len(rows) == 3
    yemen = rows[2]
    assert yemen["publisher"] == "ACAPS"
    assert yemen["missing_url"] == 1
    assert yemen["has_content"] == 0


def test_publisher_stats_view(corpus_db):
    _path, conn = corpus_db
    views.prepare(conn)
    stats = {r["publisher"]: r for r in conn.execute("SELECT * FROM v_publisher_stats").fetchall()}
    assert stats["OCHA"]["reports"] == 1
    assert stats["OCHA"]["with_content"] == 1
    assert stats["OCHA"]["latest_report"] == "2026-11-20"


def test_corpus_monthly_view(corpus_db):
    _path, conn = corpus_db
    views.prepare(conn)
    months = {
        (r["month"], r["publisher"]): r["reports"] for r in conn.execute("SELECT * FROM v_corpus_monthly").fetchall()
    }
    assert months[("2026-11", "OCHA")] == 1
    assert months[("2026-10", "ACAPS")] == 1


def test_chunk_coverage_view(corpus_db):
    _path, conn = corpus_db
    views.prepare(conn)
    rows = {r["report_id"]: r for r in conn.execute("SELECT * FROM v_chunk_coverage").fetchall()}
    assert rows[1]["chunks"] == 2
    assert rows[1]["characters"] == 150
    assert rows[3]["chunks"] == 0  # report without chunks still appears


def test_missing_objects_reports_gaps(corpus_db):
    _path, conn = corpus_db
    missing = views.missing_objects(conn)
    assert set(missing["missing_views"]) == set(views.view_names())
    views.prepare(conn)
    assert views.missing_objects(conn) == {"missing_views": [], "missing_indexes": []}


def test_prepare_script_check_mode(corpus_db):
    path, _conn = corpus_db
    before = subprocess.run(
        [sys.executable, "scripts/prepare_corpus.py", "--check", "--db", str(path)],
        capture_output=True,
        text=True,
    )
    assert before.returncode == 1
    apply = subprocess.run(
        [sys.executable, "scripts/prepare_corpus.py", "--db", str(path)],
        capture_output=True,
        text=True,
    )
    assert apply.returncode == 0, apply.stderr
    after = subprocess.run(
        [sys.executable, "scripts/prepare_corpus.py", "--check", "--db", str(path)],
        capture_output=True,
        text=True,
    )
    assert after.returncode == 0, after.stdout


def test_quality_gate_flags_missing_views(corpus_db, tmp_path, monkeypatch):
    path, _conn = corpus_db
    from datasources import indicators, quality

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()

    report = quality.report(db_path=str(path))
    assert "curated_views_present" in report["failed"]

    conn = sqlite3.connect(path)
    views.prepare(conn)
    from sightline_read import corpus

    corpus.rebuild(conn)
    conn.close()
    report = quality.report(db_path=str(path))
    assert "curated_views_present" not in report["failed"]
    indicators.reset_schema_cache()
