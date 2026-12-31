"""
Tests for the per-section figure check of a SITREP draft, and for the citation
lookup it shares with the outside-context gate.

Runs on temporary stores, no network.
"""

import datetime as dt
import sqlite3
import time

import pytest

from datasources import indicators as ind_store
from sightline_read import corpus, figure_check, verify
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE
from sightline_read.external_draft import _Item, _key_figure_urls, citation_lookup, split_draft

TODAY = dt.date(2026, 12, 21)
ITEM_URL = "https://item.example/b"
CALLER = {"1": "https://caller.example/1", "2": "https://caller.example/2"}


def _item(url: str | None, markers: list[str]) -> _Item:
    return _Item(text="Cholera rose [1].", url=url, markers=markers, publisher=None, date_problem=None)


def test_draft_sources_list_beats_item_and_caller():
    text = "## Sources\n\n[1] Draft source, https://draft.example/a\n"
    lookup = citation_lookup(split_draft(text), CALLER, [_item(ITEM_URL, ["1"])])
    assert lookup("1") == "https://draft.example/a"


def test_external_item_beats_caller_when_draft_has_no_entry():
    lookup = citation_lookup(split_draft("Body.\n"), CALLER, [_item(ITEM_URL, ["1"])])
    assert lookup("1") == ITEM_URL


def test_item_without_url_does_not_define_its_markers():
    lookup = citation_lookup(split_draft("Body.\n"), CALLER, [_item(None, ["1"])])
    assert lookup("1") == "https://caller.example/1"


def test_caller_fills_only_numbers_the_draft_does_not_define():
    lookup = citation_lookup(split_draft("Body.\n"), CALLER, [])
    assert lookup("2") == "https://caller.example/2"
    assert lookup("9") is None


def test_no_sources_at_all_resolves_nothing():
    lookup = citation_lookup(split_draft("Body.\n"), None, [])
    assert lookup("1") is None


def test_linked_marker_decides_itself_via_key_figure_urls():
    # The draft's own list says [1] is draft.example, but the inline link next to the marker wins.
    text = "## Sources\n\n[1] Draft source, https://draft.example/a\n"
    lookup = citation_lookup(split_draft(text), CALLER, [])
    body = "Cholera rose 40% [[1]](https://linked.example/x) and [2]."
    urls, missing = _key_figure_urls(body, lookup)
    assert urls == ["https://linked.example/x", "https://caller.example/2"]
    assert missing == []


def test_unlinked_marker_without_any_source_is_reported_missing():
    lookup = citation_lookup(split_draft("Body.\n"), None, [])
    urls, missing = _key_figure_urls("Cholera rose 40% [7].", lookup)
    assert urls == []
    assert missing == ["7"]


# ── check_figures ──────────────────────────────────────────────────────────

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
    page_start INTEGER, page_end INTEGER, UNIQUE (report_id, chunk_index)
);
"""
A = "https://reliefweb.int/node/1"
B = "https://reliefweb.int/node/2"
WEB = "https://news.example/story"
DTM = "https://dtm.iom.int/"
FTS = "https://fts.unocha.org/plans/1514/summary"
BODIES = {
    1: "Cholera killed 4,210 people in Kassala. Relief reached 55,300 households. In total 640 boys were treated.",
    2: "Floods displaced 71,900 people and 640 girls were treated in Gedaref.",
}


@pytest.fixture()
def stores(tmp_path):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    for report_id, body in BODIES.items():
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,ingested_at) "
            "VALUES (?,?,'2026-12-01','OCHA',?,'[\"Sudan\"]','[]','2026-12-01')",
            (report_id, f"Report {report_id}", f"https://reliefweb.int/node/{report_id}"),
        )
        conn.execute(
            "INSERT INTO chunks (id,report_id,chunk_index,source_type,content,char_count,page_start,page_end) "
            "VALUES (?,?,0,'pdf',?,?,3,3)",
            (report_id * 10, report_id, body, len(body)),
        )
    conn.commit()
    conn.close()
    corpus.configure(str(path))
    ind_store.configure(str(tmp_path / "indicators.db"))
    ind_store.store_points(
        [
            _indicator("iom_dtm", "dtm_idp_caseload", 8594507, "people", DTM),
            _indicator("fts", "fts_funding_received_usd", 1569964075, "USD", FTS),
        ]
    )
    try:
        yield
    finally:
        corpus.configure("")
        ind_store.configure("")


def _indicator(source, name, value, unit, url):
    return ind_store.IndicatorPoint(
        source=source,
        indicator=name,
        country_iso3="SDN",
        value=value,
        unit=unit,
        source_url=url,
        as_of_date="2026-12-20",
        source_tier="tier_1_core",
    )


def _check(text, sources=None):
    return figure_check.check_figures(text, sources=sources, is_outside=lambda url: url == WEB, today=TODAY)


def _section(result, name):
    return next(row for row in result["sections"] if row["section"] == name)


def _verdicts(text, sources=None):
    """{verdict: count} of the whole draft, zero counts left out."""
    totals = _check(text, sources)["totals"]
    return {key: totals[key] for key in figure_check.VERDICTS if totals[key]}


DRAFT = f"""# Sudan situation report

## Key figures
- **Displaced:** 8,594,507 people [1]
- Funding received: US$1.57 billion [2]

## Needs
Cholera killed 4,210 people [3]. Another 999,111 people are at risk [3].

### Health
Aid reached 55,300 households [3]. Prices rose by 45%.

## Response
Teams reported 12,345 kits (news) [4].

## Sources
1. {DTM}
2. {FTS}
3. {A} published 7,777 times
4. {WEB}
"""


def test_counts_per_section(stores):
    result = _check(DRAFT)
    assert result["status"] == "ok"
    assert [row["section"] for row in result["sections"]] == ["Key figures", "Needs", "Response"]
    assert (_section(result, "Key figures")["figures"], _section(result, "Key figures")["confirmed"]) == (2, 2)
    needs = _section(result, "Needs")
    assert (needs["figures"], needs["confirmed"], needs["not_found"], needs["uncited"]) == (4, 2, 1, 1)
    assert _section(result, "Response")["outside"] == 1
    for row in [*result["sections"], result["totals"]]:
        assert row["figures"] == sum(row[key] for key in figure_check.VERDICTS)
    assert result["totals"]["figures"] == 7


def test_problems_name_the_sentence_and_the_figures_worst_first(stores):
    problems = _check(DRAFT)["problems"]
    assert [(p["result"], p["reason"], p["figures"]) for p in problems] == [
        ("not_found", "not_in_source", ["999,111"]),
        ("uncited", "no_citation", ["45%"]),
    ]
    assert problems[0]["section"] == "Needs"
    assert problems[0]["sentence"].startswith("Another 999,111 people")


def test_any_cited_source_can_confirm_a_figure(stores):
    assert _verdicts(f"Floods displaced 71,900 people [1][2].\n\n## Sources\n1. {A}\n2. {B}\n") == {"confirmed": 1}
    assert _verdicts("Floods displaced 71,900 people [1,2].", {"1": A, "2": B}) == {"confirmed": 1}
    assert _verdicts("Floods displaced 71,900 people [1-2].", {"1": A, "2": B}) == {"confirmed": 1}


def test_conflict_in_one_source_is_settled_by_another(stores):
    assert _verdicts("Clinics treated 640 girls [1].", {"1": A}) == {"conflicting": 1}
    assert _verdicts("Clinics treated 640 girls [1][2].", {"1": A, "2": B}) == {"confirmed": 1}


def test_missing_figure_is_not_an_error_while_another_source_is_unchecked(stores):
    assert _verdicts("Some 88,100 people fled [1][9].", {"1": A}) == {"not_checked": 1}
    assert _verdicts("Some 88,100 people fled [1][2].", {"1": A, "2": WEB}) == {"outside": 1}


@pytest.mark.parametrize(
    "text",
    [
        f"Cholera killed 4,210 people [[1]]({A}).",
        f"Cholera killed 4,210 people ({A}).",
        f"Cholera killed 4,210 people, see {A}.",
        "Cholera killed 4,210 people (chunk_id 10).",
        "Cholera killed 4,210 people. [1]",
        "Cholera killed\n4,210 people\n[1].",
        "- Cholera killed 4,210 people [1]\n- No figure here",
        "1. Cholera killed 4,210 people [1]",
        "**Cholera:** 4,210 deaths [^1]",
    ],
)
def test_citation_forms(stores, text):
    assert _verdicts(text, {"1": A}) == {"confirmed": 1}


def test_bullets_without_full_stops_do_not_share_citations(stores):
    assert _verdicts("- Cholera killed 4,210 people\n- Relief reached 55,300 households [1]\n", {"1": A}) == {
        "confirmed": 1,
        "uncited": 1,
    }


def test_marker_after_the_full_stop_stays_with_its_sentence(stores):
    text = "Cholera killed 4,210 people. [1] Floods displaced 71,900 people. [2]"
    assert _verdicts(text, {"1": A, "2": B}) == {"confirmed": 2}


def test_table_rows_are_judged_one_by_one(stores):
    text = """| Item | Value 2,222 | Source |
|---|---|---|
| Deaths | 4,210 | [1] |
| Households | 55,300 | |
| Displaced | 71,900 | [1] |
"""
    assert _verdicts(text, {"1": A}) == {"confirmed": 1, "not_found": 1, "uncited": 1}


@pytest.mark.parametrize(
    ("line", "expected"),
    [("Source: [1]", 2), ("\nSource: [1]", 2), ("\n*Sources: [1]*", 2), ("\nMore was written [1].", 0)],
)
def test_source_line_under_a_table_covers_its_uncited_rows(stores, line, expected):
    text = f"| Item | Value |\n|---|---|\n| Deaths | 4,210 |\n| Households | 55,300 |\n{line}\n"
    assert _verdicts(text, {"1": A}) == ({"confirmed": expected} if expected else {"uncited": 2})


def test_page_reference_is_compared_and_never_read_as_a_figure(stores):
    assert _check("Cholera killed 4,210 people [1, p. 3].", {"1": A})["totals"]["page_mismatch"] == 0
    totals = _check("Cholera killed 4,210 people [1] (p. 12).", {"1": A})["totals"]
    assert (totals["figures"], totals["confirmed"], totals["page_mismatch"]) == (1, 1, 1)


def test_years_dates_and_fences_are_not_figures(stores):
    assert _verdicts("In 2026, on 2026-12-01, needs grew.\n\n```\n4,210 people\n```\n") == {}


def test_outside_context_section_is_left_out(stores):
    text = f"## Needs\nNo figures.\n\n## {SECTION_TITLE}\n{SECTION_NOTICE}\nSearch status: searched\n- 5,555 people fled [9]. | Publisher: X | Published: 2026-12-01 | URL: {WEB}\n"
    result = _check(text)
    assert result["totals"]["figures"] == 0
    assert [row["section"] for row in result["sections"]] == ["Needs"]


def test_headings_bold_missing_and_empty(stores):
    bold = _check("**Key figures**\n4,210 deaths [1]\n\n**Needs**\n55,300 households [1]\n", {"1": A})
    assert [(row["section"], row["confirmed"]) for row in bold["sections"]] == [("Key figures", 1), ("Needs", 1)]
    assert _check("4,210 deaths [1]", {"1": A})["sections"][0]["section"] == figure_check.NO_HEADING
    assert _check("## Needs\n\n## Response\n")["sections"][0]["figures"] == 0
    assert _check("")["sections"] == []


def test_text_under_the_document_title_is_counted_under_it(stores):
    result = _check("# Sudan\nCholera killed 4,210 people [1].\n\n## Needs\nNone.\n", {"1": A})
    assert [(row["section"], row["figures"]) for row in result["sections"]] == [("Sudan", 1), ("Needs", 0)]


# ── indicator sources ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("heading", "sentence", "expected", "reason"),
    [
        ("# Sudan", "Displaced: 8,594,507 [1].", "confirmed", None),
        ("# SUDAN update", "Displaced: 8.6 million [1].", "confirmed", None),
        ("# Update", "Sudan has 8,594,507 displaced people [1].", "confirmed", None),
        ("# Update", "Displaced: 8,594,507 [1].", "not_checked", "country_unclear"),
        ("# Sudan", "Chad hosts 8,594,507 people [1].", "not_checked", "no_matching_indicator_value"),
        ("# Sudan and Chad", "Displaced: 8,594,507 [1].", "not_checked", "country_unclear"),
        ("# Sudan", "Displaced: 9,100,000 [1].", "not_checked", "no_matching_indicator_value"),
    ],
)
def test_shared_indicator_url_needs_the_country(stores, heading, sentence, expected, reason):
    result = _check(f"{heading}\n\n## Key figures\n{sentence}\n", {"1": DTM})
    assert result["totals"][expected] == 1
    assert [problem["reason"] for problem in result["problems"]] == ([reason] if reason else [])


def test_nearest_heading_decides_the_country(stores):
    text = "# Sudan\n\n## Region\n\n### Chad\nDisplaced: 8,594,507 [1].\n"
    assert _verdicts(text, {"1": DTM}) == {"not_checked": 1}


def test_word_source_without_a_link_is_not_checked(stores):
    result = _check("Some 4,210 people died (Source: OCHA).")
    assert result["totals"]["not_checked"] == 1
    assert result["problems"][0]["reason"] == "citation_unresolved"


# ── limits and failures ────────────────────────────────────────────────────


def test_check_limit_reads_key_figures_first(stores, monkeypatch):
    monkeypatch.setattr(figure_check, "MAX_CHECKS", 1)
    result = _check("## Needs\n55,300 households [1]\n\n## Key figures\n4,210 deaths [1]\n", {"1": A})
    assert _section(result, "Key figures")["confirmed"] == 1
    assert _section(result, "Needs")["not_checked"] == 1
    assert result["problems"][0]["reason"] == "limit"


def test_exhausted_scan_budget_is_not_checked(stores, monkeypatch):
    monkeypatch.setattr(verify, "MAX_SCAN_CHUNKS_PER_CALL", 0)
    assert _verdicts("Some 88,100 people fled [1].", {"1": A}) == {"not_checked": 1}


def test_figures_beyond_the_claim_limit_are_not_checked(stores):
    listed = ", ".join(["4,210"] * (verify.MAX_NUMBERS_PER_CLAIM + 3))
    assert _verdicts(f"Deaths: {listed} [1].", {"1": A}) == {
        "confirmed": verify.MAX_NUMBERS_PER_CLAIM,
        "not_checked": 3,
    }


def test_very_long_sentence_is_not_checked(stores):
    assert _verdicts("word " * 300 + "4,210 people [1].", {"1": A}) == {"not_checked": 1}


def test_missing_stores_are_not_checked(tmp_path):
    corpus.configure(str(tmp_path / "none.db"))
    ind_store.configure(str(tmp_path / "none_ind.db"))
    try:
        assert _verdicts("Deaths: 4,210 [1]. Displaced: 8,594,507 [2].", {"1": A, "2": DTM}) == {"not_checked": 2}
    finally:
        corpus.configure("")
        ind_store.configure("")


def test_long_lists_are_capped_and_totals_cover_everything(stores):
    count = figure_check.MAX_SECTIONS + 5
    result = _check("\n".join(f"## Part {n}\nSome 4,210 people.\n" for n in range(count)))
    assert (len(result["sections"]), result["sections_omitted"]) == (figure_check.MAX_SECTIONS, 5)
    assert result["totals"]["uncited"] == count
    assert len(result["problems"]) == figure_check.MAX_PROBLEMS
    assert result["problems_omitted"] == count - figure_check.MAX_PROBLEMS


@pytest.mark.parametrize("marker", ["[1]", "[1-50]"])
def test_many_citations_under_a_large_table_finish_quickly(stores, marker):
    size = 100_000
    row = "| 5 | x |\n"
    text = "| a | b |\n|---|---|\n" + row * (size // len(row)) + "Source: " + marker * (size // len(marker))
    started = time.thread_time()
    totals = _check(text, {"1": A})["totals"]
    assert time.thread_time() - started < 5
    assert totals["figures"] == size // len(row)


def test_large_drafts_finish_quickly(stores):
    size = 200_000
    for part in (
        "- 5 a [1]\n",
        "| 5 | [1] |\n",
        "5. ",
        "## H 5\n5 [1]\n",
        "[1]",
        "5 people. [1] ",
        "|-",
        "p. 1 ",
        "(",
        "([a",
        "5 000 ",
        "1:50 ",
        "11:50 ",
        "no. 5 ",
        "5 May ",
        "# sources\n",
    ):
        text = (part * (size // len(part) + 1))[:size]
        started = time.thread_time()
        _check(text, {"1": A})
        assert time.thread_time() - started < 5, part


# ── text that is easy to misread ───────────────────────────────────────────


def test_unit_named_elsewhere_in_the_passage_is_unclear(stores, monkeypatch):
    real = verify.ClaimSession.check

    def unit_only(self, index, raw):
        item = real(self, index, raw)
        for number in item["numbers"]:
            number["match"] = "unit_in_context"
        return item

    monkeypatch.setattr(verify.ClaimSession, "check", unit_only)
    result = _check("Some 4,210 people died [1].", {"1": A})
    assert result["totals"]["not_checked"] == 1
    assert result["problems"][0]["reason"] == "unit_unclear"


@pytest.mark.parametrize(
    "text",
    [
        "# Sudan\n\nDRC has 8,594,507 displaced people [1].",
        "# Sudan\n\nAu Tchad, 8,594,507 personnes [1].",
        "# Sudan\n\nSouth Sudanese displaced: 8,594,507 [1].",
        "# Sudan\n\nÇad: 8,594,507 kişi [1].",
        "# Sudan\n\nChad is also affected. There, 8,594,507 people are displaced [1].",
        "# Sudan\n\n| Item | Chad |\n|---|---|\n| Displaced | 8,594,507 [1] |\n",
        "## Sudan\nNo figures.\n\n## Region\nDisplaced: 8,594,507 [1].",
        "# Sudan\n\nFunding: US$8.6 million [1].",
        "Sudan has 8.6 million displaced households [1].",
        "Sudan lost 8.6 million hectares of crops [1].",
    ],
)
def test_indicator_of_another_country_or_unit_is_not_confirmed(stores, text):
    assert _verdicts(text, {"1": DTM}) == {"not_checked": 1}


def test_head_count_is_not_confirmed_by_money(stores):
    assert _verdicts("Displaced: 1.57 billion people [1].", {"1": FTS}) == {"not_checked": 1}


def test_plain_spaces_between_thousands(stores):
    assert _verdicts("Aid reached 55 300 households [1].", {"1": A}) == {"confirmed": 1}
    # "640" is in the source, "71 640" is not.
    assert _verdicts("Some 71 640 boys fled [1].", {"1": A}) == {"not_found": 1}


def test_plain_spaces_between_thousands_in_the_source(stores):
    with sqlite3.connect(corpus.db_path()) as conn:
        conn.execute("UPDATE chunks SET content='Vaccination reached 915 377 people.' WHERE report_id=1")
    assert _verdicts("Vaccination reached 915,377 people [1].", {"1": A}) == {"confirmed": 1}


def test_dot_grouping_is_ambiguous(stores):
    result = _check("Kolera 4.210 kişiyi öldürdü [1].", {"1": A})
    assert result["problems"][0]["reason"] == "ambiguous_number"


@pytest.mark.parametrize(
    "text",
    [
        "As of 12 December 2026, cholera killed 4,210 people [1].",
        "On December 12, 2026, cholera killed 4,210 people [1].",
        "Cholera killed 4,210 people in IPC Phase 3 or above [1].",
        "Between 12-14 December cholera killed 4,210 people [1].",
        "Au 12 décembre 2026, 4,210 personnes [1].",
        "12 Aralık 2026: 4,210 kişi [1].",
        "Cholera killed 4,210 people in areas in IPC Phase 3 or 4 [1].",
        "Since COVID-19, cholera killed 4,210 people [1].",
        "Cholera killed 4,210 people, says Flash Update No. 12 [1].",
        "Cholera killed 4,210 people by 18:30 [1].",
    ],
)
def test_dates_and_labels_are_not_figures(stores, text):
    assert _verdicts(text, {"1": A}) == {"confirmed": 1}


@pytest.mark.parametrize(
    "text",
    [
        "In May 12 people died.",
        "Of these, 12 may have died.",
        "Phase 3: 12 people died.",
        "Health partners report 300 new cases.",
        "Authorities issue 120 permits a week.",
        "Of those in IPC Phase 3, 5 million are children.",
        "Those in Phase 3 and 2 million others.",
        "Phase 5 - 3 districts.",
        "Those in Phase 3 and 2.5 million others.",
        "Since March 45 people have died.",
        "Since January 60 children have died.",
        "Is aid enough? No. 300 people wait.",
        "Since COVID-19 300 clinics closed.",
        "One teacher for 1:50 pupils.",
    ],
)
def test_counts_next_to_label_like_words_stay_figures(stores, text):
    assert _verdicts(text).get("uncited", 0) >= 1


def test_day_of_a_date_is_not_joined_to_the_next_figure(stores):
    figures = _check("On December 12 300 people fled.")["problems"][0]["figures"]
    assert figures == ["12", "300"]


@pytest.mark.parametrize(
    "text",
    [
        "Cholera killed 4,210 people (approx. half of them children) [1].",
        "Cholera killed 4,210 people vs. few last month [1].",
        "Cholera killed 4,210 people, said Dr. Ali of the ministry [1].",
        "Cholera killed 4,210 people (see OCHA. Annex) [1].",
        f"Cholera killed 4,210 people ([OCHA Flash Update 12]({A})).",
        "Cholera killed 4,210 people<sup>1</sup>.",
        "Cholera killed 4,210 people 【1】.",
        f"Cholera killed 4,210 people [^3].\n\n[^3]: OCHA, {A}, 12 pages",
    ],
)
def test_sentence_keeps_its_citation(stores, text):
    assert _verdicts(text, {"1": A}) == {"confirmed": 1}


def test_source_in_the_table_header_covers_its_rows(stores):
    text = "| Item | Value [1] |\n|---|---|\n| Deaths | 4,210 |\n| Displaced | 71,900 [2] |\n"
    assert _verdicts(text, {"1": A, "2": B}) == {"confirmed": 2}


@pytest.mark.parametrize(
    "title", ["Funding and resources", "Damage to water sources", "Human resources", "Key Figures (sources)"]
)
def test_sections_that_only_mention_sources_are_counted(stores, title):
    text = f"## {title}\n1. Some 99,999 people {WEB}\n\n## Needs\nCholera killed 4,210 people [1].\n"
    result = _check(text, {"1": A})
    assert _section(result, title)["figures"] == 1
    assert _section(result, "Needs")["confirmed"] == 1


@pytest.mark.parametrize("note", ["sources: OCHA, IOM", "all sources"])
def test_title_that_names_the_sources_hides_nothing(stores, note):
    result = _check(f"# Sudan SITREP ({note})\n\n## Needs\nCholera killed 4,210 people [1].\n", {"1": A})
    assert _section(result, "Needs")["confirmed"] == 1


@pytest.mark.parametrize(
    "title",
    [
        "Sources",
        "8. Sources and references",
        "**Kaynaklar**",
        "Annex: Data sources",
        "Sources used in this report",
        "Source list",
    ],
)
def test_source_lists_are_left_out(stores, title):
    # "Source list" is not a title the gate knows, so the caller passes the list.
    result = _check(
        f"## Needs\nCholera killed 4,210 people [1].\n\n## {title}\n1. Update with 7,777 readers {A}\n", {"1": A}
    )
    assert (result["totals"]["figures"], result["totals"]["confirmed"]) == (1, 1)


def test_sources_beyond_the_limit_are_not_a_miss(stores):
    urls = {str(n): f"https://reliefweb.int/node/{n}" for n in range(1, 20)}
    text = "Some 88,100 people fled " + "".join(f"[{n}]" for n in (1, 2)) + "."
    assert _verdicts(text, urls) == {"not_found": 1}
    assert _verdicts("Some 88,100 people fled [1-12].", urls) == {"not_checked": 1}


def test_bullet_that_starts_with_its_marker_is_counted(stores):
    text = f"## Needs\n- [1] Cholera killed 4,210 people ({A})\n\nMore text.\n"
    assert _verdicts(text, {"1": A}) == {"confirmed": 1}


def test_source_list_without_a_heading_is_left_out(stores):
    text = f"Cholera killed 4,210 people [1].\n\n[1] OCHA Flash 12, {A}\n[2] OCHA 7,777, {B}\n"
    assert _verdicts(text) == {"confirmed": 1}


def test_figure_check_still_sees_outside_web_url_and_stored_indicator_source(stores):
    assert _verdicts("Some 88,100 people fled [1].", {"1": WEB}) == {"outside": 1}
    assert _verdicts("Funding received was 1,569,964,075 USD [1].", {"1": FTS}) == {"confirmed": 1}
