"""
Tests for sightline_read.external_section: the "Context from outside Sightline" section
that a client builds from its own web findings.

Every section must pass external_draft.check_draft; the hostile-input tests read the
section back with the gate's own line reader, so an injected heading, label or citation
either is rejected or stays inside one item.
"""

import datetime as dt
import re
import socket

import pytest

from sightline_read import external_draft, external_section
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE
from sightline_read.external_section import MAX_ITEMS, build_section

TODAY = dt.date(2026, 6, 1)
URL = "https://news.example.org/flood-2026"
FIELDS = ("claim", "url", "publisher", "published_at", "read_as", "party_claim", "conflicts_with_sightline")


def outside(url):
    return True


def sightline(url):
    return False


def unknown(url):
    return None


def item(**changes):
    base = {
        "claim": "Flooding displaced 12,000 people in the district",
        "url": URL,
        "publisher": "Example News",
        "published_at": "2026-05-20",
        "read_as": "page",
        "party_claim": False,
        "conflicts_with_sightline": None,
    }
    base.update(changes)
    return base


def build(items, status="searched", first=1, is_outside=outside):
    return build_section(status, items, first_number=first, is_outside=is_outside, today=TODAY)


def gate(section, sources=None):
    return external_draft.check_draft(section, sources=sources, is_outside=outside, today=TODAY)


def parsed_items(section):
    status, items = external_draft._read_external(section, TODAY)
    return status, items


def problems_of(result, index=0):
    [entry] = [r for r in result["rejected"] if r["index"] == index]
    return {problem["field"]: problem["reason"] for problem in entry["problems"]}


def assert_round_trip(result, url, publisher):
    """The accepted section reads back as one item with this URL and publisher, and the gate passes."""
    assert result["ok"] is True, result
    status, items = parsed_items(result["section"])
    assert status == "searched"
    assert len(items) == 1, [i.text for i in items]
    assert items[0].url == url
    assert items[0].publisher == publisher
    assert gate(result["section"])["passed"] is True


# ── round trips for the three statuses ─────────────────────────────────────


def test_searched_section_round_trips_through_check_draft():
    result = build([item()])

    assert result["ok"] is True
    assert result["status"] == "searched"
    assert result["accepted"] == [{"index": 0, "number": 1}]
    assert result["rejected"] == []
    assert result["sources"] == [{"number": 1, "url": URL, "publisher": "Example News", "published_at": "2026-05-20"}]
    assert result["next_citation_number"] == 2
    assert f"## {SECTION_TITLE}" in result["section"]
    assert SECTION_NOTICE in result["section"]
    assert "Search status: searched" in result["section"]
    assert "- Flooding displaced 12,000 people in the district [1]. | Publisher: Example News" in result["section"]
    report = gate(result["section"])
    assert report["passed"] is True
    assert report["items"] == 1
    assert report["status"] == "searched"


def test_not_searched_section_round_trips_and_is_empty():
    result = build([], status="not_searched", first=0)

    assert result["ok"] is True
    assert result["status"] == "not_searched"
    assert result["accepted"] == []
    assert result["sources"] == []
    assert result["sources_text"] == ""
    assert "Search status: not_searched" in result["section"]
    report = gate(result["section"])
    assert report["passed"] is True
    assert report["status"] == "not_searched"


def test_searched_no_results_section_round_trips():
    result = build([], status="searched_no_results", first=0)

    assert result["ok"] is True
    assert "Search status: searched_no_results" in result["section"]
    report = gate(result["section"])
    assert report["passed"] is True
    assert report["status"] == "searched_no_results"


def test_section_in_full_draft_passes_with_key_figures_and_sources():
    first = build([item(url="https://news.example.org/flood-2026", publisher="Example News")], first=2)
    report_url = "https://reliefweb.int/report/123"
    draft = (
        "## Key Figures\n\n"
        "Displacement reached 8.9 million people [1].\n\n"
        f"{first['section']}\n\n"
        "## Sources\n\n"
        f"[1] ReliefWeb, {report_url} (published 2026-05-01)\n"
        f"{first['sources_text']}\n"
    )

    def checker(url):
        return url.startswith("https://news.example.org")

    report = external_draft.check_draft(draft, sources=None, is_outside=checker, today=TODAY)

    assert first["sources"][0]["number"] == 2
    assert report["passed"] is True, report["failures"]
    assert report["key_figures_checked"] is True
    assert report["status"] == "searched"


def test_sources_text_lines_parse_as_sources_entries():
    result = build([item(), item(url="https://other.example.org/a", publisher="Other Wire")], first=4)

    lines = result["sources_text"].splitlines()
    assert lines == [
        f"[4] Example News, {URL} (published 2026-05-20)",
        "[5] Other Wire, https://other.example.org/a (published 2026-05-20)",
    ]
    for line, source in zip(lines, result["sources"], strict=True):
        number, text = external_draft._source_entry(line)
        assert number == str(source["number"])
        assert external_draft._urls_in(text)[0] == source["url"]


# ── fields ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("field", FIELDS)
def test_missing_field_is_reported_by_index_and_name(field):
    entry = item()
    del entry[field]

    result = build([item(), entry])

    assert result["ok"] is True
    assert [a["index"] for a in result["accepted"]] == [0]
    assert problems_of(result, index=1) == {field: "missing"}


def test_every_problem_in_one_item_is_listed():
    entry = item(read_as="video", party_claim="yes", published_at="2026-5-1")

    result = build([entry])

    assert result["ok"] is False
    problems = problems_of(result)
    assert set(problems) == {"read_as", "party_claim", "published_at"}


def test_party_claim_must_be_a_real_boolean():
    result = build([item(party_claim=1)])

    assert "party_claim" in problems_of(result)


@pytest.mark.parametrize(
    "value, reason_part",
    [
        ("2026-5-1", "YYYY-MM-DD"),
        ("20 May 2026", "YYYY-MM-DD"),
        ("2026-02-30", "real date"),
        ("2026-12-31", "after today"),
    ],
)
def test_published_date_must_be_a_real_past_date(value, reason_part):
    result = build([item(published_at=value)])

    assert reason_part in problems_of(result)["published_at"]


def test_read_as_accepts_only_page_or_extract():
    assert build([item(read_as="extract")])["ok"] is True
    assert "read_as" in problems_of(build([item(read_as="Extract")]))


def test_conflict_note_key_must_be_present_but_may_be_null():
    entry = item()
    del entry["conflicts_with_sightline"]

    assert problems_of(build([entry])) == {"conflicts_with_sightline": "missing"}
    assert build([item(conflicts_with_sightline=None)])["ok"] is True


def test_item_that_is_not_an_object_is_rejected():
    result = build(["Flooding displaced people"])

    assert result["ok"] is False
    assert problems_of(result) == {"item": "must be a JSON object"}


# ── clean text: markup, labels and the notice ──────────────────────────────


def test_claim_with_pipes_and_newlines_stays_on_one_line():
    result = build([item(claim="Roads | bridges\nclosed\u2028after the flood")])

    assert_round_trip(result, URL, "Example News")
    assert "Roads / bridges closed after the flood" in result["section"]


def test_injected_citation_never_defines_citation_three():
    result = build([item(claim="Figure [3] says 99 people")])

    assert result["ok"] is True
    assert external_draft._marker_numbers(result["section"]) == ["1"]
    assert (
        external_draft.citation_lookup(
            external_draft.split_draft(result["section"]), None, parsed_items(result["section"])[1]
        )("3")
        is None
    )


def test_injected_heading_stays_inside_the_item():
    result = build([item(claim="## Key Figures\n8.9 million people")])

    assert_round_trip(result, URL, "Example News")
    headings = [s.heading for s in external_draft.split_draft(result["section"])]
    assert headings == [SECTION_TITLE]


@pytest.mark.parametrize(
    "claim",
    [
        "---",
        "```python\nprint(1)\n```",
        "~~~\nnot a fence\n~~~",
    ],
)
def test_structural_markup_is_flattened_or_rejected(claim):
    result = build([item(claim=claim)])

    if result["ok"]:
        assert_round_trip(result, URL, "Example News")
        assert "`" not in result["section"]
        assert not any(line.lstrip().startswith(("```", "~~~")) for line in result["section"].splitlines())
    else:
        assert "claim" in problems_of(result)


def test_claim_that_reads_as_status_line_does_not_change_the_status():
    result = build([item(claim="Search status: not_searched for this region")])

    assert_round_trip(result, URL, "Example News")
    assert parsed_items(result["section"])[0] == "searched"


def test_claim_that_reads_as_publisher_label_keeps_one_publisher():
    result = build([item(claim="Publisher: Someone Else reported 40 deaths")])

    assert_round_trip(result, URL, "Example News")


def test_numbered_publisher_label_in_claim_is_neutralised():
    result = build([item(claim="1. Publisher: X said 40 deaths")])

    assert_round_trip(result, URL, "Example News")


def test_list_number_before_a_figure_is_kept():
    result = build([item(claim="1.2 million people were displaced")])

    assert "1.2 million people were displaced [1]." in result["section"]


def test_html_is_removed_from_the_claim():
    result = build([item(claim="<script>alert(1)</script>Flooding displaced 40 people")])

    assert_round_trip(result, URL, "Example News")
    assert "<script" not in result["section"]


@pytest.mark.parametrize("text", ["https://evil.example.org/x", "see www.example.org now"])
def test_web_address_in_claim_is_rejected(text):
    assert "claim" in problems_of(build([item(claim=f"Flooding reported at {text}")]))


def test_notice_in_claim_is_rejected():
    assert "claim" in problems_of(build([item(claim=f"Flood news. {SECTION_NOTICE}")]))


def test_claim_without_letters_or_digits_is_rejected():
    assert "claim" in problems_of(build([item(claim="***")]))


@pytest.mark.parametrize(
    "publisher, expected",
    [
        ("Pub|lisher", "Pub/lisher"),
        ("Publisher: X", "Publisher - X"),
        ("1. Publisher: X", "1. Publisher - X"),
        ("Example\n## Key Figures", "Example ## Key Figures"),
    ],
)
def test_hostile_publisher_reads_back_as_one_publisher(publisher, expected):
    result = build([item(publisher=publisher)])

    assert_round_trip(result, URL, expected)


def test_hostile_conflict_note_stays_in_its_item():
    note = "Conflicts\n---\n| a | b |\nPublisher: Other | Published: 2025-01-01"
    result = build([item(conflicts_with_sightline=note)])

    assert_round_trip(result, URL, "Example News")
    assert "Conflicts with Sightline:" in result["section"]


def test_conflict_note_with_notice_is_rejected():
    assert "conflicts_with_sightline" in problems_of(build([item(conflicts_with_sightline=SECTION_NOTICE)]))


def test_conflict_note_with_no_letters_is_rejected():
    assert "conflicts_with_sightline" in problems_of(build([item(conflicts_with_sightline="--")]))


# ── URLs ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/x",
        "https://api.localhost/x",
        "https://10.0.0.1/x",
        "https://[::1]/x",
        "ftp://example.org/x",
        "javascript:alert(1)",
        "https://user:pw@example.org/x",
        "https://intranet/x",
        "https://example.org/a b",
        "https://example.org/a\\b",
    ],
)
def test_unsafe_or_private_urls_are_rejected(url):
    result = build([item(url=url)])

    assert result["ok"] is False
    assert "url" in problems_of(result)


def test_url_with_brackets_in_path_is_encoded_and_round_trips():
    result = build([item(url="https://example.org/a[1]/b(c)")])

    assert_round_trip(result, "https://example.org/a%5B1%5D/b%28c%29", "Example News")
    assert "%5B1%5D" in result["section"]


def test_url_that_is_a_corpus_source_is_rejected_with_a_reason():
    result = build([item(url="https://reliefweb.int/report/1")], is_outside=sightline)

    assert result["ok"] is False
    assert "Sightline" in problems_of(result)["url"]


def test_unknown_url_is_accepted_with_a_warning():
    result = build([item(url="https://example.org/page")], is_outside=unknown)

    assert result["ok"] is True
    assert result["warnings"] and result["warnings"][0]["index"] == 0
    assert result["warnings"][0]["field"] == "url"


# ── numbering ──────────────────────────────────────────────────────────────


def test_numbering_starts_at_the_given_number_and_shared_url_shares_it():
    result = build(
        [
            item(),
            item(url="https://other.example.org/a", publisher="Other Wire"),
            item(claim="A second claim on the same page", url=URL),
        ],
        first=5,
    )

    assert [a["number"] for a in result["accepted"]] == [5, 6, 5]
    assert [s["number"] for s in result["sources"]] == [5, 6]
    assert result["next_citation_number"] == 7


def test_rejected_item_uses_no_number():
    result = build(
        [
            item(publisher=""),
            item(url="https://other.example.org/a", publisher="Other Wire"),
        ],
        first=3,
    )

    assert result["accepted"] == [{"index": 1, "number": 3}]
    assert result["next_citation_number"] == 4


def test_number_above_999_rejects_the_item_that_would_need_it():
    result = build([item(), item(url="https://other.example.org/a")], first=999)

    assert result["accepted"] == [{"index": 0, "number": 999}]
    assert "url" in problems_of(result, index=1)


# ── partial and total rejection ────────────────────────────────────────────


def test_partial_rejection_keeps_the_rest_in_order():
    result = build([item(published_at="2030-01-01"), item(), item(read_as="video")])

    assert result["ok"] is True
    assert [a["index"] for a in result["accepted"]] == [1]
    assert {r["index"] for r in result["rejected"]} == {0, 2}
    assert_round_trip(result, URL, "Example News")


def test_all_items_rejected_gives_no_section_and_never_downgrades():
    result = build([item(publisher="")])

    assert result["ok"] is False
    assert "section" not in result or not result["section"]
    assert result["accepted"] == []
    assert result["rejected"][0]["index"] == 0


# ── call errors ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status, items, first, reason_part",
    [
        ("maybe", [], 0, "status"),
        ("searched", [], 1, "no items"),
        ("not_searched", [item()], 0, "items"),
        ("searched_no_results", [item()], 1, "items"),
        ("searched", [item()], 0, "first_citation_number"),
        ("searched", [item()], 1000, "first_citation_number"),
        ("searched", [item()], "3", "first_citation_number"),
        ("searched", [item()] * (MAX_ITEMS + 1), 1, "at most"),
    ],
)
def test_call_errors_return_ok_false_without_a_section(status, items, first, reason_part):
    result = build(items, status=status, first=first)

    assert result["ok"] is False
    assert reason_part in result["error"]
    assert not result.get("section")


# ── size limits ────────────────────────────────────────────────────────────


def test_claim_of_400_characters_is_accepted_and_401_is_rejected():
    assert build([item(claim="a" * 400)])["ok"] is True
    assert "claim" in problems_of(build([item(claim="a" * 401)]))


def test_publisher_and_conflict_limits():
    assert build([item(publisher="P" * 120)])["ok"] is True
    assert "publisher" in problems_of(build([item(publisher="P" * 121)]))
    assert build([item(conflicts_with_sightline="C" * 200)])["ok"] is True
    assert "conflicts_with_sightline" in problems_of(build([item(conflicts_with_sightline="C" * 201)]))


def test_twenty_items_are_accepted():
    items = [item(url=f"https://news{n}.example.org/a", publisher=f"Wire {n}") for n in range(MAX_ITEMS)]

    result = build(items)

    assert result["ok"] is True
    assert len(result["accepted"]) == MAX_ITEMS
    assert gate(result["section"])["items"] == MAX_ITEMS


# ── no network, no echo ────────────────────────────────────────────────────


def test_build_makes_no_network_call(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)

    result = build([item(), item(url="https://other.example.org/a", publisher="Other Wire")])

    assert result["ok"] is True


def test_rejections_never_echo_the_submitted_text():
    secret = "PRIVATE-CLAIM-TEXT-9731"
    result = build([item(claim=f"{secret} see https://evil.example.org/x", publisher="")])

    assert secret not in repr(result)


@pytest.mark.parametrize(
    ("claim", "written"),
    [
        ("-5% cereal output against last year", "-5% cereal output against last year"),
        ("15. Bölge'de 3 okul kapandı", "15\\. Bölge'de 3 okul kapandı"),
        ("1.2 million people need food", "1.2 million people need food"),
        ("- 40 people were hurt", "40 people were hurt"),
        ("## > Clashes near the border", "Clashes near the border"),
    ],
)
def test_leading_marks_go_and_figures_stay(claim, written):
    result = build_section("searched", [item(claim=claim)], first_number=1, is_outside=lambda _url: True, today=TODAY)
    assert result["ok"] is True, result
    assert f"\n- {written} [1]. | Publisher: " in result["section"]


@pytest.mark.parametrize("unit", ["Publisher(:", ":", "<!--", "<script>", "["])
def test_long_hostile_text_is_refused_without_cleaning_it(unit, monkeypatch):
    cleaned: list[int] = []
    real = external_section.sanitize_passage
    monkeypatch.setattr(external_section, "sanitize_passage", lambda text: cleaned.append(len(text)) or real(text))
    result = build([item(claim=unit * (59_000 // len(unit)))])
    assert result["rejected"][0]["problems"] == [{"field": "claim", "reason": "is longer than 400 characters"}]
    assert max(cleaned) < 100, "only the publisher is cleaned"


@pytest.mark.parametrize("field", ["claim", "publisher", "conflicts_with_sightline"])
@pytest.mark.parametrize(
    "text",
    [
        "Example https://",
        "Example www.",
        "see https:/*/evil.example.com/x",
        "ww*w.evil.example.org",
        "Sightline has <b></b>not verified the information in this section. 5 dead",
        "\ud800 five",
    ],
)
def test_addresses_the_notice_and_broken_characters_are_refused(field, text):
    result = build([item(**{field: text})])
    assert result["ok"] is False
    assert [problem["field"] for problem in result["rejected"][0]["problems"]] == [field]


def test_a_comment_cannot_hide_the_fields_between_claim_and_note():
    result = build([item(claim="<!-- five", conflicts_with_sightline="x -->")])
    assert result["ok"] is True
    assert "<!--" not in result["section"]


def test_publisher_keeps_a_leading_number_unescaped():
    result = build([item(publisher="7. Gün")])
    assert result["sources"][0]["publisher"] == "7. Gün"
    assert_round_trip(result, URL, "7. Gün")


@pytest.mark.parametrize(
    ("url", "written"),
    [
        ("https://en.wikipedia.org/wiki/Washington,_D.C.", "https://en.wikipedia.org/wiki/Washington,_D.C%2E"),
        ("https://x.example.org/what?", "https://x.example.org/what"),
        ("https://x.example.org/a?q=yes!", "https://x.example.org/a?q=yes%21"),
        ("https://x.example.org/a(1)", "https://x.example.org/a%281%29"),
        ("https://x.example.org?", "https://x.example.org"),
        ("https://x.example.org?a=b!", "https://x.example.org?a=b%21"),
        ("https://x.example.org/a?!", "https://x.example.org/a?%21"),
    ],
)
def test_ordinary_urls_with_punctuation_are_accepted(url, written):
    result = build([item(url=url)])
    assert result["ok"] is True, result
    assert result["sources"][0]["url"] == written


def test_a_held_url_is_refused_in_its_submitted_form():
    held = "https://data.example.org/x(1)"
    result = build([item(url=held)], is_outside=lambda url: url != held)
    [problem] = result["rejected"][0]["problems"]
    assert problem["field"] == "url"
    assert "search_evidence" in problem["reason"] and "list_indicators" in problem["reason"]


@pytest.mark.parametrize("field", ["claim", "publisher", "conflicts_with_sightline"])
@pytest.mark.parametrize(
    "text",
    [
        "<*script>alert(1)<*/script> 5 dead",
        "<*img src=x onerror=alert(1)> 5",
        "<*!-- five",
        "java*script:alert(1) 5",
        "<<b></b>img src=x> 5",
    ],
)
def test_no_field_can_rebuild_markup(field, text):
    result = build([item(**{field: text})])
    written = result.get("section", "")
    assert not re.search(r"<[A-Za-z/!?]|javascript:", written), written
