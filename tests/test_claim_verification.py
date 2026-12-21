"""
Tests for the claim verification read layer (sightline_read.verify): number
extraction, match rules, citation resolution, excerpts and status counts.

Runs on a fixture database, no network.
"""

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
    assert item["reason"] == "no citation given (chunk_id, url or report_id)"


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
