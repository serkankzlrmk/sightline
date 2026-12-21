"""
Tests for the MCP read layer (T1): FTS5 evidence search, report metadata,
SITREP artifacts, tier-aware indicators, country briefs and response shaping.

Everything runs on fixture databases — no network, no production data.
"""

import json
import sqlite3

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
