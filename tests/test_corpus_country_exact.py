"""A05 regression: the country filter must match a complete JSON country record.

The old filter used ``reports.countries LIKE '%Sudan%'``, which also matched
"South Sudan"; these tests pin exact-element matching for both the FTS5 read
path and the LIKE fallback, including multi-country filters and unfiltered
searches, while keeping the citation response shape unchanged.
"""

from __future__ import annotations

import sqlite3

import pytest

from sightline_read import corpus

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

ROWS = [
    (1, "Sudan cholera outbreak spreads", "2026-11-20", "OCHA", '["Sudan"]'),
    (2, "South Sudan cholera response", "2026-11-18", "OCHA", '["South Sudan"]'),
    (3, "Cross-border cholera in Sudan and South Sudan", "2026-11-17", "WHO", '["South Sudan", "Sudan"]'),
    (4, "Yemen food insecurity deepens", "2026-11-01", "ACAPS", '["Yemen"]'),
    (5, "Chad cholera update with Sudan border", "2026-11-05", "UNHCR", '["Sudan", "Chad"]'),
]


def _build_db(path, *, with_fts: bool):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for report_id, title, date, source, countries in ROWS:
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
            "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                report_id,
                title,
                date,
                source,
                f"https://rw.test/{report_id}",
                countries,
                '["Health"]',
                "HTML",
                "English",
                0,
                1,
                0,
                1,
                "2026-11-21T06:10:00",
            ),
        )
        conn.execute(
            "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)",
            (report_id, 0, "html", f"Cholera update for {title}.", 50),
        )
    conn.commit()
    if with_fts:
        corpus.rebuild(conn)
    conn.close()


@pytest.fixture(params=[True, False], ids=["fts", "like-fallback"])
def country_db(request, tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build_db(path, with_fts=request.param)
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path, request.param
    corpus.configure("")


def _ids(result):
    return [item["report_id"] for item in result["items"]]


def test_sudan_filter_excludes_south_sudan_only_report(country_db):
    path, mode = country_db
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    expected_mode = "fts" if mode else "like"
    assert result["mode"] == expected_mode
    assert 2 not in _ids(result), "a South Sudan-only report leaked into the Sudan search"
    assert set(_ids(result)) == {1, 3, 5}


def test_south_sudan_filter_excludes_sudan_only_report(country_db):
    path, mode = country_db
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["South Sudan"]), limit=10)
    assert 1 not in _ids(result) and 5 not in _ids(result)
    assert set(_ids(result)) == {2, 3}


def test_report_with_both_countries_is_found_in_both_searches(country_db):
    path, mode = country_db
    sudan = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    south = corpus.search("cholera", filters=corpus.SearchFilters(countries=["South Sudan"]), limit=10)
    assert 3 in _ids(sudan)
    assert 3 in _ids(south)
    item = next(item for item in sudan["items"] if item["report_id"] == 3)
    assert "South Sudan" in item["countries"] and "Sudan" in item["countries"]


def test_multi_country_filter_is_or_of_exact_records(country_db):
    path, mode = country_db
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan", "South Sudan"]), limit=10)
    assert set(_ids(result)) == {1, 2, 3, 5}


def test_unfiltered_search_is_unchanged(country_db):
    path, mode = country_db
    result = corpus.search("cholera", limit=10)
    assert set(_ids(result)) == {1, 2, 3, 4, 5}


def test_country_filter_keeps_citation_response_shape(country_db):
    path, mode = country_db
    item = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=1)["items"][0]
    for field in (
        "source_name",
        "url",
        "published_at",
        "retrieved_at",
        "snippet",
        "title",
        "report_id",
        "chunk_index",
        "countries",
        "themes",
    ):
        assert field in item
    assert item["url"].startswith("https://")
    assert item["countries"] == ["Sudan"]


def test_country_filter_pattern_matches_json_record_not_substring():
    assert corpus._country_like_pattern("Sudan") == '%"Sudan"%'
    assert corpus._country_like_pattern("South Sudan") == '%"South Sudan"%'
    # Multi-country filter still uses OR semantics.
    sql, params = corpus._country_clause(["Sudan", "Yemen"])
    assert sql.count("LIKE ?") == 2 and " OR " in sql
    assert params == ['%"Sudan"%', '%"Yemen"%']
