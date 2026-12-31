"""
Tests for the claim verification read layer (sightline_read.verify): number
extraction, match rules, citation resolution, excerpts and status counts.

Runs on a fixture database, no network.
"""

import itertools
import json
import sqlite3

import pytest

from sightline_read import corpus, verify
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
    "VALUES (?,?,?,?,?,?,?,?,?,0,1,0,0,?)"
)
CHUNK_INSERT = "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)"

REPORTS = {
    7: ("Sudan cholera response: 42 districts", "https://reliefweb.int/node/7"),
    8: ("Khartoum cholera update", "https://rw.test/8/"),
    9: ("Uploaded field note", "manual://uploaded.pdf"),
    10: ("Injection test report", "https://rw.test/10"),
}

CHUNKS = [
    (7, 0, "html", "An estimated 25,612,000 people need assistance, including 1,200,000 children."),
    (7, 1, "html", "Funding coverage reached 8.2% of requirements; 8.6 million people are displaced."),
    (7, 2, "html", "Table 2\nState | Cases | CFR (%)\nKhartoum | 3,450 | 15,6\n"),
    (7, 3, "html", "Gezira | 1.234 | 2,1\nKassala | 740\u00a0000 internally displaced"),
    (7, 4, "pdf", "PDF annex: 9,999 households surveyed."),
    (8, 0, "html", "Cholera cases rose to 12k in Khartoum."),
    (8, 1, "html", "Water points were rehabilitated in three districts."),
    (8, 2, "html", "Health partners report that 25.6 million people are in need of health services."),
    (8, 3, "html", "Four convoys reached the north during the reporting period."),
    (9, 0, "pdf", "Private note: 5,000 people."),
    (
        10,
        0,
        "html",
        "<script>alert(1)</script> 6,543 people [x](javascript:alert(1)) data:text/html,<b>x</b>",
    ),
]


def _header(title: str, source_type: str) -> str:
    return f"[REPORT: {title} | SOURCE: OCHA | DATE: 2026-11-20 | COUNTRIES: Sudan | TYPE: {source_type.upper()}]\n"


@pytest.fixture()
def corpus_db(tmp_path):
    """Headered chunks, so every test also proves the header is kept out of the figures."""
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    for report_id, (title, url) in REPORTS.items():
        conn.execute(
            REPORT_INSERT,
            (report_id, title, "2026-11-20", "OCHA", url, '["Sudan"]', '["Health"]', "HTML", "English", "2026-11-21"),
        )
    ids = {}
    for report_id, chunk_index, source_type, body in CHUNKS:
        content = _header(REPORTS[report_id][0], source_type) + body
        cur = conn.execute(CHUNK_INSERT, (report_id, chunk_index, source_type, content, len(body)))
        ids[(report_id, chunk_index)] = cur.lastrowid
    conn.commit()
    conn.close()
    corpus.configure(str(path))
    try:
        yield ids
    finally:
        corpus.configure("")


def _check(text: str, **citation) -> dict:
    return verify.verify_claims([{"text": text, **citation}])["items"][0]


# ── Number extraction ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, expected",
    [
        ("25.6 million", [25_600_000.0]),
        ("8%", [8.0]),
        ("8 percent", [8.0]),
        ("8 per cent", [8.0]),
        ("%8", [8.0]),
        ("yüzde 8", [8.0]),
        ("8.2 percent", [8.2]),
        ("%8,2", [8.2]),
        ("1,200,000", [1_200_000.0]),
        ("1.2 million", [1_200_000.0]),
        ("15,6", [15.6]),
        ("8.6M", [8_600_000.0]),
        ("12k", [12_000.0]),
        ("740\u00a0000", [740_000.0]),
        ("1.200.000", [1_200_000.0]),
    ],
)
def test_extract_numbers_values(text, expected):
    mentions, _ = verify.extract_numbers(text)
    assert [m.values[0] for m in mentions] == pytest.approx(expected)


def test_extract_numbers_percent_flags():
    mentions, _ = verify.extract_numbers("8 percent and %9 and yüzde 10 and 11%")
    assert [m.percent for m in mentions] == [True, True, True, True]
    mentions, _ = verify.extract_numbers("8 percentage points")
    assert [m.percent for m in mentions] == [False]


def test_extract_numbers_one_group_keeps_both_readings():
    mentions, _ = verify.extract_numbers("1,200 candidates")
    assert 1200.0 in mentions[0].values
    assert 1.2 in mentions[0].values


def test_extract_numbers_plain_spaces_are_not_separators():
    mentions, _ = verify.extract_numbers("740 000")
    assert [m.values[0] for m in mentions] == [740.0, 0.0]


@pytest.mark.parametrize("text", ["[3]", "2026", "Q3", "H5N1", "1st", "https://x.test/2024/55"])
def test_extract_numbers_ignores_non_figures(text):
    mentions, _ = verify.extract_numbers(text)
    assert mentions == []


def test_extract_numbers_lists_dates_and_years_as_ignored():
    mentions, ignored = verify.extract_numbers("On 2026-11-20 and in 2026, 5 people")
    assert [m.values[0] for m in mentions] == [5.0]
    assert "2026-11-20" in ignored
    assert "2026" in ignored


# ── Citation resolution and matching ───────────────────────────────────────


def test_exact_match_by_chunk_id(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)])
    assert item["status"] == "supported"
    assert item["citation"]["resolved_by"] == "chunk_id"
    assert item["citation"]["chunk_id"] == corpus_db[(7, 0)]
    number = item["numbers"][0]
    assert number["found"] is True
    assert number["match"] == "exact"
    assert number["in_cited_chunk"] is True


def test_rounded_claim_matches_precise_source(corpus_db):
    item = _check("The response reaches 25.6 million people in need.", chunk_id=corpus_db[(7, 0)])
    assert item["status"] == "supported"
    assert item["numbers"][0]["match"] == "rounded"


def test_decimal_million_matches_thousands_separated_source(corpus_db):
    item = _check("1.2 million children need help.", chunk_id=corpus_db[(7, 0)])
    assert item["status"] == "supported"
    assert item["numbers"][0]["match"] == "exact"


def test_precise_claim_is_not_matched_by_rounded_source(corpus_db):
    item = _check("25,612,000 people are in need.", chunk_id=corpus_db[(8, 2)])
    assert item["status"] == "not_found_in_source"
    assert item["numbers"][0]["found"] is False


def test_percent_claim_matches_rounded_percent(corpus_db):
    item = _check("Funding coverage was 8%.", chunk_id=corpus_db[(7, 1)])
    assert item["status"] == "supported"
    assert item["numbers"][0]["match"] == "rounded"


@pytest.mark.parametrize("text", ["Coverage was 8.2 percent.", "Coverage was %8,2."])
def test_percent_forms_match_exactly(corpus_db, text):
    item = _check(text, chunk_id=corpus_db[(7, 1)])
    assert item["status"] == "supported"
    assert item["numbers"][0]["match"] == "exact"


def test_bare_column_matches_when_passage_names_the_unit(corpus_db):
    item = _check("CFR was 15.6%.", chunk_id=corpus_db[(7, 2)])
    assert item["status"] == "supported"
    assert item["numbers"][0]["match"] == "unit_in_context"


def test_percent_claim_needs_percent_in_passage(corpus_db):
    item = _check("Gezira CFR was 2.1%.", chunk_id=corpus_db[(7, 3)])
    assert item["status"] == "not_found_in_source"


def test_some_figures_found_is_partially_supported(corpus_db):
    item = _check("Khartoum had 3,450 cases and 77,777 deaths.", chunk_id=corpus_db[(7, 2)])
    assert item["status"] == "partially_supported"
    assert [n["found"] for n in item["numbers"]] == [True, False]


def test_neighbouring_chunk_is_searched(corpus_db):
    item = _check("Kassala had 740,000 internally displaced people.", chunk_id=corpus_db[(7, 2)])
    assert item["status"] == "supported"
    number = item["numbers"][0]
    assert number["in_cited_chunk"] is False
    assert number["chunk_id"] == corpus_db[(7, 3)]
    assert number["chunk_index"] == 3


SPACED = "WHO supported campaigns in West Kordofan, reaching 915 377 people. "


@pytest.mark.parametrize(
    ("passage", "claim", "status"),
    [
        (SPACED, "Campaigns reached 915,377 people.", "supported"),
        (SPACED, "Campaigns reached 0.92 million people.", "supported"),
        (SPACED, "Campaigns reached 915,378 people.", "not_found_in_source"),
        ("Aid needs 1 234 567 USD this year.", "Aid needs 1,234,567 USD.", "supported"),
        ("Aid needs 1 234.5 million USD.", "Aid needs 1,234.5 million USD.", "supported"),
        # Another group's figure is a conflict, as it is with "915,377".
        ("Reached: 915 377 girls and 412 200 boys.", "It reached 915,377 boys.", "context_conflict"),
        ("Reached: 915 377 girls and 412 200 boys.", "It reached 412,200 boys.", "supported"),
        # A row of cells is not one number.
        ("Kassala 45 120 300 12", "Kassala had 45,120,300 cases.", "not_found_in_source"),
        ("In 2026 915 377 people were reached.", "Aid reached 2,026,915,377 people.", "not_found_in_source"),
        ("Published 12/10/2026 300 people came.", "Aid reached 2,026,300 people.", "not_found_in_source"),
        ("Tents: 1234 567", "Aid gave 1,234,567 tents.", "not_found_in_source"),
        ("WASH 12 450\nHealth 38% 45 120\nShelter 7 300", "WASH reached 12,450 households.", "not_found_in_source"),
        ("WASH 12 450 Health 38% 45 120 Shelter 7 300", "Shelter reached 7,300 households.", "not_found_in_source"),
        ("Kassala 45 120", "Kassala had 45,120 cases.", "not_found_in_source"),
        ("Kassala 45 120", "Kassala had about 45 thousand cases.", "not_found_in_source"),
        ("Kassala 38% 45 120", "Kassala had 45,120 cases.", "not_found_in_source"),
        ("Kassala 45 120 $300", "Kassala had 45,120 cases.", "not_found_in_source"),
        ("Kassala 45 120 - 12", "Kassala had 45,120 cases.", "not_found_in_source"),
        ("Kassala 45 120 n/a 7", "Kassala had 45,120 cases.", "not_found_in_source"),
        ("displaced households 45 120\nsites 3 200", "Displaced: 45,120 households.", "not_found_in_source"),
        ("Those are in Phase 3 500 people died.", "In all 3,500 people died.", "not_found_in_source"),
        ("Those are in phase 3 500 people died.", "In all 3,500 people died.", "not_found_in_source"),
        ("On December 12 300 people fled.", "Some 12,300 people fled.", "not_found_in_source"),
        ("On 10-12 300 people fled.", "Some 12,300 people fled.", "not_found_in_source"),
        ("COVID-19 300 cases were found.", "Some 19,300 cases were found.", "not_found_in_source"),
        ("Among children under 5 300 were treated.", "Some 5,300 children were treated.", "not_found_in_source"),
        ("Children aged 5 to 17 300 were treated.", "Some 17,300 children were treated.", "not_found_in_source"),
        ("See Table 2 150 households got kits.", "Some 2,150 households got kits.", "not_found_in_source"),
        ("DTM Round 22 450 sites were assessed.", "DTM assessed 22,450 sites.", "not_found_in_source"),
        ("Le 12 mars 300 personnes.", "Some 12,300 people fled.", "not_found_in_source"),
        ("Crops on 1 234 567ha were lost.", "Crops on 1,234 ha were lost.", "not_found_in_source"),
        ("Some 915 377 people were reached.", "Aid reached 915,377 people.", "supported"),
        ("Aid reached many (915 377) in May.", "Aid reached 915,377 people.", "supported"),
        ("| Kassala | 915 377 |", "Kassala: 915,377 people.", "supported"),
        ("Funding of US$ 915 377 came.", "Funding was 915,377 USD.", "supported"),
        ("Environ 915 377 personnes aidées.", "Aid reached 915,377 people.", "supported"),
        ("The total reached 915 377.", "Aid reached 915,377 people.", "supported"),
        ("Families in camp 7 300 tents.", "Some 7,300 tents.", "not_found_in_source"),
        ("In phase: 3 500 people died.", "Some 3,500 people died.", "not_found_in_source"),
        ("A total of 45 000 IDPs fled.", "Some 45,000 IDPs fled.", "supported"),
        # The separate readings stay.
        ("Kassala 45 120", "Kassala had 120 cases.", "supported"),
    ],
)
def test_figures_grouped_with_plain_spaces_in_the_source(tmp_path, passage, claim, status):
    path = tmp_path / "spaced.db"
    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    conn.execute(REPORT_INSERT, (1, "Update", "2026-12-01", "WHO", "https://rw.test/1", "[]", "[]", "", "en", "x"))
    chunk_id = conn.execute(CHUNK_INSERT, (1, 0, "html", passage, len(passage))).lastrowid
    conn.commit()
    conn.close()
    corpus.configure(str(path))
    try:
        item = _check(claim, chunk_id=chunk_id)
    finally:
        corpus.configure("")
    assert item["status"] == status


def test_neighbour_of_other_source_type_is_not_searched(corpus_db):
    item = _check("9,999 households were surveyed.", chunk_id=corpus_db[(7, 3)])
    assert item["status"] == "not_found_in_source"


def test_unknown_chunk_id(corpus_db):
    item = _check("Coverage was 8%.", chunk_id=999999)
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "chunk_id not found in the corpus"


def test_manual_upload_is_hidden_like_unknown_chunk(corpus_db):
    result = verify.verify_claims([{"text": "Uploaded figure 5,000 people.", "chunk_id": corpus_db[(9, 0)]}])
    item = result["items"][0]
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "chunk_id not found in the corpus"
    payload = json.dumps(result)
    assert "Private note" not in payload
    assert "manual://" not in payload


def test_mismatched_report_id(corpus_db):
    item = _check("Coverage was 8%.", chunk_id=corpus_db[(7, 1)], report_id=8)
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "chunk_id does not belong to report_id"


@pytest.mark.parametrize(
    "url, text, report_id",
    [
        ("https://reliefweb.int/node/7/", "An estimated 25,612,000 people need help.", 7),
        ("http://www.reliefweb.int/node/7", "An estimated 25,612,000 people need help.", 7),
        ("https://rw.test/8", "Cholera cases rose to 12k.", 8),
    ],
)
def test_url_variants_resolve_to_the_report(corpus_db, url, text, report_id):
    item = _check(text, url=url)
    assert item["status"] == "supported"
    assert item["citation"]["resolved_by"] == "url"
    assert item["citation"]["report_id"] == report_id


def test_url_mode_picks_best_chunk_and_numbers_come_from_any_chunk(corpus_db):
    item = _check("Funding coverage reached 8.2% and 25,612,000 people need help.", url="https://reliefweb.int/node/7")
    assert item["status"] == "supported"
    assert "chunk_id" not in item["citation"]
    percent, people = item["numbers"]
    assert percent["chunk_index"] == 1
    assert people["chunk_index"] == 0


def test_unknown_url(corpus_db):
    item = _check("Coverage was 8%.", url="https://example.test/none")
    assert item["status"] == "citation_not_found"
    assert item["reason"].startswith("url does not match a report in the corpus")


def test_report_id_only(corpus_db):
    item = _check("Cholera cases rose to 12k.", report_id=8)
    assert item["status"] == "supported"
    assert item["citation"]["resolved_by"] == "report_id"


def test_no_citation_given(corpus_db):
    item = _check("Coverage was 8%.")
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "no citation given (table_id, chunk_id, url or report_id)"


def test_no_figures_with_valid_citation(corpus_db):
    item = _check("Cholera outbreak continues.", chunk_id=corpus_db[(8, 0)])
    assert item["status"] == "no_numbers"
    assert item["numbers"] == []


def test_no_figures_with_invalid_citation(corpus_db):
    item = _check("Cholera outbreak continues.", chunk_id=999999)
    assert item["status"] == "citation_not_found"


def test_invalid_claims_do_not_stop_the_others(corpus_db):
    claims = [
        "not-a-dict",
        {"text": "", "chunk_id": 1},
        {"text": "x" * (verify.MAX_CLAIM_CHARS + 1), "chunk_id": 1},
        {"text": "Cholera cases", "chunk_id": "abc"},
        {"text": "Funding coverage was 8%.", "chunk_id": corpus_db[(7, 1)]},
    ]
    result = verify.verify_claims(claims)
    statuses = [item["status"] for item in result["items"]]
    assert statuses == ["invalid", "invalid", "invalid", "invalid", "supported"]
    assert result["summary"]["invalid"] == 4
    assert result["summary"]["supported"] == 1


def test_numbers_are_capped_per_claim(corpus_db):
    text = " ".join(str(n) for n in range(1, 16)) + " people"
    item = _check(text, chunk_id=corpus_db[(7, 0)])
    assert len(item["numbers"]) == verify.MAX_NUMBERS_PER_CLAIM
    assert item["numbers_truncated"] is True


def test_report_scan_cap_is_reported(corpus_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_REPORT_CHUNKS", 2)
    item = _check("Cholera cases rose to 12k.", url="https://rw.test/8/")
    assert item["citation"]["scan_truncated"] is True


def test_excerpt_is_sanitised_and_capped(corpus_db):
    item = _check("6,543 people need help.", url="https://rw.test/10")
    assert item["status"] == "supported"
    excerpt = item["numbers"][0]["excerpt"]
    assert "<script" not in excerpt
    assert "<b>" not in excerpt
    assert "javascript:" not in excerpt
    assert "data:text/html" not in excerpt
    assert len(excerpt) <= verify.EXCERPT_CHARS + 2


def test_header_is_never_searched_or_quoted(corpus_db):
    # "42" appears only in the report title inside the chunk header.
    item = _check("42 people need help.", url="https://reliefweb.int/node/7")
    assert item["status"] == "not_found_in_source"
    assert "[REPORT:" not in json.dumps(item)

    item = _check("An estimated 25,612,000 people need help.", chunk_id=corpus_db[(7, 0)])
    assert item["numbers"][0]["found"] is True
    assert "[REPORT:" not in item["numbers"][0]["excerpt"]
    assert "SOURCE:" not in item["numbers"][0]["excerpt"]


def test_corpus_unavailable(tmp_path):
    corpus.configure(str(tmp_path / "missing.db"))
    try:
        result = verify.verify_claims([{"text": "Coverage was 8%.", "chunk_id": 1}])
    finally:
        corpus.configure("")
    assert result["corpus_available"] is False
    item = result["items"][0]
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "corpus unavailable"


def test_summary_counts_and_overall_line(corpus_db):
    claims = [
        {"text": "Funding coverage was 8%.", "chunk_id": corpus_db[(7, 1)]},
        {"text": "77,777 people.", "chunk_id": corpus_db[(7, 0)]},
        {"text": "Cholera outbreak continues.", "chunk_id": corpus_db[(8, 0)]},
    ]
    result = verify.verify_claims(claims)
    summary = result["summary"]
    assert summary["claims"] == 3
    assert summary["supported"] == 1
    assert summary["not_found_in_source"] == 1
    assert summary["no_numbers"] == 1
    assert sum(summary[s] for s in verify.STATUSES) == 3
    assert result["overall"].startswith("1 of 3 claims supported;")
    assert "textual presence" in result["method_note"]
    assert result["corpus_available"] is True


# ── Review fixes: rounding, primary reading, bad input, budget ─────────────


def _kind(claim: str, passage: str) -> str | None:
    """Match kind of the claim's first figure against the passage's figures."""
    claim_mention = verify.extract_numbers(claim)[0][0]
    passage_text = sanitize_passage(passage)
    for found in verify.extract_numbers(passage_text)[0]:
        kind = verify.match_kind(claim_mention, found, passage_text)
        if kind is not None:
            return kind
    return None


@pytest.mark.parametrize(
    "claim, passage",
    [
        ("The response reaches 1.2 million people.", "An estimated 1,180,000 people need aid."),
        ("Cholera cases: about 12k.", "Cholera cases reached 11,600 in Khartoum."),
        ("The response reaches 25.6 million people.", "An estimated 25,580,000 people need aid."),
    ],
)
def test_rounded_claim_accepts_source_slightly_below(claim, passage):
    assert _kind(claim, passage) == "rounded"


def test_rounded_claim_boundary_is_inclusive_and_just_past_it_fails():
    assert _kind("About 1.2 million people.", "1,150,000 people.") == "rounded"
    assert _kind("About 1.2 million people.", "1,149,999 people.") is None


def test_precise_claim_is_not_matched_by_rounder_source():
    assert _kind("25,612,000 people need aid.", "The total is 25.6 million people.") is None


def test_claim_uses_only_its_primary_reading():
    # "1,500 deaths" must not be read as 1.5 and matched against "CFR 1.5%".
    assert _kind("1,500 deaths were recorded.", "CFR 1.5% in the north.") is None


def test_bare_claim_number_does_not_match_percent_in_source():
    assert _kind("1,500 people were affected.", "Coverage was 1.5%.") is None
    assert _kind("8 people were displaced.", "Coverage was 8%.") is None


def test_percent_claim_does_not_match_bare_number_without_unit():
    assert _kind("Coverage was 8%.", "8 people were displaced.") is None


def test_thousands_claim_does_not_match_decimal_reading_in_source():
    assert _kind("3,450 cases were recorded.", "Rate 3.45 per unit.") is None


def test_turkish_style_decimal_claim_still_matches_thousands_source():
    assert _kind("The count was 1.200.", "The count was 1,200.") == "exact"


@pytest.mark.parametrize("chunk_id", [10**20, 2**63, 0, -4])
def test_out_of_range_chunk_id_is_invalid_and_batch_continues(corpus_db, chunk_id):
    claims = [
        {"text": "5 people", "chunk_id": chunk_id},
        {"text": "Funding coverage was 8%.", "chunk_id": corpus_db[(7, 1)]},
    ]
    result = verify.verify_claims(claims)
    assert [item["status"] for item in result["items"]] == ["invalid", "supported"]


def test_malformed_url_is_citation_not_found(corpus_db):
    item = _check("5 people", url="http://[::1")
    assert item["status"] == "citation_not_found"


def test_unexpected_error_in_one_claim_is_contained(corpus_db, monkeypatch):
    real_extract = verify.extract_numbers

    def flaky(text):
        if "BOOM" in text:
            raise RuntimeError("boom")
        return real_extract(text)

    monkeypatch.setattr(verify, "extract_numbers", flaky)
    claims = [
        {"text": "BOOM 5 people", "chunk_id": corpus_db[(7, 1)]},
        {"text": "Funding coverage was 8%.", "chunk_id": corpus_db[(7, 1)]},
    ]
    result = verify.verify_claims(claims)
    assert result["items"][0]["status"] == "invalid"
    assert result["items"][0]["reason"] == "could not be checked"
    assert result["items"][1]["status"] == "supported"


def test_scan_budget_sets_scan_truncated_and_chunk_claims_still_served(corpus_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 3)
    claims = [
        {"text": "Cholera cases rose to 12k.", "url": "https://rw.test/8/"},
        {"text": "Funding coverage was 8%.", "chunk_id": corpus_db[(7, 1)]},
    ]
    result = verify.verify_claims(claims)
    assert result["items"][0]["citation"]["scan_truncated"] is True
    assert result["items"][1]["status"] == "supported"


def test_exhausted_budget_limits_report_scans_only(corpus_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 0)
    item = _check("Cholera cases rose to 12k.", url="https://rw.test/8/")
    assert item["citation"]["scan_truncated"] is True
    assert item["status"] == "incomplete"
    assert item["numbers"][0]["found"] is None
    chunk_item = _check("Funding coverage was 8%.", chunk_id=corpus_db[(7, 1)])
    assert chunk_item["status"] == "supported"


# ── Scan budget: only cache misses are charged; cut-short scans are incomplete ──


@pytest.fixture()
def scan_db(tmp_path):
    """Node 20: 40 chunks, one figure each. Reports 21 and 22: one chunk each, no shared figures."""
    path = tmp_path / "scan.db"
    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    reports = {
        20: ("Long report", "https://reliefweb.int/node/20"),
        21: ("Short report A", "https://rw.test/21"),
        22: ("Short report B", "https://rw.test/22"),
    }
    for report_id, (title, url) in reports.items():
        conn.execute(
            REPORT_INSERT,
            (report_id, title, "2026-11-20", "OCHA", url, '["Sudan"]', '["Health"]', "HTML", "English", "2026-11-21"),
        )
    for k in range(40):
        body = f"Figure {k * 1000 + 7:,} people in district {k}."
        conn.execute(CHUNK_INSERT, (20, k, "html", body, len(body)))
    conn.execute(CHUNK_INSERT, (21, 0, "html", "Relief kits reached 5,000 households.", 35))
    conn.execute(CHUNK_INSERT, (22, 0, "html", "Shelters reached 7,000 families.", 30))
    conn.commit()
    conn.close()
    corpus.configure(str(path))
    try:
        yield
    finally:
        corpus.configure("")


def test_twenty_claims_on_one_long_report_are_all_supported(scan_db, monkeypatch):
    # The 40 chunks are parsed once (40 of the 50 budget); later claims reuse the parsed chunks.
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 50)
    claims = [
        {"text": f"Figure {k * 1000 + 7:,} people need help.", "url": "https://reliefweb.int/node/20"}
        for k in range(0, 40, 2)
    ]
    items = verify.verify_claims(claims)["items"]
    assert [item["status"] for item in items] == ["supported"] * 20
    assert all("scan_truncated" not in item["citation"] for item in items)


def test_claim_past_the_budget_is_incomplete_not_missing(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 1)
    claims = [
        {"text": "Relief kits reached 5,000 households.", "url": "https://rw.test/21"},
        {"text": "Shelters reached 7,000 families.", "url": "https://rw.test/22"},
    ]
    first, second = verify.verify_claims(claims)["items"]
    assert first["status"] == "supported"
    assert "scan_truncated" not in first["citation"]
    assert second["status"] == "incomplete"
    assert second["numbers"][0]["found"] is None
    assert second["citation"]["scan_truncated"] is True
    assert "cite the chunk_id instead" in second["citation"]["scan_reason"]


def test_parsed_chunks_are_matched_after_the_budget_is_spent(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 1)
    claims = [
        {"text": "Figure 7 people need help.", "url": "https://reliefweb.int/node/20"},
        {"text": "Figure 7 people and 7 people need help.", "url": "https://reliefweb.int/node/20"},
    ]
    first, second = verify.verify_claims(claims)["items"]
    assert first["status"] == "supported"
    assert second["status"] == "supported"
    assert second["citation"]["scan_truncated"] is True
    assert second["numbers"][0]["chunk_index"] == 0


def test_truncated_claim_keeps_found_figures_and_marks_the_rest_unknown(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 1)
    item = _check("Figure 7 people and 9,007 people need help.", url="https://reliefweb.int/node/20")
    assert item["status"] == "incomplete"
    assert [n["found"] for n in item["numbers"]] == [True, None]


def test_truncated_claim_with_every_figure_found_stays_supported(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 1)
    item = _check("Figure 7 people need help.", url="https://reliefweb.int/node/20")
    assert item["status"] == "supported"
    assert item["citation"]["scan_truncated"] is True


def test_incomplete_is_counted_in_summary_and_overall(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 1)
    claims = [
        {"text": "Relief kits reached 5,000 households.", "url": "https://rw.test/21"},
        {"text": "Shelters reached 7,000 families.", "url": "https://rw.test/22"},
    ]
    result = verify.verify_claims(claims)
    assert result["summary"]["incomplete"] == 1
    assert result["summary"]["not_found_in_source"] == 0
    assert sum(result["summary"][s] for s in verify.STATUSES) == 2
    assert "1 could not be fully checked" in result["overall"]


def test_method_note_states_precision_and_year_rules():
    assert "(1,200,000 vs 1.2 million) still counts as exact." in verify.METHOD_NOTE
    assert "Bare whole numbers from 1900 to 2100 are treated as years and not checked." in verify.METHOD_NOTE


def test_claim_echo_drops_script_schemes_and_collapses_whitespace(corpus_db):
    item = _check(
        "Cases   rose\n to 12k [x](javascript:alert(1)) vbscript:x data:text/html,<b>y</b>",
    )
    assert "javascript:" not in item["claim"]
    assert "vbscript:" not in item["claim"]
    assert "data:text/html" not in item["claim"]
    assert "  " not in item["claim"] and "\n" not in item["claim"]
    assert len(item["claim"]) <= 160


def test_ignored_numbers_are_capped(corpus_db):
    text = " ".join(f"[{n}]" for n in range(1, 21)) + " people"
    item = _check(text)
    assert len(item["ignored_numbers"]) == 12


def test_method_note_explains_ranges_and_labels():
    assert (
        "Ranges, signs and label numbers (phase, version, codes such as COVID-19) are read as plain numbers."
    ) in verify.METHOD_NOTE


# ── Page ranges (chunks.page_start / page_end) ─────────────────────────────


def test_legacy_schema_gives_null_page_keys_on_citation_and_numbers(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)])
    assert item["citation"]["page_start"] is None and item["citation"]["page_end"] is None
    number = item["numbers"][0]
    assert number["found"] is True
    assert "page_start" in number and number["page_start"] is None
    assert "page_end" in number and number["page_end"] is None


def test_report_mode_citation_has_no_page_keys_but_numbers_do(corpus_db):
    conn = sqlite3.connect(corpus.db_path())
    conn.execute("ALTER TABLE chunks ADD COLUMN page_start INTEGER")
    conn.execute("ALTER TABLE chunks ADD COLUMN page_end INTEGER")
    conn.execute("UPDATE chunks SET page_start = 4, page_end = 5 WHERE id = ?", (corpus_db[(7, 1)],))
    conn.commit()
    conn.close()

    item = _check("Funding coverage was 8.2% of requirements.", report_id=7)
    assert item["status"] == "supported"
    assert "page_start" not in item["citation"] and "page_end" not in item["citation"]
    number = item["numbers"][0]
    assert number["chunk_id"] == corpus_db[(7, 1)]
    assert (number["page_start"], number["page_end"]) == (4, 5)


def test_chunk_citation_and_found_numbers_carry_the_page_range(corpus_db):
    conn = sqlite3.connect(corpus.db_path())
    conn.execute("ALTER TABLE chunks ADD COLUMN page_start INTEGER")
    conn.execute("ALTER TABLE chunks ADD COLUMN page_end INTEGER")
    conn.execute("UPDATE chunks SET page_start = 2, page_end = 3 WHERE id = ?", (corpus_db[(7, 0)],))
    conn.commit()
    conn.close()

    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)])
    assert (item["citation"]["page_start"], item["citation"]["page_end"]) == (2, 3)
    number = item["numbers"][0]
    assert (number["page_start"], number["page_end"]) == (2, 3)


# ── Step 1: cited page (page / pages), page references in text, page_match ──


def _set_pages(pages: dict[int, tuple[int, int]]) -> None:
    """Add the page columns to the fixture corpus and set (page_start, page_end) per chunk id."""
    conn = sqlite3.connect(corpus.db_path())
    conn.execute("ALTER TABLE chunks ADD COLUMN page_start INTEGER")
    conn.execute("ALTER TABLE chunks ADD COLUMN page_end INTEGER")
    for chunk_id, (start, end) in pages.items():
        conn.execute("UPDATE chunks SET page_start = ?, page_end = ? WHERE id = ?", (start, end, chunk_id))
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({"page": 2}, (2, 2)),
        ({"page": "2"}, (2, 2)),
        ({"pages": "12"}, (12, 12)),
        ({"pages": "12-13"}, (12, 13)),
        ({"pages": "12\u201313"}, (12, 13)),
        ({"pages": "p. 12"}, (12, 12)),
        ({"pages": "pp. 12-13"}, (12, 13)),
        ({"page": None, "pages": "7"}, (7, 7)),
    ],
)
def test_valid_page_fields_are_the_cited_pages(corpus_db, fields, expected):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], **fields)
    assert item["status"] == "supported"
    assert item["cited_pages"] == {"start": expected[0], "end": expected[1], "source": "field"}


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"page": 0}, "page must be a positive integer"),
        ({"page": -3}, "page must be a positive integer"),
        ({"page": True}, "page must be a positive integer"),
        ({"page": "abc"}, "page must be a positive integer"),
        ({"page": verify.MAX_PAGE + 1}, "page must be a positive integer"),
        ({"pages": "13-12"}, 'pages must look like "12" or "12-13"'),
        ({"pages": "12-"}, 'pages must look like "12" or "12-13"'),
        ({"pages": "0"}, 'pages must look like "12" or "12-13"'),
        ({"pages": f"1-{verify.MAX_PAGE_SPAN + 1}"}, 'pages must look like "12" or "12-13"'),
        ({"pages": 12}, 'pages must look like "12" or "12-13"'),
        ({"page": 12, "pages": "12"}, "use page or pages, not both"),
    ],
)
def test_invalid_page_fields_make_the_claim_invalid_and_batch_continues(corpus_db, fields, reason):
    claims = [
        {"text": "An estimated 25,612,000 people need assistance.", "chunk_id": corpus_db[(7, 0)], **fields},
        {"text": "Funding coverage was 8.2%.", "chunk_id": corpus_db[(7, 1)]},
    ]
    first, second = verify.verify_claims(claims)["items"]
    assert first["status"] == "invalid"
    assert first["reason"] == reason
    assert second["status"] == "supported"


def test_page_reference_in_text_is_not_a_figure_and_is_listed_as_ignored(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance (p. 12).", chunk_id=corpus_db[(7, 0)])
    assert item["status"] == "supported"
    assert [n["text"] for n in item["numbers"]] == ["25,612,000"]
    assert "(p. 12)" in item["ignored_numbers"]


def test_page_reference_in_text_becomes_cited_page_when_no_field_is_sent(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance on page 12.", chunk_id=corpus_db[(7, 0)])
    assert item["cited_pages"] == {"start": 12, "end": 12, "source": "text"}


def test_page_range_in_text_is_the_cited_range(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance (pp. 12-13).", chunk_id=corpus_db[(7, 0)])
    assert item["cited_pages"] == {"start": 12, "end": 13, "source": "text"}


@pytest.mark.parametrize(
    "text",
    [
        "An estimated 25,612,000 people need assistance (p. 12) and (p. 14).",
        "An estimated 25,612,000 people need assistance (p. 0).",
    ],
)
def test_unusable_or_ambiguous_page_references_give_no_cited_page(corpus_db, text):
    item = _check(text, chunk_id=corpus_db[(7, 0)])
    assert "cited_pages" not in item
    assert item["status"] == "supported"


def test_field_page_wins_over_page_reference_in_text(corpus_db):
    item = _check(
        "An estimated 25,612,000 people need assistance (p. 14).",
        chunk_id=corpus_db[(7, 0)],
        page=12,
    )
    assert item["cited_pages"] == {"start": 12, "end": 12, "source": "field"}
    assert "(p. 14)" in item["ignored_numbers"]


def test_page_match_is_true_or_false_against_the_chunk_pages(corpus_db):
    _set_pages({corpus_db[(7, 0)]: (2, 3)})
    on_page = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], page=3)
    assert on_page["numbers"][0]["page_match"] is True
    assert "page_mismatch" not in on_page
    assert "warnings" not in on_page

    off_page = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], page=9)
    assert off_page["numbers"][0]["page_match"] is False
    assert off_page["numbers"][0]["found"] is True


def test_page_mismatch_is_a_warning_and_does_not_change_the_status(corpus_db):
    _set_pages({corpus_db[(7, 0)]: (2, 3)})
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], page=9)
    assert item["status"] == "supported"
    assert item["page_mismatch"] is True
    assert len(item["warnings"]) == 1
    assert "page" in item["warnings"][0]


def test_page_mismatch_needs_every_found_figure_off_the_cited_page(corpus_db):
    _set_pages({corpus_db[(7, 0)]: (2, 3)})
    item = _check(
        "An estimated 25,612,000 people and 1,200,000 children need assistance.",
        chunk_id=corpus_db[(7, 0)],
        page=9,
    )
    assert [n["page_match"] for n in item["numbers"]] == [False, False]
    assert item["page_mismatch"] is True


def test_page_match_is_null_when_passage_pages_are_unknown(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], page=3)
    assert item["numbers"][0]["found"] is True
    assert item["numbers"][0]["page_match"] is None
    assert "page_mismatch" not in item


def test_no_cited_page_means_no_page_match_keys(corpus_db):
    _set_pages({corpus_db[(7, 0)]: (2, 3)})
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)])
    assert "cited_pages" not in item
    assert "page_match" not in item["numbers"][0]


def test_report_mode_figure_is_taken_from_the_chunk_on_the_cited_page(corpus_db):
    conn = sqlite3.connect(corpus.db_path())
    body = "Funding coverage reached 8.2% of requirements in the north."
    conn.execute(CHUNK_INSERT, (7, 5, "html", _header(REPORTS[7][0], "html") + body, len(body)))
    conn.commit()
    later_id = conn.execute("SELECT id FROM chunks WHERE report_id = 7 AND chunk_index = 5").fetchone()[0]
    conn.close()
    _set_pages({corpus_db[(7, 1)]: (4, 5), later_id: (9, 9)})

    claim = "Funding coverage reached 8.2% of requirements."
    unpaged = _check(claim, report_id=7)
    assert unpaged["numbers"][0]["chunk_id"] == corpus_db[(7, 1)]

    paged = _check(claim, report_id=7, page=9)
    assert paged["numbers"][0]["chunk_id"] == later_id
    assert paged["numbers"][0]["page_match"] is True


def test_chunk_mode_page_decides_between_cited_chunk_and_neighbour(corpus_db):
    conn = sqlite3.connect(corpus.db_path())
    conn.execute(
        "UPDATE chunks SET content = ? WHERE id = ?",
        (
            _header(REPORTS[7][0], "html") + "Funding coverage reached 8.2% of requirements in the south.",
            corpus_db[(7, 0)],
        ),
    )
    conn.commit()
    conn.close()
    _set_pages({corpus_db[(7, 1)]: (4, 5), corpus_db[(7, 0)]: (9, 9)})

    item = _check("Funding coverage reached 8.2% of requirements.", chunk_id=corpus_db[(7, 1)], page=9)
    number = item["numbers"][0]
    assert number["chunk_id"] == corpus_db[(7, 0)]
    assert number["in_cited_chunk"] is False
    assert number["page_match"] is True


def test_chunk_mode_without_page_keeps_the_cited_chunk(corpus_db):
    _set_pages({corpus_db[(7, 1)]: (4, 5), corpus_db[(7, 0)]: (9, 9)})
    item = _check("Funding coverage reached 8.2% of requirements.", chunk_id=corpus_db[(7, 1)])
    assert item["numbers"][0]["chunk_id"] == corpus_db[(7, 1)]
    assert item["numbers"][0]["in_cited_chunk"] is True


def test_method_note_explains_page_match(corpus_db):
    assert "1-based PDF page" in verify.METHOD_NOTE
    assert "warning, not a status" in verify.METHOD_NOTE


def test_summary_counts_page_mismatch(corpus_db):
    _set_pages({corpus_db[(7, 0)]: (2, 3)})
    claims = [
        {"text": "An estimated 25,612,000 people need assistance.", "chunk_id": corpus_db[(7, 0)], "page": 9},
        {"text": "An estimated 25,612,000 people need assistance.", "chunk_id": corpus_db[(7, 0)], "page": 2},
    ]
    summary = verify.verify_claims(claims)["summary"]
    assert summary["page_mismatch"] == 1
    assert summary["supported"] == 2


# ── Step 2: context check (words and layout around a found figure) ─────────

LAYOUT_A = "Lack of civil documentation | Refugee returnees 8% | IDP returnees 10% | Host community 6%"
LAYOUT_B = "Indicator | Refugee returnees | IDP returnees | Host community\nLack of civil documentation | 8% | 10% | 6%"
LAYOUT_C = (
    "Indicator Refugee returnees IDP returnees Host community\n"
    "Lack of civil documentation 8% 10% 6%\n"
    "Lack of birth registration 7% 9% 4%"
)
LAYOUT_D = "Lack of civil documentation Refugee returnees 8% IDP returnees 10% Host community 6%"
LAYOUT_E = "Refugee returnees IDP returnees Host community\n8%\n10%\n6%"
CONFLICT_CLAIM = "10% of refugee returnees lack civil documentation"
CONSISTENT_CLAIM = "8% of refugee returnees lack civil documentation"
CONFLICT_PAIR = [{"claim": "refugee returnees", "source": "IDP returnees"}]


def _add_chunk(report_id: int, body: str, chunk_index: int = 0, source_type: str = "html") -> int:
    """Insert one chunk (creating its report on first use) into the fixture corpus and return its id."""
    title = f"Context fixture {report_id}"
    conn = sqlite3.connect(corpus.db_path())
    if conn.execute("SELECT 1 FROM reports WHERE report_id = ?", (report_id,)).fetchone() is None:
        conn.execute(
            REPORT_INSERT,
            (
                report_id,
                title,
                "2026-11-20",
                "OCHA",
                f"https://rw.test/context/{report_id}",
                '["Sudan"]',
                '["Health"]',
                "HTML",
                "English",
                "2026-11-21",
            ),
        )
    content = _header(title, source_type) + body
    cur = conn.execute(CHUNK_INSERT, (report_id, chunk_index, source_type, content, len(body)))
    conn.commit()
    chunk_id = cur.lastrowid
    conn.close()
    return chunk_id


@pytest.mark.parametrize(
    "report_id, body, basis",
    [
        (41, LAYOUT_A, "table_cell"),
        (42, LAYOUT_B, "table_column"),
        (43, LAYOUT_C, "table_aligned"),
        (44, LAYOUT_D, "segment"),
        (45, LAYOUT_E, "table_aligned"),
    ],
)
def test_other_group_next_to_the_figure_is_a_context_conflict_in_every_layout(corpus_db, report_id, body, basis):
    chunk = _add_chunk(report_id, body)
    item = _check(CONFLICT_CLAIM, chunk_id=chunk)
    assert item["status"] == "context_conflict"
    number = item["numbers"][0]
    assert number["found"] is True
    assert number["context"] == "conflicting"
    assert number["context_basis"] == basis
    assert number["qualifier_conflicts"] == CONFLICT_PAIR
    assert item["context_conflicts"] == 1
    assert item["warnings"] == [
        'figure "10%" sits next to IDP returnees, not refugee returnees; check the row',
    ]


@pytest.mark.parametrize(
    "report_id, body, basis",
    [
        (51, LAYOUT_A, "table_cell"),
        (52, LAYOUT_B, "table_column"),
        (53, LAYOUT_C, "table_aligned"),
        (54, LAYOUT_D, "segment"),
    ],
)
def test_same_group_next_to_the_figure_is_consistent_in_every_layout(corpus_db, report_id, body, basis):
    chunk = _add_chunk(report_id, body)
    item = _check(CONSISTENT_CLAIM, chunk_id=chunk)
    assert item["status"] == "supported"
    number = item["numbers"][0]
    assert number["context"] == "consistent"
    assert number["context_basis"] == basis
    assert number["terms_found"] == ["lack", "civil", "documentation"]
    assert number["terms_missing"] == []
    assert "qualifier_conflicts" not in number
    assert "context_conflicts" not in item


def test_value_only_lines_give_a_weak_context_for_a_supported_figure(corpus_db):
    # One value per line has no row label to compare, so the match is not confirmed by words.
    chunk = _add_chunk(45, LAYOUT_E)
    item = _check(CONSISTENT_CLAIM, chunk_id=chunk)
    assert item["status"] == "supported"
    assert item["numbers"][0]["context"] == "weak"
    assert item["numbers"][0]["context_basis"] == "table_aligned"


def test_figure_missing_from_every_layout_is_not_a_context_problem(corpus_db):
    chunk = _add_chunk(41, LAYOUT_A)
    item = _check("18% of refugee returnees lack civil documentation", chunk_id=chunk)
    assert item["status"] == "not_found_in_source"
    assert "context" not in item["numbers"][0]


def test_extra_column_makes_the_row_ambiguous_and_the_context_weak(corpus_db):
    body = "Indicator Total Refugee returnees IDP returnees Host community\nLack of civil documentation 12% 8% 10% 6%"
    chunk = _add_chunk(46, body)
    item = _check(CONSISTENT_CLAIM, chunk_id=chunk)
    assert item["status"] == "supported"
    number = item["numbers"][0]
    assert number["context"] == "weak"
    assert number["context_basis"] == "table_row"
    assert number["context_reason"] == "several groups named near the figure"


def test_prose_with_two_groups_is_weak_not_conflicting(corpus_db):
    body = "Among refugee returnees, 8% lacked civil documentation, compared with 10% of IDP returnees."
    chunk = _add_chunk(47, body)
    item = _check(CONFLICT_CLAIM, chunk_id=chunk)
    assert item["status"] == "supported"
    assert item["numbers"][0]["context"] == "weak"
    assert item["numbers"][0]["context_basis"] == "sentence"


def test_turkish_claim_with_known_qualifier_can_conflict(corpus_db):
    body = "Belge eksikliği | Geri dönen mülteciler 8% | Geri dönen yerinden edilmiş kişiler 10%"
    chunk = _add_chunk(48, body)
    item = _check("Geri dönen mültecilerin %10'u belgesiz", chunk_id=chunk)
    assert item["status"] == "context_conflict"
    assert item["numbers"][0]["context"] == "conflicting"
    assert item["numbers"][0]["qualifier_conflicts"] == CONFLICT_PAIR


def test_turkish_claim_without_known_qualifier_is_unverified_and_still_supported(corpus_db):
    body = "Belge eksikliği | Geri dönen mülteciler 8% | Geri dönen yerinden edilmiş kişiler 10%"
    chunk = _add_chunk(49, body)
    item = _check("%8'i belge eksikliği yaşıyor", chunk_id=chunk)
    assert item["status"] == "supported"
    number = item["numbers"][0]
    assert number["context"] == "unverified"
    assert number["context_reason"] == "claim language not comparable; only known qualifiers were checked"


def test_year_in_prose_is_weak_not_a_conflict(corpus_db):
    chunk = _add_chunk(50, "As of December 2024, coverage was 8%.")
    item = _check("8% coverage in 2025", chunk_id=chunk)
    assert item["status"] == "supported"
    number = item["numbers"][0]
    assert number["context"] == "weak"
    assert number["context_basis"] == "sentence"
    assert number["context_reason"] == "a different year or quarter is named near the figure"
    assert "qualifier_conflicts" not in number


def test_cited_chunk_loses_to_a_neighbour_whose_words_agree(corpus_db):
    cited = _add_chunk(55, "Lack of civil documentation | Refugee returnees 8% | IDP returnees 10%", chunk_index=0)
    neighbour = _add_chunk(55, "Lack of civil documentation | Refugee returnees 10%", chunk_index=1)
    item = _check(CONFLICT_CLAIM, chunk_id=cited)
    number = item["numbers"][0]
    assert number["chunk_id"] == neighbour
    assert number["in_cited_chunk"] is False
    assert number["context"] == "consistent"
    assert item["status"] == "supported"


def test_context_tries_are_capped_per_figure(corpus_db, monkeypatch):
    cited = _add_chunk(56, "Lack of civil documentation | Refugee returnees 8% | IDP returnees 10%", chunk_index=0)
    _add_chunk(56, "Lack of civil documentation | Refugee returnees 10%", chunk_index=1)
    calls = []
    real_compare = verify.claim_context.compare

    def counting(side, passage):
        calls.append(1)
        return real_compare(side, passage)

    monkeypatch.setattr(verify.claim_context, "compare", counting)
    monkeypatch.setattr(verify, "MAX_CONTEXT_TRIES", 1)
    item = _check(CONFLICT_CLAIM, chunk_id=cited)
    assert len(calls) == 1
    assert item["numbers"][0]["chunk_id"] == cited
    assert item["status"] == "context_conflict"


def test_context_conflict_in_partial_status_keeps_the_status_and_warns(corpus_db):
    chunk = _add_chunk(57, LAYOUT_A)
    item = _check(CONFLICT_CLAIM + " and 18% need shelter", chunk_id=chunk)
    assert item["status"] == "partially_supported"
    assert item["context_conflicts"] == 1
    assert len(item["warnings"]) == 1


def test_summary_counts_context_conflict_and_overall_line(corpus_db):
    chunk = _add_chunk(58, LAYOUT_A)
    claims = [
        {"text": CONFLICT_CLAIM, "chunk_id": chunk},
        {"text": CONSISTENT_CLAIM, "chunk_id": chunk},
    ]
    result = verify.verify_claims(claims)
    assert result["summary"]["context_conflict"] == 1
    assert result["summary"]["supported"] == 1
    assert sum(result["summary"][s] for s in verify.STATUSES) == 2
    assert "1 with a figure next to a different group, period or row (context_conflict);" in result["overall"]


def test_method_note_explains_the_context_check(corpus_db):
    assert "compared with the words around it in the source" in verify.METHOD_NOTE
    assert "context is consistent, weak, conflicting" in verify.METHOD_NOTE
    assert "flattened tables can still mislead it" in verify.METHOD_NOTE


# ── Review fixes: false context conflicts and nits ─────────────────────────

_REVIEW_REPORTS = itertools.count(100)


def _assert_no_context_conflict(item: dict) -> None:
    assert item["status"] != "context_conflict"
    assert all(number.get("context") != "conflicting" for number in item["numbers"])


def _review_item(claim: str, body: str, corpus_db) -> dict:
    chunk = _add_chunk(next(_REVIEW_REPORTS), body)
    return _check(claim, chunk_id=chunk)


@pytest.mark.parametrize(
    "claim, body",
    [
        (
            "8% of refugee returnees lack documentation",
            "Compared with host communities, 8% of refugee returnees lack documentation.",
        ),
        ("40% of refugees have documents", "Unlike IDPs, 40% of refugees have documents."),
        ("30% of men reported", "In 2025, 40% of women and 30% of men reported."),
        ("8 million displaced since April 2023", "As of 2025, 8 million people have been displaced since April 2023."),
    ],
)
def test_a_label_before_the_figure_does_not_make_a_false_conflict(corpus_db, claim, body):
    _assert_no_context_conflict(_review_item(claim, body, corpus_db))


@pytest.mark.parametrize(
    "claim, body",
    [
        (
            "In 2026, 30.4 million people need aid",
            "Since 2023, 30.4 million people have needed humanitarian aid, the highest number since 2019.",
        ),
        (
            "In 2026, 30.4 million people need aid",
            "30.4 million people need humanitarian aid, 5 million more than in 2025.",
        ),
        (
            "3.5 million children are acutely malnourished in 2026",
            "Some 3.5 million children are acutely malnourished, according to the IPC analysis of December 2025.",
        ),
        ("Coverage reached 8% in 2026", "Coverage: 8% (2025: 12%)"),
        (
            "In Q3, 1,200 incidents were recorded",
            "1,200 incidents were recorded between July and September, 20% more than in Q2.",
        ),
    ],
)
def test_a_year_or_quarter_elsewhere_in_prose_is_weak_not_a_conflict(corpus_db, claim, body):
    item = _review_item(claim, body, corpus_db)
    _assert_no_context_conflict(item)
    assert item["numbers"][0]["context"] == "weak"


def test_year_conflict_in_a_table_row_still_conflicts(corpus_db):
    body = "Year 2024 2025\nPeople in need 24.8 million 30.4 million"
    chunk = _add_chunk(next(_REVIEW_REPORTS), body)
    item = _check("In 2025, 24.8 million people need assistance", chunk_id=chunk)
    assert item["status"] == "context_conflict"
    number = item["numbers"][0]
    assert number["context_basis"] == "table_aligned"
    assert number["qualifier_conflicts"] == [{"claim": "2025", "source": "2024"}]


@pytest.mark.parametrize(
    "claim, body",
    [
        (
            "1,300 refugees in Chad",
            "| Country | Refugees | Returnees |\n| Chad | 1,300 | 200 |",
        ),
        ("1,300 refugees in Chad", "Refugees\n1,300\nReturnees\n200"),
        (
            "1,300 refugees in Chad",
            "| Country | Refugees | Returnees | IDPs |\n|---|---|---|---|\n| Chad | 1,300 | 200 | 400 |",
        ),
    ],
)
def test_alias_split_by_a_pipe_or_a_line_break_is_not_a_group(corpus_db, claim, body):
    _assert_no_context_conflict(_review_item(claim, body, corpus_db))


@pytest.mark.parametrize(
    "claim, body",
    [
        ("400,000 IDPs in the camp", "400,000 IDP returnees were registered in the camp."),
        ("1.2 million refugee returnees", "1.2 million refugees returned to South Sudan."),
        ("1.2 million refugees have returned", "Some 1.2 million refugee returnees were recorded."),
        ("%12 mülteci", "12% of refugee returnees"),
        (
            "1,300 refugees in Chad",
            "Location Refugees Returnees IDPs\nChad 1,300 200 400",
        ),
        (
            "1,300 refugees in Chad",
            "Country Refugees\nReturnees IDPs\nChad 1,300 200 400",
        ),
    ],
)
def test_generic_and_specific_groups_are_related_not_conflicting(corpus_db, claim, body):
    _assert_no_context_conflict(_review_item(claim, body, corpus_db))


@pytest.mark.parametrize(
    "claim, body",
    [
        (
            "1,200 tents were distributed to women",
            "The Turkish Red Crescent (Kizilay) distributed 1,200 tents.",
        ),
        (
            "Kızamık nedeniyle 1.200 vaka",
            "1.200 measles cases were reported, mostly among boys.",
        ),
    ],
)
def test_turkish_prefix_does_not_match_longer_words(corpus_db, claim, body):
    _assert_no_context_conflict(_review_item(claim, body, corpus_db))


@pytest.mark.parametrize("pages", ["١٢", "١٢-١٣"])
def test_page_digits_must_be_ascii(corpus_db, pages):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], pages=pages)
    assert item["status"] == "invalid"


def test_page_prefix_is_case_insensitive(corpus_db):
    item = _check("An estimated 25,612,000 people need assistance.", chunk_id=corpus_db[(7, 0)], pages="P.12")
    assert item["cited_pages"] == {"start": 12, "end": 12, "source": "field"}


def test_exact_figure_beats_a_rounded_one_when_context_ties(corpus_db):
    rounded = _add_chunk(150, "Refugee returnees lack civil documentation: 8.2%.", chunk_index=0)
    exact = _add_chunk(150, "Refugee returnees lack civil documentation: 8%.", chunk_index=1)
    item = _check("8% of refugee returnees lack civil documentation", report_id=150)
    number = item["numbers"][0]
    assert number["match"] == "exact"
    assert number["chunk_id"] == exact
    assert rounded != exact


def test_figure_missing_from_the_best_passage_comes_from_the_lowest_chunk_index(corpus_db):
    lowest = _add_chunk(151, "Coverage was 8%.", chunk_index=0)
    _add_chunk(151, "Coverage was 8% and 15%.", chunk_index=1)
    _add_chunk(151, "Coverage was 15%, 20% and 25%.", chunk_index=3)
    item = _check("8%, 15%, 20% and 25% were reported", report_id=151)
    by_text = {number["text"]: number for number in item["numbers"]}
    assert by_text["8%"]["chunk_id"] == lowest


# ── URL lookup for the SITREP gate ─────────────────────────────────────────


def test_url_in_corpus_matches_reliefweb_node_and_normalised_urls(corpus_db):
    assert verify.url_in_corpus("https://reliefweb.int/node/7") is True
    assert verify.url_in_corpus("https://rw.test/8") is True
    assert verify.url_in_corpus("https://example.org/not-stored") is False


def test_url_in_corpus_reliefweb_misses_are_unknown(corpus_db):
    assert verify.url_in_corpus("https://reliefweb.int/node/999") is None
    assert verify.url_in_corpus("https://reliefweb.int/report/7-sudan") is None


def test_url_in_corpus_without_corpus_is_unknown(tmp_path):
    corpus.configure(str(tmp_path / "absent.db"))
    try:
        assert verify.url_in_corpus("https://rw.test/8") is None
        assert verify.url_in_corpus("https://example.org/x") is None
    finally:
        corpus.configure("")


# ── Claim session: one connection and one budget shared by several checks ──


def test_claim_session_shares_the_scan_budget_across_checks(scan_db, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 2)
    with verify.claim_session() as session:
        assert session.available is True
        first = session.check(0, {"text": "Relief kits reached 5,000 households.", "url": "https://rw.test/21"})
        second = session.check(1, {"text": "Shelters reached 7,000 families.", "url": "https://rw.test/22"})
        third = session.check(2, {"text": "Figure 7,007 people in district 7.", "url": "https://reliefweb.int/node/20"})
    assert first["status"] == "supported"
    assert "scan_truncated" not in first["citation"]
    assert second["status"] == "supported"
    assert "scan_truncated" not in second["citation"]
    assert third["citation"]["scan_truncated"] is True


def test_claim_session_without_corpus_is_unavailable(tmp_path):
    corpus.configure(str(tmp_path / "missing.db"))
    try:
        with verify.claim_session() as session:
            assert session.available is False
            item = session.check(0, {"text": "Coverage was 8%.", "chunk_id": 1})
    finally:
        corpus.configure("")
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "corpus unavailable"


# ── Outside Sightline (is_outside checker) ─────────────────────────────────

WEB = "https://news.example/story"
STORED_SOURCE = "https://fts.unocha.org/plans/1514/summary"
NOT_HELD = "url does not match a report in the corpus"
BAD_CHARS = "url contains a space, control character or backslash"
MALFORMED = "url is malformed or has an invalid port"
SCHEME = "url must start with http:// or https://"
USERINFO = "url must not contain a user name or password"
NO_HOST = "url has no host name"
IP_LITERAL = "url must use a host name, not an IP address"
LOCAL_NAME = "url must not point to a private or local host name"
NO_DOT = "url host name must contain a dot"
NUMERIC_END = "url host name must not end in a number"


def _outside_check(text, url, is_outside, **extra):
    result = verify.verify_claims([{"text": text, "url": url, **extra}], is_outside=is_outside)
    return result["items"][0]


def test_valid_outside_web_url_is_outside_corpus_and_not_checked(corpus_db):
    calls = []

    def is_outside(url):
        calls.append(url)
        return True

    item = _outside_check("Relief reached 5,000 households.", WEB, is_outside)
    assert item["status"] == "outside_corpus"
    assert "outside Sightline" in item["reason"]
    assert "neither supported nor false" in item["reason"]
    assert [number["found"] for number in item["numbers"]] == [None]
    assert calls == [WEB]


def test_outside_claim_without_figures_is_outside_corpus(corpus_db):
    item = _outside_check("Relief reached many households.", WEB, lambda url: True)
    assert item["status"] == "outside_corpus"
    assert item["numbers"] == []


def test_stored_indicator_source_is_citation_not_found_with_a_reason(corpus_db):
    item = _outside_check("Funding received was 1,569,964,075 USD.", STORED_SOURCE, lambda url: False)
    assert item["status"] == "citation_not_found"
    assert "a Sightline data source, not a report" in item["reason"]
    assert "get_funding_and_displacement" in item["reason"]
    assert "not evidence that the figure is wrong" in item["reason"]


def test_reliefweb_url_unknown_to_the_corpus_keeps_the_old_text(corpus_db):
    item = _outside_check("Coverage was 8%.", "https://reliefweb.int/node/99", lambda url: None)
    assert item["status"] == "citation_not_found"
    assert item["reason"].startswith(NOT_HELD)


def test_other_url_the_checker_cannot_place_is_citation_not_found(corpus_db):
    item = _outside_check("Coverage was 8%.", WEB, lambda url: None)
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "could not tell whether Sightline holds this source"


@pytest.mark.parametrize(
    "url, reason",
    [
        ("http://localhost:8000/report", LOCAL_NAME),
        ("https://app.localhost/x", LOCAL_NAME),
        ("https://printer.local/x", LOCAL_NAME),
        ("https://svc.internal./x", LOCAL_NAME),
        ("https://nas.lan/x", LOCAL_NAME),
        ("https://router.home.arpa/x", LOCAL_NAME),
        ("http://10.0.0.1/x", IP_LITERAL),
        ("https://1.2.3.4/x", IP_LITERAL),
        ("http://[::1]/x", IP_LITERAL),
        ("http://[::1", MALFORMED),
        ("https://news.example:99999/x", MALFORMED),
        ("https://news.example:abc/x", MALFORMED),
        ("https://news.example:0/x", MALFORMED),
        ("ftp://news.example/file", SCHEME),
        ("javascript:alert(1)", SCHEME),
        ("https://user:pass@news.example/x", USERINFO),
        ("https://news/x", NO_DOT),
        ("https://", NO_HOST),
        ("https://news.example/a b", BAD_CHARS),
        ("https://news.example/a\tb", BAD_CHARS),
        ("https://news.example/a\\b", BAD_CHARS),
        ("https://news.example.123/x", NUMERIC_END),
        ("https://1.2.3.256/x", NUMERIC_END),
        ("https://0x7f.example.0x1/x", NUMERIC_END),
    ],
)
def test_malformed_private_or_non_http_url_is_rejected_before_the_checker(corpus_db, url, reason):
    calls = []

    def is_outside(value):
        calls.append(value)
        return True

    item = _outside_check("Coverage was 8%.", url, is_outside)
    assert item["status"] == "citation_not_found"
    assert item["reason"] == reason
    assert calls == []


@pytest.mark.parametrize(
    "url",
    [
        "https://news.example/story",
        "https://www.bbc.com/news/x?y=1",
        "http://news.example./story",
        "https://a.b/" + "c" * 400,
    ],
)
def test_web_url_problem_accepts_public_web_addresses(url):
    assert verify.web_url_problem(url) is None


def test_web_url_problem_rejects_overlong_url():
    assert verify.web_url_problem("https://news.example/" + "a" * verify.MAX_URL_CHARS) is not None


def test_bad_chunk_table_or_missing_citation_is_unchanged_with_a_checker(corpus_db):
    def is_outside(url):
        return True

    claims = [
        {"text": "5 people", "chunk_id": 999999},
        {"text": "4,210 people", "table_id": 999},
        {"text": "Coverage was 8%."},
    ]
    items = verify.verify_claims(claims, is_outside=is_outside)["items"]
    plain = verify.verify_claims(claims)["items"]
    assert [item["status"] for item in items] == ["citation_not_found"] * 3
    assert [item["reason"] for item in items] == [item["reason"] for item in plain]
    assert items[0]["reason"] == "chunk_id not found in the corpus"
    assert items[2]["reason"] == "no citation given (table_id, chunk_id, url or report_id)"


def test_url_with_report_id_is_unchanged_with_a_checker(corpus_db):
    item = _outside_check("Coverage was 8%.", WEB, lambda url: True, report_id=7)
    assert item["status"] == "citation_not_found"
    assert item["reason"].startswith(NOT_HELD)


def test_corpus_unavailable_is_unchanged_with_a_checker(tmp_path):
    corpus.configure(str(tmp_path / "missing.db"))
    try:
        item = _outside_check("Coverage was 8%.", WEB, lambda url: True)
    finally:
        corpus.configure("")
    assert item["status"] == "citation_not_found"
    assert item["reason"] == "corpus unavailable"


def test_without_a_checker_outside_url_keeps_the_old_status(corpus_db):
    item = _check("Coverage was 8%.", url=WEB)
    assert item["status"] == "citation_not_found"
    assert item["reason"].startswith(NOT_HELD)


def test_summary_counts_outside_corpus_and_adds_up(corpus_db):
    verdicts = {WEB: True, STORED_SOURCE: False}
    claims = [
        {"text": "Relief reached 5,000 households.", "url": WEB},
        {"text": "Funding received was 1,569,964,075 USD.", "url": STORED_SOURCE},
        {"text": "Cholera cases rose to 12k.", "url": "https://rw.test/8/"},
        {"text": "5 people", "url": "http://localhost/x"},
    ]
    result = verify.verify_claims(claims, is_outside=verdicts.get)
    summary = result["summary"]
    assert summary["outside_corpus"] == 1
    assert summary["citation_not_found"] == 2
    assert summary["supported"] == 1
    assert sum(summary[status] for status in verify.STATUSES) == len(claims)
    assert "1 outside Sightline, not checked (outside_corpus: neither supported nor false)" in result["overall"]
    assert "outside_corpus is expected for items in the outside-context section" in result["overall"]
    assert "read the reason" in result["overall"]
