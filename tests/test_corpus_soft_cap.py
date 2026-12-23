"""Soft per-report cap, primary boost and the filter-first FTS SQL on a real SQLite corpus.

The default and hard-cap orderings must match the old SQL (kept below as oracles,
with a chunk id tie-break). The soft cap, the boost and ``primary_country`` are new.
"""

from __future__ import annotations

import re
import sqlite3

import pytest

from sightline_read import corpus
from tests.test_corpus_primary_per_report import DEFAULT_BODY, HEAVY_BODY, _build

SHARED = "Cholera shared brief {idx}."
MALARIA = "Malaria weekly bulletin {idx} for {title}."

# report_id, title, countries, chunks, body. Identical bodies give BM25 ties.
RICH_ROWS = [
    (1, "Sudan cholera outbreak", ["Sudan"], 3, DEFAULT_BODY),
    (2, "Global cholera overview", ["World", "Sudan"], 2, DEFAULT_BODY),
    (3, "Regional cholera brief", ["South Sudan", "Sudan"], 1, DEFAULT_BODY),
    (4, "Syria cholera update", ["Syrian Arab Republic"], 1, DEFAULT_BODY),
    (5, "Lebanon cholera notes", ["Lebanon", "Syrian Arab Republic"], 1, DEFAULT_BODY),
    (6, "Ivory Coast cholera response", ["Côte d'Ivoire"], 1, DEFAULT_BODY),
    (7, "Second Sudan cholera update", ["Sudan", "South Sudan"], 2, DEFAULT_BODY),
    *[(rid, f"Tie {rid}", ["Sudan"], 2, SHARED) for rid in range(8, 12)],
    *[(rid, f"Tie {rid}", ["Chad", "Sudan"], 2, SHARED) for rid in range(12, 16)],
    *[(rid, f"Tie {rid}", ["World"], 1, SHARED) for rid in range(16, 19)],
    *[(rid, f"Malaria {rid}", ["Chad"], 1, MALARIA) for rid in range(30, 35)],
]


def _set_metadata(path) -> None:
    """Spread sources and dates so every filter kind keeps a different subset."""
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE reports SET source = CASE WHEN report_id % 2 = 0 THEN 'WFP' ELSE 'OCHA' END, "
        "date = CASE WHEN report_id <= 7 THEN '2026-12-01' ELSE '2026-08-15' END"
    )
    conn.commit()
    conn.close()


def _use(monkeypatch, path) -> None:
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))


@pytest.fixture()
def rich_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build(path, with_fts=True, rows=RICH_ROWS)
    _set_metadata(path)
    _use(monkeypatch, path)
    yield path
    corpus.configure("")


@pytest.fixture()
def big_db(tmp_path, monkeypatch):
    # The big report repeats the term, so its chunks outrank the one-chunk reports under BM25.
    path = tmp_path / "reliefweb.db"
    rows = [(1, "Big report", ["Sudan"], 60, HEAVY_BODY)] + [
        (10 + n, f"Other report {n}", ["Sudan"], 1, DEFAULT_BODY) for n in range(20)
    ]
    _build(path, with_fts=True, rows=rows)
    _use(monkeypatch, path)
    yield path
    corpus.configure("")


@pytest.fixture()
def lone_big_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build(path, with_fts=True, rows=[(1, "Big report", ["Sudan"], 60, HEAVY_BODY)])
    _use(monkeypatch, path)
    yield path
    corpus.configure("")


@pytest.fixture(params=[True, False], ids=["fts", "like-fallback"])
def country_db(request, tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    rows = [
        (1, "Sudan report", ["Sudan"], 1, DEFAULT_BODY),
        (2, "World report", ["World", "Sudan"], 1, DEFAULT_BODY),
        (3, "Syria report", ["Syrian Arab Republic"], 1, DEFAULT_BODY),
        (4, "World syria report", ["World", "Syrian Arab Republic"], 1, DEFAULT_BODY),
    ]
    _build(path, with_fts=request.param, rows=rows)
    _use(monkeypatch, path)
    yield request.param
    corpus.configure("")


# ── oracles: the SQL as it was before this change ──────────────────────────


def _old_default_ids(path, where_sql, params, *, query="cholera", limit=10, offset=0) -> list[int]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT c.id FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
        "JOIN reports r ON r.report_id = c.report_id "
        f"WHERE chunks_fts MATCH ? {where_sql} ORDER BY bm25(chunks_fts), c.id LIMIT ? OFFSET ?",
        [query, *params, limit, offset],
    ).fetchall()
    conn.close()
    return [row[0] for row in rows]


def _old_per_report_ids(path, where_sql, params, *, per_report, query="cholera", limit=10) -> list[int]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        f"""
        WITH hits AS MATERIALIZED (
            SELECT chunks_fts.rowid AS chunk_id, c.report_id AS report_id, bm25(chunks_fts) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN reports r ON r.report_id = c.report_id
            WHERE chunks_fts MATCH ? {where_sql}
        ),
        ranked AS (
            SELECT chunk_id, report_id, rank,
                   ROW_NUMBER() OVER (PARTITION BY report_id ORDER BY rank, chunk_id) AS report_rank
            FROM hits
        )
        SELECT c.id FROM ranked
        JOIN chunks c ON c.id = ranked.chunk_id
        JOIN reports r ON r.report_id = c.report_id
        WHERE ranked.report_rank <= ?
        ORDER BY ranked.rank, c.id
        LIMIT ? OFFSET ?
        """,
        [query, *params, per_report, limit, 0],
    ).fetchall()
    conn.close()
    return [row[0] for row in rows]


def _filter_cases():
    country_sql, country_params = corpus._country_clause(["Sudan"])
    return {
        "none": ("", []),
        "country": (country_sql, country_params),
        "source": (" AND r.source IN (?)", ["WFP"]),
        "date": (" AND r.date >= ?", ["2026-11-01"]),
        "combined": (
            country_sql + " AND r.source IN (?) AND r.date >= ?",
            [*country_params, "OCHA", "2026-11-01"],
        ),
    }


def _filters_for(name: str) -> corpus.SearchFilters:
    return {
        "none": corpus.SearchFilters(),
        "country": corpus.SearchFilters(countries=["Sudan"]),
        "source": corpus.SearchFilters(sources=["WFP"]),
        "date": corpus.SearchFilters(date_from="2026-11-01"),
        "combined": corpus.SearchFilters(countries=["Sudan"], sources=["OCHA"], date_from="2026-11-01"),
    }[name]


def _ids(result) -> list[int]:
    return [item["chunk_id"] for item in result["items"]]


# ── helpers ─────────────────────────────────────────────────────────────────


def test_soft_cap_for_clamps_the_limit_like_search():
    assert corpus.soft_cap_for(1) == 2
    assert corpus.soft_cap_for(5) == 2
    assert corpus.soft_cap_for(6) == 3
    assert corpus.soft_cap_for(10) == 3
    assert corpus.soft_cap_for(50) == 3
    assert corpus.soft_cap_for(0) == 2


def test_primary_names_are_lowercased_variants_of_every_country():
    names = corpus.primary_names(["SYR", "Sudan"])
    assert "syrian arab republic" in names
    assert "sudan" in names
    assert "world" not in names
    assert corpus.primary_names([]) == set()
    assert corpus.primary_names(None) == set()


def test_primary_boost_is_a_mild_factor():
    assert corpus.PRIMARY_BOOST == 1.2


# ── default and hard cap keep the old ordering (plus the id tie-break) ─────


@pytest.mark.parametrize("name", ["none", "country", "source", "date", "combined"])
def test_default_order_matches_the_old_sql(rich_db, name):
    where_sql, params = _filter_cases()[name]
    result = corpus.search("cholera", filters=_filters_for(name), limit=10)
    assert result["mode"] == "fts"
    assert _ids(result) == _old_default_ids(rich_db, where_sql, params, limit=10)


@pytest.mark.parametrize("name", ["none", "country", "source", "date", "combined"])
def test_default_order_matches_the_old_sql_on_later_pages(rich_db, name):
    where_sql, params = _filter_cases()[name]
    result = corpus.search("cholera", filters=_filters_for(name), limit=4, offset=4)
    assert result["mode"] == "fts"
    assert _ids(result) == _old_default_ids(rich_db, where_sql, params, limit=4, offset=4)


@pytest.mark.parametrize("name", ["none", "country", "combined"])
def test_hard_cap_matches_the_old_per_report_sql(rich_db, name):
    where_sql, params = _filter_cases()[name]
    filters = _filters_for(name)
    filters.per_report = 2
    result = corpus.search("cholera", filters=filters, limit=10)
    assert result["mode"] == "fts"
    assert _ids(result) == _old_per_report_ids(rich_db, where_sql, params, per_report=2)


def test_per_report_wins_over_soft_per_report(big_db):
    filters = corpus.SearchFilters(countries=["Sudan"], per_report=2, soft_per_report=5)
    result = corpus.search("cholera", filters=filters, limit=10)
    assert result["mode"] == "fts"
    assert sum(1 for item in result["items"] if item["report_id"] == 1) == 2


# ── soft cap ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "filters",
    [corpus.SearchFilters(soft_per_report=3), corpus.SearchFilters(countries=["Sudan"], soft_per_report=3)],
    ids=["no-filter", "country"],
)
def test_soft_cap_limits_a_big_report_when_others_fill_the_page(big_db, filters):
    result = corpus.search("cholera", filters=filters, limit=10)
    assert result["mode"] == "fts"
    big = [item for item in result["items"] if item["report_id"] == 1]
    assert len(big) == 3
    assert len(result["items"]) == 10


def test_soft_cap_fills_the_page_when_the_big_report_is_the_only_one(lone_big_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(soft_per_report=3), limit=10)
    assert result["mode"] == "fts"
    assert len(result["items"]) == 10
    assert {item["report_id"] for item in result["items"]} == {1}


@pytest.fixture()
def across_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    rows = [(1, "Mixed report", ["Sudan"], 2, "Cholera outbreak {idx}.")]
    rows += [(10 + n, f"Partial {n}", ["Chad"], 1, "Cholera update {idx} for {title}.") for n in range(10)]
    _build(path, with_fts=True, rows=rows)
    conn = sqlite3.connect(path)
    # Five partial matches in report 1: "cholera" without "outbreak", two mentions each.
    conn.executemany(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (1, ?, 'html', ?, 50)",
        [(10 + k, f"Cholera cholera update {k}.") for k in range(5)],
    )
    conn.commit()
    conn.close()
    _use(monkeypatch, path)
    yield path
    corpus.configure("")


def test_soft_cap_across_stages_counts_chunks_already_on_the_page(across_db):
    result = corpus.search(
        "cholera outbreak",
        filters=corpus.SearchFilters(soft_per_report=corpus.soft_cap_for(10)),
        limit=10,
    )
    assert result["mode"] == "fts"
    assert len(result["items"]) == 10
    assert sum(1 for item in result["items"] if item["report_id"] == 1) == 3
    assert [item["match"] for item in result["items"][:2]] == ["all_terms", "all_terms"]
    assert all(item["match"] == "any_term" for item in result["items"][2:])
    assert result["widened"] == ["any_term"]


def test_overflow_chunks_do_not_take_the_last_places_from_other_reports(across_db):
    conn = sqlite3.connect(across_db)
    conn.execute("DELETE FROM chunks WHERE report_id > 12")
    conn.commit()
    conn.close()
    result = corpus.search("cholera outbreak", filters=corpus.SearchFilters(soft_per_report=3), limit=6)
    assert result["mode"] == "fts"
    # Report 1 has more and stronger partial matches, but it already holds two places.
    assert sorted(item["report_id"] for item in result["items"]) == [1, 1, 1, 10, 11, 12]


def test_strict_matches_of_one_report_come_before_partial_matches_of_others(tmp_path, monkeypatch):
    path = tmp_path / "strict.db"
    rows = [(1, "Strict", ["Sudan"], 8, "Locust swarm in area {idx}.")]
    rows += [(10 + n, f"Partial {n}", ["Sudan"], 1, "Locust report {idx}.") for n in range(5)]
    _build(path, with_fts=True, rows=rows)
    _use(monkeypatch, path)
    result = corpus.search("locust swarm", filters=corpus.SearchFilters(soft_per_report=3), limit=10)
    corpus.configure("")
    assert result["mode"] == "fts"
    assert [item["report_id"] for item in result["items"][:8]] == [1] * 8
    assert {item["report_id"] for item in result["items"][8:]} <= set(range(10, 15))


def test_soft_cap_pages_do_not_overlap_and_repeat(big_db):
    filters = corpus.SearchFilters(countries=["Sudan"], soft_per_report=3)
    first = corpus.search("cholera", filters=filters, limit=5, offset=0)
    second = corpus.search("cholera", filters=filters, limit=5, offset=5)
    assert first["mode"] == second["mode"] == "fts"
    assert len(first["items"]) == len(second["items"]) == 5
    assert not set(_ids(first)) & set(_ids(second))
    again = corpus.search("cholera", filters=filters, limit=5, offset=0)
    assert _ids(again) == _ids(first)


# ── primary boost ──────────────────────────────────────────────────────────

BOOST_ROWS = [
    (1, "World brief", ["World", "Sudan"], 1, "Cholera update {idx} for World report."),
    (2, "Sudan brief", ["Sudan"], 1, "Cholera update {idx} for Sudan report."),
    (3, "Chad brief", ["Chad", "Sudan"], 1, "Cholera cholera cholera cholera update {idx} for Chad report."),
    *[(rid, f"Malaria {rid}", ["Kenya"], 1, MALARIA) for rid in range(10, 16)],
]


@pytest.fixture()
def boost_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    _build(path, with_fts=True, rows=BOOST_ROWS)
    _use(monkeypatch, path)
    yield path
    corpus.configure("")


def _report_order(result) -> list[int]:
    seen: list[int] = []
    for item in result["items"]:
        if item["report_id"] not in seen:
            seen.append(item["report_id"])
    return seen


def test_boost_puts_a_near_equal_primary_chunk_before_a_world_chunk(boost_db):
    plain = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    boosted = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], boost_primary=True), limit=10)
    assert plain["mode"] == boosted["mode"] == "fts"
    assert _report_order(plain).index(1) < _report_order(plain).index(2), "tie falls to the lower chunk id"
    assert _report_order(boosted).index(2) < _report_order(boosted).index(1)


def test_boost_keeps_a_clearly_stronger_chunk_first(boost_db):
    boosted = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"], boost_primary=True), limit=10)
    assert _report_order(boosted)[0] == 3


def test_boost_without_countries_changes_nothing(boost_db):
    default = corpus.search("cholera", limit=10)
    boosted = corpus.search("cholera", filters=corpus.SearchFilters(boost_primary=True), limit=10)
    assert boosted["mode"] == "fts"
    assert _ids(boosted) == _ids(default)


@pytest.mark.parametrize(
    ("query", "countries", "expected"),
    [
        ("Sudanese refugees arriving in Chad", ["Sudan"], True),
        ("sudanese refugees in chad", ["SDN"], True),
        ("returnees in South Sudan", ["Sudan"], True),
        ("returnees in South Sudan", ["South Sudan"], False),
        ("people displaced Sudan December 2026", ["Sudan"], False),
        ("needs in Turkey", ["Türkiye"], False),
        ("refugees in Chad", ["Sudan", "Chad"], False),
        ("nigerian floods", ["Chad"], False),
        ("food insecurity IPC phase 3", ["Sudan"], False),
        ("", ["Sudan"], False),
    ],
)
def test_names_other_country(query, countries, expected):
    assert corpus.names_other_country(query, countries) is expected


def test_boost_is_off_when_the_query_names_another_country(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    text = "Refugees arriving in Chad, update {idx}."
    rows = [(1, "Chad update", ["Chad", "Sudan"], 1, text), (2, "Sudan update", ["Sudan", "Chad"], 1, text)]
    rows += [(rid, f"Malaria {rid}", ["Kenya"], 1, MALARIA) for rid in range(10, 16)]
    _build(path, with_fts=True, rows=rows)
    _use(monkeypatch, path)
    filters = corpus.SearchFilters(countries=["Sudan"], boost_primary=True)
    chad = corpus.search("refugees arriving Chad", filters=filters, limit=10)
    general = corpus.search("refugees arriving", filters=filters, limit=10)
    corpus.configure("")
    assert chad["mode"] == general["mode"] == "fts"
    assert _report_order(chad) == [1, 2], "equal scores fall to the lower chunk id"
    assert _report_order(general) == [2, 1]


# ── primary_country on items ───────────────────────────────────────────────


def _by_report(result) -> dict[int, dict]:
    return {item["report_id"]: item for item in result["items"]}


def test_primary_country_names_the_first_country_when_it_is_not_requested(country_db):
    result = corpus.search("cholera", filters=corpus.SearchFilters(countries=["Sudan"]), limit=10)
    assert result["mode"] == ("fts" if country_db else "like")
    by = _by_report(result)
    assert set(by) == {1, 2}
    assert "primary_country" not in by[1], "Sudan is the first listed country"
    assert by[2]["primary_country"] == "World"


@pytest.mark.parametrize("requested", [["SDN"], ["Sudan"]])
def test_primary_country_for_iso3_and_name_requests(country_db, requested):
    by = _by_report(corpus.search("cholera", filters=corpus.SearchFilters(countries=requested), limit=10))
    assert "primary_country" not in by[1]
    assert by[2]["primary_country"] == "World"


@pytest.mark.parametrize("requested", [["SYR"], ["Syrian Arab Republic"]])
def test_primary_country_for_alias_requests(country_db, requested):
    by = _by_report(corpus.search("cholera", filters=corpus.SearchFilters(countries=requested), limit=10))
    assert set(by) == {3, 4}
    assert "primary_country" not in by[3]
    assert by[4]["primary_country"] == "World"


def test_primary_country_absent_without_a_country_filter(country_db):
    result = corpus.search("cholera", limit=10)
    assert result["items"]
    assert all("primary_country" not in item for item in result["items"])


# ── SQL shape ──────────────────────────────────────────────────────────────


def test_country_filtered_query_scans_reports_then_uses_the_covering_index(rich_db):
    clause, params = corpus._country_clause(["Sudan"])
    conn = sqlite3.connect(rich_db)
    sql = corpus._fts_sql(
        cap="none",
        route="allowed",
        filters_sql=clause,
        primary_sql="0",
        pages=corpus.page_columns_sql(conn, "c"),
    )
    plan = conn.execute("EXPLAIN QUERY PLAN " + sql, [*params, "cholera", 10, 0]).fetchall()
    conn.close()
    detail = " | ".join(str(row[-1]) for row in plan)
    assert re.search(r"SEARCH c USING COVERING INDEX \S+ \(report_id=\?\)", detail), detail


def test_soft_cap_with_a_date_only_filter(rich_db):
    result = corpus.search(
        "cholera",
        filters=corpus.SearchFilters(date_from="2026-11-01", soft_per_report=2),
        limit=10,
    )
    assert result["mode"] == "fts"
    assert len(result["items"]) == 10
    assert sum(1 for item in result["items"] if item["report_id"] == 1) <= 2
