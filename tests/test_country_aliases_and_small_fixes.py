"""Small Faz B fixes: country aliases across corpus reads and Proposal evidence.

Fixture databases only, no network."""

import sqlite3

import pytest

from sightline_read import briefs, corpus, reports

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
def tr_corpus(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    rows = [
        (
            1,
            "Türkiye 3RP humanitarian needs update",
            "2026-11-20",
            "UNHCR",
            "https://rw.test/1",
            '["Türkiye"]',
            '["Displacement"]',
            "HTML",
            "English",
            0,
            1,
            0,
            1,
            "2026-11-21T06:10:00",
        ),
        (
            2,
            "Syria displacement funding snapshot",
            "2026-11-18",
            "OCHA",
            "https://rw.test/2",
            '["Syrian Arab Republic"]',
            '["Funding"]',
            "HTML",
            "English",
            0,
            1,
            0,
            1,
            "2026-11-21T06:10:00",
        ),
        (
            3,
            "Sudan cholera outbreak",
            "2026-11-10",
            "WHO",
            "https://rw.test/3",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            0,
            1,
            0,
            1,
            "2026-11-21T06:10:00",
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
        [
            (1, 0, "html", "Humanitarian needs, displacement and funding gaps for refugees in Türkiye.", 70),
            (2, 0, "html", "Humanitarian needs, displacement and funding in north-west Syria.", 60),
            (3, 0, "html", "Humanitarian needs as cholera spreads and displacement grows in Sudan.", 60),
        ],
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path
    corpus.configure("")


# ── Country aliases ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("Turkey", "Türkiye"),
        ("Türkiye", "Turkey"),
        ("TUR", "Türkiye"),
        ("syria", "Syrian Arab Republic"),
        ("DRC", "Democratic Republic of the Congo"),
        ("CAR", "Central African Republic"),
        ("UAE", "United Arab Emirates"),
        ("UK", "United Kingdom"),
        ("US", "United States"),
        ("Gaza Strip", "occupied Palestinian territory"),
    ],
)
def test_country_variants_expand_both_directions(given, expected):
    variants = corpus.country_variants(given)
    assert variants[0] == given
    assert expected.lower() in [v.lower() for v in variants]


def test_country_variants_keep_unknown_names():
    assert corpus.country_variants("Atlantis") == ["Atlantis"]
    assert corpus.country_variants("  ") == []


@pytest.mark.parametrize("given", ["Turkey", "Türkiye", "TUR"])
def test_search_finds_turkiye_reports_by_any_name(tr_corpus, given):
    result = corpus.search("humanitarian needs", filters=corpus.SearchFilters(countries=[given]))
    assert [i["report_id"] for i in result["items"]] == [1]


@pytest.mark.parametrize("given", ["Turkey", "Türkiye"])
def test_list_reports_and_browse_find_turkiye_by_any_name(tr_corpus, given):
    listed = reports.list_reports(country=given)
    assert [i["report_id"] for i in listed["items"]] == [1]
    browsed = reports.browse_corpus(country=given)
    assert [i["report_id"] for i in browsed["items"]] == [1]


def test_country_filter_still_excludes_other_countries(tr_corpus):
    assert [i["report_id"] for i in reports.list_reports(country="Syria")["items"]] == [2]
    assert [i["report_id"] for i in reports.list_reports(country="Sudan")["items"]] == [3]


# ── Proposal Studio evidence ────────────────────────────────────────────────


def test_proposal_context_returns_corpus_evidence(tr_corpus, monkeypatch):
    from sightline_read import indicators as sr_ind

    monkeypatch.setattr(sr_ind, "series", lambda *_a, **_kw: {"points": [], "tier_note": ""})
    ctx = briefs.proposal_country_context("SDN")
    assert not any(w.startswith("corpus_unavailable") for w in ctx["warnings"])
    assert [e["report_id"] for e in ctx["recent_evidence"]] == [3]
    assert ctx["recent_evidence"][0]["url"] == "https://rw.test/3"
    assert ctx["recent_evidence"][0]["date"]
    assert ctx["recent_evidence"][0]["source"]


def test_proposal_context_finds_turkiye_through_alias(tr_corpus, monkeypatch):
    from sightline_read import indicators as sr_ind

    monkeypatch.setattr(sr_ind, "series", lambda *_a, **_kw: {"points": [], "tier_note": ""})
    ctx = briefs.proposal_country_context("TUR")
    assert [e["report_id"] for e in ctx["recent_evidence"]] == [1]
