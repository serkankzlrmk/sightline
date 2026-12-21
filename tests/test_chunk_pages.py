"""
Test: 1-based PDF page ranges on chunks.

Covers the chunk_spans / chunk_pdf_pages helpers, PDF page extraction (with a
fake pypdf reader, so no real PDF or network is involved), the page-aware
ingest_from_api PDF branch, and the chunks table migration for old databases.
"""

import random
import re
import sqlite3

import pypdf
import pytest

from reliefweb_api.db_manager import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    DatabaseManager,
    build_chunk_with_header,
    chunk_pdf_pages,
    chunk_spans,
    chunk_text,
    extract_pdf_pages,
)

NORMALISE = re.compile(r"\n{3,}")


def _normalised_join(pages: list[tuple[int, str]], first: int, last: int) -> str:
    """Normalised text of the pages in [first, last], joined the way the chunker sees them."""
    return "\n\n".join(NORMALISE.sub("\n\n", t) for n, t in pages if t and first <= n <= last)


def _assert_pieces_consistent(pages, pieces):
    stripped = [(n, t.strip()) for n, t in pages]
    for piece in pieces:
        assert piece["page_start"] <= piece["page_end"]
        page_numbers = {n for n, t in stripped if t}
        assert piece["page_start"] in page_numbers
        assert piece["page_end"] in page_numbers
        window = _normalised_join(stripped, piece["page_start"], piece["page_end"])
        assert piece["text"] in window


class _FakePage:
    def __init__(self, text):
        self._text = text

    def extract_text(self):
        if isinstance(self._text, Exception):
            raise self._text
        return self._text


class _FakeReader:
    def __init__(self, texts):
        self.pages = [_FakePage(t) for t in texts]


# ── chunk_spans / chunk_text ───────────────────────────────────────────────────


class TestChunkSpans:
    def test_chunk_text_is_the_chunk_column_of_chunk_spans(self):
        text = "Lorem ipsum dolor sit amet. " * 120
        assert chunk_text(text, 200, 30) == [c for c, _, _ in chunk_spans(text, 200, 30)]

    def test_offsets_point_at_the_stripped_chunk_in_normalised_text(self):
        text = "  First paragraph here.\n\n\n\nSecond paragraph follows.   " * 10
        normalised = NORMALISE.sub("\n\n", text.strip())
        for chunk, start, end in chunk_spans(text, 120, 20):
            assert normalised[start:end] == chunk

    def test_empty_input(self):
        assert chunk_spans("   \n\n ") == []


# ── chunk_pdf_pages ────────────────────────────────────────────────────────────


EDGE_CASES = {
    "whitespace_only_first": [(1, ""), (2, "Alpha beta gamma."), (3, "Delta.")],
    "whitespace_only_middle": [(1, "Alpha beta gamma."), (2, ""), (3, "Delta epsilon.")],
    "whitespace_only_last": [(1, "Alpha beta gamma."), (2, "Delta epsilon."), (3, "")],
    "internal_quad_newlines": [(1, "Line one.\n\n\n\nLine two.\n\n\n\n\nLine three.")],
    "long_pages": [(1, "A" * 900), (2, "B" * 900), (3, "C" * 900)],
    "many_tiny_pages": [(n, f"p{n} word") for n in range(1, 120)],
    "all_empty": [(1, ""), (2, " \n ")],
    "no_pages": [],
}


@pytest.mark.parametrize("name", sorted(EDGE_CASES))
def test_pieces_match_chunk_text_on_joined_pages(name):
    pages = [(n, t.strip()) for n, t in EDGE_CASES[name]]
    pieces = chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP)
    expected = chunk_text("\n\n".join(t for _, t in pages), CHUNK_SIZE, CHUNK_OVERLAP)
    assert [p["text"] for p in pieces] == expected
    _assert_pieces_consistent(pages, pieces)


def test_seeded_fuzz_matches_chunk_text_and_page_ranges():
    rng = random.Random(1)
    alphabet = "ab .\n"
    for _ in range(200):
        size = rng.choice([40, 120, 800])
        overlap = size // 5
        pages = []
        for n in range(1, rng.randint(1, 6) + 1):
            raw = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 300)))
            pages.append((n, raw.strip()))
        pieces = chunk_pdf_pages(pages, size, overlap)
        expected = chunk_text("\n\n".join(t for _, t in pages), size, overlap)
        assert [p["text"] for p in pieces] == expected
        _assert_pieces_consistent(pages, pieces)


def test_chunk_spanning_two_pages_gets_a_range():
    pages = [(1, "X" * 500), (2, "Y" * 500)]
    pieces = chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP)
    assert any(p["page_start"] == 1 and p["page_end"] == 2 for p in pieces)
    assert all(p["page_start"] == 1 for p in pieces if set(p["text"]) == {"X"})
    assert all(p["page_end"] == 2 for p in pieces if set(p["text"]) == {"Y"})


def test_skipped_empty_pages_keep_their_physical_numbers():
    pages = [(1, "Alpha."), (2, ""), (3, "Beta.")]
    pieces = chunk_pdf_pages(pages, CHUNK_SIZE, CHUNK_OVERLAP)
    assert len(pieces) == 1
    assert pieces[0]["page_start"] == 1
    assert pieces[0]["page_end"] == 3


# ── extract_pdf_pages ──────────────────────────────────────────────────────────


def test_extract_pdf_pages_numbers_pages_from_one_and_skips_empty_text(monkeypatch):
    monkeypatch.setattr(pypdf, "PdfReader", lambda source: _FakeReader(["  Alpha  ", None, "   ", "Gamma"]))
    pages, count = extract_pdf_pages("ignored.pdf")
    assert count == 4
    assert pages == [(1, "Alpha"), (3, ""), (4, "Gamma")]


def test_extract_pdf_pages_returns_empty_on_reader_failure(monkeypatch):
    def boom(source):
        raise ValueError("corrupt")

    monkeypatch.setattr(pypdf, "PdfReader", boom)
    assert extract_pdf_pages("broken.pdf") == ([], 0)


def test_extract_pdf_pages_returns_empty_when_a_page_raises(monkeypatch):
    monkeypatch.setattr(pypdf, "PdfReader", lambda source: _FakeReader(["Fine", RuntimeError("bad page")]))
    assert extract_pdf_pages("partly-broken.pdf") == ([], 0)


# ── ingest_from_api PDF branch ─────────────────────────────────────────────────


class _Resp:
    def __init__(self, payload=None, content=b""):
        self._payload = payload
        self.content = content

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


def test_ingest_from_api_stores_pdf_page_ranges_and_html_nulls(tmp_path, monkeypatch):
    from reliefweb_api import ingest_pipeline

    pdf_pages = ["Situation summary text. " * 25, "Shelter needs overview. " * 25, "Final notes. " * 20]
    fields = {
        "title": "Sitrep test",
        "date": {"original": "2025-01-15"},
        "source": [{"shortname": "UNHCR"}],
        "country": [{"name": "Sudan"}],
        "body-html": "<p>HTML body paragraph for the report.</p>",
        "file": [{"mimetype": "application/pdf", "url": "https://example.invalid/r.pdf", "filesize": 1000}],
    }
    payload = {"data": [{"fields": fields}]}

    def fake_retry(method, url, **kwargs):
        if url.endswith(".pdf"):
            return _Resp(content=b"%PDF-fake")
        return _Resp(payload=payload)

    monkeypatch.setattr(ingest_pipeline, "retry_request", fake_retry)
    monkeypatch.setattr(ingest_pipeline, "_archive_pdf_to_r2", lambda report_id, data: None)
    monkeypatch.setattr(pypdf, "PdfReader", lambda source: _FakeReader(pdf_pages))
    monkeypatch.setenv("INGEST_SKIP_VECTORSTORE", "true")

    db_path = str(tmp_path / "reliefweb.db")
    result = ingest_pipeline.ingest_from_api(777, db_path=db_path, chroma_dir=str(tmp_path / "chroma"))
    assert result["success"] is True

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT chunk_index, source_type, content, page_start, page_end FROM chunks "
        "WHERE report_id = ? ORDER BY chunk_index",
        (777,),
    ).fetchall()
    conn.close()

    html_rows = [r for r in rows if r["source_type"] == "html"]
    pdf_rows = [r for r in rows if r["source_type"] == "pdf"]
    assert html_rows and all(r["page_start"] is None and r["page_end"] is None for r in html_rows)
    assert pdf_rows
    assert all(r["page_start"] is not None and r["page_end"] is not None for r in pdf_rows)
    assert any(r["page_start"] != r["page_end"] for r in pdf_rows)

    metadata = {
        "title": "Sitrep test",
        "date": {"original": "2025-01-15"},
        "source": [{"shortname": "UNHCR"}],
        "countries": [{"name": "Sudan"}],
    }
    expected = [
        build_chunk_with_header(raw, metadata, "pdf")
        for raw in chunk_text("\n\n".join(p.strip() for p in pdf_pages), CHUNK_SIZE, CHUNK_OVERLAP)
    ]
    assert [r["content"] for r in pdf_rows] == expected
    assert min(r["page_start"] for r in pdf_rows) == 1
    assert max(r["page_end"] for r in pdf_rows) == 3


def test_ingest_from_api_stores_the_archived_pdf_key(tmp_path, monkeypatch):
    from reliefweb_api import ingest_pipeline

    fields = {
        "title": "Archive test",
        "date": {"original": "2025-01-15"},
        "source": [{"shortname": "OCHA"}],
        "country": [{"name": "Sudan"}],
        "file": [{"mimetype": "application/pdf", "url": "https://example.invalid/a.pdf", "filesize": 1000}],
    }
    payload = {"data": [{"fields": fields}]}

    def fake_retry(method, url, **kwargs):
        return _Resp(content=b"%PDF-fake") if url.endswith(".pdf") else _Resp(payload=payload)

    monkeypatch.setattr(ingest_pipeline, "retry_request", fake_retry)
    monkeypatch.setattr(ingest_pipeline, "_archive_pdf_to_r2", lambda report_id, data: f"reports/{report_id}.pdf")
    monkeypatch.setattr(pypdf, "PdfReader", lambda source: _FakeReader(["Archived page text. " * 20]))
    monkeypatch.setenv("INGEST_SKIP_VECTORSTORE", "true")

    db_path = str(tmp_path / "reliefweb.db")
    result = ingest_pipeline.ingest_from_api(778, db_path=db_path, chroma_dir=str(tmp_path / "chroma"))
    assert result["success"] is True
    assert result["source_object_key"] == "reports/778.pdf"

    conn = sqlite3.connect(db_path)
    stored = conn.execute("SELECT source_object_key FROM reports WHERE report_id = 778").fetchone()[0]
    conn.close()
    assert stored == "reports/778.pdf"


# ── migration of an old chunks table ───────────────────────────────────────────


def test_old_database_gains_page_columns_and_second_open_is_a_noop(tmp_path):
    db_path = str(tmp_path / "old.db")
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE reports (
            report_id INTEGER PRIMARY KEY, title TEXT NOT NULL, date TEXT, source TEXT,
            url TEXT, countries TEXT, themes TEXT, format_type TEXT, language TEXT,
            has_pdf INTEGER DEFAULT 0, has_content INTEGER DEFAULT 0, pdf_pages INTEGER DEFAULT 0,
            total_chunks INTEGER DEFAULT 0, ingested_at TEXT NOT NULL
        );
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL, source_type TEXT NOT NULL, content TEXT NOT NULL,
            char_count INTEGER, UNIQUE (report_id, chunk_index)
        );
        INSERT INTO reports (report_id, title, ingested_at) VALUES (1, 'Old', '2025-01-01');
        INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count)
            VALUES (1, 0, 'pdf', 'old text', 8);
    """)
    conn.commit()
    conn.close()

    DatabaseManager(db_path)
    DatabaseManager(db_path)

    conn = sqlite3.connect(db_path)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(chunks)").fetchall()]
    row = conn.execute("SELECT content, page_start, page_end FROM chunks WHERE report_id = 1").fetchone()
    conn.close()
    assert "page_start" in columns
    assert "page_end" in columns
    assert row == ("old text", None, None)
