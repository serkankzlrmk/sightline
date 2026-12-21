"""Deterministic SITREP evidence bundle: topic parsing, retrieval, compaction, fit.

All searches go through a fake ``search`` callable. No database or network is used.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime

import pytest

from sightline_read import corpus
from sightline_read import sitrep_bundle as sb

NOW = datetime(2026, 12, 21, tzinfo=UTC)
RECENT_FROM = "2026-09-22"  # NOW minus RECENT_DAYS (90)


def _size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


def _item(chunk_id, report_id=None, *, countries=("Sudan",), published="2026-12-01", snippet="Some text"):
    return {
        "title": f"Report {report_id or chunk_id}",
        "url": f"https://example.org/r/{report_id or chunk_id}",
        "published_at": published,
        "source_name": "ReliefWeb",
        "snippet": snippet,
        "report_id": report_id or f"rep-{chunk_id}",
        "chunk_id": chunk_id,
        "countries": list(countries),
        "page_start": None,
        "page_end": None,
    }


class FakeSearch:
    """Returns one canned list per window: "recent" (date_from set) or "all".

    Like corpus.search, each call returns at most ``limit`` hits starting at ``offset``.
    """

    def __init__(self, recent=(), everything=()):
        self.recent = list(recent)
        self.everything = list(everything)
        self.calls: list[tuple[str, object, int]] = []
        self.offsets: list[int] = []

    def __call__(self, query, *, filters=None, limit=5, offset=0, **_kwargs):
        self.calls.append((query, filters, limit))
        self.offsets.append(offset)
        window = self.recent if filters is not None and filters.date_from else self.everything
        page = window[offset : offset + limit]
        return {"items": [dict(i) for i in page], "total_estimate": len(window)}


# ── parse_topics ───────────────────────────────────────────────────────────


def test_parse_topics_empty_returns_defaults():
    topics, dropped = sb.parse_topics("")
    assert topics == list(sb.DEFAULT_TOPICS)
    assert dropped == []


def test_parse_topics_splits_strips_and_dedupes_case_insensitively():
    topics, dropped = sb.parse_topics("  Food  security ;water,\nFOOD security,  ")
    assert topics == ["Food security", "water"]
    assert dropped == []


def test_parse_topics_caps_at_twelve_and_returns_rest():
    raw = ", ".join(f"topic {i}" for i in range(15))
    topics, dropped = sb.parse_topics(raw)
    assert len(topics) == sb.MAX_SECTIONS == 12
    assert topics[-1] == "topic 11"
    assert dropped == ["topic 12", "topic 13", "topic 14"]


def test_parse_topics_cuts_long_topics_to_120_chars():
    topics, _ = sb.parse_topics("x" * 200)
    assert len(topics[0]) == 120


# ── or_query ───────────────────────────────────────────────────────────────


def test_or_query_default_topic_uses_curated_terms():
    query = sb.or_query("humanitarian needs")
    words = query.split(" OR ")
    assert words == sb.TOPIC_TERMS["humanitarian needs"].split()


def test_or_query_focus_words_come_first_and_stopwords_drop():
    query = sb.or_query("funding and access", focus="what is the cholera outbreak")
    words = query.split(" OR ")
    assert words[:2] == ["cholera", "outbreak"]
    assert "what" not in words and "the" not in words
    assert "funding" in words


def test_or_query_custom_topic_uses_its_own_words():
    query = sb.or_query("Flood Response")
    assert query == "Flood OR Response"


def test_or_query_falls_back_to_raw_text_when_nothing_left():
    assert sb.or_query("the and", focus="of") == "of the and"


# ── is_low_value ───────────────────────────────────────────────────────────


def test_is_low_value_flags_contents_pages_and_bibliographies():
    contents = "Introduction ........ 3 Methods ........ 7"
    dotted = "Chapter 1. . . . . . 4 Chapter 2. . . . . . 9"
    biblio = "See https://a.example.org/x and http://b.example.org/y for details."
    assert sb.is_low_value(contents)
    assert sb.is_low_value(dotted)
    assert sb.is_low_value(biblio)


def test_is_low_value_keeps_ordinary_text():
    assert not sb.is_low_value("Cholera cases rose in Gedaref; one link https://a.example.org")
    assert not sb.is_low_value("Wait... just one leader ....")


# ── select_passages ────────────────────────────────────────────────────────


def test_select_passages_dedupes_chunks_and_caps_per_report():
    items = [_item(1, "R1"), _item(1, "R1"), _item(2, "R1"), _item(3, "R1"), _item(4, "R2")]
    chosen = sb.select_passages(items)
    assert [i["chunk_id"] for i in chosen] == [1, 2, 4]


def test_select_passages_respects_taken_and_limit():
    first = [_item(1, "R1"), _item(2, "R2")]
    taken = sb.select_passages(first, limit=2)
    more = [_item(2, "R2"), _item(3, "R3"), _item(4, "R4")]
    chosen = sb.select_passages(more, limit=4, taken=taken)
    assert [i["chunk_id"] for i in chosen] == [3, 4]
    capped = sb.select_passages(more, limit=3, taken=taken)
    assert [i["chunk_id"] for i in capped] == [3]


# ── gather_section ─────────────────────────────────────────────────────────


def test_gather_section_without_countries_returns_empty_and_never_searches():
    fake = FakeSearch(recent=[_item(1)], everything=[_item(2)])
    assert sb.gather_section("funding and access", focus="", countries=[], now=NOW, search=fake) == []
    assert fake.calls == []


def test_gather_section_never_runs_an_unfiltered_search():
    fake = FakeSearch(recent=[_item(1)], everything=[_item(2)])
    sb.gather_section("humanitarian needs", focus="cholera", countries=["Sudan"], now=NOW, search=fake)
    assert fake.calls, "expected at least one search"
    for _query, filters, limit in fake.calls:
        assert filters is not None and filters.countries == ["Sudan"]
        assert limit == 10


def test_gather_section_recent_first_then_older_top_up():
    recent = [_item(1, "R1", published="2026-12-01"), _item(2, "R2", published="2026-11-01")]
    older = [
        _item(3, "R3", published="2025-01-01"),
        _item(4, "R4", published="2025-02-01"),
        _item(5, "R5", published="2025-03-01"),
        _item(6, "R6", published="2025-04-01"),
    ]
    fake = FakeSearch(recent=recent, everything=older)
    out = sb.gather_section("situation overview", focus="", countries=["Sudan"], now=NOW, search=fake)
    assert [p["report_id"] for p in out] == ["R1", "R2", "R3", "R4", "R5"]
    assert fake.calls[0][1].date_from == RECENT_FROM
    assert fake.calls[-1][1].date_from == ""


def test_gather_section_skips_duplicate_candidates_when_focus_empty():
    fake = FakeSearch(recent=[_item(1, "R1")], everything=[])
    sb.gather_section("funding and access", focus="", countries=["Sudan"], now=NOW, search=fake)
    # Two distinct candidates, each searched once per pass (own reports, then shared reports).
    searches = [(q, f.date_from, f.primary_only) for q, f, _ in fake.calls]
    assert len(searches) == len(set(searches)) == 4
    assert len(fake.calls) <= 8


def test_gather_section_caps_passages_per_report():
    recent = [_item(1, "R1"), _item(2, "R1"), _item(3, "R1"), _item(4, "R2")]
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=recent)
    )
    reports = [p["report_id"] for p in out]
    assert reports.count("R1") == sb.MAX_PER_REPORT
    assert reports == ["R1", "R1", "R2"]


def test_gather_section_prefers_primary_country_for_sudan():
    recent = [
        _item(1, "R1", countries=("South Sudan", "Sudan")),
        _item(2, "R2", countries=("Sudan",)),
    ]
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=recent)
    )
    assert [p["chunk_id"] for p in out] == [2, 1]


def test_gather_section_skips_contents_and_bibliography_unless_nothing_else():
    contents = _item(1, "R1", snippet="Intro ........ 3 Annex ........ 9")
    biblio = _item(2, "R2", snippet="https://a.example.org https://b.example.org")
    good = _item(3, "R3", snippet="Cholera cases rose.")
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=[contents, biblio, good])
    )
    assert [p["chunk_id"] for p in out] == [3]

    only_low = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=[contents, biblio])
    )
    assert [p["chunk_id"] for p in only_low] == [1, 2]


def test_gather_section_fills_with_shared_reports_and_labels_them():
    shared = [
        _item(2, "G1", countries=("World", "Sudan")),
        _item(3, "G1", countries=("World", "Sudan")),
        _item(4, "G1", countries=("World", "Sudan")),
        _item(5, "G2", countries=("Global", "Sudan")),
    ]
    primary = [_item(1, "S1", countries=("Sudan",))]
    fake = FakeSearch(recent=[*shared, *primary], everything=[])
    out = sb.gather_section("situation overview", focus="", countries=["Sudan"], now=NOW, search=fake)
    assert [p["report_id"] for p in out] == ["S1", "G1", "G1", "G2"]
    assert "primary_country" not in out[0]
    assert [p.get("primary_country") for p in out[1:]] == ["World", "World", "Global"]


def test_gather_section_stops_searching_once_the_section_is_full():
    hits = [_item(300 + i, f"S{i}", countries=("Sudan",)) for i in range(10)]
    fake = FakeSearch(recent=hits, everything=hits)
    out = sb.gather_section("situation overview", focus="", countries=["Sudan"], now=NOW, search=fake)
    assert len(out) == sb.PASSAGES_PER_SECTION
    assert len(fake.calls) == 1


def test_gather_section_low_value_fallback_puts_country_passages_first():
    contents_shared = _item(1, "G1", countries=("World", "Sudan"), snippet="Intro ........ 3 Annex ........ 9")
    contents_primary = _item(2, "S1", countries=("Sudan",), snippet="Intro ........ 3 Annex ........ 9")
    fake = FakeSearch(recent=[contents_shared, contents_primary], everything=[])
    out = sb.gather_section("situation overview", focus="", countries=["Sudan"], now=NOW, search=fake)
    assert [p["chunk_id"] for p in out] == [2, 1]
    assert "primary_country" not in out[0]
    assert out[1]["primary_country"] == "World"


def test_gather_section_output_shape_and_date_from_published_at():
    item = _item(7, "R7", published="2026-12-03")
    item["page_start"] = 4
    item["page_end"] = 5
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=[item])
    )
    assert len(out) == 1
    passage = out[0]
    assert set(passage) == {
        "title",
        "url",
        "date",
        "source",
        "snippet",
        "report_id",
        "chunk_id",
        "page_start",
        "page_end",
    }
    assert passage["date"] == "2026-12-03"
    assert passage["source"] == "ReliefWeb"
    assert passage["page_start"] == 4 and passage["page_end"] == 5


def test_gather_section_omits_page_keys_when_none():
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=[_item(8, "R8")])
    )
    assert "page_start" not in out[0] and "page_end" not in out[0]


def test_gather_section_truncates_title_and_snippet():
    item = _item(9, "R9", snippet="y" * 900)
    item["title"] = "t" * 400
    out = sb.gather_section(
        "situation overview", focus="", countries=["Sudan"], now=NOW, search=FakeSearch(recent=[item])
    )
    assert len(out[0]["title"]) == 250
    assert len(out[0]["snippet"]) == 400


# ── compact_indicator ──────────────────────────────────────────────────────


def _row(**extra):
    base = {
        "indicator": "IDPs",
        "value": 1200,
        "unit": "people",
        "measure_type": "stock",
        "tier": "tier_1_core",
        "source": "DTM",
        "source_url": "https://example.org/dtm",
        "as_of_date": "2026-11-30",
        "reference_period": {"start": "2026-11-30", "end": "2026-11-30"},
        "provenance_complete": True,
    }
    base.update(extra)
    return base


def test_compact_indicator_keeps_core_fields_and_drops_equal_period():
    out = sb.compact_indicator(_row())
    assert set(out) == {"indicator", "value", "unit", "measure_type", "tier", "source", "source_url", "as_of_date"}


def test_compact_indicator_adds_round_and_pcode_only_when_set():
    out = sb.compact_indicator(_row(round=3, admin_pcode="SD07"))
    assert out["round"] == 3 and out["admin_pcode"] == "SD07"
    bare = sb.compact_indicator(_row(round=None, admin_pcode=""))
    assert "round" not in bare and "admin_pcode" not in bare


def test_compact_indicator_keeps_reference_period_only_when_range():
    ranged = sb.compact_indicator(_row(reference_period={"start": "2026-01-01", "end": "2026-12-31"}))
    assert ranged["reference_period"] == {"start": "2026-01-01", "end": "2026-12-31"}


def test_compact_indicator_flags_incomplete_provenance_only_when_false():
    assert "provenance_complete" not in sb.compact_indicator(_row(provenance_complete=True))
    assert sb.compact_indicator(_row(provenance_complete=False))["provenance_complete"] is False


# ── fit ────────────────────────────────────────────────────────────────────


def _passage(i: int) -> dict:
    return {
        "title": f"Situation report {i} " + "t" * 180,
        "url": f"https://example.org/report/{i}",
        "date": "2026-12-01",
        "source": "ReliefWeb",
        "snippet": "s" * 400,
        "report_id": f"rep-{i}",
        "chunk_id": i,
    }


def _indicator(i: int, tier: str) -> dict:
    return {
        "indicator": f"indicator-{i}",
        "value": i * 10,
        "unit": "people",
        "measure_type": "stock",
        "tier": tier,
        "source": "DTM",
        "source_url": "https://example.org/dtm",
        "as_of_date": "2026-11-30",
    }


def _heavy_bundle() -> dict:
    evidence = {}
    n = 0
    for topic in sb.DEFAULT_TOPICS:
        evidence[topic] = []
        for _ in range(5):
            n += 1
            evidence[topic].append(_passage(n))
    return {
        "evidence": evidence,
        "indicators": [_indicator(i, "tier_1_core") for i in range(25)],
        "filler": "f" * 4000,
    }


def test_fit_trims_evidence_but_keeps_tier_1_and_every_section():
    bundle = _heavy_bundle()
    assert _size(bundle) > 24000  # the test is meaningful only if trimming is needed
    out = sb.fit(bundle, 24000)
    assert _size(out) <= 24000
    assert all(len(rows) >= 1 for rows in out["evidence"].values())
    assert len(out["indicators"]) == 25
    assert all(row["tier"] == "tier_1_core" for row in out["indicators"])
    assert out["omitted"]["evidence_passages"] > 0
    assert out["omitted"]["indicator_rows"] == 0
    assert "search_evidence" in out["omitted"]["note"]


def test_fit_does_not_mutate_input():
    bundle = _heavy_bundle()
    snapshot = copy.deepcopy(bundle)
    sb.fit(bundle, 24000)
    assert bundle == snapshot


def test_fit_cuts_tier_3_before_tier_2():
    indicators = [_indicator(1, "tier_1_core")]
    indicators += [dict(_indicator(10 + i, "tier_2_context"), filler="g" * 50) for i in range(3)]
    indicators += [dict(_indicator(20 + i, "tier_3_telemetry"), filler="h" * 1000) for i in range(3)]
    bundle = {"evidence": {"situation overview": [_passage(1)]}, "indicators": indicators}
    full = _size(bundle)
    out = sb.fit(bundle, full - 1500)
    tiers = [row["tier"] for row in out["indicators"]]
    assert tiers.count("tier_2_context") == 3
    assert tiers.count("tier_3_telemetry") == 1
    assert out["omitted"]["indicator_rows"] == 2
    assert out["omitted"]["evidence_passages"] == 0


def test_fit_adds_no_omitted_key_when_already_fits():
    bundle = {"evidence": {"situation overview": [_passage(1)]}, "indicators": [_indicator(1, "tier_1_core")]}
    out = sb.fit(bundle, 50000)
    assert "omitted" not in out
    assert out == bundle


def test_fit_merges_existing_omitted_sections():
    bundle = _heavy_bundle()
    bundle["omitted"] = {"sections": ["extra topic"]}
    out = sb.fit(bundle, 24000)
    assert out["omitted"]["sections"] == ["extra topic"]
    assert out["omitted"]["evidence_passages"] > 0
    assert "note" in out["omitted"]


def test_fit_keeps_existing_omitted_when_nothing_cut():
    bundle = {"evidence": {}, "indicators": [], "omitted": {"sections": ["extra topic"]}}
    out = sb.fit(bundle, 50000)
    assert out["omitted"] == {"sections": ["extra topic"]}


def test_fit_keeps_existing_note_when_it_cuts():
    bundle = _heavy_bundle()
    bundle["omitted"] = {"sections": ["extra topic"], "note": "At most 12 sections per bundle."}
    out = sb.fit(bundle, 24000)
    assert out["omitted"]["evidence_passages"] > 0
    assert "At most 12 sections per bundle." in out["omitted"]["note"]
    assert "search_evidence" in out["omitted"]["note"]


def _price(i: int) -> dict:
    return dict(_indicator(i, "tier_1_core"), indicator=f"wfp_price_{i}", measure_type="index", unit="USD")


def test_fit_cuts_tier_2_before_market_prices():
    tier2 = [dict(_indicator(10 + i, "tier_2_context"), filler="g" * 1000) for i in range(3)]
    prices = [dict(_price(50 + i), filler="p" * 1000) for i in range(3)]
    bundle = {"evidence": {"situation overview": [_passage(1)]}, "indicators": [*tier2, *prices]}
    out = sb.fit(bundle, _size(bundle) - 2500)
    assert [row["measure_type"] for row in out["indicators"]] == ["index", "index", "index"]
    assert out["omitted"]["indicator_rows"] == 3


def test_fit_cuts_market_prices_and_keeps_every_other_tier_1_row():
    others = [_indicator(i, "tier_1_core") for i in range(10)]
    prices = [_price(100 + i) for i in range(60)]
    bundle = {"evidence": {"situation overview": [_passage(1)]}, "indicators": [*others, *prices]}
    limit = _size({"evidence": bundle["evidence"], "indicators": others}) + 600
    out = sb.fit(bundle, limit)
    assert _size(out) <= limit
    assert [row for row in out["indicators"] if row["measure_type"] != "index"] == others
    kept_prices = [row for row in out["indicators"] if row["measure_type"] == "index"]
    assert 0 < len(kept_prices) < 60
    assert out["omitted"]["indicator_rows"] == 60 - len(kept_prices)
    assert out["omitted"]["evidence_passages"] == 0


# ── gather_section on a real SQLite FTS corpus ─────────────────────────────

REAL_SCHEMA = """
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


def _real_corpus(path, monkeypatch, reports):
    """reports: (report_id, countries, chunk count). Every chunk mentions cholera."""
    conn = sqlite3.connect(path)
    conn.executescript(REAL_SCHEMA)
    for report_id, countries, chunks in reports:
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
            "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                report_id,
                f"Cholera report {report_id}",
                "2026-12-01",
                "OCHA",
                f"https://rw.test/{report_id}",
                json.dumps(countries, ensure_ascii=False),
                '["Health"]',
                "HTML",
                "English",
                0,
                1,
                0,
                chunks,
                "2026-12-02T06:10:00",
            ),
        )
        for idx in range(chunks):
            conn.execute(
                "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,?,?,?)",
                (report_id, idx, "html", f"Cholera cases rose in district {idx} of report {report_id}.", 60),
            )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))


@pytest.fixture()
def real_corpus(tmp_path, monkeypatch):
    yield lambda reports: _real_corpus(tmp_path / "reliefweb.db", monkeypatch, reports)
    corpus.configure("")


def _gather_real(countries=("Sudan",)):
    return sb.gather_section("cholera", focus="", countries=list(countries), now=NOW, search=corpus.search)


def test_real_corpus_own_reports_beat_a_long_shared_report(real_corpus):
    real_corpus(
        [(1, ["World", "Sudan"], 60)] + [(100 + n, ["Sudan"], 1) for n in range(20)],
    )
    out = _gather_real()
    assert len(out) == sb.PASSAGES_PER_SECTION
    assert all(p["report_id"] != 1 for p in out), "a shared report with 60 chunks crowded out the own reports"
    assert all("primary_country" not in p for p in out)


def test_real_corpus_one_long_own_report_cannot_fill_the_section(real_corpus):
    real_corpus([(1, ["Sudan"], 60)] + [(100 + n, ["Sudan"], 1) for n in range(20)])
    out = _gather_real()
    assert len(out) == sb.PASSAGES_PER_SECTION
    counts = Counter(p["report_id"] for p in out)
    assert max(counts.values()) <= sb.MAX_PER_REPORT


def test_real_corpus_shared_only_reports_fill_the_section_and_are_labelled(real_corpus):
    real_corpus([(200 + n, ["World", "Sudan"], 1) for n in range(10)])
    out = _gather_real()
    assert len(out) == sb.PASSAGES_PER_SECTION
    assert [p["primary_country"] for p in out] == ["World"] * sb.PASSAGES_PER_SECTION
    counts = Counter(p["report_id"] for p in out)
    assert max(counts.values()) <= sb.MAX_PER_REPORT


def test_real_corpus_search_budget_is_eight_per_section(real_corpus):
    real_corpus([(200 + n, ["World", "Sudan"], 1) for n in range(3)])
    calls = []

    def counting(query, **kwargs):
        calls.append(kwargs)
        return corpus.search(query, **kwargs)

    sb.gather_section("cholera", focus="cholera outbreak", countries=["Sudan"], now=NOW, search=counting)
    assert 0 < len(calls) <= 8
    assert all(c["filters"].per_report == 4 and c["limit"] == 10 for c in calls)
