"""
Tests for report passage reading (MCP read layer): sequential paging, query
selection with neighbouring context, LIKE fallback, manual-upload exclusion and
passage sanitisation. Runs on a fixture database, no network.
"""

import sqlite3

import pytest

from reliefweb_api.db_manager import CHUNK_OVERLAP
from sightline_read import corpus
from sightline_read.reports import CHUNK_OVERLAP_CHARS, MAX_PASSAGE_CHARS, report_passages
from sightline_read.response import sanitize_passage

CORPUS_SCHEMA = """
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

REPORT_INSERT = (
    "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
    "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,0,1,0,?,?)"
)
CHUNK_INSERT = "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)"

TABLE_ROWS = "\n".join(f"State {i} | {100 + i * 7} | {i}" for i in range(1, 25))
BODIES_REPORT_7 = [
    (0, "html", "Introduction to the Sudan situation overview for partners."),
    (1, "html", "Water and sanitation services remain limited in several districts."),
    (2, "html", "Table 1: Reported cases by state\nState | Suspected cholera cases | Deaths\n" + TABLE_ROWS),
    (3, "html", "Measles vaccination campaigns reached children in two states."),
    (4, "html", "Food prices continued to rise in the main markets."),
    (5, "html", "Access constraints affected humanitarian convoys on the northern route."),
    (6, "pdf", "Famine conditions were confirmed in two localities according to the analysis."),
    (7, "pdf", "Annex: methodology and data sources for the analysis."),
]


def _header(title: str, source_type: str) -> str:
    return f"[REPORT: {title} | SOURCE: OCHA | DATE: 2026-11-20 | COUNTRIES: Sudan | TYPE: {source_type.upper()}]\n"


@pytest.fixture()
def corpus_db(tmp_path):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    conn.execute(
        REPORT_INSERT,
        (
            7,
            "Sudan health brief",
            "2026-11-20",
            "OCHA",
            "https://rw.test/7",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            8,
            "2026-11-21T06:10:00",
        ),
    )
    conn.execute(
        REPORT_INSERT,
        (
            8,
            "Khartoum cholera update",
            "2026-11-12",
            "WHO",
            "https://rw.test/8",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            1,
            "2026-11-13T06:10:00",
        ),
    )
    conn.execute(
        REPORT_INSERT,
        (
            9,
            "Uploaded cholera note",
            "2026-11-01",
            "Internal",
            "manual://uploaded.pdf",
            '["Sudan"]',
            '["Health"]',
            "PDF",
            "English",
            1,
            "2026-11-02T06:10:00",
        ),
    )
    for chunk_index, source_type, body in BODIES_REPORT_7:
        content = _header("Sudan health brief", source_type) + body
        conn.execute(CHUNK_INSERT, (7, chunk_index, source_type, content, len(content)))
    conn.execute(CHUNK_INSERT, (8, 0, "html", _header("Khartoum cholera update", "html") + "Cholera cases rose.", 60))
    conn.execute(CHUNK_INSERT, (9, 0, "pdf", _header("Uploaded cholera note", "pdf") + "Manual cholera note.", 60))
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.configure(str(path))
    yield path
    corpus.configure("")


def _indices(result) -> list[int]:
    return [item["chunk_index"] for item in result["items"]]


def _matched(result) -> list[bool]:
    return [item["matched"] for item in result["items"]]


# ── Sequential reading ─────────────────────────────────────────────────────


def test_sequential_reading_returns_full_untruncated_passages_in_order(corpus_db):
    result = report_passages(7)
    assert result is not None
    assert result["mode"] == "sequential"
    assert _indices(result) == list(range(8))
    assert result["total_chunks"] == 8

    table = result["items"][2]
    assert "\n" in table["content"]
    assert len(table["content"]) > 400
    assert "cholera" in table["content"]
    assert "content_truncated" not in table
    assert table["char_count"] == len(table["content"])
    assert table["chunk_id"] > 0
    assert table["source_type"] == "html"
    for item in result["items"]:
        assert not item["content"].startswith("[REPORT:")
        assert "matched" not in item


def test_report_header_carries_metadata_and_total_chunks(corpus_db):
    report = report_passages(7)["report"]
    assert report["report_id"] == 7
    assert report["title"] == "Sudan health brief"
    assert report["publisher"] == "OCHA"
    assert report["published_at"] == "2026-11-20"
    assert report["url"] == "https://rw.test/7"
    assert report["total_chunks"] == 8
    assert "chunks" not in report


def test_sequential_offset_and_limit(corpus_db):
    result = report_passages(7, offset=5, limit=2)
    assert _indices(result) == [5, 6]


def test_limit_is_clamped_to_passage_cap(corpus_db):
    assert len(report_passages(7, limit=500)["items"]) == 8
    assert len(report_passages(7, limit=-5)["items"]) == 1


def test_long_passage_is_capped_and_flagged(corpus_db):
    long_text = "cholera " + "a" * 7000
    conn = sqlite3.connect(corpus_db)
    conn.execute(CHUNK_INSERT, (8, 1, "html", _header("Khartoum cholera update", "html") + long_text, 7100))
    conn.commit()
    conn.close()
    result = report_passages(8, offset=1, limit=1)
    item = result["items"][0]
    assert item["content_truncated"] is True
    assert len(item["content"]) == MAX_PASSAGE_CHARS
    assert item["char_count"] == MAX_PASSAGE_CHARS


def test_unknown_report_returns_none(corpus_db):
    assert report_passages(999) is None


def test_manual_upload_report_is_not_served(corpus_db):
    assert report_passages(9) is None
    assert report_passages(9, query="cholera") is None


def test_missing_corpus_returns_none(tmp_path):
    corpus.configure(str(tmp_path / "missing.db"))
    try:
        assert report_passages(7) is None
    finally:
        corpus.configure("")


# ── Query-driven selection ─────────────────────────────────────────────────


def test_query_returns_hit_with_neighbours_and_flags_matches(corpus_db):
    result = report_passages(7, query="cholera")
    assert result["mode"] == "query"
    assert result["match"] == "all_terms"
    assert _indices(result) == [1, 2, 3]
    assert _matched(result) == [False, True, False]
    assert result["matched_chunks"] == 1
    assert result["more_matches"] is False
    assert {item["report_id"] for item in result["items"]} == {7}


def test_or_query_keeps_each_chunk_once_and_flags_every_hit(corpus_db):
    result = report_passages(7, query="cholera OR measles")
    assert _indices(result) == [1, 2, 3, 4]
    assert _matched(result) == [False, True, True, False]
    assert result["matched_chunks"] == 2


def test_query_matches_are_context_limited_to_same_source_type(corpus_db):
    result = report_passages(7, query="famine")
    assert _indices(result) == [6, 7]
    assert _matched(result) == [True, False]


def test_widened_query_labels_its_stage(corpus_db):
    result = report_passages(7, query="cholera zzzqqq")
    assert result["match"] == "any_term"
    assert _indices(result) == [1, 2, 3]
    assert _matched(result) == [False, True, False]


def test_query_without_any_match_returns_no_items(corpus_db):
    result = report_passages(7, query="zzzqqq")
    assert result["items"] == []
    assert result["matched_chunks"] == 0
    assert result["match"] == ""


def test_hits_beat_context_when_limit_is_small(corpus_db):
    result = report_passages(7, query="cholera", limit=1)
    assert _indices(result) == [2]
    assert _matched(result) == [True]
    assert result["more_matches"] is False


def test_malformed_fts_syntax_does_not_raise(corpus_db):
    result = report_passages(7, query='cholera" NEAR(x')
    assert result is not None
    assert 2 in _indices(result)


def test_query_falls_back_to_like_without_fts_index(corpus_db):
    conn = sqlite3.connect(corpus_db)
    conn.executescript("DROP TRIGGER chunks_ai; DROP TRIGGER chunks_ad; DROP TRIGGER chunks_au; DROP TABLE chunks_fts;")
    conn.close()
    result = report_passages(7, query="cholera")
    assert result["mode"] == "like"
    assert result["match"] == "exact_text"
    assert _indices(result) == [1, 2, 3]
    assert _matched(result) == [False, True, False]


# ── Sanitisation and constants ─────────────────────────────────────────────


def test_sanitize_passage_keeps_lines_and_strips_markup():
    raw = (
        "<p>Line one</p>\r\n\r\n\r\n\r\n<script>alert(1)</script>Line   two\n"
        "JavaScript:alert(2) <a href='x'>link</a>\tEnd  "
    )
    out = sanitize_passage(raw)
    assert out.startswith("Line one")
    assert "\n" in out
    assert "\n\n\n" not in out
    assert "Line two" in out
    assert "link" in out
    assert "<" not in out
    assert "script" not in out.lower()
    assert "javascript:" not in out.lower()
    assert out == out.strip()


def test_sanitize_passage_removes_html_data_urls_and_handles_none():
    out = sanitize_passage("see data:text/html,<b>x</b> now")
    assert "data:text/html" not in out.lower()
    assert sanitize_passage(None) == ""


def test_chunk_overlap_constant_matches_ingest_pipeline():
    assert CHUNK_OVERLAP_CHARS == CHUNK_OVERLAP


# ── Page ranges (chunks.page_start / page_end) ─────────────────────────────


def test_passages_carry_null_pages_on_legacy_schema(corpus_db):
    """The legacy fixture has no page columns: the keys are still present, with null values."""
    result = report_passages(7)
    assert result is not None
    for item in result["items"]:
        assert "page_start" in item and "page_end" in item
        assert item["page_start"] is None and item["page_end"] is None


@pytest.fixture()
def paged_corpus_db(corpus_db):
    conn = sqlite3.connect(corpus_db)
    conn.execute("ALTER TABLE chunks ADD COLUMN page_start INTEGER")
    conn.execute("ALTER TABLE chunks ADD COLUMN page_end INTEGER")
    conn.execute("UPDATE chunks SET page_start = 3, page_end = 4 WHERE report_id = 7 AND chunk_index = 6")
    conn.commit()
    conn.close()
    return corpus_db


def test_sequential_passages_carry_the_page_range_of_pdf_chunks(paged_corpus_db):
    result = report_passages(7)
    by_index = {item["chunk_index"]: item for item in result["items"]}
    assert (by_index[6]["page_start"], by_index[6]["page_end"]) == (3, 4)
    assert by_index[0]["page_start"] is None and by_index[0]["page_end"] is None


def test_query_hit_carries_its_page_range(paged_corpus_db):
    result = report_passages(7, query="famine")
    hit = next(item for item in result["items"] if item["matched"])
    assert hit["chunk_index"] == 6
    assert (hit["page_start"], hit["page_end"]) == (3, 4)
