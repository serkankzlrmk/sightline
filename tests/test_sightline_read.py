"""
Tests for the MCP read layer (T1): FTS5 evidence search, report metadata,
SITREP artifacts, tier-aware indicators, country briefs and response shaping.

Everything runs on fixture databases — no network, no production data.
"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from sightline_read import briefs, corpus, indicators, reports, response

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
def corpus_db(tmp_path, monkeypatch):
    """A tiny, realistic corpus with an FTS index built."""
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    rows = [
        (
            1,
            "Sudan cholera outbreak spreads",
            "2026-11-20",
            "OCHA",
            "https://rw.test/1",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            0,
            1,
            0,
            2,
            "2026-11-21T06:10:00",
        ),
        (
            2,
            "Sudan displacement update",
            "2026-11-10",
            "UNHCR",
            "https://rw.test/2",
            '["Sudan"]',
            '["Displacement"]',
            "PDF",
            "English",
            1,
            1,
            12,
            1,
            "2026-11-11T06:10:00",
        ),
        (
            3,
            "Yemen food insecurity deepens",
            "2026-10-05",
            "ACAPS",
            "javascript:alert(1)",
            '["Yemen"]',
            '["Food Security"]',
            "HTML",
            "English",
            0,
            1,
            0,
            1,
            "2026-10-06T06:10:00",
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
            (1, 0, "html", "Cholera cases rose sharply in Khartoum and Blue Nile states.", 60),
            (1, 1, "html", "WHO and partners scaled up oral cholera vaccination campaigns.", 60),
            (2, 0, "pdf", "Over 3.1 million people remain displaced across Sudan.", 50),
            (3, 0, "html", "IPC phase 4 conditions reported in several Yemeni governorates.", 60),
        ],
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    yield path
    corpus.configure("")


# ── Search ─────────────────────────────────────────────────────────────────


def test_search_returns_cited_passages(corpus_db):
    result = corpus.search("cholera")
    assert result["mode"] == "fts"
    assert result["items"], "expected matches"
    item = result["items"][0]
    for field in ("source_name", "url", "published_at", "retrieved_at", "snippet"):
        assert field in item
    assert item["source_name"] == "OCHA"
    assert item["url"].startswith("https://")
    assert item["report_id"] == 1
    assert all(isinstance(i["chunk_id"], int) for i in result["items"])
    assert len(item["snippet"]) <= 400


def test_search_snippet_strips_chunk_header(tmp_path, monkeypatch):
    """The ingest header repeats title/source/date, so search snippets must start at the body.

    The header stays in the indexed content, so the title is still searchable.
    """
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (1,?,?,?,?,?,?,?,?,0,1,0,1,?)",
        (
            "Sudan cholera outbreak spreads",
            "2026-11-20",
            "OCHA",
            "https://rw.test/1",
            '["Sudan"]',
            '["Health"]',
            "HTML",
            "English",
            "2026-11-21T06:10:00",
        ),
    )
    header = (
        "[REPORT: Sudan cholera outbreak spreads | SOURCE: OCHA | DATE: 2026-11-20 | COUNTRIES: Sudan | TYPE: HTML]\n"
    )
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (1, 0, 'html', ?, 600)",
        (header + "Measles " + "body text " * 60,),
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    try:
        result = corpus.search("outbreak spreads")
        assert result["items"], "header title must stay searchable"
        snippet = result["items"][0]["snippet"]
        assert snippet.startswith("Measles")
        assert "[REPORT:" not in snippet
        assert len(snippet) <= 400
    finally:
        corpus.configure("")


def test_search_widens_long_natural_language_questions(corpus_db):
    # No single chunk holds every word of the question, so the strict AND finds nothing.
    question = "What is the latest on cholera vaccination campaigns in Khartoum?"
    result = corpus.search(question, limit=5)
    assert result["items"], "a long question must not come back empty"
    assert result["widened"] == ["any_term"]
    matches = [item["match"] for item in result["items"]]
    assert set(matches) == {"any_term"}
    # Chunks that match more of the content words rank first.
    assert result["items"][0]["report_id"] == 1


def test_search_strict_matches_come_first_and_are_labelled(corpus_db):
    result = corpus.search("cholera vaccination campaigns", limit=5)
    assert result["items"][0]["match"] == "all_terms"
    assert "vaccination" in result["items"][0]["snippet"]
    # The page is then filled with partial matches, never duplicates.
    chunk_keys = [(i["report_id"], i["chunk_index"]) for i in result["items"]]
    assert len(chunk_keys) == len(set(chunk_keys))


def test_search_drops_stopwords_before_widening_to_any_term(corpus_db):
    result = corpus.search("cholera in Khartoum", limit=1)
    assert [i["match"] for i in result["items"]] == ["all_terms"]
    result = corpus.search("what about cholera in Khartoum", limit=5)
    # "what"/"about"/"in" are not in the chunk; the content words are.
    assert result["items"][0]["match"] == "content_terms"


def test_search_full_page_of_strict_matches_is_not_widened(corpus_db):
    result = corpus.search("cholera", limit=1)
    assert "widened" not in result
    assert result["items"][0]["match"] == "all_terms"


def test_search_explicit_or_is_never_widened(corpus_db):
    result = corpus.search("cholera OR nonexistentword", limit=10)
    assert "widened" not in result
    assert {i["match"] for i in result["items"]} == {"all_terms"}
    assert all("holera" in i["snippet"] for i in result["items"])


def test_search_snippet_is_capped(corpus_db):
    long_text = "cholera " * 300
    conn = sqlite3.connect(str(corpus_db))
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (2,5,'pdf',?,?)",
        (long_text, len(long_text)),
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    items = corpus.search("cholera", max_snippet=120)["items"]
    assert items and all(len(i["snippet"]) <= 120 for i in items)


def test_search_country_filter(corpus_db):
    sudan = corpus.search("cholera OR IPC OR displaced", filters=corpus.SearchFilters(countries=["Sudan"]))
    assert sudan["items"]
    assert all("Sudan" in i["countries"] or i["report_id"] in (1, 2) for i in sudan["items"])


def test_search_publisher_filter(corpus_db):
    result = corpus.search("displaced", filters=corpus.SearchFilters(sources=["UNHCR"]))
    assert [i["source_name"] for i in result["items"]] == ["UNHCR"]


def test_search_date_filter(corpus_db):
    result = corpus.search(
        "cholera OR displaced OR IPC",
        filters=corpus.SearchFilters(date_from="2026-11-01"),
    )
    assert result["items"]
    assert all(i["published_at"] >= "2026-11-01" for i in result["items"])


def test_search_like_fallback_when_no_fts(tmp_path, monkeypatch):
    path = tmp_path / "plain.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (1,'x','2026-11-01','OCHA','https://rw.test/1','[\"Sudan\"]','[]','HTML','English',0,1,0,1,'2026-11-01T00:00:00')"
    )
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) "
        "VALUES (1,0,'html','flooding affected thousands in Sudan',42)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    result = corpus.search("flooding")
    assert result["mode"] == "like"
    assert len(result["items"]) == 1


def test_search_empty_query_and_missing_db(tmp_path, monkeypatch):
    assert corpus.search("")["items"] == []
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(tmp_path / "missing.db"))
    assert corpus.search("anything")["items"] == []


def test_index_status_reports_mismatch(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (1,'t','2026-01-01','OCHA','https://x','[\"Sudan\"]','[]','HTML','English',0,1,0,1,'2026-01-01T00:00:00')"
    )
    conn.execute(
        "INSERT INTO chunks (report_id,chunk_index,source_type,content,char_count) VALUES (1,0,'html','text',4)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    conn = corpus.connect(readonly=True)
    status = corpus.index_status(conn)
    conn.close()
    assert status == {"available": False, "chunks": 1, "indexed": 0}


def test_rebuild_is_idempotent(corpus_db):
    conn = sqlite3.connect(str(corpus_db))
    first = corpus.rebuild(conn)
    second = corpus.rebuild(conn)
    conn.close()
    assert first == second


# ── Reports ────────────────────────────────────────────────────────────────


def test_list_reports_and_get_report(corpus_db):
    listed = reports.list_reports(limit=10)
    assert listed["total"] == 3
    assert listed["items"][0]["published_at"] == "2026-11-20"  # newest first
    item = reports.get_report(2)
    assert item["publisher"] == "UNHCR"
    assert item["countries"] == ["Sudan"]
    assert reports.get_report(9999) is None


def test_list_reports_strips_unsafe_urls(corpus_db):
    yemen = reports.list_reports(country="Yemen")["items"]
    assert yemen and yemen[0]["url"] == ""  # javascript: scheme stripped


# ── SITREP artifacts ───────────────────────────────────────────────────────


def test_sitrep_artifacts(tmp_path, monkeypatch):
    out = tmp_path / "output"
    sitreps = out / "reports"
    sitreps.mkdir(parents=True)
    (sitreps / "sudan-2026.json").write_text(
        json.dumps(
            {
                "title": "Sudan SITREP",
                "country": "Sudan",
                "generated_at": "2026-11-30T06:00:00",
                "sections": [{"title": "Overview", "body": "Cholera spread."}],
                "citations": [{"url": "https://rw.test/1"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(out))
    listed = reports.list_sitreps()
    assert listed["total"] == 1 and listed["items"][0]["sitrep_id"] == "sudan-2026"
    full = reports.get_sitrep("sudan-2026")
    assert full["sections"][0]["title"] == "Overview"
    assert reports.get_sitrep("../etc/passwd") is None


def test_country_brief_attaches_tiered_indicators(monkeypatch):
    """The card should carry funding/displacement rows with tier labels."""
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {"country": "Ukraine", "iso3": "UKR", "severity": "high"},
    )
    monkeypatch.setattr(
        "sightline_read.indicators.series",
        lambda q: {
            "points": [
                {"indicator": "hdx_idps_total", "value": 3481336, "source_tier": "tier_1_core"},
                {"indicator": "fts_requirements_revised", "value": 2.3e9, "source_tier": "tier_1_core"},
            ],
            "tier_note": "tier labels",
        },
    )
    briefs._CACHE.clear()
    result = briefs.country_brief("UKR")
    assert result["ok"] is True
    assert len(result["brief"]["indicators"]) == 2
    assert result["brief"]["indicators"][0]["source_tier"] == "tier_1_core"
    assert result["brief"]["indicator_note"] == "tier labels"


def test_country_brief_lists_empty_sections_with_reasons(monkeypatch):
    """Empty fields must be disclosed, so a client does not fill them from memory."""
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {
            "country": "Ukraine",
            "iso3": "UKR",
            "narrative": "",
            "hdx_key_figures": [],
            "worldbank_indicators": {},
            "top_themes": ["Health"],
        },
    )
    monkeypatch.setattr("sightline_read.indicators.series", lambda q: {"points": [{"indicator": "x"}]})
    briefs._CACHE.clear()
    brief = briefs.country_brief("UKR")["brief"]
    sections = [gap["section"] for gap in brief["empty_sections"]]
    assert sections[:3] == ["narrative", "hdx_key_figures", "worldbank_indicators"]
    assert "indicators" not in sections and "top_themes" not in sections
    assert all(gap["reason"] for gap in brief["empty_sections"])
    assert brief["empty_sections_note"] == briefs.EMPTY_SECTIONS_NOTE


def test_country_brief_is_local_only(monkeypatch):
    """The MCP card must not call upstream APIs or write the product artifact."""
    from sightline_read import briefs

    seen = {}

    def fake_generate(name, force_hdx=False, local_only=False):
        seen["local_only"] = local_only
        return {"country": name, "iso3": "UKR", "severity": "high"}

    monkeypatch.setattr("sitrep.country_summary.generate_country_summary", fake_generate)
    briefs._CACHE.clear()
    result = briefs.country_brief("UKR")
    assert result["ok"] is True and seen["local_only"] is True


def test_country_brief_maps_iso3_and_reports_missing_data(monkeypatch):
    """generate_country_summary expects a country NAME; None means 'no data yet'."""
    from sightline_read import briefs

    seen = {}

    def fake_generate(name, force_hdx=False, local_only=False):
        seen["name"] = name
        return None

    monkeypatch.setattr("sitrep.country_summary.generate_country_summary", fake_generate)
    briefs._CACHE.clear()
    result = briefs.country_brief("UKR")
    assert seen["name"] == "Ukraine"
    assert result["ok"] is False
    assert "insufficient indexed data" in result["error"]


def test_country_brief_rejects_unknown_iso3(monkeypatch):
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {"should": "not be called"},
    )
    briefs._CACHE.clear()
    result = briefs.country_brief("ZZZ")
    assert result["ok"] is False
    assert "unknown ISO3" in result["error"]


@pytest.mark.parametrize(
    ("given", "iso", "name"),
    [
        ("Sudan", "SDN", "Sudan"),
        ("sudan", "SDN", "Sudan"),
        ("  South   Sudan ", "SSD", "South Sudan"),
        ("sdn", "SDN", "Sudan"),
        ("Syrian Arab Republic", "SYR", None),
        ("DRC", "COD", None),
    ],
)
def test_country_brief_accepts_country_names(monkeypatch, given, iso, name):
    from sightline_read import briefs

    seen = {}

    def fake_generate(country_name, force_hdx=False, local_only=False):
        seen["name"] = country_name
        return {"country": country_name, "summary": "fixture"}

    monkeypatch.setattr("sitrep.country_summary.generate_country_summary", fake_generate)
    monkeypatch.setattr("sightline_read.indicators.series", lambda q: {"points": [], "tier_note": ""})
    monkeypatch.setattr("datasources.hazards.get_active_hazards", lambda **k: [])
    briefs._CACHE.clear()
    result = briefs.country_brief(given)
    assert result["ok"] is True, result
    assert result["country"] == iso
    if name:
        assert seen["name"] == name


def test_country_brief_rejects_unknown_names_with_a_usable_hint(monkeypatch):
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {"should": "not be called"},
    )
    briefs._CACHE.clear()
    for given in ("Atlantis", ""):
        result = briefs.country_brief(given)
        assert result["ok"] is False
        assert "ISO3 code (e.g. SDN)" in result["error"]
        assert "country name (e.g. Sudan)" in result["error"]
    assert "unknown country 'Atlantis'" in briefs.country_brief("Atlantis")["error"]


def test_sitrep_list_ignores_raw_chunk_dumps(tmp_path, monkeypatch):
    """output/reports also holds multi-MB *_chunks_raw.json arrays; they must be
    ignored instead of crashing the listing (production failure 2026-12-02)."""
    out = tmp_path / "output"
    reports_dir = out / "reports"
    reports_dir.mkdir(parents=True)
    (reports_dir / "Sudan_Sudan_report.json").write_text(
        json.dumps(
            {
                "file_name": "Sudan_Sudan",
                "summary": "Sudan remains in crisis with 8.9 million displaced [1].",
                "narrative_sources": {
                    "0": {"title": "OCHA", "url": "https://reliefweb.int/x"},
                    "1": {"title": "IOM", "url": "https://dtm.iom.int/y"},
                },
                "hdx_data": {"country": "Sudan"},
            }
        ),
        encoding="utf-8",
    )
    (reports_dir / "Sudan_Sudan_chunks_raw.json").write_text(
        json.dumps([{"chunk": "x" * 100} for _ in range(10)]), encoding="utf-8"
    )
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(out))
    listed = reports.list_sitreps()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["sitrep_id"] == "Sudan_Sudan_report"
    assert item["country"] == "Sudan"
    assert item["citations"] == 2
    assert item["has_summary"] is True

    full = reports.get_sitrep("Sudan_Sudan")
    assert full is not None
    assert full["sections"][0]["title"] == "Situation summary"
    assert len(full["citations"]) == 2
    assert full["citations"][0]["url"].startswith("https://")

    # A raw dump id must never resolve to a report.
    assert reports.get_sitrep("Sudan_Sudan_chunks_raw") is None


def test_sitrep_list_skips_non_dict_and_invalid(tmp_path, monkeypatch):
    out = tmp_path / "output"
    reports_dir = out / "reports"
    reports_dir.mkdir(parents=True)
    (reports_dir / "bad_report.json").write_text("{not json", encoding="utf-8")
    (reports_dir / "array_report.json").write_text("[]", encoding="utf-8")
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(out))
    listed = reports.list_sitreps()
    assert listed["items"] == []
    assert listed["skipped"] == 2


def test_sitrep_list_empty_when_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(tmp_path / "nope"))
    assert reports.list_sitreps()["items"] == []


# ── Indicators ─────────────────────────────────────────────────────────────


@pytest.fixture()
def indicator_store(tmp_path, monkeypatch):
    from datasources import indicators as store

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(store, "db_path", lambda: str(db), raising=False)
    store.reset_schema_cache()
    store.store_points(
        [
            store.IndicatorPoint(
                source="iom_dtm",
                indicator="dtm_idp_caseload",
                country_iso3="SDN",
                value=3061922,
                unit="individuals",
                measure_type="stock",
                source_tier="tier_1_core",
                as_of_date="2026-01-31",
                round="3",
            ),
            store.IndicatorPoint(
                source="fts",
                indicator="fts_requirements_revised",
                country_iso3="SDN",
                value=2.87e9,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-12-31",
            ),
            store.IndicatorPoint(
                source="gdelt",
                indicator="news_tone",
                country_iso3="SDN",
                value=-3.1,
                unit="",
                measure_type="signal",
                source_tier="tier_3_telemetry",
                as_of_date="2026-11-30",
            ),
        ]
    )
    yield store
    store.reset_schema_cache()


def test_series_is_tier_labelled(indicator_store):
    result = indicators.series(indicators.SeriesQuery(country_iso3="SDN"))
    assert len(result["points"]) == 3
    assert result["mixed_tiers"] is True
    assert {p["tier"] for p in result["points"]} == {
        "tier_1_core",
        "tier_3_telemetry",
    }
    assert "never mix" in result["tier_note"]


def test_series_tier_filter(indicator_store):
    result = indicators.series(indicators.SeriesQuery(country_iso3="SDN", tier="tier_1_core"))
    assert {p["tier"] for p in result["points"]} == {"tier_1_core"}
    assert result["mixed_tiers"] is False


def test_series_indicator_filter(indicator_store):
    result = indicators.series(indicators.SeriesQuery(country_iso3="SDN", indicators=("dtm_idp_caseload",)))
    assert [p["indicator"] for p in result["points"]] == ["dtm_idp_caseload"]


def test_available_reports_volumes(indicator_store):
    data = indicators.available()
    assert data["points"] == 3
    assert data["by_tier"]["tier_1_core"] == 2


# ── Country brief ──────────────────────────────────────────────────────────


def test_country_brief_wraps_generator(monkeypatch):
    import sys
    import types

    module = types.ModuleType("sitrep.country_summary")
    calls = {"n": 0}

    def generate_country_summary(iso3, local_only=False):
        calls["n"] += 1
        return {"country": iso3, "summary": "ok"}

    module.generate_country_summary = generate_country_summary
    monkeypatch.setitem(sys.modules, "sitrep.country_summary", module)
    briefs._CACHE.clear()

    first = briefs.country_brief("SDN")
    second = briefs.country_brief("SDN")
    assert first["ok"] is True and first["cache_hit"] is False
    assert second["cache_hit"] is True
    assert calls["n"] == 1  # cached


def test_country_brief_validates_country():
    # Names are accepted now (see test_country_brief_accepts_country_names);
    # input that is neither an ISO3 code nor a known name is still rejected.
    assert briefs.country_brief("Narnia")["ok"] is False
    assert "ISO3" in briefs.country_brief("Narnia")["error"]


def test_country_brief_failure_is_structured(monkeypatch):
    import sys
    import types

    module = types.ModuleType("sitrep.country_summary")

    def boom(_iso3):
        raise RuntimeError("network down")

    module.generate_country_summary = boom
    monkeypatch.setitem(sys.modules, "sitrep.country_summary", module)
    briefs._CACHE.clear()
    result = briefs.country_brief("YEM")
    assert result["ok"] is False
    assert "unavailable" in result["error"]


# ── Response shaping ───────────────────────────────────────────────────────


def test_envelope_wraps_untrusted_note_and_caps():
    items = [{"id": i, "text": "x" * 100} for i in range(50)]
    payload = response.envelope(items, max_chars=1000)
    assert payload["data"]
    assert "untrusted source material" in payload["note"]
    assert payload["truncated"] is True
    assert response.decode_cursor(payload["next_cursor"]) == len(payload["data"])


def test_envelope_without_truncation_has_no_cursor():
    payload = response.envelope([{"id": 1}])
    assert "next_cursor" not in payload
    assert "truncated" not in payload
    assert "oversized" not in payload


def test_envelope_keeps_single_oversized_item_and_flags_it():
    payload = response.envelope([{"id": 7, "text": "x" * 5_000}], max_chars=1_000)
    assert payload["returned"] == 1
    assert payload["data"][0]["id"] == 7
    assert payload["oversized"] is True
    assert "truncated" not in payload
    assert "next_cursor" not in payload


def test_envelope_oversized_first_of_two_keeps_it_and_advances_cursor():
    items = [{"id": 1, "text": "x" * 5_000}, {"id": 2, "text": "short"}]
    payload = response.envelope(items, max_chars=1_000, cursor_offset=4)
    assert payload["returned"] == 1
    assert payload["data"][0]["id"] == 1
    assert payload["oversized"] is True
    assert payload["truncated"] is True
    assert response.decode_cursor(payload["next_cursor"]) == 5


def test_snippet_and_url_hygiene():
    assert len(response.snippet("y " * 900, 50)) <= 50
    assert response.clean_url("javascript:alert(1)") == ""
    assert response.clean_url("https://ok.test/x") == "https://ok.test/x"
    assert (
        response.citation(
            source_name="OCHA",
            url="ftp://x",
            published_at="2026-11-20T00:00:00",
            retrieved_at="2026-11-21T06:00:00",
            text="hi",
        )["url"]
        == ""
    )


def test_cursor_roundtrip_and_garbage():
    assert response.decode_cursor(response.encode_cursor(42)) == 42
    assert response.decode_cursor("not-base64") == 0
    assert response.decode_cursor(None) == 0


def test_series_points_carry_provenance(indicator_store):
    for pt in indicators.series(indicators.SeriesQuery(country_iso3="SDN"))["points"]:
        assert pt["source_url"].startswith("https://")
        assert set(pt["reference_period"]) == {"start", "end"}
        assert pt["fetched_at"] and pt["provenance_complete"] is True


def test_series_falls_back_for_legacy_rows(indicator_store):
    conn = indicator_store.connect()
    try:
        # Simulates a row written by an older (pre-provenance) image after the migration.
        conn.execute(
            "UPDATE indicator_points SET source_url='', reference_period_start='', "
            "reference_period_end='', fetched_at='' WHERE source='fts'"
        )
        conn.commit()
    finally:
        conn.close()
    pts = indicators.series(indicators.SeriesQuery(country_iso3="SDN", indicators=("fts_requirements_revised",)))
    (pt,) = pts["points"]
    assert pt["provenance_complete"] is False
    assert pt["source_url"] == "https://fts.unocha.org/"
    assert pt["reference_period"] == {"start": "2026-12-31", "end": "2026-12-31"}
    assert pt["fetched_at"]  # falls back to ingested_at


# ── Page ranges (chunks.page_start / page_end) ─────────────────────────────


def test_search_items_have_null_pages_on_legacy_schema(corpus_db):
    items = corpus.search("cholera")["items"]
    assert items
    assert all("page_start" in item and item["page_start"] is None for item in items)
    assert all("page_end" in item and item["page_end"] is None for item in items)


@pytest.mark.parametrize("with_fts", [True, False])
def test_search_items_carry_page_range_when_columns_exist(tmp_path, monkeypatch, with_fts):
    path = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,language,"
        "has_pdf,has_content,pdf_pages,total_chunks,ingested_at) VALUES "
        "(1,'Sudan annex','2026-11-20','OCHA','https://rw.test/1','[\"Sudan\"]','[]','PDF','English',1,1,0,1,"
        "'2026-11-21T06:10:00')"
    )
    conn.execute("ALTER TABLE chunks ADD COLUMN page_start INTEGER")
    conn.execute("ALTER TABLE chunks ADD COLUMN page_end INTEGER")
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count, page_start, page_end) "
        "VALUES (1, 0, 'pdf', '[REPORT: Sudan annex | SOURCE: OCHA | DATE: 2026-11-20 | TYPE: PDF]\n"
        "Cholera deaths rose sharply in July.', 60, 5, 6)"
    )
    conn.commit()
    if with_fts:
        corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    corpus.configure(str(path))
    try:
        result = corpus.search("cholera")
    finally:
        corpus.configure("")
    assert result["mode"] == ("fts" if with_fts else "like")
    item = result["items"][0]
    assert (item["page_start"], item["page_end"]) == (5, 6)


# ── Funding: per-appeal reads (FTS primary, HDX fallback) ──────────────────

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
FRESH = "2026-12-20T09:00:00+00:00"  # 3 h before NOW
STALE_FTS = "2026-12-17T10:00:00+00:00"  # 74 h before NOW, past the 72 h FTS hard max age


@pytest.fixture()
def funding_store(tmp_path):
    from datasources import indicators as store

    store.configure(str(tmp_path / "indicators.db"))
    store.reset_schema_cache()
    yield store
    store.configure("")
    store.reset_schema_cache()


def _fts(
    store, indicator, value, *, code="HSDN26", countries=("SDN",), as_of="2026-12-20", fetched=FRESH, year=2026, **meta
):
    pct = indicator.endswith("_pct")
    base = {
        "plan_id": "1514",
        "plan_name": f"{code} plan",
        "plan_type": "Humanitarian response plan",
        "appeal_code": code,
        "countries": list(countries),
    }
    base.update(meta)
    return store.IndicatorPoint(
        source="fts",
        indicator=indicator,
        country_iso3=countries[0] if len(countries) == 1 else "REG",
        value=value,
        unit="percent" if pct else "USD",
        measure_type="rate" if pct else "flow",
        source_tier="tier_1_core",
        as_of_date=as_of,
        round=code,
        meta=base,
        fetched_at=fetched,
        reference_period_start=f"{year}-01-01",
        reference_period_end=f"{year}-12-31",
    )


def _hdx(store, indicator, value, *, code="HSDN26", as_of="2026-12-20", fetched=FRESH, year=2026):
    pct = indicator.endswith("_pct")
    return store.IndicatorPoint(
        source="hdx",
        indicator=indicator,
        country_iso3="SDN",
        value=value,
        unit="percent" if pct else "USD",
        measure_type="rate" if pct else "flow",
        source_tier="tier_1_core",
        as_of_date=as_of,
        round=code,
        meta={"appeal_code": code, "appeal_name": "HDX name", "appeal_type": "HRP"},
        fetched_at=fetched,
        reference_period_start=f"{year}-01-01",
        reference_period_end=f"{year}-12-31",
    )


def _fts_received_set(store, *, code="HSDN26", received=1000.0, required=2000.0, fetched=FRESH):
    return [
        _fts(
            store,
            "fts_funding_received_usd",
            received,
            code=code,
            fetched=fetched,
            required_usd=required,
            sectors=[{"name": "WASH", "required_usd": 500.0, "received_usd": 100.0, "coverage_pct": 20.0}],
            sectors_shared_usd=50.0,
            sectors_not_specified_usd=25.0,
            note="paid + commitments; pledges excluded",
        ),
        _fts(store, "fts_funding_gap_usd", required - received, code=code, fetched=fetched),
        _fts(store, "fts_funding_pledged_usd", 50.0, code=code, fetched=fetched),
        _fts(store, "fts_funding_coverage_pct", 50.0, code=code, fetched=fetched),
    ]


def test_appeal_funding_prefers_fts_for_one_code(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store)
        + [_fts(store, "fts_requirements_revised", 2000.0)]
        + [_hdx(store, "hdx_funding_received_usd", 400.0), _hdx(store, "hdx_funding_required_usd", 1000.0)]
    )
    from sightline_read import indicators

    result = indicators.appeal_funding("SDN", now=NOW)
    (row,) = result["appeals"]
    assert result["regional_appeals"] == []
    assert row["appeal_code"] == "HSDN26"
    assert row["appeal_name"] == "HSDN26 plan"
    assert row["appeal_type"] == "Humanitarian response plan"
    assert row["source"] == "fts"
    assert row["tier"] == "tier_1_core"
    assert row["required_usd"] == 2000.0
    assert row["received_usd"] == 1000.0
    assert row["gap_usd"] == 1000.0
    assert row["pledged_usd"] == 50.0
    assert row["coverage_pct"] == 50.0
    assert row["as_of_date"] == "2026-12-20"
    assert row["fetched_at"] == FRESH
    assert row["source_url"].startswith("https://")
    assert row["sectors"][0]["name"] == "WASH"
    assert row["sectors_shared_usd"] == 50.0
    assert row["sectors_not_specified_usd"] == 25.0


def test_fts_received_past_hard_max_age_falls_back_to_hdx(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store, fetched=STALE_FTS)
        + [_fts(store, "fts_requirements_revised", 2000.0)]
        + [_hdx(store, "hdx_funding_received_usd", 400.0), _hdx(store, "hdx_funding_required_usd", 1000.0)]
    )
    from sightline_read import indicators

    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["source"] == "hdx"
    assert row["received_usd"] == 400.0
    assert "sectors" not in row


def test_hdx_only_appeal_is_kept(funding_store):
    store = funding_store
    store.store_points(
        [
            _hdx(store, "hdx_funding_required_usd", 1000.0, code="HSDN25"),
            _hdx(store, "hdx_funding_received_usd", 250.0, code="HSDN25"),
            _hdx(store, "hdx_funding_coverage_pct", 25.0, code="HSDN25"),
        ]
    )
    from sightline_read import indicators

    (row,) = indicators.appeal_funding("SDN", year=2026, now=NOW)["appeals"]
    assert row["appeal_code"] == "HSDN25"
    assert row["source"] == "hdx"
    assert row["required_usd"] == 1000.0
    assert row["coverage_pct"] == 25.0


def test_requirement_only_row_when_no_funding_is_fresh(funding_store):
    store = funding_store
    store.store_points(
        [
            _fts(store, "fts_requirements_revised", 3000.0, code="HSDN26"),
            _fts(store, "fts_requirements_original", 2500.0, code="HSDN26"),
        ]
    )
    from sightline_read import indicators

    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["source"] == "fts"
    assert row["required_usd"] == 3000.0
    assert row["funding_status"] == "received not available"
    assert "received_usd" not in row
    assert "gap_usd" not in row


def test_required_comes_from_received_point_and_mismatched_dates_are_omitted(funding_store):
    store = funding_store
    store.store_points(
        [
            _fts(store, "fts_funding_received_usd", 1000.0, as_of="2026-12-20", required_usd=2000.0),
            _fts(store, "fts_funding_gap_usd", 1000.0, as_of="2026-12-19"),
            _fts(store, "fts_requirements_revised", 9999.0, as_of="2026-12-01"),
        ]
    )
    from sightline_read import indicators

    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["required_usd"] == 2000.0
    assert row["received_usd"] == 1000.0
    assert "gap_usd" not in row
    assert "pledged_usd" not in row


def test_regional_plan_listed_only_for_member_countries(funding_store):
    store = funding_store
    store.store_points(
        [
            _fts(
                store,
                "fts_funding_received_usd",
                4000.0,
                code="RRP26",
                countries=("SDN", "SSD"),
                required_usd=9000.0,
                sectors=[{"name": "Food", "required_usd": 1.0, "received_usd": 0.0}],
            ),
            # HDX reports the same regional appeal for Sudan: the FTS row wins, nothing is added twice.
            _hdx(store, "hdx_funding_received_usd", 3900.0, code="RRP26"),
        ]
    )
    from sightline_read import indicators

    sudan = indicators.appeal_funding("SDN", now=NOW)
    assert sudan["appeals"] == []
    (regional,) = sudan["regional_appeals"]
    assert regional["appeal_code"] == "RRP26"
    assert regional["source"] == "fts"
    assert regional["country_specific"] is False
    assert regional["countries"] == ["SDN", "SSD"]
    assert "sectors" not in regional
    assert indicators.appeal_funding("YEM", now=NOW)["regional_appeals"] == []


def test_year_selection_keeps_newest_year_per_source(funding_store):
    store = funding_store
    store.store_points(
        [
            _fts(
                store,
                "fts_funding_received_usd",
                100.0,
                code="HSDN25",
                year=2025,
                as_of="2025-12-31",
                required_usd=200.0,
            ),
            _fts(store, "fts_funding_received_usd", 1000.0, code="HSDN26", year=2026, required_usd=2000.0),
        ]
    )
    from sightline_read import indicators

    newest = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert [r["appeal_code"] for r in newest] == ["HSDN26"]
    old = indicators.appeal_funding("SDN", year=2025, now=NOW)["appeals"]
    assert [r["appeal_code"] for r in old] == ["HSDN25"]


JAN_NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
JUNE_NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)


def _closing_year_store(store, now):
    """FTS HSDN26 (received 50), FTS HSDN25 (received 900) and HDX HSDN25 (received 700), all fresh at ``now``."""
    fetched, as_of = now.isoformat(), now.date().isoformat()
    store.store_points(
        [
            _fts(
                store,
                "fts_funding_received_usd",
                50.0,
                code="HSDN26",
                year=2026,
                as_of=as_of,
                fetched=fetched,
                required_usd=100.0,
            ),
            _fts(
                store,
                "fts_funding_received_usd",
                900.0,
                code="HSDN25",
                year=2025,
                as_of=as_of,
                fetched=fetched,
                required_usd=2000.0,
            ),
            _hdx(store, "hdx_funding_received_usd", 700.0, code="HSDN25", as_of=as_of, fetched=fetched),
        ]
    )


@pytest.mark.parametrize(
    "now, years",
    [
        (datetime(2026, 1, 10, 12, 0, tzinfo=UTC), [2026, 2025]),
        (datetime(2026, 3, 31, 12, 0, tzinfo=UTC), [2026, 2025]),
        (datetime(2026, 4, 1, 12, 0, tzinfo=UTC), [2026]),
        (JUNE_NOW, [2026]),
    ],
)
def test_closing_year_is_kept_only_from_january_to_march(funding_store, now, years):
    _closing_year_store(funding_store, now)
    from sightline_read import indicators

    result = indicators.appeal_funding("SDN", now=now)
    assert [r["year"] for r in result["appeals"]] == years
    assert all(r["source"] == "fts" for r in result["appeals"])
    assert "hdx" not in {r["source"] for r in result["appeals"]}


def test_january_shows_both_fts_plan_years_and_no_hdx_row(funding_store):
    _closing_year_store(funding_store, JAN_NOW)
    from sightline_read import indicators

    appeals = indicators.appeal_funding("SDN", now=JAN_NOW)["appeals"]
    assert [(r["appeal_code"], r["year"], r["source"], r["received_usd"]) for r in appeals] == [
        ("HSDN26", 2026, "fts", 50.0),
        ("HSDN25", 2025, "fts", 900.0),
    ]


def test_june_shows_only_the_newest_year(funding_store):
    _closing_year_store(funding_store, JUNE_NOW)
    from sightline_read import indicators

    appeals = indicators.appeal_funding("SDN", now=JUNE_NOW)["appeals"]
    assert [r["appeal_code"] for r in appeals] == ["HSDN26"]


def test_explicit_year_returns_only_that_year(funding_store):
    _closing_year_store(funding_store, JAN_NOW)
    from sightline_read import indicators

    appeals = indicators.appeal_funding("SDN", year=2025, now=JAN_NOW)["appeals"]
    assert [(r["appeal_code"], r["source"], r["received_usd"], r["year"]) for r in appeals] == [
        ("HSDN25", "fts", 900.0, 2025)
    ]


def test_year_is_chosen_once_per_scope_across_both_sources(funding_store):
    store = funding_store
    store.store_points(
        [
            _fts(store, "fts_funding_received_usd", 900.0, code="HSDN25", year=2025, fetched=JUNE_NOW.isoformat()),
            _hdx(store, "hdx_funding_received_usd", 300.0, code="HSDN26", year=2026, fetched=JUNE_NOW.isoformat()),
        ]
    )
    from sightline_read import indicators

    appeals = indicators.appeal_funding("SDN", now=JUNE_NOW)["appeals"]
    assert [(r["appeal_code"], r["source"]) for r in appeals] == [("HSDN26", "hdx")]


def test_drop_shadowed_funding_agrees_with_the_reader_in_january(funding_store):
    _closing_year_store(funding_store, JAN_NOW)
    from sightline_read import indicators

    rows = funding_store.latest(country_iso3="SDN", limit=200)
    kept = indicators.drop_shadowed_funding(rows, "SDN", now=JAN_NOW)
    hdx_kept = [r for r in kept if r["source"] == "hdx" and r["indicator"] == "hdx_funding_received_usd"]
    fts_received = sorted(
        r["value"] for r in kept if r["source"] == "fts" and r["indicator"] == "fts_funding_received_usd"
    )
    assert hdx_kept == []
    assert fts_received == [50.0, 900.0]


def test_legacy_fts_row_without_appeal_code_is_ignored(funding_store):
    store = funding_store
    store.store_points(
        [_fts(store, "fts_funding_received_usd", 100.0, code="plan-1514", required_usd=200.0, appeal_code=None)]
    )
    from sightline_read import indicators

    result = indicators.appeal_funding("SDN", now=NOW)
    assert result == {"appeals": [], "regional_appeals": []}


def test_series_unfiltered_has_no_duplicate_appeal_but_explicit_hdx_filter_works(funding_store):
    store = funding_store
    just_now = datetime.now(UTC).isoformat(timespec="seconds")  # series() judges freshness by the real clock
    store.store_points(
        _fts_received_set(store, fetched=just_now)
        + [
            _hdx(store, "hdx_funding_received_usd", 400.0, fetched=just_now),
            _hdx(store, "hdx_funding_required_usd", 1000.0, fetched=just_now),
        ]
    )

    unfiltered = indicators.series(indicators.SeriesQuery(country_iso3="SDN", limit=50))["points"]
    hdx_names = [p for p in unfiltered if p["source"] == "hdx" and p["indicator"].startswith("hdx_funding_")]
    assert hdx_names == []
    assert any(p["indicator"] == "fts_funding_received_usd" for p in unfiltered)

    explicit = indicators.series(indicators.SeriesQuery(country_iso3="SDN", indicators=("hdx_funding_received_usd",)))[
        "points"
    ]
    assert [(p["source"], p["value"]) for p in explicit] == [("hdx", 400.0)]


def test_drop_shadowed_funding_removes_expired_fts_appeal_rows(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store, fetched=STALE_FTS)
        + [_hdx(store, "hdx_funding_received_usd", 400.0), _hdx(store, "hdx_funding_required_usd", 1000.0)]
        + [_fts(store, "fts_requirements_revised", 2000.0)]
    )
    rows = store.latest(country_iso3="SDN", limit=200)
    kept = indicators.drop_shadowed_funding(rows, "SDN", now=NOW)
    names = {(r["source"], r["indicator"]) for r in kept}
    assert ("fts", "fts_funding_received_usd") not in names
    assert ("fts", "fts_funding_gap_usd") not in names
    assert ("hdx", "hdx_funding_received_usd") in names
    assert ("fts", "fts_requirements_revised") in names


def test_country_brief_lists_appeals_without_sector_detail(monkeypatch):
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {"country": "Sudan", "iso3": "SDN", "severity": "high"},
    )
    monkeypatch.setattr("sightline_read.indicators.series", lambda q: {"points": [], "tier_note": ""})
    appeal = {
        "appeal_code": "HSDN26",
        "source": "fts",
        "required_usd": 2000.0,
        "received_usd": 1000.0,
        "sectors": [{"name": "WASH"}],
        "sectors_omitted": 2,
        "sectors_shared_usd": 50.0,
        "sectors_not_specified_usd": 25.0,
    }
    regional = {"appeal_code": "RRP26", "source": "fts", "country_specific": False, "countries": ["SDN", "SSD"]}
    monkeypatch.setattr(
        "sightline_read.indicators.appeal_funding",
        lambda iso, **k: {"appeals": [appeal], "regional_appeals": [regional]},
    )
    briefs._CACHE.clear()
    brief = briefs.country_brief("SDN")["brief"]
    (row,) = brief["funding_by_appeal"]
    assert row == {"appeal_code": "HSDN26", "source": "fts", "required_usd": 2000.0, "received_usd": 1000.0}
    assert brief["regional_appeals"] == [regional]


def test_next_year_hdx_appeal_in_december_keeps_its_own_year_and_does_not_hide_the_running_plan(funding_store):
    """HDX points built by the real ingest carry the plan period only in meta."""
    from types import SimpleNamespace

    from datasources.ingest import hdx_funding_points
    from sightline_read import indicators

    store = funding_store
    anchor = datetime.now(UTC).date()
    this_year, next_year = anchor.year, anchor.year + 1
    row = {
        "appeal_code": "HSDNNEXT",
        "appeal_name": "Next plan",
        "appeal_type": "HRP",
        "requirements_usd": 100,
        "funding_usd": 5,
        "reference_period_start": f"{next_year}-01-01",
        "reference_period_end": f"{next_year}-12-31",
    }
    client = SimpleNamespace(get_funding_sync=lambda **_kw: SimpleNamespace(success=True, data=[row], error=""))
    store.store_points(hdx_funding_points(client=client, countries=("SDN",), anchor_date=anchor.isoformat()))
    store.store_points(
        [
            _fts(
                store,
                "fts_funding_received_usd",
                900.0,
                code="HSDNNOW",
                as_of=anchor.isoformat(),
                fetched=datetime.now(UTC).isoformat(timespec="seconds"),
                year=this_year,
                required_usd=2000.0,
            )
        ]
    )

    def codes(**kw):
        return [(a["appeal_code"], a["year"]) for a in indicators.appeal_funding("SDN", **kw)["appeals"]]

    assert codes() == [("HSDNNEXT", next_year), ("HSDNNOW", this_year)]
    assert codes(year=this_year) == [("HSDNNOW", this_year)]
    assert codes(year=next_year) == [("HSDNNEXT", next_year)]


# ── FTS reader windows: closed plan years and the donor breakdown ─────────────


@pytest.mark.parametrize(("days", "expected"), [(9, ["HSDN25"]), (11, [])])
def test_closed_year_fts_row_is_usable_for_ten_days(funding_store, days, expected):
    store = funding_store
    fetched = (NOW - timedelta(days=days)).isoformat()
    store.store_points(
        [_fts(store, "fts_funding_received_usd", 900.0, code="HSDN25", year=2025, fetched=fetched, required_usd=2000.0)]
    )
    found = indicators.appeal_funding("SDN", now=NOW)
    assert [a["appeal_code"] for a in found["appeals"]] == expected


def test_current_year_fts_row_is_dropped_at_seventy_three_hours(funding_store):
    store = funding_store
    fetched = (NOW - timedelta(hours=73)).isoformat()
    store.store_points(_fts_received_set(store, code="HSDN26", fetched=fetched))
    assert indicators.appeal_funding("SDN", now=NOW)["appeals"] == []


def test_current_year_fts_row_is_kept_at_seventy_one_hours(funding_store):
    store = funding_store
    fetched = (NOW - timedelta(hours=71)).isoformat()
    store.store_points(_fts_received_set(store, code="HSDN26", fetched=fetched))
    assert [a["appeal_code"] for a in indicators.appeal_funding("SDN", now=NOW)["appeals"]] == ["HSDN26"]


def test_donor_row_is_absent_from_series_and_from_drop_shadowed_funding(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store, fetched=NOW.isoformat())
        + [_fts(store, indicators.FTS_DONOR_INDICATOR, 1000.0, fetched=NOW.isoformat(), donors=[])]
    )
    names = {p["indicator"] for p in indicators.series(indicators.SeriesQuery(country_iso3="SDN", limit=200))["points"]}
    assert indicators.FTS_DONOR_INDICATOR not in names
    assert "fts_funding_received_usd" in names

    only_donor = indicators.series(
        indicators.SeriesQuery(country_iso3="SDN", indicators=(indicators.FTS_DONOR_INDICATOR,))
    )
    assert only_donor["points"] == []

    rows = store.latest(country_iso3="SDN", limit=200)
    assert indicators.FTS_DONOR_INDICATOR not in {
        r["indicator"] for r in indicators.drop_shadowed_funding(rows, "SDN", now=NOW)
    }


def test_funding_window_is_eight_and_ten_days_for_donors_and_closed_years():
    day = 86400
    assert indicators._funding_window("fts", indicators.FTS_DONOR_INDICATOR, 2026, NOW) == (8 * day, 10 * day)
    assert indicators._funding_window("fts", "", 2025, NOW) == (8 * day, 10 * day)
    assert indicators._funding_window("fts", "", 2026, NOW) == (86400, 3 * day)
    assert indicators._funding_window("hdx", "", 2025, NOW) == (indicators._funding_window("hdx", "", 2026, NOW))


def test_funding_window_takes_registry_values_for_an_unreadable_year():
    assert indicators._funding_window("fts", "", "not a year", NOW) == (86400, 3 * 86400)
    assert indicators._funding_window("fts", "", None, NOW) == (86400, 3 * 86400)


DONORS = [{"name": "Donor A", "amount_usd": 200.0}, {"name": "Donor B", "amount_usd": 100.0}]


def _donor(
    store, total, *, donors=DONORS, code="HSDN26", countries=("SDN",), as_of="2026-12-18", fetched=FRESH, **meta
):
    return _fts(
        store,
        indicators.FTS_DONOR_INDICATOR,
        total,
        code=code,
        countries=countries,
        as_of=as_of,
        fetched=fetched,
        donors=donors,
        **meta,
    )


def test_donor_block_shares_use_the_donor_total_not_received(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store, fetched=NOW.isoformat())
        + [_donor(store, 800.0, fetched=NOW.isoformat(), donor_count=2, others_usd=0.0, shared_usd=-10.0)]
    )
    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["received_usd"] == 1000.0
    assert row["as_of_date"] == "2026-12-20"
    donors = row["donors"]
    assert donors["total_usd"] == 800.0
    assert donors["as_of_date"] == "2026-12-18"
    assert donors["fetched_at"]
    assert donors["top"] == [
        {"name": "Donor A", "amount_usd": 200.0, "share_pct": 25.0},
        {"name": "Donor B", "amount_usd": 100.0, "share_pct": 12.5},
    ]
    assert donors["donor_count"] == 2
    assert donors["shared_usd"] == -10.0
    assert "others_usd" not in donors and "not_specified_usd" not in donors


def test_eleven_day_old_donor_point_is_omitted(funding_store):
    store = funding_store
    old = (NOW - timedelta(days=11)).isoformat()
    store.store_points(_fts_received_set(store, fetched=NOW.isoformat()) + [_donor(store, 800.0, fetched=old)])
    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["received_usd"] == 1000.0
    assert "donors" not in row


def test_zero_donor_total_adds_no_donor_block(funding_store):
    store = funding_store
    store.store_points(
        _fts_received_set(store, fetched=NOW.isoformat()) + [_donor(store, 0.0, donors=[], fetched=NOW.isoformat())]
    )
    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert "donors" not in row


def test_regional_row_keeps_donors_but_not_sectors(funding_store):
    store = funding_store
    both = ("SDN", "YEM")
    store.store_points(
        [
            _fts(
                store,
                "fts_funding_received_usd",
                1000.0,
                code="RRP26",
                countries=both,
                fetched=NOW.isoformat(),
                required_usd=2000.0,
                sectors=[{"name": "WASH", "required_usd": 500.0, "received_usd": 100.0, "coverage_pct": 20.0}],
            ),
            _donor(store, 800.0, code="RRP26", countries=both, fetched=NOW.isoformat()),
        ]
    )
    (row,) = indicators.appeal_funding("SDN", now=NOW)["regional_appeals"]
    assert row["country_specific"] is False
    assert "sectors" not in row
    assert row["donors"]["top"][0] == {"name": "Donor A", "amount_usd": 200.0, "share_pct": 25.0}


def test_hdx_row_never_carries_donors(funding_store):
    store = funding_store
    store.store_points(
        [
            _hdx(store, "hdx_funding_required_usd", 2000.0, fetched=NOW.isoformat()),
            _hdx(store, "hdx_funding_received_usd", 500.0, fetched=NOW.isoformat()),
            _donor(store, 800.0, fetched=NOW.isoformat()),
        ]
    )
    (row,) = indicators.appeal_funding("SDN", now=NOW)["appeals"]
    assert row["source"] == "hdx"
    assert "donors" not in row


def test_country_brief_keeps_donor_block_and_drops_sectors(monkeypatch):
    from sightline_read import briefs

    monkeypatch.setattr(
        "sitrep.country_summary.generate_country_summary",
        lambda *a, **k: {"country": "Sudan", "iso3": "SDN", "severity": "high"},
    )
    monkeypatch.setattr("sightline_read.indicators.series", lambda q: {"points": [], "tier_note": ""})
    donors = {"total_usd": 800.0, "top": [{"name": "Donor A", "amount_usd": 200.0, "share_pct": 25.0}]}
    appeal = {
        "appeal_code": "HSDN26",
        "source": "fts",
        "received_usd": 1000.0,
        "sectors": [{"name": "WASH"}],
        "donors": donors,
    }
    monkeypatch.setattr(
        "sightline_read.indicators.appeal_funding",
        lambda iso, **k: {"appeals": [appeal], "regional_appeals": []},
    )
    briefs._CACHE.clear()
    brief = briefs.country_brief("SDN")["brief"]
    (row,) = brief["funding_by_appeal"]
    assert row == {"appeal_code": "HSDN26", "source": "fts", "received_usd": 1000.0, "donors": donors}


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        ("Sudan", {"a_report", "d_report"}),
        ("SDN", {"a_report", "d_report", "f_report"}),
        ("south sudan", {"b_report"}),
        ("Turkey", {"c_report"}),
        ("Sahel", {"e_report"}),
        ("Chad", set()),
        ("", {"a_report", "b_report", "c_report", "d_report", "e_report", "f_report"}),
    ],
)
def test_sitrep_list_matches_the_country_exactly(tmp_path, monkeypatch, asked, found):
    reports_dir = tmp_path / "output" / "reports"
    reports_dir.mkdir(parents=True)
    stored = {
        "a": {"country": "Sudan"},
        "b": {"country": "South Sudan"},
        "c": {"country": "Türkiye"},
        "d": {"title": "SITREP: Sudan, December 2026"},
        "e": {"title": "Sahel regional overview"},
        "f": {"title": "SITREP SDN Dec 2026"},
    }
    for name, data in stored.items():
        (reports_dir / f"{name}_report.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(tmp_path / "output"))
    assert {item["sitrep_id"] for item in reports.list_sitreps(country=asked)["items"]} == found


@pytest.mark.parametrize(
    "stem", ["South Sudan_South Sudan", "Côte d'Ivoire_Abidjan", "Congo (DRC)_Goma", "Sudan_Sudan"]
)
def test_every_listed_sitrep_can_be_read(tmp_path, monkeypatch, stem):
    reports_dir = tmp_path / "output" / "reports"
    reports_dir.mkdir(parents=True)
    (reports_dir / f"{stem}_report.json").write_text(json.dumps({"country": "X", "summary": "Text."}), encoding="utf-8")
    (reports_dir / f"{stem}_chunks_raw.json").write_text("{}", encoding="utf-8")
    (tmp_path / "output" / "secret_report.json").write_text(json.dumps({"summary": "secret"}), encoding="utf-8")
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(tmp_path / "output"))

    [listed] = reports.list_sitreps()["items"]
    assert reports.get_sitrep(listed["sitrep_id"])["sitrep_id"] == f"{stem}_report"
    assert reports.get_sitrep(stem)["sitrep_id"] == f"{stem}_report"
    for refused in ("../secret", "../secret_report", f"../reports/{stem}", f"{stem}_chunks_raw", "", "  "):
        assert reports.get_sitrep(refused) is None
