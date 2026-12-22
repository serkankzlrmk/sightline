"""SearchFilters.primary_only and per_report on a real SQLite FTS corpus.

``primary_only`` keeps a report only when the requested country is the FIRST
country listed on it (aliases included). ``per_report`` caps how many of the
best-ranked chunks one report may contribute, before LIMIT/OFFSET. Defaults must
keep the existing results and SQL.
"""

from __future__ import annotations

import json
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

# report_id, title, countries, number of chunks; every chunk mentions cholera.
COUNTRY_ROWS = [
    (1, "Sudan cholera outbreak", ["Sudan"], 1),
    (2, "Global cholera overview", ["World", "Sudan"], 1),
    (3, "Regional cholera brief", ["South Sudan", "Sudan"], 1),
    (4, "Syria cholera update", ["Syrian Arab Republic"], 1),
    (5, "Lebanon cholera notes", ["Lebanon", "Syrian Arab Republic"], 1),
    (6, "Ivory Coast cholera response", ["Côte d'Ivoire"], 1),
    (7, "Second Sudan cholera update", ["Sudan", "South Sudan"], 1),
]


DEFAULT_BODY = "Cholera update {idx} for {title}."
HEAVY_BODY = "Cholera cholera cholera update {idx}."


def _insert_report(conn, report_id, title, countries, chunks, body=DEFAULT_BODY, *, date="2026-12-01"):
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            report_id,
            title,
            date,
            "OCHA",
            f"https://rw.test/{report_id}",
            json.dumps(countries, ensure_ascii=False),
            '["Health"]',
            "HTML",
            "English",
            0,
            1,
            0,
            chunks,
            "2026-12-02T06:10:00",
        ),
    )
    for idx in range(chunks):
        conn.execute(
            "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)",
            (report_id, idx, "html", body.format(idx=idx, title=title), 50),
        )


def _build(path, *, with_fts: bool, rows) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for row in rows:
        _insert_report(conn, *row)
    conn.commit()
    if with_fts:
        corpus.rebuild(conn)
    conn.close()


@pytest.fixture(params=[True, False], ids=["fts", "like-fallback"])
def country_db(request, tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build(path, with_fts=request.param, rows=COUNTRY_ROWS)
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path, request.param
    corpus.configure("")


@pytest.fixture()
def fts_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    # The big report repeats the term, so its chunks outrank the one-chunk reports under BM25.
    rows = [(1, "Big report", ["Sudan"], 60, HEAVY_BODY)] + [
        (10 + n, f"Other report {n}", ["Sudan"], 1, DEFAULT_BODY) for n in range(20)
    ]
    _build(path, with_fts=True, rows=rows)
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path
    corpus.configure("")


def _ids(result):
    return {item["report_id"] for item in result["items"]}


def test_primary_only_keeps_reports_whose_first_country_is_requested(country_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], primary_only=True), limit=10)
    assert _ids(result) == {1, 7}


def test_primary_only_excludes_world_and_south_sudan_first_reports(country_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], primary_only=True), limit=10)
    assert 2 not in _ids(result), "a report listing World first leaked into the primary search"
    assert 3 not in _ids(result), "a report listing South Sudan first leaked into the primary search"


def test_default_filter_still_keeps_shared_reports(country_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    assert _ids(result) == {1, 2, 3, 7}


def test_primary_only_matches_iso3_alias_and_official_name(country_db):
    by_code = corpus.search("cholera", filters=corpus.SearchFilters(countries=["SYR"], primary_only=True), limit=10)
    by_name = corpus.search(
        "cholera",
        filters=corpus.SearchFilters(countries=["Syrian Arab Republic"], primary_only=True),
        limit=10,
    )
    assert _ids(by_code) == {4}
    assert _ids(by_name) == {4}
    assert 5 not in _ids(by_code), "a report listing Lebanon first is not a Syria primary report"


def test_primary_only_matches_names_with_apostrophe_and_accent(country_db):
    result = corpus.search(
        "cholera",
        filters=corpus.SearchFilters(countries=["Côte d'Ivoire"], primary_only=True),
        limit=10,
    )
    assert _ids(result) == {6}


def test_primary_only_without_countries_changes_nothing(country_db):
    everything = corpus.search("cholera", filters=corpus.SearchFilters(primary_only=True), limit=10)
    default = corpus.search("cholera", limit=10)
    assert _ids(everything) == _ids(default) == {1, 2, 3, 4, 5, 6, 7}


def test_country_primary_pattern_anchors_the_first_json_element():
    # The closing quote stays in the token, so "Sudanese" is not a Sudan match.
    assert corpus._country_primary_pattern("Sudan") == '["Sudan"%'
    sql, params = corpus._country_clause(["Sudan"], primary_only=True)
    assert sql.count("LIKE ?") == 1
    assert params == ['["Sudan"%']
    default_sql, default_params = corpus._country_clause(["Sudan"])
    assert default_params == ['%"Sudan"%'] and default_sql == corpus._country_clause(["Sudan"])[0]


def test_per_report_caps_a_sixty_chunk_report_before_the_limit(fts_db):
    capped = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], per_report=3), limit=10)
    big = [item for item in capped["items"] if item["report_id"] == 1]
    assert len(big) == 3
    assert len(capped["items"]) == 10, "the other reports fill the page after the cap"


def test_per_report_keeps_the_best_ranked_chunks_of_a_report(fts_db):
    capped = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], per_report=2), limit=10)
    capped_big = [item["chunk_id"] for item in capped["items"] if item["report_id"] == 1]
    conn = sqlite3.connect(fts_db)
    best = [
        row[0]
        for row in conn.execute(
            "SELECT c.id FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
            "WHERE chunks_fts MATCH 'cholera' AND c.report_id = 1 ORDER BY bm25(chunks_fts), c.id LIMIT 2"
        )
    ]
    conn.close()
    assert capped_big == best and len(best) == 2


def test_per_report_one_gives_one_passage_per_report(fts_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], per_report=1), limit=10)
    reports = [item["report_id"] for item in result["items"]]
    assert len(reports) == len(set(reports)) == 10


def test_per_report_zero_is_the_unchanged_search(fts_db):
    default = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    explicit = corpus.search(
        "cholera", filters=corpus.SearchFilters(countries=["Sudan"], primary_only=False, per_report=0), limit=10
    )
    assert [i["chunk_id"] for i in default["items"]] == [i["chunk_id"] for i in explicit["items"]]
    assert sum(1 for item in default["items"] if item["report_id"] == 1) == 10, (
        "uncapped, the big report fills the page"
    )


def test_per_report_applies_before_offset(fts_db):
    first = corpus.search("cholera", filters=corpus.SearchFilters(per_report=1), limit=10, offset=0)
    second = corpus.search("cholera", filters=corpus.SearchFilters(per_report=1), limit=10, offset=10)
    assert len(first["items"]) == 10
    assert not _ids(first) & _ids(second)
