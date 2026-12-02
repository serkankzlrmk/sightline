"""
Tests for the data-quality gates (datasources/quality.py).

Fixtures simulate a healthy corpus, a stale corpus, a missing index and a
corrupt/chunk-less corpus; thresholds are exercised through env overrides.
"""

import json
import sqlite3
from datetime import date, timedelta

import pytest

from datasources import quality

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


def _make_corpus(
    tmp_path,
    *,
    reports=30,
    publishers=22,
    fresh_days=1,
    with_chunks=True,
    with_index=True,
    content_ratio=1.0,
    dup_titles=0,
):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    published = (date.today() - timedelta(days=fresh_days)).isoformat()
    for i in range(reports):
        title = "Duplicate report" if i < dup_titles else f"Report {i}"
        has_content = 1 if i < int(reports * content_ratio) else 0
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
            "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                i,
                title,
                published,
                f"Org {i % publishers}",
                f"https://rw.test/{i}",
                '["Sudan"]',
                '["Health"]',
                "HTML",
                "English",
                0,
                has_content,
                0,
                1,
                "2026-11-21T00:00:00",
            ),
        )
        if with_chunks:
            conn.execute(
                "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,0,'html',?,?)",
                (i, f"Text for report {i}", 20),
            )
    conn.commit()
    # A "healthy" corpus is a prepared one: curated views + indexes exist.
    from sightline_read import views

    views.prepare(conn)
    if with_index:
        from sightline_read import corpus

        corpus.rebuild(conn)
    conn.close()
    return path


@pytest.fixture()
def empty_indicators(tmp_path, monkeypatch):
    """Point the indicator store at an empty temp DB so gates are deterministic."""
    from datasources import indicators

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    yield
    indicators.reset_schema_cache()


def test_healthy_corpus_passes_all_gates(tmp_path, empty_indicators, monkeypatch):
    path = _make_corpus(tmp_path)
    monkeypatch.setenv("DQ_MIN_PUBLISHERS", "20")
    report = quality.report(db_path=str(path))
    assert report["corpus"]["reports"] == 30
    assert report["corpus"]["fts_indexed"] == 30
    assert report["ok"] is True, report["failed"]
    assert len(report["checks"]) >= 9


def test_stale_corpus_fails_freshness(tmp_path, empty_indicators, monkeypatch):
    path = _make_corpus(tmp_path, fresh_days=30)
    monkeypatch.setenv("DQ_MAX_STALE_DAYS", "7")
    report = quality.report(db_path=str(path))
    assert "corpus_fresh" in report["failed"]
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "corpus_fresh")
    assert "max 7" in detail


def test_missing_search_index_fails_index_gate(tmp_path, empty_indicators):
    path = _make_corpus(tmp_path, with_index=False)
    report = quality.report(db_path=str(path))
    assert "search_index_complete" in report["failed"]
    assert "build_fts_index" in next(c["detail"] for c in report["checks"] if c["name"] == "search_index_complete")


def test_missing_chunks_fail_coverage(tmp_path, empty_indicators):
    path = _make_corpus(tmp_path, with_chunks=False, with_index=False)
    report = quality.report(db_path=str(path))
    assert "chunk_coverage" in report["failed"]


def test_low_content_ratio_fails(tmp_path, empty_indicators, monkeypatch):
    path = _make_corpus(tmp_path, content_ratio=0.2)
    monkeypatch.setenv("DQ_MIN_CONTENT_RATIO", "0.8")
    report = quality.report(db_path=str(path))
    assert "content_extraction" in report["failed"]


def test_duplicate_titles_flagged(tmp_path, empty_indicators, monkeypatch):
    path = _make_corpus(tmp_path, reports=20, dup_titles=10)
    monkeypatch.setenv("DQ_MAX_DUP_TITLES", "0.05")
    report = quality.report(db_path=str(path))
    assert "duplicate_titles" in report["failed"]


def test_orphan_chunks_flagged(tmp_path, empty_indicators):
    path = _make_corpus(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) "
        "VALUES (999999,0,'html','orphan',6)"
    )
    conn.commit()
    conn.close()
    report = quality.report(db_path=str(path))
    assert report["corpus"]["orphan_chunks"] == 1
    assert "no_orphan_chunks" in report["failed"]


def test_missing_database_is_reported_not_raised(tmp_path, empty_indicators):
    report = quality.report(db_path=str(tmp_path / "nope.db"))
    assert report["ok"] is False
    assert report["corpus"]["available"] is False


def test_write_report_persists_latest(tmp_path, empty_indicators):
    path = _make_corpus(tmp_path)
    payload = quality.report(db_path=str(path))
    written = quality.write_report(payload, output_dir=str(tmp_path / "output"))
    latest = tmp_path / "output" / "data_quality" / "latest.json"
    assert written and latest.exists()
    data = json.loads(latest.read_text())
    assert data["corpus"]["reports"] == 30


def test_admin_endpoint_returns_report(client_fixture_factory, empty_indicators, tmp_path, monkeypatch):
    path = _make_corpus(tmp_path)
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    client = client_fixture_factory()
    resp = client.get("/api/admin/data-quality")
    assert resp.status_code == 200
    body = resp.get_json()
    assert "checks" in body and "corpus" in body


@pytest.fixture()
def client_fixture_factory():
    import server

    server.app.config["TESTING"] = True
    return lambda: server.app.test_client()


def test_content_ratio_excludes_image_only_pdfs(tmp_path):
    """Infographics/maps have no extractable text; they must not fail extraction."""
    import sqlite3

    from datasources import quality

    db = tmp_path / "reliefweb.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE reports (
                report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, source TEXT,
                url TEXT, countries TEXT DEFAULT '[]', themes TEXT DEFAULT '[]',
                format_type TEXT DEFAULT '', language TEXT DEFAULT '', has_pdf INTEGER DEFAULT 0,
                has_content INTEGER DEFAULT 0, pdf_pages INTEGER DEFAULT 0,
                total_chunks INTEGER DEFAULT 0, ingested_at TEXT DEFAULT '',
                source_object_key TEXT DEFAULT ''
            );
            CREATE TABLE chunks (
                id INTEGER PRIMARY KEY, report_id INTEGER, chunk_index INTEGER,
                content TEXT, metadata TEXT DEFAULT '{}'
            );
            """
        )
        rows = [
            (1, "Report A", "2026-11-30", "OCHA", "https://x/1", "Situation Report", 1, 1),
            (2, "Report B", "2026-11-29", "OCHA", "https://x/2", "Situation Report", 1, 1),
            (3, "Report C", "2026-11-28", "UNHCR", "https://x/3", "Situation Report", 1, 1),
            (4, "Infographic A", "2026-11-27", "IOM", "https://x/4", "Infographic", 1, 0),
            (5, "Map A", "2026-11-26", "IOM", "https://x/5", "Map", 1, 0),
        ]
        for rid, title, d, src, url, fmt, pdf, content in rows:
            conn.execute(
                "INSERT INTO reports (report_id, title, date, source, url, format_type, has_pdf, has_content) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (rid, title, d, src, url, fmt, pdf, content),
            )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    snap = quality.corpus_snapshot(conn)
    conn.close()
    assert snap["reports"] == 5
    assert snap["image_only_reports"] == 2
    assert snap["text_bearing_reports"] == 3
    assert snap["text_bearing_ratio"] == 1.0
    assert snap["content_ratio"] == 0.6


def test_indicator_row_staleness_gate(tmp_path, monkeypatch):
    """A current-looking source can still hide a rotted indicator."""
    import os
    import sqlite3

    from datasources import indicators, quality

    db = tmp_path / "indicators.db"
    monkeypatch.setenv("INDICATORS_DB_PATH", str(db))
    indicators.configure(str(db))
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS indicator_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, indicator TEXT,
                country_iso3 TEXT, admin_pcode TEXT DEFAULT '', measure_type TEXT,
                value REAL, unit TEXT, source_tier TEXT, as_of_date TEXT,
                round TEXT DEFAULT '', value_text TEXT DEFAULT '', meta TEXT DEFAULT '{}'
            );
            """
        )
        conn.execute(
            "INSERT INTO indicator_points (source, indicator, country_iso3, measure_type, "
            "value, unit, source_tier, as_of_date) VALUES "
            "('hdx','hdx_returnees_total','AFG','stock',1,'individuals','tier_1_core','2020-01-01')"
        )
        conn.execute("CREATE VIEW v_latest_indicator AS SELECT * FROM indicator_points")
        conn.execute(
            "CREATE VIEW v_indicator_freshness AS SELECT source, indicator, "
            "COUNT(DISTINCT country_iso3) AS countries, MAX(as_of_date) AS latest_as_of, "
            "CAST(julianday('now') - julianday(MAX(as_of_date)) AS INTEGER) AS age_days "
            "FROM indicator_points GROUP BY source, indicator"
        )
    stale = quality.stale_indicator_rows(max_days=365)
    assert stale and stale[0]["indicator"] == "hdx_returnees_total"
    assert quality.stale_indicator_rows(max_days=100000) == []
    os.environ.pop("INDICATORS_DB_PATH", None)
    indicators.configure("")
