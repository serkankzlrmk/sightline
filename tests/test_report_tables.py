"""Stored report tables in the MCP: reading them and checking claims against their rows and columns."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from reliefweb_api import table_store
from reliefweb_api.db_manager import DatabaseManager
from sightline_read import corpus, tables
from sightline_read.verify import verify_claims

REACHED = {
    "page": 4,
    "title": "People reached by governorate",
    "header": ["Governorate", "People targeted", "People reached", "Coverage %"],
    "rows": [
        ["Aleppo", "12,000", "4,210", "35"],
        ["Rural Aleppo", "9,000", "3,150", "35"],
        ["Idlib", "8,000", "7,400", "93"],
        ["Homs (city)", "740 000", "2014", "1"],
        ["Total", "769,000", "16,774", "2"],
    ],
}
BY_GROUP = {
    "page": 7,
    "title": "Arrivals in Phase 3 areas",
    "header": ["Month", "Women", "Men", "2025", "2026"],
    "rows": [["June", "510", "480", "900", "990"]],
}


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "reliefweb.db")
    DatabaseManager(path)
    with sqlite3.connect(path) as conn:
        for report_id, url in (
            (1, "https://reliefweb.int/node/1"),
            (2, "https://reliefweb.int/node/2"),
            (3, "manual://x"),
        ):
            conn.execute(
                "INSERT INTO reports (report_id, title, date, url, has_pdf, ingested_at) VALUES (?, ?, '2026-12-20', ?, 1, '2026-12-20')",
                (report_id, f"Report {report_id}", url),
            )
    table_store.save_scan(
        path, 1, table_store.READ, {"tables": [REACHED, BY_GROUP], "rejected": {}, "skipped_pages": []}
    )
    table_store.save_scan(path, 3, table_store.READ, {"tables": [REACHED], "rejected": {}, "skipped_pages": []})
    corpus.configure(path)
    yield path
    corpus.configure("")


def _ids(path):
    with sqlite3.connect(path) as conn:
        return [row[0] for row in conn.execute("SELECT table_id FROM report_tables ORDER BY table_id")]


def _check(text, table_id=1, **extra):
    return verify_claims([{"text": text, "table_id": table_id, **extra}])["items"][0]


# ── reading ─────────────────────────────────────────────────────────────────


def test_tables_come_back_in_order_with_rows_and_page(db):
    result = tables.report_tables(1)
    assert [t["page"] for t in result["items"]] == [4, 7]
    first = result["items"][0]
    assert first["header"] == REACHED["header"] and first["rows"] == REACHED["rows"]
    assert first["url"] == "https://reliefweb.int/node/1"
    assert result["total"] == result["tables_in_report"] == 2
    assert result["scan"] == "read"


def test_tables_by_page_and_query(db):
    assert [t["page"] for t in tables.report_tables(1, page=7)["items"]] == [7]
    by_place = tables.report_tables(1, query="reached in Idlib")
    assert ([t["page"] for t in by_place["items"]], by_place["match"]) == ([4], "all_terms")
    partly = tables.report_tables(1, query="women Idlib")
    assert (len(partly["items"]), partly["match"]) == (2, "any_term")
    assert tables.report_tables(1, query="zebra")["items"] == []


def test_reports_without_tables_say_why(db):
    assert tables.report_tables(2)["scan"] == "not_read"
    assert tables.report_tables(99) is None
    assert tables.report_tables(3) is None, "manual uploads are never served"
    assert (tables.count_tables(1), tables.count_tables(2)) == (2, 0)


def test_a_corpus_without_the_table_store_still_works(db):
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE report_tables")
        conn.execute("DROP TABLE table_scans")
    assert tables.report_tables(1)["scan"] == "not_read"
    assert tables.count_tables(1) == 0
    assert _check("4,210 people")["status"] == "citation_not_found"


def test_markup_in_cells_is_removed(db):
    bad = {"page": 1, "title": "<script>x</script>T", "header": ["A", "<b>B</b>"], "rows": [["<i>r</i>", "5"]]}
    table_store.save_scan(db, 2, table_store.READ, {"tables": [bad]})
    item = tables.report_tables(2)["items"][0]
    assert (item["title"], item["header"], item["rows"]) == ("T", ["A", "B"], [["r", "5"]])


# ── claims with a given row and column ──────────────────────────────────────


def test_given_row_and_column_support_the_figure(db):
    item = _check("4,210 people were reached", row="Aleppo", column="People reached", page=4)
    number = item["numbers"][0]
    assert item["status"] == "supported"
    assert (number["row"], number["column"], number["excerpt"]) == ("Aleppo", "People reached", "4,210")
    assert (number["context"], number["page_match"], number["page_start"]) == ("consistent", True, 4)
    assert item["citation"]["table_id"] == 1


@pytest.mark.parametrize("place", [{"row": "Idlib"}, {"column": "People targeted"}])
def test_a_figure_in_another_row_or_column_is_a_conflict(db, place):
    item = _check("4,210 people", **place)
    assert item["status"] == "context_conflict"
    assert item["numbers"][0]["qualifier_conflicts"]
    assert item["warnings"]


def test_a_given_total_row_is_checked_like_any_other(db):
    assert _check("16,774 reached", row="Total", column="People reached")["status"] == "supported"
    assert _check("16,774 reached", row="Idlib")["status"] == "context_conflict"


def test_the_same_value_in_two_rows_is_read_from_the_cited_one(db):
    number = _check("35% coverage", row="Rural Aleppo", column="Coverage %")["numbers"][0]
    assert (number["row"], number["context"], number["match"]) == ("Rural Aleppo", "consistent", "unit_in_context")


@pytest.mark.parametrize("place", [{"row": "Damascus"}, {"column": "Governorate"}, {"column": "People"}])
def test_an_unknown_or_unclear_label_is_reported(db, place):
    item = _check("4,210 people", **place)
    assert item["status"] == "citation_not_found"
    assert "table" in item["reason"]


@pytest.mark.parametrize(
    "extra", [{"row": 3}, {"row": " "}, {"column": "x" * 301}, {"table_id": "abc"}, {"table_id": None, "row": "Aleppo"}]
)
def test_bad_fields_make_the_claim_invalid(db, extra):
    assert _check(**{"text": "4,210 people", **extra})["status"] == "invalid"


def test_table_id_must_exist_and_belong_to_the_report(db):
    assert _check("4,210", table_id=999)["status"] == "citation_not_found"
    assert _check("4,210", report_id=2)["status"] == "citation_not_found"
    assert _check("4,210", table_id=_ids(db)[-1])["status"] == "citation_not_found", "manual upload"


# ── claims without a given row ──────────────────────────────────────────────


def test_a_row_named_in_the_text_is_compared(db):
    assert _check("In Idlib, 7,400 people were reached")["numbers"][0]["context"] != "conflicting"
    wrong = _check("In Idlib, 4,210 people were reached")
    assert wrong["status"] == "context_conflict"
    assert "Idlib" in wrong["warnings"][0] and "Aleppo" in wrong["warnings"][0]


def test_a_longer_name_is_not_read_as_the_shorter_one(db):
    assert _check("Rural Aleppo: 4,210 people reached")["status"] == "context_conflict"
    assert _check("Northern Idlib: 4,210 people reached")["numbers"][0]["context"] == "weak"


def test_a_bracket_note_in_the_label_is_optional(db):
    assert _check("In Homs 740,000 people were targeted")["numbers"][0]["context"] != "conflicting"


def test_a_claim_without_a_row_or_with_several_is_weak(db):
    none = _check("4,210 people were reached")["numbers"][0]
    several = _check("Aleppo reached 4,210 people and Idlib 7,400")
    assert none["context"] == "weak" and "row" in none["context_reason"]
    assert several["status"] == "supported"
    assert {n["context"] for n in several["numbers"]} == {"weak"}


def test_the_total_next_to_a_named_row_is_not_a_conflict(db):
    item = _check("Aleppo reached 4,210 of the 16,774 people")
    assert item["status"] == "supported"
    assert item["numbers"][1]["context"] == "weak"


def test_a_named_column_is_compared_when_there_is_one_figure(db):
    assert _check("In Aleppo the number of people reached was 12,000")["status"] == "context_conflict"
    assert _check("In Aleppo 4,210 people reached of 12,000")["status"] == "supported"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("510 women arrived in June", "supported"),
        ("510 men arrived in June", "context_conflict"),
        ("990 people arrived in June 2026", "supported"),
        ("990 people arrived in June 2025", "context_conflict"),
    ],
)
def test_group_and_year_come_from_the_column_header(db, text, status):
    assert _check(text, table_id=2)["status"] == status


# ── figures ─────────────────────────────────────────────────────────────────


def test_a_value_that_looks_like_a_year_or_has_spaces_is_a_figure(db):
    assert _check("2,014 people", row="Homs", column="People reached")["status"] == "supported"
    assert _check("740,000 people", row="Homs", column="People targeted")["status"] == "supported"


def test_a_claim_may_write_thousands_with_spaces_like_the_table(db):
    assert _check("740 000 people", row="Homs", column="People targeted")["status"] == "supported"
    apart = _check("Group 3 740 000 people")["numbers"]
    assert [n["text"] for n in apart][0] == "3"


def test_a_number_in_a_named_header_is_not_taken_from_another_row(db):
    table = {
        "page": 1,
        "title": "",
        "header": ["State", "Absent aged 6 to 11", "%"],
        "rows": [["Zulia", "62", "1.5%"], ["Lara", "6", "11%"]],
    }
    table_store.save_scan(db, 2, table_store.READ, {"tables": [table]})
    table_id = tables.report_tables(2)["items"][0]["table_id"]
    item = _check("Absent aged 6 to 11 in Zulia: 62", table_id=table_id)
    assert item["status"] == "supported"
    assert [n["match"] for n in item["numbers"]] == ["label", "label", "exact"]
    assert _check("1.5% in Zulia", table_id=table_id, row="Zulia", column="%")["status"] == "supported"


def test_a_label_with_brackets_is_recognised_in_the_text(db):
    assert _check("In Homs (city) 7,400 people were reached")["status"] == "context_conflict"


def test_the_unit_can_be_in_the_row_label(db):
    rows = [["CPI inflation (percent)", "27.0"], ["Fuel price (US$)", "27.0"]]
    table_id = _store(db, ["Indicator", "2027"], rows)
    assert _check("CPI inflation is 27%", table_id=table_id, row=rows[0][0])["status"] == "supported"
    assert _check("Fuel price is 27%", table_id=table_id, row=rows[1][0])["status"] != "supported"


@pytest.mark.parametrize(
    ("label", "claim"),
    [
        ("Districts with >20% GAM", "27% of districts"),
        ("Million-plus cities", "27 million people"),
        ("Kits per thousand people", "27 thousand kits"),
        ("Kits (per thousand people)", "27 thousand kits"),
    ],
)
def test_a_unit_word_elsewhere_in_the_row_label_is_not_the_unit(db, label, claim):
    table_id = _store(db, ["Indicator", "Value"], [[label, "27"]])
    assert _check(claim, table_id=table_id, row=label)["status"] == "not_found_in_source"


@pytest.mark.parametrize(
    ("cell", "claim"),
    [
        ("5.000%", "5%"),
        ("12,345%", "12.345%"),
        ("1.000 million", "1 million"),
        ("3,250 million", "3.25 million"),
        ("0,500", "0.5"),
        ("1.000", "1.000 kits"),
    ],
)
def test_likely_decimals_and_quoted_cells_are_kept(db, cell, claim):
    table_id = _store(db, ["Indicator", "Value"], [["Rate", cell]])
    assert _check(claim, table_id=table_id, row="Rate")["status"] == "supported"


def test_a_grouped_number_is_not_read_as_a_decimal(db):
    table_id = _store(db, ["Place", "Kits"], [["Homs", "1,000"], ["Hama", "1.000"], ["Lara", "625.748"]])
    for row in ("Homs", "Hama"):
        assert _check("1 kit", table_id=table_id, row=row)["status"] == "not_found_in_source"
        assert _check("1,000 kits", table_id=table_id, row=row)["status"] == "supported"
    assert _check("625,748 kits", table_id=table_id, row="Lara")["status"] == "supported"


def test_a_number_of_a_label_alone_does_not_support_a_claim(db):
    assert _check("3 people arrived", table_id=2)["status"] == "not_found_in_source"
    both = _check("In Phase 3 areas 510 women arrived in June", table_id=2)
    assert both["status"] == "supported"
    assert both["numbers"][0]["match"] == "label"


def _store(db, header, rows, title=""):
    table_store.save_scan(
        db, 2, table_store.READ, {"tables": [{"page": 1, "title": title, "header": header, "rows": rows}]}
    )
    return tables.report_tables(2)["items"][0]["table_id"]


@pytest.mark.parametrize(
    ("row", "column", "value"),
    [
        ("Sudan", "Refugees", "500"),
        ("Halfa", "Refugees", "11"),
        ("Chad", "Vaccinated", "50"),
        ("Phase 3", "Refugees", "70"),
        ("Phase 3 +", "Refugees", "60"),
        ("Homs", "Refugees", "81"),
    ],
)
def test_a_given_label_never_stands_for_a_different_one(db, row, column, value):
    table_id = _store(
        db,
        ["Place", "Refugees", "Not vaccinated"],
        [
            ["South Sudan", "500", "1"],
            ["New Halfa", "11", "2"],
            ["Chad", "300", "50"],
            ["Phase 3", "60", "3"],
            ["Phase 3+", "70", "4"],
            ["Homs (city)", "81", "5"],
            ["Homs (rural)", "82", "6"],
        ],
    )
    item = _check(f"{value} people", table_id=table_id, row=row, column=column)
    assert item["status"] in ("citation_not_found", "context_conflict")


def test_an_unknown_label_error_lists_similar_labels(db):
    assert "Rural Aleppo" in _check("4,210 people", row="Aleppo rural area")["reason"]


def test_a_repeated_label_is_weak(db):
    rows = [["Aleppo", "900"], ["Women", "500"], ["Idlib", "700"], ["Women", "300"]]
    number = _check("500 women", table_id=_store(db, ["Place", "Reached"], rows), row="Women", column="Reached")
    assert number["numbers"][0]["context"] == "weak"


@pytest.mark.parametrize("text", ["In Idlib, 4,210 people were reached", "People targeted: 4,210"])
def test_the_text_must_agree_with_the_given_place(db, text):
    assert _check(text, row="Aleppo", column="People reached")["status"] == "context_conflict"


def test_several_figures_in_the_text_are_weak_when_names_differ(db):
    item = _check("Idlib reached 7,400 and the next place 4,210", row="Aleppo")
    assert [n["context"] for n in item["numbers"]] == ["conflicting", "weak"]


@pytest.mark.parametrize("place", [{}, {"row": "Homs", "column": "Female"}])
def test_female_and_male_headers_are_compared_with_the_claim(db, place):
    table_id = _store(db, ["Area", "Female", "Male"], [["Homs", "500", "600"], ["Hama", "1", "2"]])
    for wrong in ("500 men in Homs", "500 boys in Homs", "500 males in Homs"):
        assert _check(wrong, table_id=table_id, **place)["status"] == "context_conflict"
    for right in ("500 women in Homs", "500 females in Homs", "500 people in Homs"):
        assert _check(right, table_id=table_id, **place)["status"] == "supported"
    assert _check("500 men and 600 women in Homs", table_id=table_id)["status"] == "context_conflict"
    assert _check("500 women and 600 men in Homs", table_id=table_id)["status"] == "supported"


@pytest.mark.parametrize(
    "text",
    [
        "In Homs, 500 females and 600 men were reached",
        "In Homs, 500 women and 600 males were reached",
        "600 male patients were treated in Homs, more than women",
        "Unlike men, 500 females were reached in Homs",
        "El Niño: 500 people reached in Homs",
    ],
)
def test_mixed_words_for_a_sex_are_not_a_conflict(db, text):
    table_id = _store(db, ["Area", "Female", "Male"], [["Homs", "500", "600"], ["Hama", "1", "2"]])
    assert _check(text, table_id=table_id)["status"] == "supported"


def test_women_and_men_headers_know_females_and_males(db):
    table_id = _store(db, ["Area", "Women", "Men"], [["Homs", "500", "600"]])
    assert _check("500 males in Homs", table_id=table_id, column="Women")["status"] == "context_conflict"


@pytest.mark.parametrize("place", [{}, {"row": "Aleppo", "column": "People reached"}])
def test_a_word_from_another_column_header_is_weak(db, place):
    for text in ("4,210 were targeted in Aleppo", "Partners targeted 4,210 people in Aleppo"):
        assert _check(text, **place)["numbers"][0]["context"] == "weak"


def test_many_equal_values_never_make_a_conflict_by_themselves(db):
    rows = [[f"Refugees district {i}", "0"] for i in range(120)] + [["IDPs district", "0"]]
    item = _check("0 cases among internally displaced people", table_id=_store(db, ["Place", "Cases"], rows))
    assert (item["status"], item["numbers"][0]["context"]) == ("supported", "weak")


def test_a_total_label_with_punctuation(db):
    table_id = _store(db, ["Country", "Refugees"], [["Chad", "300"], ["Niger", "500"], ["Total:", "800"]])
    assert _check("Chad hosts refugees: 800", table_id=table_id)["numbers"][0]["context"] == "weak"


def test_spaced_thousands_count_as_one_figure(db):
    assert _check("In Homs the number of people reached was 740 000")["status"] == "context_conflict"


def test_a_damaged_table_does_not_hide_the_others(db):
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE report_tables SET rows = '[[]]' WHERE table_id = 1")
    assert [t["page"] for t in tables.report_tables(1)["items"]] == [7]
    assert _check("4,210")["status"] == "citation_not_found"


def test_a_table_full_of_one_value_costs_a_bounded_number_of_comparisons(db, monkeypatch):
    from sightline_read import verify

    table_id = _store(db, ["Place", *(f"C{i}" for i in range(11))], [[f"Row {i}", *["0"] * 11] for i in range(100)])
    calls = []
    real = tables.cell_context
    monkeypatch.setattr(tables, "cell_context", lambda *args: calls.append(1) or real(*args))
    assert _check("Values " + "0, " * 12, table_id=table_id)["status"] == "supported"
    assert len(calls) <= 12 * verify.MAX_CELLS_PER_FIGURE


def test_a_missing_figure_is_not_found(db):
    item = _check("5,555 people in Aleppo")
    assert (item["status"], item["numbers"][0]["found"]) == ("not_found_in_source", False)
    assert _check("4,210 of 5,555 people in Aleppo")["status"] == "partially_supported"


def test_a_claim_without_figures(db):
    assert _check("Aid was delivered in Aleppo")["status"] == "no_numbers"


# ── MCP tools ───────────────────────────────────────────────────────────────


@pytest.fixture()
def app(db, tmp_path, monkeypatch):
    from mcp_server import audit, quota
    from mcp_server.app import create_app
    from mcp_server.settings import Settings

    events = str(tmp_path / "mcp_events.db")
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", db)
    monkeypatch.setattr(quota, "db_path", lambda: events)
    monkeypatch.setattr(audit, "db_path", lambda: events)
    quota.reset_schema_cache()
    audit.reset_schema_cache()

    def build(**settings):
        return create_app(Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=db, **settings))

    return build


def _call(app, name, args):
    result = asyncio.run(app.call_tool(name, args))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads("".join(block.text for block in blocks))


def test_the_tool_pages_through_the_tables(app):
    server = app()
    first = _call(server, "get_report_tables", {"report_id": 1, "limit": 1})
    assert (first["returned"], first["total"], first["reading_status"]) == (1, 2, "read")
    assert "untrusted source material" in first["note"]
    second = _call(server, "get_report_tables", {"report_id": 1, "limit": 1, "cursor": first["next_cursor"]})
    assert second["data"][0]["page"] == 7
    assert "next_cursor" not in second


def test_the_tool_explains_an_empty_answer(app):
    server = app()
    assert "not read" in _call(server, "get_report_tables", {"report_id": 2})["empty_reason"]
    assert "matches" in _call(server, "get_report_tables", {"report_id": 1, "query": "zebra"})["empty_reason"]
    assert _call(server, "get_report_tables", {"report_id": 99})["ok"] is False
    assert _call(server, "get_report_tables", {"report_id": 1, "query": "a" * 301})["ok"] is False


def test_other_tools_point_to_the_tables(app):
    server = app()
    assert _call(server, "get_report", {"report_id": 1})["data"][0]["tables"] == 2
    assert "get_report_tables" in _call(server, "get_report_passages", {"report_id": 1})["tables_note"]
    assert "tables_note" not in _call(server, "get_report_passages", {"report_id": 2})


def test_verify_claims_takes_a_table_citation(app):
    claims = [{"text": "4,210 people", "table_id": 1, "row": "Idlib", "column": "People reached"}]
    payload = _call(app(), "verify_claims", {"claims_json": json.dumps(claims)})
    assert payload["data"][0]["status"] == "context_conflict"
