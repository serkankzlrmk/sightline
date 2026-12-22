"""A05 regression: the country filter must match a complete JSON country record.

The old filter used ``reports.countries LIKE '%Sudan%'``, which also matched
"South Sudan"; these tests pin exact-element matching for both the FTS5 read
path and the LIKE fallback, including multi-country filters and unfiltered
searches, while keeping the citation response shape unchanged.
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


# ── Exact country matching on list_reports and browse_corpus ───────────────


def test_list_reports_sudan_excludes_south_sudan_only_report(country_db):
    from sightline_read import reports

    result = reports.list_reports(country="Sudan", limit=10)
    assert set(_ids(result)) == {1, 3, 5}
    assert result["total"] == 3


def test_browse_corpus_sudan_excludes_south_sudan_only_report(country_db):
    from sightline_read import reports

    result = reports.browse_corpus(country="Sudan", limit=10)
    assert set(_ids(result)) == {1, 3, 5}
    assert result["total"] == 3


def test_list_reports_south_sudan_filter(country_db):
    from sightline_read import reports

    assert set(_ids(reports.list_reports(country="South Sudan", limit=10))) == {2, 3}


def test_browse_corpus_south_sudan_filter(country_db):
    from sightline_read import reports

    assert set(_ids(reports.browse_corpus(country="South Sudan", limit=10))) == {2, 3}


@pytest.mark.parametrize("given", ["sudan", "SDN"])
def test_list_and_browse_treat_case_and_iso3_as_sudan(country_db, given):
    from sightline_read import reports

    assert set(_ids(reports.list_reports(country=given, limit=10))) == {1, 3, 5}
    assert set(_ids(reports.browse_corpus(country=given, limit=10))) == {1, 3, 5}


def test_browse_corpus_stats_count_only_matching_reports(country_db):
    from sightline_read import reports

    stats = reports.browse_corpus(country="Sudan", limit=10)["stats"]
    assert stats["reports"] == 3
    assert {p["publisher"]: p["reports"] for p in stats["publishers"]} == {"OCHA": 1, "WHO": 1, "UNHCR": 1}
    assert stats["date_range"] == {"min": "2026-11-05", "max": "2026-11-20"}


NAME_ROWS = [
    (1, "Congo report", "2026-11-01", '["Congo"]'),
    (2, "DRC report", "2026-11-02", '["Democratic Republic of the Congo"]'),
    (3, "Guinea report", "2026-11-03", '["Guinea"]'),
    (4, "PNG report", "2026-11-04", '["Papua New Guinea"]'),
    (5, "Guinea-Bissau report", "2026-11-05", '["Guinea-Bissau"]'),
    (6, "Niger report", "2026-11-06", '["Niger"]'),
    (7, "Nigeria report", "2026-11-07", '["Nigeria"]'),
    (8, "World report", "2026-11-08", '["World"]'),
]


@pytest.fixture()
def names_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for report_id, title, date, countries in NAME_ROWS:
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
    conn.commit()
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path
    corpus.configure("")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Congo", 1),
        ("Democratic Republic of the Congo", 2),
        ("DRC", 2),
        ("Guinea", 3),
        ("Papua New Guinea", 4),
        ("Guinea-Bissau", 5),
        ("Niger", 6),
        ("Nigeria", 7),
        ("World", 8),
    ],
)
def test_each_name_returns_only_its_own_report(names_db, name, expected):
    from sightline_read import reports

    assert _ids(reports.list_reports(country=name, limit=10)) == [expected]
    assert _ids(reports.browse_corpus(country=name, limit=10)) == [expected]


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_country_applies_no_filter(names_db, blank):
    from sightline_read import reports

    assert reports.list_reports(country=blank, limit=25)["total"] == len(NAME_ROWS)
    assert reports.browse_corpus(country=blank, limit=100)["total"] == len(NAME_ROWS)


def test_country_note_is_empty_for_known_or_present_countries(names_db):
    from sightline_read import reports

    assert reports.country_note("") == ""
    assert reports.country_note("   ") == ""
    assert reports.country_note("World") == ""
    assert reports.country_note("DRC") == ""
    assert reports.country_note("Yemen") == ""


def test_country_note_explains_unrecognised_country(names_db):
    from sightline_read import reports

    note = reports.country_note("Korea")
    assert note.startswith("Country 'Korea' was not recognised, so no report matched.")
    assert "ISO3 code (e.g. SDN)" in note
    assert reports.country_note("Atlantis").startswith("Country 'Atlantis' was not recognised")


def test_country_note_caps_the_echoed_name(names_db):
    from sightline_read import reports

    note = reports.country_note("X" * 200)
    assert f"'{'X' * 80}'" in note
    assert "X" * 81 not in note


def test_offset_is_clamped_to_zero(names_db):
    from sightline_read import reports

    assert _ids(reports.list_reports(limit=2, offset=-5)) == [8, 7]
    assert _ids(reports.browse_corpus(limit=2, offset=-5)) == [8, 7]


def test_browse_corpus_no_longer_returns_next_offset(names_db):
    from sightline_read import reports

    assert "next_offset" not in reports.browse_corpus(limit=2)


def _add_reports(path, rows):
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (?,'t','2026-01-01','OCHA',?,?,'[]','','en',0,1,0,1,'2026-01-01')",
        [(rid, f"https://rw.test/{rid}", json.dumps(names, ensure_ascii=False)) for rid, names in rows],
    )
    conn.commit()
    conn.close()


def test_country_note_lists_stored_names_that_contain_the_given_one(names_db):
    from sightline_read import reports

    _add_reports(names_db, [(101, ["Mayotte (France)"]), (102, ["China - Taiwan Province", "World"])])

    assert reports.list_reports(country="Mayotte")["total"] == 0
    assert "Similar names in the corpus: Mayotte (France)." in reports.country_note("mayotte")
    assert "China - Taiwan Province" in reports.country_note("Taiwan")
    assert reports.list_reports(country="Mayotte (France)")["total"] == 1
    assert "Similar names" not in reports.country_note("Ma")


@pytest.mark.parametrize("given", ["CÔTE D'IVOIRE", "Côte d'Ivoire", "CIV"])
def test_accented_names_match_in_any_case(names_db, given):
    from sightline_read import reports

    _add_reports(names_db, [(103, ["Côte d'Ivoire"])])
    assert _ids(reports.list_reports(country=given)) == [103]


def test_country_note_neutralises_stored_names(names_db):
    from sightline_read import reports

    _add_reports(names_db, [(104, ["Zedland\n" + "x" * 500]), (105, [None])])
    note = reports.country_note("Zedland")
    assert "Zedland" in note and "\n" not in note
    assert len(note) < 300
