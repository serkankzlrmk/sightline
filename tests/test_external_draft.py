"""
Tests for sightline_read.external_draft: the deterministic form gate for the
"Context from outside Sightline" section of a SITREP draft.

Pure functions only: no corpus, no network. `is_outside` is a stub.
"""

import datetime as dt
import time

import pytest

from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE
from sightline_read.external_draft import check_draft, split_draft, strip_external

TODAY = dt.date(2026, 12, 21)
NOTICE = SECTION_NOTICE
ITEM_OK = "- Cholera cases rose 40% in Khartoum [1]. | Publisher: OCHA | Published: 2026-12-20 | URL: https://www.unocha.org/x"
SOURCES_OK = {"1": "https://www.unocha.org/x"}


def _external(body: str, heading: str = f"## {SECTION_TITLE}") -> str:
    return f"{heading}\n\n{body}\n"


def _check(text, *, sources=None, is_outside=None, today=TODAY):
    return check_draft(
        text,
        sources=sources or {},
        is_outside=is_outside or (lambda url: False),
        today=today,
    )


def _rules(result):
    return [f["rule"] for f in result["failures"]]


def _key_figures(body: str) -> str:
    return f"## Key Figures\n\n{body}\n"


# ── split_draft ────────────────────────────────────────────────────────────


def test_split_reads_atx_setext_and_bold_headings():
    text = (
        "# Title\n\nIntro.\n\n## Alpha\n\nBody a.\n\nBeta heading\n===========\n\nBody b.\n\n**Sources:**\n\nBody g.\n"
    )
    headings = [(s.heading, s.level) for s in split_draft(text)]
    assert headings == [("Title", 1), ("Alpha", 2), ("Beta heading", 1), ("Sources", 2)]


def test_split_accepts_numbered_and_colon_headings():
    text = "**7. Key Figures:**\n\nBody.\n\n8) **Sources**\n\nMore.\n"
    headings = [s.heading for s in split_draft(text)]
    assert headings == ["Key Figures", "Sources"]


def test_bold_line_with_other_text_is_not_a_heading():
    text = "**Key Figures** and more text here\n\nBody.\n"
    assert split_draft(text) == []


def test_numbered_list_item_is_not_a_heading():
    text = "1. Key Figures\n2. Something else\n"
    assert split_draft(text) == []


def test_headings_inside_fences_are_ignored():
    text = f"{_external(NOTICE)}\n```\n## Key Figures\n```\n"
    sections = split_draft(text)
    assert [s.heading for s in sections] == [SECTION_TITLE]
    assert "## Key Figures" in sections[0].body


def test_section_runs_to_next_heading_of_same_or_higher_level_and_keeps_deeper_ones():
    text = "## Key Figures\n\nFirst.\n\n### Detail 2026\n\nDeeper.\n\n## Other\n\nAfter.\n"
    by_heading = {s.heading: s for s in split_draft(text)}
    assert "### Detail 2026" in by_heading["Key Figures"].body
    assert "Deeper." in by_heading["Key Figures"].body
    assert "After." not in by_heading["Key Figures"].body
    assert "After." in by_heading["Other"].body


def test_section_offsets_cover_the_section_text():
    text = "Lead.\n\n## Key Figures\n\n8.9 million [1].\n\n## Other\n\nEnd.\n"
    section = split_draft(text)[0]
    assert text[section.start :].startswith("## Key Figures")
    assert text[: section.end].endswith("8.9 million [1].\n\n")


# ── section and notice ─────────────────────────────────────────────────────


def test_missing_section_fails_and_names_the_title():
    result = _check("## Key Figures\n\n8.9 million people [1].\n")
    assert result["passed"] is False
    assert _rules(result) == ["section_missing"]
    message = result["failures"][0]["message"]
    assert SECTION_TITLE in message
    assert "not_searched" in message


def test_not_searched_with_notice_and_status_passes():
    text = _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    result = _check(text)
    assert result["passed"] is True, result
    assert result["status"] == "not_searched"
    assert result["items"] == 0


def test_searched_no_results_passes_without_items():
    text = _external(f"{NOTICE}\n\nSearch status: searched_no_results\n")
    result = _check(text)
    assert result["passed"] is True, result
    assert result["status"] == "searched_no_results"


def test_searched_without_items_fails_status_conflict():
    text = _external(f"{NOTICE}\n\nSearch status: searched\n")
    result = _check(text)
    assert "status_conflict" in _rules(result)


def test_items_while_not_searched_fail_status_conflict():
    text = _external(f"{NOTICE}\n\nSearch status: not_searched\n\n{ITEM_OK}\n")
    result = _check(text, sources=SOURCES_OK)
    assert "status_conflict" in _rules(result)


def test_missing_notice_fails():
    text = _external("Search status: not_searched\n")
    assert "notice_missing" in _rules(_check(text))


def test_notice_ignores_case_emphasis_blockquote_and_line_breaks():
    body = "> *Sightline has not\n> VERIFIED the information* in this section.\n\nSearch status: not_searched\n"
    assert "notice_missing" not in _rules(_check(_external(body)))


def test_missing_status_fails_and_unknown_value_counts_as_missing():
    assert "status_missing" in _rules(_check(_external(NOTICE)))
    unknown = _check(_external(f"{NOTICE}\n\nSearch status: maybe\n"))
    assert "status_missing" in _rules(unknown)
    assert unknown["status"] is None


def test_status_accepts_spaces_hyphens_underscores_and_punctuation():
    for value in ("searched no results.", "searched-no-results", "**Searched_No_Results**"):
        body = f"{NOTICE}\n\n- Search status: {value}\n"
        result = _check(_external(body))
        assert result["status"] == "searched_no_results", value


def test_status_line_in_bold_is_read():
    body = f"{NOTICE}\n\n**Search status:** not searched\n"
    result = _check(_external(body))
    assert result["status"] == "not_searched"
    assert result["passed"] is True


def test_multiple_external_sections_are_combined():
    text = _external(f"{NOTICE}\n\nSearch status: not_searched\n") + _external(
        "Nothing new.", heading=f"## {SECTION_TITLE} (second)"
    )
    result = _check(text)
    assert result["status"] == "not_searched"
    assert result["passed"] is True


def test_translated_title_beside_english_title_is_recognised():
    body = f"{NOTICE}\n\nSearch status: not_searched\n"
    text = _external(body, heading=f"## {SECTION_TITLE} / Sightline dışından bağlam")
    result = _check(text)
    assert result["passed"] is True, result


# ── items ──────────────────────────────────────────────────────────────────


def test_complete_item_passes():
    text = _external(f"{NOTICE}\n\nSearch status: searched\n\n{ITEM_OK}\n")
    result = _check(text, sources=SOURCES_OK)
    assert result["passed"] is True, result
    assert result["items"] == 1


def test_item_without_url_fails():
    item = "- Cholera cases rose 40% | Publisher: OCHA | Published: 2026-12-20"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"))
    assert "item_missing_url" in _rules(result)


def test_item_url_resolves_through_caller_sources_and_draft_sources_list():
    item = "- Cholera cases rose 40% [2]. | Publisher: OCHA | Published: 2026-12-20"
    body = f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"
    via_caller = _check(_external(body), sources={"2": "https://www.unocha.org/y"})
    assert "item_missing_url" not in _rules(via_caller)
    sources_list = "## Sources\n\n[2] OCHA update, https://www.unocha.org/y\n"
    via_draft = _check(_external(body) + sources_list)
    assert "item_missing_url" not in _rules(via_draft)


def test_item_with_markdown_link_has_url():
    item = "- Cholera cases rose 40%. | Publisher: OCHA | Published: 2026-12-20 | [OCHA](https://www.unocha.org/x)"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"))
    assert "item_missing_url" not in _rules(result)


def test_item_without_publisher_fails():
    item = "- Cholera cases rose 40% [1]. | Published: 2026-12-20 | URL: https://www.unocha.org/x"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"), sources=SOURCES_OK)
    assert "item_missing_publisher" in _rules(result)


def test_item_date_missing_invalid_or_future_fails():
    head = f"{NOTICE}\n\nSearch status: searched\n\n"
    base = "- Cholera cases rose 40% [1]. | Publisher: OCHA | URL: https://www.unocha.org/x"
    for tail in ("", " | Published: 2026-02-30", " | Published: 20 Dec 2026", " | Published: 2026-12-23"):
        result = _check(_external(head + base + tail + "\n"), sources=SOURCES_OK)
        assert "item_missing_date" in _rules(result), tail


def test_item_date_one_day_in_the_future_is_tolerated():
    item = "- Cholera cases rose 40% [1]. | Publisher: OCHA | Published: 2026-12-22 | URL: https://www.unocha.org/x"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"), sources=SOURCES_OK)
    assert result["passed"] is True, result


def test_continuation_lines_belong_to_the_item():
    item = "- Cholera cases rose 40% [1].\n  | Publisher: OCHA\n  | Published: 2026-12-20\n  | URL: https://www.unocha.org/x"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"))
    assert result["items"] == 1
    assert result["passed"] is True, result


def test_numbered_items_are_checked():
    item = "1. Cholera cases rose 40% [1]."
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"), sources=SOURCES_OK)
    assert set(_rules(result)) >= {"item_missing_publisher", "item_missing_date"}


def test_prose_claim_with_a_figure_is_checked_as_an_item():
    body = f"{NOTICE}\n\nSearch status: searched\n\nCholera cases rose 40% in Khartoum this week.\n"
    result = _check(_external(body))
    assert "item_missing_url" in _rules(result)
    assert "item_missing_publisher" in _rules(result)


def test_prose_without_digits_or_url_is_not_an_item():
    body = f"{NOTICE}\n\nSearch status: searched_no_results\n\nNo new reports were found.\n"
    result = _check(_external(body))
    assert result["items"] == 0
    assert result["passed"] is True, result


def test_item_failures_are_capped_per_rule_with_a_count():
    items = "\n".join(f"- Claim number {n} [1]." for n in range(12))
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{items}\n"))
    url_failures = [f for f in result["failures"] if f["rule"] == "item_missing_url"]
    assert len(url_failures) == 11
    assert "2 more" in url_failures[-1]["message"]
    assert len(url_failures[0]["message"]) <= 200


def test_item_quote_is_at_most_80_characters():
    long_claim = "x" * 300
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n- {long_claim} 42\n"))
    message = next(f["message"] for f in result["failures"] if f["rule"] == "item_missing_url")
    assert "x" * 81 not in message


# ── Key Figures ────────────────────────────────────────────────────────────


def test_web_url_in_key_figures_fails():
    text = _key_figures("Funding is 42% [see](https://www.bbc.com/news/x).") + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: "bbc" in url)
    assert "external_in_key_figures" in _rules(result)
    assert result["key_figures_checked"] is True


def test_web_url_via_marker_from_sources_json_fails():
    text = _key_figures("Funding is 42% [3].") + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    result = _check(text, sources={"3": "https://www.bbc.com/news/x"}, is_outside=lambda url: True)
    assert "external_in_key_figures" in _rules(result)


def test_web_url_via_marker_from_draft_sources_list_fails():
    text = (
        _key_figures("Funding is 42% [[4]](https://www.bbc.com/news/y).")
        + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
        + "\n## Sources\n\n4. BBC News, https://www.bbc.com/news/y\n"
    )
    result = _check(text, is_outside=lambda url: url.startswith("https://www.bbc.com"))
    assert "external_in_key_figures" in _rules(result)


def test_marker_format_with_link_after_it_is_resolved():
    text = _key_figures("Funding is 42% [5](https://www.bbc.com/news/z).") + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    seen = []

    def outside(url):
        seen.append(url)
        return False

    result = _check(text, is_outside=outside)
    assert "https://www.bbc.com/news/z" in seen
    assert result["passed"] is True


def test_corpus_and_indicator_urls_in_key_figures_pass():
    text = _key_figures("Cases 1,200 [1]; funding 42% [https://fts.unocha.org/plans/1/summary].") + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, sources=SOURCES_OK, is_outside=lambda url: False)
    assert result["passed"] is True, result


def test_unknown_url_in_key_figures_only_warns():
    text = _key_figures("Cases 1,200 at https://reliefweb.int/report/123.") + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: None)
    assert result["passed"] is True, result
    assert [w["rule"] for w in result["warnings"]] == ["source_unknown"]


def test_missing_key_figures_heading_is_a_warning_not_a_failure():
    text = _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    result = _check(text)
    assert result["passed"] is True
    assert result["key_figures_checked"] is False
    assert [w["rule"] for w in result["warnings"]] == ["key_figures_not_found"]


def test_key_figures_heading_in_other_languages_is_found():
    cases = {
        "## Temel rakamlar": "tr",
        "## ÖNEMLİ RAKAMLAR": "tr",
        "## الأرقام الرئيسية": "ar",
        "## Chiffres clés": "fr",
        "## Cifras clave": "es",
    }
    for heading in cases:
        text = f"{heading}\n\nCases 1,200 at https://www.bbc.com/news/x.\n\n" + _external(
            f"{NOTICE}\n\nSearch status: not_searched\n"
        )
        result = _check(text, is_outside=lambda url: True)
        assert result["key_figures_checked"] is True, heading
        assert "external_in_key_figures" in _rules(result), heading


# ── Translated drafts ──────────────────────────────────────────────────────


def test_turkish_draft_with_english_title_and_translation_is_checked():
    text = (
        "## Durum özeti\n\nKolera vakaları arttı.\n\n"
        "## Context from outside Sightline / Sightline dışından bağlam\n\n"
        f"{NOTICE}\n\nSearch status: searched\n\n"
        "- Kolera vakaları %40 arttı [1]. | Publisher: OCHA | Published: 2026-12-20 | URL: https://www.unocha.org/x\n"
    )
    result = _check(text, sources=SOURCES_OK)
    assert result["passed"] is True, result


def test_arabic_draft_missing_item_date_fails():
    text = (
        "## Context from outside Sightline / السياق من خارج سايتلاين\n\n"
        f"{NOTICE}\n\nSearch status: searched\n\n"
        "- ارتفعت حالات الكوليرا بنسبة 40% [1]. | Publisher: OCHA | URL: https://www.unocha.org/x\n"
    )
    result = _check(text, sources=SOURCES_OK)
    assert "item_missing_date" in _rules(result)


# ── strip_external ─────────────────────────────────────────────────────────


def test_strip_external_removes_only_the_external_section():
    text = (
        "## Key Figures\n\n8.9 million people [1].\n\n"
        + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
        + "\n## Sources\n\n1. OCHA, https://www.unocha.org/x\n"
    )
    stripped = strip_external(text)
    assert SECTION_TITLE not in stripped
    assert "Search status" not in stripped
    assert "8.9 million people [1]." in stripped
    assert "## Sources" in stripped


def test_strip_external_without_section_returns_the_draft():
    text = "## Key Figures\n\n8.9 million people [1].\n"
    assert strip_external(text) == text


# ── linear time ────────────────────────────────────────────────────────────


def test_adversarial_input_finishes_quickly():
    size = 200_000
    prefix = f"## {SECTION_TITLE}\n"
    payloads = [
        "**" * (size // 2),
        "1. " * (size // 3),
        "-\n" * (size // 2),
        "[" * size,
        "## Key Figures\n" * (size // 15),
        "x " + " " * size + "2026",
        "Sightline has not " * (size // 18),
        "| Publisher: | Published: | URL: " * (size // 30),
        "Search status: " + "_ " * (size // 2),
    ]
    for payload in payloads:
        text = (prefix + payload)[:size]
        started = time.thread_time()  # processor time: a busy test machine must not count
        check_draft(text, sources={}, is_outside=lambda url: None, today=TODAY)
        split_draft(text)
        strip_external(text)
        elapsed = time.thread_time() - started
        assert elapsed < 1.0, (payload[:20], elapsed)


# ── hardening: quadratic inputs ────────────────────────────────────────────


def _padded(head: str, tail: str, size: int = 200_000) -> str:
    return head + " " * (size - len(head) - len(tail)) + tail


def test_quadratic_status_and_label_payloads_finish_under_two_seconds():
    payloads = [
        _padded("-", "x"),
        _padded("Search status", "x"),
        _padded("- publisher", "x"),
        _padded("- Published", "x"),
        _padded("**", "x"),
        _padded("Sightline has not", "x"),
        _padded("| Publisher:", "x"),
    ]
    for payload in payloads:
        for text in (payload, _external(payload)):
            started = time.perf_counter()
            check_draft(text, sources={}, is_outside=lambda url: None, today=TODAY)
            elapsed = time.perf_counter() - started
            assert elapsed < 2.0, (payload[:20], elapsed)


def test_adversarial_fences_finish_quickly():
    size = 200_000
    for payload in ("```a\n" * (size // 5), "~~~~ x\n" * (size // 7), "````\n" * (size // 5)):
        text = _external(f"{NOTICE}\n\nSearch status: not_searched\n") + payload
        started = time.perf_counter()
        check_draft(text, sources={}, is_outside=lambda url: None, today=TODAY)
        assert time.perf_counter() - started < 2.0


# ── bold lines ─────────────────────────────────────────────────────────────


def test_bold_sub_label_in_key_figures_is_body_text_not_a_heading():
    text = "## Key Figures\n\n**Funding**\n\nFunding covers 42% [2]. https://www.bbc.com/news/x\n\n" + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: "bbc" in url)
    assert "external_in_key_figures" in _rules(result)


def test_bold_sub_labels_and_bold_notice_in_external_section_do_not_fail():
    body = f"**{NOTICE}**\n\n**Funding**\n\nSearch status: searched\n\n**2026 update**\n\n{ITEM_OK}\n"
    result = _check(_external(body), sources=SOURCES_OK)
    assert result["passed"] is True, result
    assert result["items"] == 1


def test_bold_line_is_a_heading_only_when_recognised_or_the_draft_has_no_markup_headings():
    assert [s.heading for s in split_draft("## Alpha\n\n**Funding**\n\nBody.\n")] == ["Alpha"]
    assert [s.heading for s in split_draft("## Key Figures\n\n**Sources**\n\nBody.\n")] == ["Key Figures", "Sources"]
    assert [s.heading for s in split_draft("**Funding**\n\nBody.\n")] == ["Funding"]


def test_notice_is_never_a_heading_bold_or_plain():
    assert split_draft(f"**{NOTICE}**\n\nBody.\n") == []
    assert [s.heading for s in split_draft(f"## Key Figures\n\n{NOTICE}\n\nBody.\n")] == ["Key Figures"]


# ── citations: Sources entries, markers and precedence ─────────────────────

SOURCE_FORMS = [
    "1. OCHA update, https://www.unocha.org/x",
    "[1] OCHA update, https://www.unocha.org/x",
    "[1]: https://www.unocha.org/x",
    "- [1] OCHA update, https://www.unocha.org/x",
    "**[1]** OCHA update, https://www.unocha.org/x",
    "| 1 | OCHA update | https://www.unocha.org/x |",
    "| [1] | OCHA update | https://www.unocha.org/x |",
    "[1] OCHA update\n    https://www.unocha.org/x",
]


@pytest.mark.parametrize("entry", SOURCE_FORMS)
def test_draft_sources_entry_forms_resolve_item_citations(entry):
    item = "- Cholera cases rose 40% [1]. | Publisher: OCHA | Published: 2026-12-20"
    text = _external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n") + f"\n## Sources\n\n{entry}\n"
    result = _check(text)
    assert "item_missing_url" not in _rules(result), entry


@pytest.mark.parametrize("marker", ["[1,2]", "[1, 2]", "[1-3]", "[^1]"])
def test_citation_marker_forms_resolve_in_key_figures(marker):
    sources = {str(n): f"https://www.unocha.org/{n}" for n in (1, 2, 3)}
    text = _key_figures(f"Cases rose {marker}.") + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    seen = []
    result = _check(text, sources=sources, is_outside=lambda url: seen.append(url) or False)
    assert "citation_unresolved" not in [w["rule"] for w in result["warnings"]]
    assert set(seen) >= {"https://www.unocha.org/1"}
    if "2" in marker or "-" in marker:
        assert "https://www.unocha.org/2" in seen
    if "-" in marker:
        assert "https://www.unocha.org/3" in seen


def test_citation_range_expands_at_most_fifty_numbers():
    sources = {str(n): f"https://www.unocha.org/{n}" for n in range(1, 101)}
    text = _key_figures("Cases rose [1-100].") + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    seen = []
    _check(text, sources=sources, is_outside=lambda url: seen.append(url) or False)
    assert "https://www.unocha.org/50" in seen
    assert "https://www.unocha.org/51" not in seen


def test_unresolved_key_figures_markers_warn_and_list_at_most_ten():
    markers = " ".join(f"[{n}]" for n in range(1, 13))
    text = _key_figures(f"Cases {markers}.") + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    result = _check(text)
    assert result["passed"] is True, result
    warning = next(w for w in result["warnings"] if w["rule"] == "citation_unresolved")
    assert "[10]" in warning["message"]
    assert "[11]" not in warning["message"]


def test_scheme_less_www_url_in_key_figures_is_checked_as_https():
    text = _key_figures("Cases rose at www.bbc.com/news/x.") + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    seen = []
    _check(text, is_outside=lambda url: seen.append(url) or True)
    assert seen == ["https://www.bbc.com/news/x"]


def test_inline_link_decides_its_marker_by_itself():
    text = (
        _key_figures("Funding is 42% [[1]](https://www.bbc.com/news/x).")
        + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
        + "\n## Sources\n\n1. UN, https://www.unocha.org/x\n"
    )
    seen = []
    _check(text, is_outside=lambda url: seen.append(url) or False)
    assert "https://www.bbc.com/news/x" in seen
    assert "https://www.unocha.org/x" not in seen


def test_draft_sources_list_beats_external_item_for_the_same_number():
    item = "- Claim [1]. | Publisher: BBC | Published: 2026-12-20 | URL: https://www.bbc.com/news/x"
    text = (
        _key_figures("Cases [1].")
        + _external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n")
        + "\n## Sources\n\n1. UN, https://www.unocha.org/x\n"
    )
    seen = []
    _check(text, is_outside=lambda url: seen.append(url) or False)
    assert seen == ["https://www.unocha.org/x"]


def test_external_item_defines_its_marker_for_key_figures():
    item = "- Claim [2]. | Publisher: BBC | Published: 2026-12-20 | URL: https://www.bbc.com/news/x"
    text = _key_figures("Funding is 42% [2].") + _external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n")
    result = _check(text, is_outside=lambda url: url.startswith("https://www.bbc.com"))
    assert "external_in_key_figures" in _rules(result)


def test_sources_json_fills_only_gaps_in_key_figures():
    text = (
        _key_figures("Funding is 42% [1].")
        + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
        + "\n## Sources\n\n1. UN, https://www.unocha.org/x\n"
    )
    seen = []
    _check(text, sources={"1": "https://www.bbc.com/news/x"}, is_outside=lambda url: seen.append(url) or False)
    assert seen == ["https://www.unocha.org/x"]


def test_key_figures_urls_are_checked_at_most_two_hundred_times():
    urls = " ".join(f"https://www.bbc.com/news/{n}" for n in range(250))
    text = _key_figures(urls) + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    seen = []
    result = _check(text, is_outside=lambda url: seen.append(url) or None)
    assert len(seen) == 200
    assert "source_unknown" in [w["rule"] for w in result["warnings"]]


def test_repeated_key_figures_url_is_checked_once():
    text = _key_figures(" ".join(["https://www.bbc.com/news/x"] * 1000)) + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    seen = []
    _check(text, is_outside=lambda url: seen.append(url) or False)
    assert seen == ["https://www.bbc.com/news/x"]


def test_external_in_key_figures_message_says_what_to_cite():
    text = _key_figures("Funding is 42% [see](https://www.bbc.com/news/x).") + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: True)
    message = next(f["message"] for f in result["failures"] if f["rule"] == "external_in_key_figures")
    assert "Cite the exact URL the Sightline tool returned." in message


# ── translations and labels ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("`searched`", "searched"),
        ("searched (2 reports)", "searched"),
        ("searched — 3 items", "searched"),
        ("searched/none", "searched"),
        ("searched no results", "searched_no_results"),
        ("searched_no_results (none found)", "searched_no_results"),
        ("`not searched`", "not_searched"),
        ("not_searched.", "not_searched"),
    ],
)
def test_status_accepts_a_known_value_with_a_separator_or_surrounding_marks(value, expected):
    result = _check(_external(f"{NOTICE}\n\nSearch status: {value}\n"))
    assert result["status"] == expected, value


def test_status_with_unknown_words_after_a_space_stays_invalid():
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched partially\n"))
    assert result["status"] is None
    assert "status_missing" in _rules(result)


@pytest.mark.parametrize(
    "item",
    [
        "- Cholera cases rose 40% [1]. | Publisher / Yayıncı: OCHA | Published (Yayımlanma): 2026-12-20"
        " | URL / Bağlantı: https://www.unocha.org/x",
        "- Cholera cases rose 40% [1]. | Publisher (Yayıncı): OCHA | Published / Yayımlanma: 2026-12-20"
        " | URL (Bağlantı): https://www.unocha.org/x",
    ],
)
def test_translated_field_labels_are_read(item):
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"), sources=SOURCES_OK)
    assert result["passed"] is True, result
    assert result["items"] == 1


def test_published_date_may_carry_a_trailing_period_and_backticks():
    item = "- Cholera cases rose 40% [1]. | Publisher: OCHA | Published: `2026-12-20`. | URL: https://www.unocha.org/x"
    result = _check(_external(f"{NOTICE}\n\nSearch status: searched\n\n{item}\n"), sources=SOURCES_OK)
    assert "item_missing_date" not in _rules(result), result


# ── false items ────────────────────────────────────────────────────────────


def test_prose_and_bullets_without_source_are_allowed_when_not_searched():
    body = (
        f"{NOTICE}\n\nSearch status: not_searched\n\n"
        "No web search was made as of 21 December 2026.\n\n"
        "- Topics searched: politics\n- Coverage: 12 districts\n"
    )
    result = _check(_external(body))
    assert result["items"] == 0
    assert result["passed"] is True, result


def test_date_only_paragraph_is_not_an_item_under_searched():
    item = "- Cholera cases rose 40% [1]. | Publisher: OCHA | Published: 2026-12-20 | URL: https://www.unocha.org/x"
    body = f"{NOTICE}\n\nSearch status: searched\n\nNo web search was made as of 21 December 2026.\n\n{item}\n"
    result = _check(_external(body), sources=SOURCES_OK)
    assert result["items"] == 1
    assert result["passed"] is True, result


def test_paragraph_with_a_figure_is_still_an_item_under_searched():
    body = f"{NOTICE}\n\nSearch status: searched\n\nCholera cases rose 40% in Khartoum.\n"
    assert "item_missing_url" in _rules(_check(_external(body)))


def test_list_item_without_source_is_an_item_under_searched():
    body = f"{NOTICE}\n\nSearch status: searched\n\n- Topics reviewed: politics\n"
    assert "item_missing_url" in _rules(_check(_external(body)))


def test_thematic_breaks_are_not_items():
    item = "- Cholera cases rose 40% [1]. | Publisher: OCHA | Published: 2026-12-20 | URL: https://www.unocha.org/x"
    body = f"{NOTICE}\n\nSearch status: searched\n\n{item}\n\n* * *\n\n---\n"
    result = _check(_external(body), sources=SOURCES_OK)
    assert result["items"] == 1
    assert result["passed"] is True, result


# ── external heading ───────────────────────────────────────────────────────


def test_translated_heading_with_the_title_in_brackets_is_external():
    text = _external(
        f"{NOTICE}\n\nSearch status: not_searched\n",
        heading="## Sightline dışından bağlam (Context from outside Sightline)",
    )
    assert _check(text)["passed"] is True


def test_title_inside_other_heading_text_is_not_external():
    text = _external(
        f"{NOTICE}\n\nSearch status: not_searched\n", heading="## Summary (see Context from outside Sightline)"
    )
    assert _rules(_check(text)) == ["section_missing"]


# ── H1 external heading ────────────────────────────────────────────────────


def _external_heading(style: str) -> str:
    return {"h1": f"# {SECTION_TITLE}", "h2": f"## {SECTION_TITLE}", "bold": f"**{SECTION_TITLE}**"}[style]


@pytest.mark.parametrize("style", ["h1", "h2", "bold"])
def test_strip_external_keeps_a_following_sources_section(style):
    text = (
        f"{_external_heading(style)}\n\n{NOTICE}\n\nSearch status: not_searched\n\n"
        "## Key Figures\n\n8.9 million people [1].\n\n"
        "## Sources\n\n1. OCHA, https://www.unocha.org/x\n"
    )
    stripped = strip_external(text)
    assert SECTION_TITLE not in stripped
    assert "## Sources" in stripped
    assert "8.9 million people [1]." in stripped


def test_h1_external_section_does_not_swallow_key_figures_or_their_bullets():
    item = "- Claim [1]. | Publisher: OCHA | Published: 2026-12-20 | URL: https://www.unocha.org/x"
    text = f"# {SECTION_TITLE}\n\n{NOTICE}\n\nSearch status: searched\n\n{item}\n\n## Key Figures\n\n- Cases 1,200 at 40%.\n"
    result = _check(text, sources=SOURCES_OK)
    assert result["items"] == 1
    assert result["passed"] is True, result
    flagged = _check(
        f"# {SECTION_TITLE}\n\n{NOTICE}\n\nSearch status: not_searched\n\n## Key Figures\n\nSee https://www.bbc.com/news/x.\n",
        is_outside=lambda url: True,
    )
    assert "external_in_key_figures" in _rules(flagged)


# ── fences ─────────────────────────────────────────────────────────────────


def test_unclosed_fence_opening_line_is_normal_text():
    text = "```\n## Key Figures\n\nCases 1,200 at https://www.bbc.com/news/x.\n\n" + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: "bbc" in url)
    assert result["key_figures_checked"] is True
    assert "external_in_key_figures" in _rules(result)


@pytest.mark.parametrize(
    ("opener", "closer"),
    [("~~~", "```"), ("````", "```"), ("```", "```python")],
)
def test_fence_that_never_closes_with_the_same_marker_is_normal_text(opener, closer):
    text = f"{opener}\n## Key Figures\n{closer}\n\nCases at https://www.bbc.com/news/x.\n" + _external(
        f"{NOTICE}\n\nSearch status: not_searched\n"
    )
    assert _check(text, is_outside=lambda url: False)["key_figures_checked"] is True, (opener, closer)


@pytest.mark.parametrize(("opener", "closer"), [("~~~", "~~~"), ("````", "````"), ("```", "```   ")])
def test_fence_closed_by_the_same_marker_hides_its_headings(opener, closer):
    text = f"{opener}\n## Key Figures\n{closer}\n\n" + _external(f"{NOTICE}\n\nSearch status: not_searched\n")
    assert _check(text)["key_figures_checked"] is False, (opener, closer)


# ── long input, translated labels and bold-only drafts ─────────────────────


@pytest.mark.parametrize(
    "tail",
    ["a" * 200_000, "a" * 199_999 + "5", "1" + " " * 199_000 + "x", "a 1" + " " * 199_000 + "x", "[1 " * 60_000],
)
def test_long_runs_in_a_searched_section_finish_quickly(tail):
    started = time.monotonic()
    _check(_external(f"{NOTICE}\nSearch status: searched\n{tail}"))
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("label", ["Search status / Arama durumu", "Search status (Arama durumu)"])
def test_status_label_may_carry_a_translation(label):
    result = _check(_external(f"{NOTICE}\n\n{label}: not_searched"))
    assert result["status"] == "not_searched"
    assert result["passed"]


@pytest.mark.parametrize(
    "marker", ["[1;2]", "[ 2 ]", "[2, p. 4]", "[2, pp. 4-5]", "[2 p. 4]", "[2, page 4]", "[1 - 3]"]
)
def test_marker_forms_resolve_in_key_figures(marker):
    text = _key_figures(f"Funding covers 42% {marker}.") + _external(f"{NOTICE}\n\nSearch status: not_searched")
    result = _check(text, sources={"2": "https://news.example/x"}, is_outside=lambda url: "news.example" in url)
    assert "external_in_key_figures" in _rules(result)


def test_caller_source_that_is_not_a_url_is_unresolved_not_outside():
    text = _key_figures("Funding covers 42% [1].") + _external(f"{NOTICE}\n\nSearch status: not_searched")
    result = _check(text, sources={"1": "OCHA dashboard"}, is_outside=lambda url: True)
    assert result["passed"]
    assert "citation_unresolved" in [w["rule"] for w in result["warnings"]]


def test_bold_section_names_under_one_document_title_end_sections():
    text = (
        "# Sudan SITREP\n\n**Key Figures**\n\n5 million displaced [1].\n\n"
        "**Needs by sector**\n\nSee https://news.example/x\n\n"
        f"**{SECTION_TITLE}**\n\n{NOTICE}\n\nSearch status: not_searched\n\n"
        "**Operational signals**\n\n- 3 alerts https://news.example/y\n"
    )
    result = _check(text, sources=SOURCES_OK, is_outside=lambda url: "news.example" in url)
    assert result["passed"], result["failures"]


def test_key_figures_closed_at_once_by_a_bold_line_is_reported_as_unchecked():
    text = (
        "**Key Figures**\n**Funding**\n- 42% https://news.example/x\n\n"
        f"**{SECTION_TITLE}**\n\n{NOTICE}\n\nSearch status: not_searched\n"
    )
    result = _check(text, is_outside=lambda url: True)
    assert result["key_figures_checked"] is False
    assert "key_figures_not_found" in [w["rule"] for w in result["warnings"]]


@pytest.mark.parametrize("space", [" ", "\t"])
def test_long_whitespace_inside_a_marker_finishes_quickly(space):
    marker = f"[1{space * 199_000}2]"
    started = time.monotonic()
    _check(_key_figures(marker) + _external(f"{NOTICE}\nSearch status: searched\n- {marker}"))
    assert time.monotonic() - started < 2
