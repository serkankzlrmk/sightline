"""
Tests for the MCP index tool catalogue (T4) — schemas, citations, caps.

Tools are exercised through the FastMCP app, exactly like a client would call
them, against fixture databases.
"""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from mcp_server.app import create_app
from mcp_server.settings import Settings
from sightline_read import corpus
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE
from sightline_read.response import encode_cursor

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


@pytest.fixture()
def corpus_db(tmp_path, monkeypatch):
    path = tmp_path / "reliefweb.db"
    from sightline_read import corpus

    conn = sqlite3.connect(path)
    conn.executescript(CORPUS_SCHEMA)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (1,'Sudan cholera update','2026-11-20','OCHA','https://rw.test/1',"
        "'[\"Sudan\"]','[\"Health\"]','HTML','English',0,1,0,1,'2026-11-21T06:10:00')"
    )
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) "
        "VALUES (1,0,'html','Cholera cases rose sharply in Khartoum.',40)"
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    monkeypatch.setenv("MCP_CORPUS_DB_PATH", str(path))
    from sightline_read import corpus as _corpus

    _corpus.configure(str(path))
    yield path
    _corpus.configure("")


@pytest.fixture()
def app_with_corpus(corpus_db, tmp_path, monkeypatch):
    # Keep quota/audit state out of the repo (same DB file, temp directory).
    from mcp_server import audit, quota

    events_db = tmp_path / "mcp_events.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    # Dev mode refuses the default token at startup (fail-closed).
    return create_app(Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=str(corpus_db)))


@pytest.fixture()
def app_with_country_brief_success(app_with_corpus, monkeypatch):
    """Offline country brief success payload matching the current MCP envelope."""
    from mcp_server.tools import index as index_tools

    monkeypatch.setattr(
        index_tools.brief_mod,
        "country_brief",
        lambda country: {
            "ok": True,
            "country": country,
            "brief": {"country": country, "summary": "Fixture country summary."},
            "cache_hit": False,
        },
    )
    return app_with_corpus


@pytest.fixture()
def app_with_country_brief_source_error(app_with_corpus, monkeypatch):
    """Offline upstream failure payload matching the current MCP error shape."""
    from mcp_server.tools import index as index_tools

    monkeypatch.setattr(
        index_tools.brief_mod,
        "country_brief",
        lambda country: {
            "ok": False,
            "country": country,
            "brief": None,
            "error": "country brief unavailable right now (RuntimeError)",
        },
    )
    return app_with_corpus


def _call(app, name, args=None):
    async def go():
        return await app.call_tool(name, args or {})

    result = asyncio.run(go())
    # FastMCP returns (list[TextContent], metadata_dict) for tool calls.
    if isinstance(result, tuple):
        result = result[0]
    if not isinstance(result, list):
        result = [result]
    text = "".join(getattr(block, "text", "") or "" for block in result)
    return json.loads(text) if text.strip().startswith("{") else text


def test_tool_catalogue_complete(app_with_corpus):
    async def go():
        return await app_with_corpus.list_tools()

    names = {t.name for t in asyncio.run(go())}
    expected = {
        "search_evidence",
        "list_reports",
        "get_report",
        "get_report_passages",
        "get_report_tables",
        "verify_claims",
        "get_funding_and_displacement",
        "list_sitreps",
        "get_sitrep",
        "get_country_brief",
        "get_index_status",
        "get_quota_status",
        "build_sitrep_bundle",
        "check_sitrep_citations",
        "browse_corpus",
        "list_indicators",
        "add_external_context",
    }
    assert expected <= names


def test_search_evidence_returns_citations(app_with_corpus):
    payload = _call(app_with_corpus, "search_evidence", {"query": "cholera"})
    assert payload["data"], payload
    item = payload["data"][0]
    assert item["source_name"] == "OCHA"
    assert item["url"] == "https://rw.test/1"
    assert item["published_at"] == "2026-11-20"
    assert "untrusted source material" in payload["note"]
    assert payload["mode"] == "fts"


def test_search_evidence_reports_widened_matches(app_with_corpus):
    payload = _call(
        app_with_corpus, "search_evidence", {"query": "What do field teams report about cholera in Khartoum today?"}
    )
    assert payload["data"], payload
    assert payload["widened"]
    assert "partial matches" in payload["match_note"]
    assert payload["data"][0]["match"] in {"content_terms", "any_term"}


def test_search_evidence_country_filter(app_with_corpus):
    payload = _call(app_with_corpus, "search_evidence", {"query": "cholera", "countries": "Yemen"})
    assert payload["data"] == []


def test_search_evidence_fts_query_is_phrase_quoted(app_with_corpus):
    """User input must not be parsed as FTS5 MATCH syntax.

    Unquoted, a query containing quotes/operators raises an fts5 syntax error,
    which used to silently fall back to the LIKE full scan. Quoted as a phrase
    the search stays on the FTS index and matches real content.
    """
    payload = _call(app_with_corpus, "search_evidence", {"query": 'cholera" OR cases NEAR (x)'})
    assert payload["mode"] == "fts"
    payload = _call(app_with_corpus, "search_evidence", {"query": 'cholera" --'})
    assert payload["mode"] == "fts"
    assert payload["data"], payload


def test_list_reports_and_get_report(app_with_corpus):
    listed = _call(app_with_corpus, "list_reports", {"limit": 5})
    assert listed["total"] == 1
    assert "next_cursor" not in listed
    assert "next_offset" not in listed
    item = _call(app_with_corpus, "get_report", {"report_id": 1})
    assert item["data"][0]["report_id"] == 1
    missing = _call(app_with_corpus, "get_report", {"report_id": 424242})
    assert missing["ok"] is False


def test_unknown_tool_inputs_are_rejected(app_with_corpus):
    """Bad arguments must surface an actionable error, never a silent success."""
    try:
        result = _call(app_with_corpus, "get_report", {"nonexistent": 1})
    except Exception as exc:  # noqa: BLE001 — either style is acceptable, see below
        assert "nonexistent" in str(exc).lower() or "error" in str(exc).lower()
        return
    # FastMCP may return the validation error as content instead of raising.
    text = json.dumps(result) if not isinstance(result, str) else result
    assert "error" in text.lower() or "unexpected" in text.lower()


def test_funding_tool_returns_tier_note(app_with_corpus):
    payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
    assert "tier_note" in payload
    assert payload["country_iso3"] == "SDN"
    assert isinstance(payload["data"], list)


def test_index_status_tool(app_with_corpus):
    payload = _call(app_with_corpus, "get_index_status")
    assert payload["ok"] is True
    assert payload["corpus"]["reports"] >= 1
    assert "search_index" in payload and "tier_note" in json.dumps(payload["indicators"])


def test_index_status_reports_freshness(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store
    from datasources.indicators import IndicatorPoint

    ind_store.configure(str(tmp_path / "indicators_fresh.db"))
    try:
        ind_store.store_points(
            [IndicatorPoint(source="fts", indicator="x", country_iso3="SDN", value=1.0, as_of_date="2026-11-30")]
        )
        payload = _call(app_with_corpus, "get_index_status", {})
        fts = next(e for e in payload["freshness"]["sources"] if e["source"] == "fts")
        assert fts["status"] == "fresh"
    finally:
        ind_store.configure("")


def test_index_status_freshness_degrades_when_snapshot_raises(app_with_corpus, monkeypatch):
    from datasources import freshness

    def boom(**kwargs):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(freshness, "source_freshness", boom)
    payload = _call(app_with_corpus, "get_index_status", {})
    assert payload["ok"] is True
    assert payload["freshness"] == {"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}


def test_sitrep_tools_graceful_without_artifacts(app_with_corpus, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_OUTPUT_DIR", str(tmp_path / "no-output"))
    listed = _call(app_with_corpus, "list_sitreps", {})
    assert listed["data"] == []
    missing = _call(app_with_corpus, "get_sitrep", {"sitrep_id": "nope"})
    assert missing["ok"] is False


def test_country_brief_success_matches_current_envelope_offline(app_with_country_brief_success):
    payload = _call(app_with_country_brief_success, "get_country_brief", {"country": "SDN"})
    assert payload["data"] == [{"country": "SDN", "summary": "Fixture country summary."}]
    assert payload["country_iso3"] == "SDN"
    assert payload["cache_hit"] is False
    assert "untrusted source material" in payload["note"]
    assert "ok" not in payload


def test_country_brief_source_error_matches_current_error_contract_offline(app_with_country_brief_source_error):
    payload = _call(app_with_country_brief_source_error, "get_country_brief", {"country": "SDN"})
    assert payload == {
        "ok": False,
        "country": "SDN",
        "error": "country brief unavailable right now (RuntimeError)",
    }


def test_build_sitrep_bundle_returns_pipeline_and_citations(app_with_corpus):
    """Client-side generation: the bundle carries steps, cited evidence, tiers."""
    payload = _call(
        app_with_corpus,
        "build_sitrep_bundle",
        {"country_iso3": "SDN", "sections": "cholera response"},
    )
    assert payload["citation_required"] is True
    assert payload["server_llm_used"] is False
    bundle = payload["data"][0]
    assert bundle["country_iso3"] == "SDN"
    assert bundle["pipeline"], "pipeline steps must be visible"
    step_names = [s["step"] for s in bundle["pipeline"]]
    assert step_names.count("retrieve section evidence") == 1
    assert step_names.count("attach tiered indicators") == 1
    evidence_step = next(s for s in bundle["pipeline"] if s["step"] == "retrieve section evidence")
    assert "cited passages" in evidence_step["detail"]
    assert bundle["evidence"]["cholera response"][0]["source"]
    assert "cholera response" in bundle["evidence"]
    passages = bundle["evidence"]["cholera response"]
    assert passages and passages[0]["url"].startswith("https://")
    assert "every number" in bundle["instructions"].lower()
    assert payload["quota"]["generate"]["limit"] >= 1
    assert payload["quota"]["generate"]["remaining"] >= 0
    assert payload["quota_resets_at"] == "00:00 UTC"
    assert bundle["templates"]["sitrep_format"]


def test_build_sitrep_bundle_rejects_bad_iso3(app_with_corpus):
    payload = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "Sudan"})
    assert payload["ok"] is False
    assert "ISO3" in payload["error"]


def test_check_sitrep_citations_flags_uncited_numbers(app_with_corpus):
    payload = _call(
        app_with_corpus,
        "check_sitrep_citations",
        {"text": "8.9 million people are displaced. Funding covers 42% of needs [1]."},
    )
    assert payload["ok"] is True
    assert payload["numeric_sentences"] == 2
    assert len(payload["uncited"]) == 1
    assert payload["score"] == 50
    assert payload["pass"] is False


def test_check_sitrep_citations_passes_cited_text(app_with_corpus):
    payload = _call(
        app_with_corpus,
        "check_sitrep_citations",
        {"text": "Displacement reached 8.9 million [1]. Funding covers 42% [2]."},
    )
    assert payload["pass"] is True
    assert payload["score"] == 100


def test_browse_corpus_reads_whole_dataset_with_stats(app_with_corpus):
    payload = _call(app_with_corpus, "browse_corpus", {"limit": 10})
    assert payload["read_only"] is True
    assert payload["citation_required"] is True
    assert payload["total"] >= 1
    item = payload["data"][0]
    assert item["url"].startswith("https://")
    assert any(p["publisher"] == "OCHA" for p in payload["stats"]["publishers"])


def test_browse_corpus_filters_and_paginates(app_with_corpus):
    page = _call(app_with_corpus, "browse_corpus", {"publisher": "OCHA", "limit": 1})
    assert page["total"] == 1
    assert page["next_offset"] is None
    empty = _call(app_with_corpus, "browse_corpus", {"publisher": "NOPE"})
    assert empty["total"] == 0 and empty["data"] == []


def test_score_sitrep_draft_combines_structure_and_citations(app_with_corpus, tmp_path, monkeypatch):
    from mcp_server import quality_log

    quality_log.configure(str(tmp_path / "mcp_events.db"))
    quality_log.reset_schema_cache()
    draft = (
        "Situation overview: 8.9 million people are displaced [1]. "
        "Needs rose sharply this quarter [2]. Funding covers 42% of requirements [1]. "
        "Response and access remain constrained by insecurity [2]."
    )
    payload = _call(
        app_with_corpus,
        "score_sitrep_draft",
        {"text": draft, "sources_json": '["https://reliefweb.int/node/1","https://reliefweb.int/node/2"]'},
    )
    assert payload["ok"] is True
    assert 0 <= payload["score"] <= 100
    assert payload["components"]["citation_score"] == 100
    assert payload["numeric_sentences"] >= 2
    assert payload["uncited_sentences"] == []
    summary = quality_log.summary(days=1)
    assert summary["submissions"] == 1
    assert summary["average_citation_score"] == 100
    quality_log.configure("")


def test_score_sitrep_draft_resolves_one_based_markers(app_with_corpus, tmp_path):
    """[1] against a single submitted URL must resolve (sources are keyed
    1-based, matching how drafts cite [1], [2], ...)."""
    from mcp_server import quality_log

    quality_log.configure(str(tmp_path / "mcp_events3.db"))
    quality_log.reset_schema_cache()
    draft = (
        "Displacement reached 8.9 million people [1]. "
        "Funding covers 42% of requirements [1]. "
        "Response capacity is strained [1]."
    )
    payload = _call(
        app_with_corpus,
        "score_sitrep_draft",
        {"text": draft, "sources_json": '["https://reliefweb.int/node/1"]'},
    )
    assert payload["ok"] is True
    checks = {c["name"]: c for c in payload["structure"]["checks"]}
    assert checks["citations_resolved"]["ok"] is True
    assert payload["structure"]["stats"]["unresolved"] == []
    quality_log.configure("")


def test_score_sitrep_draft_flags_uncited_numbers(app_with_corpus, tmp_path, monkeypatch):
    from mcp_server import quality_log

    quality_log.configure(str(tmp_path / "mcp_events2.db"))
    quality_log.reset_schema_cache()
    payload = _call(
        app_with_corpus,
        "score_sitrep_draft",
        {"text": "Displacement reached 8.9 million people. Funding is 42% covered."},
    )
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert len(payload["uncited_sentences"]) == 2
    quality_log.configure("")


def test_funding_and_displacement_includes_coverage_transparency(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_funding.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="fts",
                    indicator="fts_requirements_revised",
                    country_iso3="SDN",
                    value=2_700_000_000,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
                ind_store.IndicatorPoint(
                    source="hdx",
                    indicator="hdx_idps_total",
                    country_iso3="SDN",
                    value=8_900_000,
                    unit="individuals",
                    measure_type="stock",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
            ]
        )
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        assert payload["country_iso3"] == "SDN"
        assert "tier_note" in payload
        assert payload["sources_present"] == ["fts", "hdx"]
        assert payload["sources_without_data"] == ["unhcr_population", "idmc", "iom_dtm", "wfp_vam"]
        assert payload["coverage_note"] == (
            "Absence of a source for this country means no indexed data is available — "
            "never interpret missing sources as zero."
        )
    finally:
        ind_store.configure("")


def test_list_indicators_includes_coverage_transparency_for_country(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_list.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="fts",
                    indicator="fts_requirements_revised",
                    country_iso3="SDN",
                    value=2_700_000_000,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
                ind_store.IndicatorPoint(
                    source="iom_dtm",
                    indicator="dtm_idp_caseload",
                    country_iso3="SDN",
                    value=8_900_000,
                    unit="individuals",
                    measure_type="stock",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
            ]
        )
        payload = _call(app_with_corpus, "list_indicators", {"country_iso3": "SDN"})
        assert payload["read_only"] is True
        assert payload["citation_required"] is True
        assert payload["total"] == 2
        assert payload["sources_present"] == ["fts", "iom_dtm"]
        assert payload["sources_without_data"] == ["hdx", "unhcr_population", "idmc", "wfp_vam"]
        assert payload["coverage_note"] == (
            "Absence of a source for this country means no indexed data is available — "
            "never interpret missing sources as zero."
        )

        # A page, a source filter or an indicator filter does not change what the country has.
        for args in ({"limit": 1}, {"limit": 1, "offset": 1}, {"source": "fts"}, {"indicator": "dtm_idp_caseload"}):
            part = _call(app_with_corpus, "list_indicators", {"country_iso3": "sdn", **args})
            assert part["returned"] == 1
            assert part["sources_present"] == ["fts", "iom_dtm"]
            assert part["sources_without_data"] == payload["sources_without_data"]
        numbers = {"country_iso3": "SDN", "indicators_filter": "dtm_idp_caseload"}
        assert _call(app_with_corpus, "get_funding_and_displacement", numbers)["sources_present"] == ["fts", "iom_dtm"]

        unfiltered = _call(app_with_corpus, "list_indicators", {})
        assert "sources_present" not in unfiltered
        assert "sources_without_data" not in unfiltered
        assert "coverage_note" not in unfiltered
    finally:
        ind_store.configure("")


def test_funding_tool_says_when_the_filter_matched_nothing(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_filter.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="hdx",
                    indicator="hdx_idps_total",
                    country_iso3="SDN",
                    value=8_900_000,
                    unit="individuals",
                    measure_type="stock",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
            ]
        )
        payload = _call(
            app_with_corpus,
            "get_funding_and_displacement",
            {"country_iso3": "SDN", "indicators_filter": "idps"},
        )
        assert payload["data"] == []
        reason = payload["empty_reason"]
        assert "No stored indicator rows" not in reason
        assert "indicators_filter 'idps' matched no indicator name" in reason
        assert "hdx_idps_total" in reason

        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "YEM"})
        assert payload["empty_reason"].startswith("No stored indicator rows for this country yet")
    finally:
        ind_store.configure("")


def test_funding_tool_filter_finds_indicators_older_than_the_newest_rows(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_old.db"))
    try:
        newer = [
            ind_store.IndicatorPoint(
                source="wfp",
                indicator=f"wfp_price_item_{i:02d}",
                country_iso3="SDN",
                value=float(i),
                unit="SDG/KG",
                measure_type="signal",
                source_tier="tier_2_context",
                as_of_date="2026-12-01",
            )
            for i in range(60)
        ]
        older = ind_store.IndicatorPoint(
            source="hdx",
            indicator="hdx_idps_total",
            country_iso3="SDN",
            value=8_900_000,
            unit="individuals",
            measure_type="stock",
            source_tier="tier_1_core",
            as_of_date="2026-06-01",
        )
        ind_store.store_points([*newer, older])
        payload = _call(
            app_with_corpus,
            "get_funding_and_displacement",
            {"country_iso3": "SDN", "indicators_filter": "hdx_idps_total"},
        )
        assert [p["indicator"] for p in payload["data"]] == ["hdx_idps_total"]
    finally:
        ind_store.configure("")


def test_funding_tool_reports_source_discrepancies(app_with_corpus, tmp_path):
    from datasources import indicators

    indicators.configure(str(tmp_path / "indicators.db"))
    try:
        base = dict(
            country_iso3="SDN",
            unit="individuals",
            measure_type="stock",
            source_tier="tier_1_core",
        )
        indicators.store_points(
            [
                indicators.IndicatorPoint(
                    source="hdx", indicator="hdx_idps_total", value=6_794_467, as_of_date="2026-09-30", **base
                ),
                indicators.IndicatorPoint(
                    source="idmc", indicator="idmc_idps_conflict", value=9_117_000, as_of_date="2025-12-31", **base
                ),
            ]
        )
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        (found,) = payload["source_discrepancies"]
        assert {r["source"] for r in found["readings"]} == {"hdx", "idmc"}
        status = _call(app_with_corpus, "get_index_status")
        assert status["indicators"]["source_discrepancies"] == 1
    finally:
        indicators.configure("")


def test_funding_tool_groups_funding_by_appeal(app_with_corpus, tmp_path):
    from datasources import indicators
    from datasources.ingest import hdx_funding_points

    class _Client:
        def get_funding_sync(self, location_code=None, **kw):  # noqa: ARG002
            row = {
                "location_code": "SDN",
                "appeal_code": "HSDN26",
                "appeal_type": "HRP",
                "requirements_usd": 1000,
                "funding_usd": 250,
                "reference_period_start": "2026-01-01",
                "reference_period_end": "2026-12-31",
            }
            return type("R", (), {"success": True, "data": [row]})()

    indicators.configure(str(tmp_path / "indicators.db"))
    try:
        indicators.store_points(hdx_funding_points(client=_Client(), countries=("SDN",), anchor_date="2026-12-12"))
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        (appeal,) = payload["funding_by_appeal"]
        core = {k: appeal[k] for k in ("appeal_code", "source", "tier", "required_usd", "received_usd", "gap_usd")}
        assert core == {
            "appeal_code": "HSDN26",
            "source": "hdx",
            "tier": "tier_1_core",
            "required_usd": 1000,
            "received_usd": 250,
            "gap_usd": 750,
        }
        assert appeal["coverage_pct"] == 25.0
        assert appeal["as_of_date"] == "2026-12-12"
        assert "never add them" in payload["funding_note"]
        assert "OCHA FTS" in payload["funding_note"]
    finally:
        indicators.configure("")


def test_funding_and_displacement_points_carry_source_url(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_provenance.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="fts",
                    indicator="fts_requirements_revised",
                    country_iso3="SDN",
                    value=2_700_000_000,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
            ]
        )
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        assert payload["data"]
        for item in payload["data"]:
            assert item["source_url"].startswith("https://") and item["fetched_at"]
            assert item["reference_period"]["end"] == "2026-11-01"
    finally:
        ind_store.configure("")


def test_list_indicators_rows_carry_provenance(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_list_prov.db"))
    try:
        ind_store.store_points(
            [
                ind_store.IndicatorPoint(
                    source="fts",
                    indicator="fts_requirements_revised",
                    country_iso3="SDN",
                    value=1.0,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-11-01",
                ),
            ]
        )
        payload = _call(app_with_corpus, "list_indicators", {"country_iso3": "SDN"})
        (item,) = payload["data"]
        assert item["source_url"] == "https://fts.unocha.org/"
        assert item["reference_period"] == {"start": "2026-11-01", "end": "2026-11-01"}
        assert item["fetched_at"] and item["provenance_complete"] is True
    finally:
        ind_store.configure("")


@pytest.mark.parametrize(
    "sections",
    [
        "cholera response; displacement",
        "cholera response, displacement",
        "cholera response\ndisplacement",
    ],
)
def test_build_sitrep_bundle_splits_sections_on_common_separators(app_with_corpus, sections):
    payload = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": sections})
    bundle = payload["data"][0]
    assert list(bundle["evidence"]) == ["cholera response", "displacement"]


# ── get_report_passages ────────────────────────────────────────────────────

LONG_BODY_FILLER = "Field teams described access constraints and shortages of clean water in the district. "


@pytest.fixture()
def app_with_long_report(app_with_corpus, corpus_db):
    """Report 2: 30 chunks of ~800 characters; chunk 12 mentions cholera and a table."""
    conn = sqlite3.connect(corpus_db)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (2,'Long Sudan situation report','2026-11-18','OCHA','https://rw.test/2',"
        "'[\"Sudan\"]','[\"Health\"]','HTML','English',0,1,0,30,'2026-11-19T06:10:00')"
    )
    for idx in range(30):
        header = "[REPORT: Long Sudan situation report | SOURCE: OCHA | DATE: 2026-11-18 | TYPE: HTML]\n"
        if idx == 12:
            body = "Cholera cases by state:\nState | Cases | Deaths\nKhartoum | 120 | 4\nGezira | 75 | 2\n"
            body += LONG_BODY_FILLER * 4
        else:
            body = f"Section {idx}. " + LONG_BODY_FILLER * 6
        content = header + body
        conn.execute(
            "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (2,?,'html',?,?)",
            (idx, content, len(content)),
        )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.reset_index_status_cache()
    return app_with_corpus


def test_report_passages_pages_in_document_order(app_with_long_report):
    first = _call(app_with_long_report, "get_report_passages", {"report_id": 2, "limit": 10})
    assert [item["chunk_index"] for item in first["data"]] == list(range(10))
    assert first["report"]["total_chunks"] == 30
    assert "overlap_note" in first
    assert "untrusted source material" in first["note"]
    assert first["next_cursor"]

    second = _call(
        app_with_long_report,
        "get_report_passages",
        {"report_id": 2, "limit": 10, "cursor": first["next_cursor"]},
    )
    assert second["data"][0]["chunk_index"] == 10

    last = _call(
        app_with_long_report, "get_report_passages", {"report_id": 2, "limit": 10, "cursor": encode_cursor(20)}
    )
    assert [item["chunk_index"] for item in last["data"]] == list(range(20, 30))
    assert "next_cursor" not in last


def test_report_passages_size_cap_continues_from_first_unreturned(app_with_long_report, corpus_db, monkeypatch):
    from mcp_server import audit, quota

    events_db = corpus_db.parent / "events_small.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    small = create_app(
        Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=str(corpus_db), max_response_chars=6_000)
    )
    payload = _call(small, "get_report_passages", {"report_id": 2, "limit": 25})
    assert payload["truncated"] is True
    assert len(json.dumps(payload)) < 8_000
    returned = payload["data"]
    assert returned and returned[0]["chunk_index"] == 0
    follow = _call(small, "get_report_passages", {"report_id": 2, "limit": 25, "cursor": payload["next_cursor"]})
    assert follow["data"][0]["chunk_index"] == returned[-1]["chunk_index"] + 1


def test_report_passages_oversized_passage_still_advances(app_with_long_report, corpus_db, monkeypatch):
    from mcp_server import audit, quota

    conn = sqlite3.connect(corpus_db)
    big = "[REPORT: Long Sudan situation report | SOURCE: OCHA | DATE: 2026-11-18 | TYPE: HTML]\n" + "x " * 2_500
    conn.execute("UPDATE chunks SET content = ? WHERE report_id = 2 AND chunk_index = 0", (big,))
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.reset_index_status_cache()

    events_db = corpus_db.parent / "events_tiny.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    tiny = create_app(
        Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=str(corpus_db), max_response_chars=2_000)
    )
    payload = _call(tiny, "get_report_passages", {"report_id": 2, "limit": 5})
    assert [item["chunk_index"] for item in payload["data"]] == [0]
    assert payload["truncated"] is True
    follow = _call(tiny, "get_report_passages", {"report_id": 2, "limit": 5, "cursor": payload["next_cursor"]})
    assert follow["data"][0]["chunk_index"] == 1


def test_report_passages_query_returns_hit_with_neighbours(app_with_long_report):
    payload = _call(app_with_long_report, "get_report_passages", {"report_id": 2, "query": "cholera"})
    assert [item["chunk_index"] for item in payload["data"]] == [11, 12, 13]
    assert [item["matched"] for item in payload["data"]] == [False, True, False]
    assert payload["matched_chunks"] == 1
    assert "next_cursor" not in payload
    assert "cursor was ignored" not in payload.get("match_note", "")
    assert "Khartoum | 120 | 4" in payload["data"][1]["content"]


def test_report_passages_query_without_matches_says_how_to_read(app_with_long_report):
    payload = _call(app_with_long_report, "get_report_passages", {"report_id": 2, "query": "zyxwvu"})
    assert payload["data"] == []
    assert "without a query" in payload["match_note"]


def test_report_passages_unknown_report_is_not_found(app_with_corpus):
    payload = _call(app_with_corpus, "get_report_passages", {"report_id": 424242})
    assert payload["ok"] is False
    assert "424242" in payload["error"]


def test_report_passages_manual_upload_is_not_served(app_with_corpus, corpus_db):
    conn = sqlite3.connect(corpus_db)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (3,'Manual upload','2026-11-17','Manual','manual://upload/3','[\"Sudan\"]','[]','PDF','English',1,1,1,1,"
        "'2026-11-17T06:10:00')"
    )
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (3,0,'pdf','Private text.',13)"
    )
    conn.commit()
    conn.close()
    corpus.reset_index_status_cache()
    payload = _call(app_with_corpus, "get_report_passages", {"report_id": 3})
    assert payload["ok"] is False


def test_report_passages_limit_is_capped_at_25(app_with_long_report):
    payload = _call(app_with_long_report, "get_report_passages", {"report_id": 2, "limit": 999})
    assert payload["returned"] <= 25


def test_report_passages_rejects_long_query(app_with_long_report):
    payload = _call(app_with_long_report, "get_report_passages", {"report_id": 2, "query": "a" * 301})
    assert payload["ok"] is False
    assert "too long" in payload["error"]


def test_search_evidence_items_carry_chunk_id(app_with_corpus):
    payload = _call(app_with_corpus, "search_evidence", {"query": "cholera"})
    assert isinstance(payload["data"][0]["chunk_id"], int)


# ── verify_claims (claim figures checked against the cited passages) ──────

FIGURES_HEADER = "[REPORT: Figures report | SOURCE: OCHA | DATE: 2026-11-18 | TYPE: HTML]\n"


@pytest.fixture()
def app_with_figures(app_with_corpus, corpus_db):
    """Report 5 (reliefweb node URL): figures in two headed chunks."""
    conn = sqlite3.connect(corpus_db)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (5,'Figures report','2026-11-18','OCHA','https://reliefweb.int/node/5',"
        "'[\"Sudan\"]','[\"Health\"]','HTML','English',0,1,0,2,'2026-11-19T06:10:00')"
    )
    bodies = [
        "An estimated 25,612,000 people need assistance.",
        "Funding coverage reached 8.2% of requirements.",
    ]
    for idx, body in enumerate(bodies):
        content = FIGURES_HEADER + body
        conn.execute(
            "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (5,?,'html',?,?)",
            (idx, content, len(content)),
        )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.reset_index_status_cache()
    return app_with_corpus


def _verify(app, claims):
    return _call(app, "verify_claims", {"claims_json": json.dumps(claims, ensure_ascii=False)})


def test_verify_claims_round_trip_from_search_evidence(app_with_figures):
    found = _call(app_with_figures, "search_evidence", {"query": "coverage"})
    chunk_id = found["data"][0]["chunk_id"]
    payload = _verify(app_with_figures, [{"text": "Coverage was 8%", "chunk_id": chunk_id}])
    item = payload["data"][0]
    assert item["status"] == "supported"
    assert item["numbers"][0]["found"] is True
    assert item["numbers"][0]["match"] == "rounded"
    assert payload["summary"]["supported"] == 1
    assert payload["overall"].startswith("1 of 1 claims supported")
    assert "textual presence" in payload["method_note"]
    assert payload["corpus_available"] is True
    assert payload["note"]


def test_verify_claims_reports_each_status_in_order(app_with_figures):
    cid_0 = _call(app_with_figures, "search_evidence", {"query": "assistance"})["data"][0]["chunk_id"]
    cid_1 = _call(app_with_figures, "search_evidence", {"query": "coverage"})["data"][0]["chunk_id"]
    claims = [
        {"text": "25.6 million people need assistance", "chunk_id": cid_0},
        {"text": "Funding coverage was 77,777%", "chunk_id": cid_1},
        {"text": "Coverage was 8.2% and 99 people", "chunk_id": cid_1},
        {"text": "Coverage was 8.2%", "chunk_id": 999999},
        {"text": "No figures in this sentence at all", "chunk_id": cid_1},
    ]
    items = _verify(app_with_figures, claims)["data"]
    assert [item["index"] for item in items] == [0, 1, 2, 3, 4]
    assert [item["status"] for item in items] == [
        "supported",
        "not_found_in_source",
        "partially_supported",
        "citation_not_found",
        "no_numbers",
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"text": "a 5 b", "chunk_id": 1}',
        "[]",
    ],
)
def test_verify_claims_rejects_bad_input_before_running(app_with_figures, raw):
    payload = _call(app_with_figures, "verify_claims", {"claims_json": raw})
    assert payload["ok"] is False
    assert "claims_json" in payload["error"]


def test_verify_claims_caps_the_number_of_claims(app_with_figures):
    claims = [{"text": "Coverage was 8%", "report_id": 5}] * 31
    payload = _verify(app_with_figures, claims)
    assert payload["ok"] is False
    assert "30" in payload["error"]


def test_verify_claims_size_cap_hands_over_the_next_claim(app_with_figures, corpus_db):
    """Long responses stop on a whole claim, and next_claim_index says where to resume."""
    cid_0 = _call(app_with_figures, "search_evidence", {"query": "assistance"})["data"][0]["chunk_id"]
    claim = {
        "text": "Figures: 25,612,000 people, 8.2% coverage, 1,200,000 children, 8.6 million displaced",
        "chunk_id": cid_0,
    }
    payload = _verify(app_with_figures, [claim] * 30)
    assert payload["truncated"] is True
    assert "next_cursor" not in payload
    assert payload["next_claim_index"] == payload["data"][-1]["index"] + 1
    assert payload["returned"] < 30


def test_build_sitrep_bundle_evidence_carries_citation_ids(app_with_figures):
    payload = _call(app_with_figures, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": "coverage"})
    bundle = payload["data"][0]
    passages = bundle["evidence"]["coverage"]
    assert passages
    assert all(isinstance(p["chunk_id"], int) and isinstance(p["report_id"], int) for p in passages)
    assert "verify_claims" in bundle["instructions"]


WEB_SOURCE = "https://news.example/story"
STORED_FTS = "https://fts.unocha.org/plans/1514/summary"


def test_verify_claims_description_explains_outside_corpus(app_with_figures):
    async def go():
        return await app_with_figures.list_tools()

    description = next(t.description for t in asyncio.run(go()) if t.name == "verify_claims")
    assert "outside_corpus" in description


def test_verify_claims_round_trip_separates_web_urls_from_stored_sources(app_with_figures, indicator_tmp):
    from datasources import indicators as ind_store

    ind_store.store_points(
        [
            ind_store.IndicatorPoint(
                source="fts",
                indicator="fts_funding_received_usd",
                country_iso3="SDN",
                value=1569964075,
                unit="USD",
                source_url=STORED_FTS,
                as_of_date="2026-12-20",
                source_tier="tier_1_core",
            )
        ]
    )
    payload = _verify(
        app_with_figures,
        [
            {"text": "Relief reached 5,000 households.", "url": WEB_SOURCE},
            {"text": "Funding received was 1,569,964,075 USD.", "url": STORED_FTS},
        ],
    )
    web, stored = payload["data"]
    assert web["status"] == "outside_corpus"
    assert stored["status"] == "citation_not_found"
    assert "a Sightline data source, not a report" in stored["reason"]
    assert payload["summary"]["outside_corpus"] == 1
    assert "1 outside Sightline, not checked" in payload["overall"]


def test_search_evidence_snippets_drop_the_chunk_header(app_with_long_report):
    items = _call(app_with_long_report, "search_evidence", {"query": "cholera"})["data"]
    assert items
    assert all(not item["snippet"].startswith("[REPORT:") for item in items)


def test_verify_claims_oversized_first_item_is_still_served(app_with_figures, corpus_db, monkeypatch):
    """An item over the size budget is served alone, so next_claim_index always advances."""
    from mcp_server import audit, quota
    from sightline_read import verify as verify_module

    events_db = corpus_db.parent / "events_verify_small.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()

    def fake_verify(claims, **_kwargs):
        big = {"index": 0, "status": "invalid", "reason": "x" * 7_000}
        small_item = {"index": 1, "status": "invalid", "reason": "short"}
        return {
            "items": [big, small_item],
            "summary": {"claims": 2},
            "overall": "0 of 2 claims supported.",
            "method_note": "note",
            "corpus_available": True,
        }

    monkeypatch.setattr(verify_module, "verify_claims", fake_verify)
    small = create_app(
        Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=str(corpus_db), max_response_chars=2_000)
    )
    payload = _verify(small, [{"text": "a 1"}, {"text": "b 2"}])
    assert payload["returned"] == 1
    assert payload["data"][0]["index"] == 0
    assert payload["truncated"] is True
    assert payload["next_claim_index"] == 1
    assert "next_cursor" not in payload


def test_get_sitrep_item_larger_than_cap_is_still_returned(app_with_corpus, corpus_db, monkeypatch):
    """A single SITREP over the response cap is served (flagged oversized), not dropped as empty data."""
    from mcp_server import audit, quota
    from sightline_read import reports

    events_db = corpus_db.parent / "events_sitrep_small.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()

    big_sitrep = {"id": "sitrep-big", "title": "Big", "body": "x " * 5_000}
    monkeypatch.setattr(reports, "get_sitrep", lambda sitrep_id: big_sitrep)
    small = create_app(
        Settings(dev_mode=True, dev_token="test-dev-token", corpus_db_path=str(corpus_db), max_response_chars=2_000)
    )
    payload = _call(small, "get_sitrep", {"sitrep_id": "sitrep-big"})
    assert payload["returned"] == 1
    assert payload["data"][0]["id"] == "sitrep-big"
    assert payload["oversized"] is True
    assert "truncated" not in payload


# ── Page ranges on passages, figures and bundle evidence ───────────────────


def test_search_evidence_items_carry_page_keys(app_with_corpus):
    item = _call(app_with_corpus, "search_evidence", {"query": "cholera"})["data"][0]
    assert "page_start" in item and "page_end" in item
    assert item["page_start"] is None or isinstance(item["page_start"], int)


def test_page_range_is_described_on_passage_and_figure_tools():
    import asyncio

    from mcp_server.app import create_app

    by_name = {t.name: t.description for t in asyncio.run(create_app().list_tools())}
    for name in ("search_evidence", "get_report_passages", "verify_claims"):
        assert "page_start" in by_name[name], name
        assert "null" in by_name[name], name


def test_bundle_evidence_passages_omit_null_page_keys(app_with_figures):
    """HTML passages have no page numbers, so the bundle leaves the page keys out."""
    payload = _call(app_with_figures, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": "coverage"})
    passages = payload["data"][0]["evidence"]["coverage"]
    assert passages
    for passage in passages:
        assert "page_start" not in passage and "page_end" not in passage


def test_verify_claims_round_trip_with_cited_page_and_context_summary(app_with_figures):
    found = _call(app_with_figures, "search_evidence", {"query": "coverage"})
    chunk_id = found["data"][0]["chunk_id"]
    payload = _verify(app_with_figures, [{"text": "Coverage was 8%", "chunk_id": chunk_id, "page": 3}])
    item = payload["data"][0]
    assert item["cited_pages"] == {"start": 3, "end": 3, "source": "field"}
    assert item["numbers"][0]["found"] is True
    assert "context" in item["numbers"][0]
    assert payload["summary"]["context_conflict"] == 0
    assert "context_conflict" in payload["summary"]


# ── build_sitrep_bundle: coverage gaps, size fitting, country scope ───────

SUDAN_BODY = (
    "Conflict and crisis affected civilians across the region; displaced families need food, "
    "health, water and shelter assistance. Protection and access constraints slowed the response, "
    "and the funding gap widened across the appeal. Field teams reported shortages of clean water, "
    "rising malnutrition and cholera cases in several districts. "
)


@pytest.fixture()
def app_with_sudan_corpus(app_with_corpus, corpus_db):
    """20 recent Sudan reports with two long chunks each, plus one South Sudan-only report."""
    now = datetime.now(UTC)
    conn = sqlite3.connect(corpus_db)
    columns = (
        "report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at"
    )
    for n in range(20):
        report_id = 100 + n
        day = (now - timedelta(days=3 + n)).date().isoformat()
        conn.execute(
            f"INSERT INTO reports ({columns}) VALUES (?,?,?,'OCHA',?,'[\"Sudan\"]','[\"Health\"]','HTML',"
            "'English',0,1,0,2,?)",
            (
                report_id,
                f"Sudan situation update {n}: displacement, needs and funding",
                day,
                f"https://reliefweb.int/node/{report_id}",
                now.isoformat(timespec="seconds"),
            ),
        )
        for idx in range(2):
            content = f"Update {n}.{idx}. " + SUDAN_BODY * 6
            conn.execute(
                "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,'html',?,?)",
                (report_id, idx, content, len(content)),
            )
    day = (now - timedelta(days=2)).date().isoformat()
    conn.execute(
        f"INSERT INTO reports ({columns}) VALUES (900,'South Sudan cholera response',?,'OCHA',"
        "'https://reliefweb.int/node/900','[\"South Sudan\"]','[\"Health\"]','HTML','English',0,1,0,1,?)",
        (day, now.isoformat(timespec="seconds")),
    )
    content = "South Sudan cholera response. " + SUDAN_BODY * 6
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (900,0,'html',?,?)",
        (content, len(content)),
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.reset_index_status_cache()
    return app_with_corpus


@pytest.fixture()
def sudan_indicator_store(tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_bundle.db"))
    ind_store.store_points(
        [
            ind_store.IndicatorPoint(
                source="hdx",
                indicator=f"hdx_series_{i:02d}",
                country_iso3="SDN",
                value=1000 + i,
                unit="individuals",
                measure_type="stock",
                source_tier="tier_1_core",
                as_of_date="2026-12-01",
                source_url="https://data.example.org/indicator-series/" + "x" * 220 + f"/{i}",
            )
            for i in range(25)
        ]
    )
    yield
    ind_store.configure("")


def test_build_sitrep_bundle_default_sections_fit_one_response(app_with_sudan_corpus, sudan_indicator_store):
    payload = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})
    assert payload["returned"] == 1
    assert "truncated" not in payload
    assert "next_cursor" not in payload
    assert "oversized" not in payload
    bundle = payload["data"][0]
    assert all(bundle["evidence"][topic] for topic in payload["sections"])
    assert len(bundle["indicators"]) == 25
    assert len(json.dumps(bundle, ensure_ascii=False)) <= 24_000


def test_build_sitrep_bundle_evidence_dates_are_filled(app_with_sudan_corpus):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    passages = [p for rows in bundle["evidence"].values() for p in rows]
    assert passages
    assert all(p["date"] for p in passages)


def test_build_sitrep_bundle_never_uses_another_country(app_with_sudan_corpus):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    urls = {p["url"] for rows in bundle["evidence"].values() for p in rows}
    assert urls
    assert "https://reliefweb.int/node/900" not in urls


def test_build_sitrep_bundle_unknown_country_gets_gaps_not_evidence(app_with_corpus):
    bundle = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "QQQ"})["data"][0]
    assert bundle["country"] == "QQQ"
    assert all(rows == [] for rows in bundle["evidence"].values())
    reasons = {g["reason"] for g in bundle["coverage_gaps"]}
    assert {"country_name_unresolved", "no_matching_passages"} <= reasons
    empty = {g["topic"] for g in bundle["coverage_gaps"] if g["reason"] == "no_matching_passages"}
    assert empty == set(bundle["evidence"])


@pytest.fixture()
def app_with_fiji_corpus(app_with_corpus, corpus_db):
    """One Fiji report with a body that matches the default sitrep topics."""
    now = datetime.now(UTC)
    conn = sqlite3.connect(corpus_db)
    columns = (
        "report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at"
    )
    conn.execute(
        f"INSERT INTO reports ({columns}) VALUES (950,'Fiji flood response update',?,'OCHA',"
        "'https://reliefweb.int/node/950','[\"Fiji\"]','[\"Health\"]','HTML','English',0,1,0,1,?)",
        ((now - timedelta(days=4)).date().isoformat(), now.isoformat(timespec="seconds")),
    )
    content = "Fiji flood response update. " + SUDAN_BODY * 6
    conn.execute(
        "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (950,0,'html',?,?)",
        (content, len(content)),
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    corpus.reset_index_status_cache()
    return app_with_corpus


def test_build_sitrep_bundle_resolves_fiji_by_iso3(app_with_fiji_corpus):
    bundle = _call(app_with_fiji_corpus, "build_sitrep_bundle", {"country_iso3": "FJI"})["data"][0]
    assert bundle["country"] == "Fiji"
    urls = {p["url"] for rows in bundle["evidence"].values() for p in rows}
    assert "https://reliefweb.int/node/950" in urls
    reasons = {g["reason"] for g in bundle["coverage_gaps"]}
    assert "country_name_unresolved" not in reasons


@pytest.mark.parametrize("bad_iso", ["Sudan", "SD", "S1N", "ÉTH"])
def test_build_sitrep_bundle_bad_iso3_does_not_use_quota(app_with_corpus, bad_iso):
    before = _call(app_with_corpus, "get_quota_status")["quota"]["generate"]["used"]
    payload = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": bad_iso})
    assert payload["ok"] is False
    assert "ISO3" in payload["error"]
    assert _call(app_with_corpus, "get_quota_status")["quota"]["generate"]["used"] == before


def test_build_sitrep_bundle_v2_carries_gaps_and_external_slot(app_with_sudan_corpus):
    from sightline_read import external_context

    payload = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})
    assert payload["bundle_version"] == 2
    bundle = payload["data"][0]
    assert isinstance(bundle["coverage_gaps"], list)
    slot = bundle["external_context"]
    assert slot["title"] == external_context.SECTION_TITLE
    assert slot["notice"] == external_context.SECTION_NOTICE
    assert slot["status"] == "not_searched"
    assert "smart_rubric" not in bundle["templates"]
    assert bundle["templates"]["sitrep_format"]
    assert list(bundle).index("coverage_gaps") < list(bundle).index("evidence")
    assert list(bundle).index("external_context") < list(bundle).index("evidence")
    assert bundle["instructions"].startswith("Write the SITREP's sections from this bundle only.")
    assert "coverage_gaps lists topics" in bundle["instructions"]
    assert "status as not_searched" in bundle["instructions"]
    steps = {s["step"]: s for s in bundle["pipeline"]}
    assert steps["load SITREP format"]["detail"] == "format guide"
    assert steps["check coverage gaps"]["detail"] == f"{len(bundle['coverage_gaps'])} topics with gaps"


def test_build_sitrep_bundle_caps_sections_at_twelve_and_names_the_rest(app_with_sudan_corpus):
    sections = "; ".join(f"topic {n:02d}" for n in range(14))
    payload = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": sections})
    bundle = payload["data"][0]
    assert len(payload["sections"]) == 12
    assert len(bundle["evidence"]) == 12
    assert bundle["omitted"]["sections"] == ["topic 12", "topic 13"]
    assert "At most 12 sections per bundle." in bundle["omitted"]["note"]


def _raw(app, name, args=None) -> str:
    """The tool's response text exactly as the client receives it."""

    async def go():
        return await app.call_tool(name, args or {})

    result = asyncio.run(go())
    if isinstance(result, tuple):
        result = result[0]
    if not isinstance(result, list):
        result = [result]
    return "".join(getattr(block, "text", "") or "" for block in result)


@pytest.fixture()
def mixed_tier_indicator_store(tmp_path):
    """25 older tier 1 readings and 40 newer tier 3 telemetry readings for Sudan."""
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_mixed_tiers.db"))
    points = [
        ind_store.IndicatorPoint(
            source="hdx",
            indicator=f"hdx_core_{i:02d}",
            country_iso3="SDN",
            value=100 + i,
            unit="people",
            measure_type="stock",
            source_tier="tier_1_core",
            as_of_date="2026-06-01",
            source_url=f"https://data.example.org/core/{i}",
        )
        for i in range(25)
    ]
    points += [
        ind_store.IndicatorPoint(
            source="telemetry",
            indicator=f"telemetry_{i:02d}",
            country_iso3="SDN",
            value=i,
            unit="events",
            measure_type="flow",
            source_tier="tier_3_telemetry",
            as_of_date="2026-12-10",
            source_url=f"https://data.example.org/telemetry/{i}",
        )
        for i in range(40)
    ]
    ind_store.store_points(points)
    yield
    ind_store.configure("")


def test_build_sitrep_bundle_keeps_every_tier_1_row_ahead_of_newer_telemetry(
    app_with_corpus, mixed_tier_indicator_store
):
    bundle = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    core = [row for row in bundle["indicators"] if row["tier"] == "tier_1_core"]
    assert len(core) == 25


def test_build_sitrep_bundle_lists_at_most_five_omitted_sections(app_with_sudan_corpus):
    sections = "; ".join(f"topic {n:04d}" for n in range(3000))
    payload = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": sections})
    bundle = payload["data"][0]
    assert len(json.dumps(bundle, ensure_ascii=False)) <= 24_000
    assert bundle["omitted"]["sections"] == [f"topic {n:04d}" for n in range(12, 17)]
    assert bundle["omitted"]["sections_count"] == 2988


def test_build_sitrep_bundle_full_response_fits_the_limit(app_with_sudan_corpus, sudan_indicator_store):
    raw = _raw(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})
    assert len(raw) <= 24_000


def test_build_sitrep_bundle_instructions_explain_primary_country(app_with_sudan_corpus):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    sentence = (
        "A passage with primary_country comes from a report that also covers other countries: "
        "check that it is about this country before using it. "
    )
    assert sentence in bundle["instructions"]
    assert bundle["instructions"].index(sentence) < bundle["instructions"].index("coverage_gaps lists")


def test_build_sitrep_bundle_full_response_stays_within_the_limit_with_long_section_names(app_with_corpus, monkeypatch):
    """The fit budget follows the real envelope extras, so twelve long section names cannot push the reply over 24,000."""
    from sightline_read import sitrep_bundle

    def heavy_section(topic, *, focus, countries, now):
        return [
            {
                "title": f"{topic} report {n} " + "t" * 230,
                "url": f"https://example.org/{topic[-2:]}/{n}",
                "date": "2026-12-01",
                "source": "ReliefWeb",
                "snippet": "s" * 400,
                "report_id": n,
                "chunk_id": n,
            }
            for n in range(5)
        ]

    monkeypatch.setattr(sitrep_bundle, "gather_section", heavy_section)
    sections = "; ".join(f"section {n:02d} " + "word " * 19 for n in range(12))
    text = _raw(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": sections})
    assert len(text) <= 24_000
    payload = json.loads(text)
    assert len(payload["sections"]) == 12
    assert payload["data"][0]["omitted"]["evidence_passages"] > 0


# ── SITREP gate: "Context from outside Sightline" (score_sitrep_draft) ─────

EXTERNAL_OK = f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\nSearch status: not_searched\n"
GATE_BODY = "## Situation\n\nDisplacement reached 8.9 million people [1]. Funding covers 42% of requirements [1].\n"
REL_SOURCES = '["https://reliefweb.int/node/1"]'


@pytest.fixture()
def quality_tmp(tmp_path):
    from mcp_server import quality_log

    quality_log.configure(str(tmp_path / "mcp_quality_gate.db"))
    quality_log.reset_schema_cache()
    yield
    quality_log.configure("")


@pytest.fixture()
def indicator_tmp(app_with_corpus, tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_gate.db"))
    yield
    ind_store.configure("")


def _score(app, text, sources=None):
    args = {"text": text}
    if sources is not None:
        args["sources_json"] = sources
    return _call(app, "score_sitrep_draft", args)


def _external_rules(payload):
    return [f["rule"] for f in payload["external_context"]["failures"]]


def test_gate_missing_section_fails_and_names_the_title(app_with_corpus, quality_tmp):
    payload = _score(app_with_corpus, GATE_BODY, REL_SOURCES)
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert _external_rules(payload) == ["section_missing"]
    assert SECTION_TITLE in payload["external_context"]["failures"][0]["message"]
    # Existing response keys stay.
    for key in ("score", "passed", "components", "uncited_sentences", "numeric_sentences", "structure"):
        assert key in payload


def test_gate_reports_figures_found_in_their_source(app_with_corpus, quality_tmp, indicator_tmp):
    payload = _score(app_with_corpus, GATE_BODY, REL_SOURCES)
    check = payload["figure_check"]
    assert check["status"] == "ok"
    assert check["totals"]["figures"] == sum(row["figures"] for row in check["sections"]) > 0


def test_gate_figure_check_failure_changes_nothing_else(
    app_with_corpus, quality_tmp, indicator_tmp, monkeypatch, caplog
):
    from mcp_server import quality_log
    from mcp_server.tools import checks

    recorded = []
    monkeypatch.setattr(quality_log, "record", lambda **kwargs: recorded.append(kwargs))
    before = _score(app_with_corpus, GATE_BODY, REL_SOURCES)

    def broken(text, **_kwargs):
        raise RuntimeError(text)

    monkeypatch.setattr(checks.figure_check, "check_figures", broken)
    after = _score(app_with_corpus, GATE_BODY, REL_SOURCES)
    assert after.pop("figure_check") == {"status": "unavailable"}
    before.pop("figure_check")
    assert after == before
    assert recorded[0] == recorded[1]
    assert "figure check failed: RuntimeError" in caplog.text
    assert GATE_BODY[:40] not in caplog.text


def test_gate_not_searched_section_passes(app_with_corpus, quality_tmp):
    payload = _score(app_with_corpus, GATE_BODY + "\n" + EXTERNAL_OK, REL_SOURCES)
    assert payload["external_context"]["passed"] is True, payload["external_context"]
    assert payload["external_context"]["status"] == "not_searched"


def test_gate_searched_no_results_passes(app_with_corpus, quality_tmp):
    body = f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\nSearch status: searched_no_results\n"
    payload = _score(app_with_corpus, GATE_BODY + "\n" + body, REL_SOURCES)
    assert payload["external_context"]["passed"] is True


def test_gate_searched_without_items_fails(app_with_corpus, quality_tmp):
    body = f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\nSearch status: searched\n"
    payload = _score(app_with_corpus, GATE_BODY + "\n" + body, REL_SOURCES)
    assert _external_rules(payload) == ["status_conflict"]


def test_gate_web_url_in_key_figures_fails(app_with_corpus, indicator_tmp, quality_tmp):
    text = "## Key Figures\n\nFunding is 42% ([see](https://www.bbc.com/news/x)).\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert payload["passed"] is False
    assert "external_in_key_figures" in _external_rules(payload)


def test_gate_web_url_via_sources_json_marker_fails(app_with_corpus, indicator_tmp, quality_tmp):
    text = "## Key Figures\n\nFunding is 42% [2].\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, '["https://reliefweb.int/node/1","https://www.bbc.com/news/x"]')
    assert "external_in_key_figures" in _external_rules(payload)


def test_gate_web_url_via_draft_sources_list_fails(app_with_corpus, indicator_tmp, quality_tmp):
    text = (
        "## Key Figures\n\nFunding is 42% [3].\n\n"
        + EXTERNAL_OK
        + "\n## Sources\n\n3. BBC News, https://www.bbc.com/news/x\n"
    )
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert "external_in_key_figures" in _external_rules(payload)


def test_gate_corpus_url_in_key_figures_passes(app_with_corpus, indicator_tmp, quality_tmp):
    text = "## Key Figures\n\nCases rose at https://rw.test/1.\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert payload["external_context"]["passed"] is True, payload["external_context"]


def test_gate_indicator_source_url_in_key_figures_passes(app_with_corpus, indicator_tmp, tmp_path, quality_tmp):
    from datasources import indicators as ind_store

    ind_store.store_points(
        [
            ind_store.IndicatorPoint(
                source="fts",
                indicator="fts_requirements_revised",
                country_iso3="SDN",
                value=2_700_000_000,
                unit="USD",
                measure_type="flow",
                source_tier="tier_1_core",
                as_of_date="2026-11-01",
                source_url="https://fts.unocha.org/plans/1/summary",
            )
        ]
    )
    text = "## Key Figures\n\nRequirements 2.7 billion USD (https://fts.unocha.org/plans/1/summary).\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert payload["external_context"]["passed"] is True, payload["external_context"]


def test_gate_unknown_reliefweb_url_only_warns(app_with_corpus, indicator_tmp, quality_tmp):
    text = "## Key Figures\n\nSee https://reliefweb.int/report/123 for cases.\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert payload["external_context"]["passed"] is True
    assert [w["rule"] for w in payload["external_context"]["warnings"]] == ["source_unknown"]


def test_gate_missing_corpus_does_not_fail_key_figures(app_with_corpus, indicator_tmp, tmp_path, quality_tmp):
    corpus.configure(str(tmp_path / "absent.db"))
    text = "## Key Figures\n\nSee https://www.bbc.com/news/x for context.\n\n" + EXTERNAL_OK
    payload = _score(app_with_corpus, text, REL_SOURCES)
    assert payload["external_context"]["passed"] is True
    assert payload["external_context"]["key_figures_checked"] is True


def test_gate_item_without_date_fails(app_with_corpus, indicator_tmp, quality_tmp):
    body = (
        f"## {SECTION_TITLE}\n\n{SECTION_NOTICE}\n\nSearch status: searched\n\n"
        "- Cholera cases rose 40% [1]. | Publisher: OCHA | URL: https://www.unocha.org/x\n"
    )
    payload = _score(app_with_corpus, GATE_BODY + "\n" + body, REL_SOURCES)
    assert "item_missing_date" in _external_rules(payload)


def test_gate_does_not_change_numeric_score(app_with_corpus, indicator_tmp, quality_tmp):
    without = _score(app_with_corpus, GATE_BODY, REL_SOURCES)
    with_section = _score(app_with_corpus, GATE_BODY + "\n" + EXTERNAL_OK, REL_SOURCES)
    assert with_section["score"] == without["score"]
    assert with_section["components"] == without["components"]
    assert with_section["numeric_sentences"] == without["numeric_sentences"]
    assert with_section["uncited_sentences"] == without["uncited_sentences"]


def test_gate_quality_log_stores_final_passed(app_with_corpus, indicator_tmp, quality_tmp):
    from mcp_server import quality_log

    payload = _score(app_with_corpus, GATE_BODY, REL_SOURCES)
    assert payload["passed"] is False
    assert quality_log.summary(days=1)["pass_rate"] == 0.0

    payload = _score(app_with_corpus, GATE_BODY + "\n" + EXTERNAL_OK, REL_SOURCES)
    expected = 1.0 if payload["passed"] else 0.0
    # Two submissions: the first failed, so the rate is (0 + expected) / 2.
    assert quality_log.summary(days=1)["pass_rate"] == pytest.approx(expected / 2)


def test_gate_internal_error_returns_not_ok(app_with_corpus, indicator_tmp, quality_tmp, monkeypatch):
    from mcp_server.tools import checks

    def boom(*args, **kwargs):
        raise RuntimeError("gate broke")

    monkeypatch.setattr(checks, "check_draft", boom)
    payload = _score(app_with_corpus, GATE_BODY + "\n" + EXTERNAL_OK, REL_SOURCES)
    assert payload["ok"] is False
    assert "passed" not in payload


def test_outside_checker_known_urls_and_query_rules(corpus_db, indicator_tmp):
    from sightline_read.source_scope import make_outside_checker

    is_outside = make_outside_checker(
        ["https://fts.unocha.org/plans/1/summary", "https://data.humdata.org/organization/wfp?x=1"]
    )
    assert is_outside("https://fts.unocha.org/plans/1/summary") is False
    assert is_outside("https://fts.unocha.org/plans/1/summary?extra=1") is False
    assert is_outside("https://data.humdata.org/organization/wfp") is True
    assert is_outside("https://data.humdata.org/organization/wfp?x=1") is False
    assert is_outside("https://rw.test/1") is False
    assert is_outside("https://www.bbc.com/news/x") is True
    assert is_outside("https://reliefweb.int/node/99") is None


def test_indicator_source_urls_tolerate_missing_store(tmp_path):
    from datasources import indicators as ind_store
    from sightline_read.source_scope import _indicator_source_urls

    ind_store.configure(str(tmp_path / "never_created.db"))
    try:
        assert _indicator_source_urls() == []
        assert not (tmp_path / "never_created.db").exists()
    finally:
        ind_store.configure("")


def test_indicator_source_urls_unreadable_store_is_unknown(tmp_path):
    from datasources import indicators as ind_store
    from sightline_read.source_scope import _indicator_source_urls

    broken = tmp_path / "broken.db"
    broken.write_bytes(b"this is not a sqlite database" * 64)
    ind_store.configure(str(broken))
    try:
        assert _indicator_source_urls() is None
    finally:
        ind_store.configure("")


def test_indicator_source_urls_store_without_table_is_unknown(tmp_path):
    import sqlite3

    from datasources import indicators as ind_store
    from sightline_read.source_scope import _indicator_source_urls

    old = tmp_path / "old.db"
    sqlite3.connect(old).close()
    ind_store.configure(str(old))
    try:
        assert _indicator_source_urls() is None
    finally:
        ind_store.configure("")


def test_outside_checker_unknown_store_leaves_non_corpus_urls_unknown(corpus_db):
    from sightline_read.source_scope import make_outside_checker

    is_outside = make_outside_checker(["https://fts.unocha.org/plans/1/summary"], complete=False)
    assert is_outside("https://fts.unocha.org/plans/1/summary") is False
    assert is_outside("https://www.bbc.com/news/x") is None
    assert is_outside("https://rw.test/1") is False


def test_gate_unreadable_indicator_store_warns_instead_of_failing(app_with_corpus, tmp_path, quality_tmp):
    from datasources import indicators as ind_store

    broken = tmp_path / "broken_gate.db"
    broken.write_bytes(b"this is not a sqlite database" * 64)
    ind_store.configure(str(broken))
    try:
        text = "## Key Figures\n\nFunding is 42% ([see](https://www.bbc.com/news/x)).\n\n" + EXTERNAL_OK
        payload = _score(app_with_corpus, text, REL_SOURCES)
    finally:
        ind_store.configure("")
    assert payload["ok"] is True
    assert "external_in_key_figures" not in _external_rules(payload)
    assert payload["external_context"]["passed"] is True
    assert [w["rule"] for w in payload["external_context"]["warnings"]] == ["source_unknown"]


def test_gate_draft_over_the_size_limit_is_rejected_before_scoring(app_with_corpus, quality_tmp, monkeypatch):
    from mcp_server import quality_log
    from mcp_server.tools import checks
    from sitrep_eval import harness

    calls = []
    monkeypatch.setattr(quality_log, "record", lambda **kwargs: calls.append("record"))
    monkeypatch.setattr(harness, "evaluate", lambda artifact: calls.append("evaluate"))
    payload = _score(app_with_corpus, "a" * (checks.MAX_DRAFT_CHARS + 1), REL_SOURCES)
    assert payload["ok"] is False
    assert "error" in payload
    assert "passed" not in payload
    assert calls == []


def test_score_tool_describes_sources_json_numbering():
    from mcp_server.app import create_app

    tools = {t.name: t for t in asyncio.run(create_app().list_tools())}
    schema = tools["score_sitrep_draft"].inputSchema
    assert "item n of the list is [n]" in schema["properties"]["sources_json"]["description"]


def test_build_sitrep_bundle_instructions_say_the_section_is_always_required(app_with_sudan_corpus):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    assert "always required, even when nothing was searched" in bundle["instructions"]
    assert "item n of the list is [n]" in bundle["instructions"]
    assert "only for information" not in bundle["instructions"]


def test_score_sitrep_draft_keeps_numbering_when_a_source_is_not_a_string(app_with_corpus, tmp_path):
    from mcp_server import quality_log

    quality_log.configure(str(tmp_path / "mcp_events_numbering.db"))
    quality_log.reset_schema_cache()
    draft = (
        "## Key Figures\n\nFunding covers 42% [2].\n\n## Context from outside Sightline\n\n"
        "Sightline has not verified the information in this section.\n\nSearch status: not_searched\n"
    )
    payload = _call(
        app_with_corpus,
        "score_sitrep_draft",
        {"text": draft, "sources_json": '[null, "https://news.example/x"]'},
    )
    assert "external_in_key_figures" in [f["rule"] for f in payload["external_context"]["failures"]]
    quality_log.configure("")


# ── paging: list_reports, browse_corpus, list_indicators ───────────────────

# Report 1 (2026-11-20) plus reports 2..12 (2026-11-02..12): all Sudan, newest first.
PAGING_REPORT_IDS = [1, *range(12, 1, -1)]
PAGING_INDICATOR_NAMES = [f"fixture_indicator_{i:02d}" for i in range(12)]


@pytest.fixture()
def paging_corpus(corpus_db):
    conn = sqlite3.connect(corpus_db)
    for report_id in range(2, 13):
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
            "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                report_id,
                f"Sudan situation report {report_id}",
                f"2026-11-{report_id:02d}",
                "OCHA",
                f"https://rw.test/{report_id}",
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
        )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    return corpus_db


def _paging_app(corpus_db, tmp_path, monkeypatch, max_chars):
    from mcp_server import audit, quota

    events_db = tmp_path / f"events_paging_{max_chars}.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events_db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events_db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    return create_app(
        Settings(
            dev_mode=True,
            dev_token="test-dev-token",
            corpus_db_path=str(corpus_db),
            max_response_chars=max_chars,
        )
    )


def _walk_pages(app, tool, args, *, next_arg, id_key, max_calls=20):
    """Follow next_cursor (next_arg="cursor") or next_offset (next_arg="offset") to the end.

    Returns (collected ids, number of truncated pages, last payload).
    """
    collected: list = []
    truncated_pages = 0
    calls = 0
    while True:
        calls += 1
        assert calls <= max_calls, f"{tool} did not finish within {max_calls} calls"
        payload = _call(app, tool, args)
        collected.extend(item[id_key] for item in payload["data"])
        truncated_pages += bool(payload.get("truncated"))
        if next_arg == "cursor":
            nxt = payload.get("next_cursor")
            if nxt is None:
                return collected, truncated_pages, payload
            args = {**args, "cursor": nxt}
        else:
            assert "next_cursor" not in payload, tool
            nxt = payload["next_offset"]
            if nxt is None:
                return collected, truncated_pages, payload
            args = {**args, "offset": nxt}


def test_list_reports_walks_every_page_in_order(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 1_000)
    ids, truncated_pages, last = _walk_pages(app, "list_reports", {"limit": 25}, next_arg="cursor", id_key="report_id")
    assert ids == PAGING_REPORT_IDS
    assert len(set(ids)) == len(ids)
    assert truncated_pages >= 1
    assert "next_cursor" not in last
    assert "next_offset" not in last


def test_browse_corpus_walks_every_page_in_order(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 1_000)
    ids, truncated_pages, last = _walk_pages(
        app, "browse_corpus", {"limit": 100}, next_arg="offset", id_key="report_id"
    )
    assert ids == PAGING_REPORT_IDS
    assert len(set(ids)) == len(ids)
    assert truncated_pages >= 1
    assert last["next_offset"] is None


def _same_day_indicator_points():
    from datasources import indicators as ind_store

    return [
        ind_store.IndicatorPoint(
            source="fts",
            indicator=name,
            country_iso3="SDN",
            value=float(i),
            unit="USD",
            measure_type="flow",
            source_tier="tier_1_core",
            as_of_date="2026-11-01",
        )
        for i, name in enumerate(PAGING_INDICATOR_NAMES)
    ]


def test_list_indicators_walks_every_page_in_order(paging_corpus, tmp_path, monkeypatch):
    from datasources import indicators as ind_store

    # create_app() binds the indicator store itself, so the store is configured after the app exists.
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 1_000)
    ind_store.configure(str(tmp_path / "indicators_paging.db"))
    try:
        ind_store.store_points(_same_day_indicator_points())
        ids, truncated_pages, last = _walk_pages(
            app,
            "list_indicators",
            {"country_iso3": "SDN", "limit": 300},
            next_arg="offset",
            id_key="indicator",
        )
        assert ids == PAGING_INDICATOR_NAMES
        assert len(set(ids)) == len(ids)
        assert truncated_pages >= 1
        assert last["next_offset"] is None
    finally:
        ind_store.configure("")


def test_list_indicators_negative_offset_is_clamped(paging_corpus, tmp_path, monkeypatch):
    from datasources import indicators as ind_store

    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    ind_store.configure(str(tmp_path / "indicators_paging_clamp.db"))
    try:
        ind_store.store_points(_same_day_indicator_points())
        base = {"country_iso3": "SDN", "limit": 3}
        from_zero = _call(app, "list_indicators", {**base, "offset": 0})
        negative = _call(app, "list_indicators", {**base, "offset": -5})
        assert negative["data"] == from_zero["data"]
        assert negative["next_offset"] == from_zero["next_offset"] == 3
    finally:
        ind_store.configure("")


def test_list_reports_normal_size_pages_five_five_two(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    first = _call(app, "list_reports", {"limit": 5})
    second = _call(app, "list_reports", {"limit": 5, "cursor": first["next_cursor"]})
    last = _call(app, "list_reports", {"limit": 5, "cursor": second["next_cursor"]})
    assert [len(p["data"]) for p in (first, second, last)] == [5, 5, 2]
    assert "next_cursor" in first and "next_cursor" in second
    assert "next_cursor" not in last
    assert "truncated" not in last


def test_list_reports_offset_past_the_end_is_empty_without_next_cursor(paging_corpus, tmp_path, monkeypatch):
    from sightline_read.response import encode_cursor

    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    payload = _call(app, "list_reports", {"limit": 5, "cursor": encode_cursor(100)})
    assert payload["data"] == []
    assert "next_cursor" not in payload
    assert "truncated" not in payload


def test_browse_corpus_offset_past_the_end_is_empty_without_next_offset(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    payload = _call(app, "browse_corpus", {"limit": 5, "offset": 100})
    assert payload["data"] == []
    assert payload["total"] == 12
    assert payload["next_offset"] is None
    assert "next_cursor" not in payload
    assert "country_note" not in payload


def test_negative_offset_and_cursor_are_clamped_to_zero(paging_corpus, tmp_path, monkeypatch):
    from sightline_read.response import encode_cursor

    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    browse_zero = _call(app, "browse_corpus", {"limit": 3, "offset": 0})
    browse_negative = _call(app, "browse_corpus", {"limit": 3, "offset": -5})
    assert browse_negative["data"] == browse_zero["data"]
    assert browse_negative["next_offset"] == browse_zero["next_offset"] == 3

    reports_zero = _call(app, "list_reports", {"limit": 3})
    reports_negative = _call(app, "list_reports", {"limit": 3, "cursor": encode_cursor(-5)})
    assert reports_negative["data"] == reports_zero["data"]


def test_rows_larger_than_budget_advance_one_at_a_time(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 10)
    collected: list = []
    calls = 0
    cursor = ""
    while True:
        calls += 1
        assert calls <= 20
        args = {"limit": 25, "cursor": cursor} if cursor else {"limit": 25}
        payload = _call(app, "list_reports", args)
        assert payload["returned"] == 1
        collected.extend(item["report_id"] for item in payload["data"])
        if "next_cursor" not in payload:
            break
        cursor = payload["next_cursor"]
    assert collected == PAGING_REPORT_IDS


def test_no_next_cursor_from_truncated_funding_response(paging_corpus, tmp_path, monkeypatch):
    from datasources import indicators as ind_store

    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 1_000)
    ind_store.configure(str(tmp_path / "indicators_paging_funding.db"))
    try:
        ind_store.store_points(_same_day_indicator_points())
        payload = _call(app, "get_funding_and_displacement", {"country_iso3": "SDN"})
        assert payload["truncated"] is True
        assert "next_cursor" not in payload
    finally:
        ind_store.configure("")


def test_country_note_for_unrecognised_country_in_both_tools(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    listed = _call(app, "list_reports", {"country": "Atlantis"})
    browsed = _call(app, "browse_corpus", {"country": "Atlantis"})
    for payload in (listed, browsed):
        assert payload["total"] == 0
        assert payload["country_note"].startswith("Country 'Atlantis' was not recognised")


def test_country_note_absent_for_known_country_without_reports(paging_corpus, tmp_path, monkeypatch):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    listed = _call(app, "list_reports", {"country": "Yemen"})
    browsed = _call(app, "browse_corpus", {"country": "Yemen"})
    for payload in (listed, browsed):
        assert payload["total"] == 0
        assert "country_note" not in payload


def test_country_note_absent_for_world_with_unmatched_publisher(paging_corpus, tmp_path, monkeypatch):
    conn = sqlite3.connect(paging_corpus)
    conn.execute(
        "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
        "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
        "VALUES (13,'Global overview','2026-11-13','WHO','https://rw.test/13','[\"World\"]','[\"Health\"]',"
        "'HTML','English',0,1,0,1,'2026-11-21T06:10:00')"
    )
    conn.commit()
    corpus.rebuild(conn)
    conn.close()
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    listed = _call(app, "list_reports", {"country": "World", "publisher": "NOPE"})
    browsed = _call(app, "browse_corpus", {"country": "World", "publisher": "NOPE"})
    for payload in (listed, browsed):
        assert payload["total"] == 0
        assert "country_note" not in payload


def test_country_note_absent_for_offset_past_the_end(paging_corpus, tmp_path, monkeypatch):
    from sightline_read.response import encode_cursor

    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    listed = _call(app, "list_reports", {"country": "Sudan", "cursor": encode_cursor(500)})
    browsed = _call(app, "browse_corpus", {"country": "Sudan", "offset": 500})
    for payload in (listed, browsed):
        assert payload["data"] == []
        assert payload["total"] == 12
        assert "country_note" not in payload


@pytest.mark.parametrize("cursor", ["10", "MTA=", "not a cursor"])
def test_list_reports_explains_an_unusable_cursor(paging_corpus, tmp_path, monkeypatch, cursor):
    app = _paging_app(paging_corpus, tmp_path, monkeypatch, 24_000)
    first = _call(app, "list_reports", {"limit": 5})
    bad = _call(app, "list_reports", {"limit": 5, "cursor": cursor})
    assert bad["data"] == first["data"]
    assert "not recognised" in bad["cursor_note"]
    assert "cursor_note" not in first
    assert "cursor_note" not in _call(app, "list_reports", {"limit": 5, "cursor": first["next_cursor"]})


def test_search_evidence_spreads_reports_and_marks_other_countries(app_with_corpus, corpus_db):
    conn = sqlite3.connect(corpus_db)
    rows = [(900, ["World", "Sudan"], 8), *[(901 + n, ["Sudan"], 1) for n in range(4)]]
    for rid, countries, chunks in rows:
        conn.execute(
            "INSERT INTO reports (report_id,title,date,source,url,countries,themes,format_type,"
            "language,has_pdf,has_content,pdf_pages,total_chunks,ingested_at) "
            "VALUES (?,?,'2026-12-01','OCHA',?,?,'[]','','en',0,1,0,?,'2026-12-01T00:00:00')",
            (rid, f"Report {rid}", f"https://reliefweb.int/node/{rid}", json.dumps(countries), chunks),
        )
        for i in range(chunks):
            text = f"Locust swarm {'locust ' * (3 if rid == 900 else 1)}reported in area {i}."
            conn.execute(
                "INSERT INTO chunks (report_id, chunk_index, source_type, content, char_count) VALUES (?,?,'html',?,?)",
                (rid, i, text, len(text)),
            )
    conn.commit()
    conn.close()

    payload = _call(app_with_corpus, "search_evidence", {"query": "locust", "countries": "SDN", "limit": 6})
    assert payload["mode"] == "fts"
    ids = [item["report_id"] for item in payload["data"]]
    assert ids.count(900) == 2 and set(ids) == {900, 901, 902, 903, 904}
    for item in payload["data"]:
        assert item.get("primary_country") == ("World" if item["report_id"] == 900 else None)


def test_funding_tool_prefers_fts_and_lists_regional_plans(app_with_corpus, tmp_path):
    from datetime import UTC, datetime

    from datasources import indicators

    now = datetime.now(UTC).isoformat(timespec="seconds")
    fts_meta = {
        "plan_name": "Sudan HRP",
        "plan_type": "Humanitarian response plan",
        "appeal_code": "HSDN26",
        "countries": ["SDN"],
        "required_usd": 2000.0,
        "sectors": [],
        "note": "paid + commitments; pledges excluded",
    }
    regional_meta = {"plan_name": "RRP", "appeal_code": "RRP26", "countries": ["SDN", "SSD"]}
    indicators.configure(str(tmp_path / "indicators_fts_first.db"))
    try:
        indicators.store_points(
            [
                indicators.IndicatorPoint(
                    source="fts",
                    indicator="fts_funding_received_usd",
                    country_iso3="SDN",
                    value=1000.0,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-12-12",
                    round="HSDN26",
                    meta=fts_meta,
                    fetched_at=now,
                ),
                indicators.IndicatorPoint(
                    source="fts",
                    indicator="fts_funding_received_usd",
                    country_iso3="REG",
                    value=4000.0,
                    unit="USD",
                    measure_type="flow",
                    source_tier="tier_1_core",
                    as_of_date="2026-12-12",
                    round="RRP26",
                    meta=regional_meta,
                    fetched_at=now,
                ),
            ]
        )
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        (appeal,) = payload["funding_by_appeal"]
        assert appeal["source"] == "fts"
        assert appeal["received_usd"] == 1000.0
        assert appeal["required_usd"] == 2000.0
        (regional,) = payload["regional_appeals"]
        assert regional["appeal_code"] == "RRP26"
        assert regional["country_specific"] is False
        assert "regional amounts are not the country's share" in payload["funding_note"]
        assert "closing year" in payload["funding_note"] and "must not be added" in payload["funding_note"]
    finally:
        indicators.configure("")


def test_funding_tool_carries_the_donor_block_and_hides_the_donor_point(app_with_corpus, tmp_path):
    from datetime import UTC, datetime

    from datasources import indicators

    now = datetime.now(UTC).isoformat(timespec="seconds")
    meta = {"plan_id": "1514", "plan_name": "Sudan HRP 2026", "plan_type": "HRP", "appeal_code": "HSDN26"}
    common = {
        "source": "fts",
        "country_iso3": "SDN",
        "unit": "USD",
        "measure_type": "flow",
        "source_tier": "tier_1_core",
        "as_of_date": "2026-12-20",
        "round": "HSDN26",
        "fetched_at": now,
        "reference_period_start": "2026-01-01",
        "reference_period_end": "2026-12-31",
    }
    donor_meta = {
        **meta,
        "donors": [{"name": "Donor A", "amount_usd": 200.0}],
        "donor_count": 1,
        "others_usd": 0.0,
        "shared_usd": 0.0,
        "not_specified_usd": None,
    }
    indicators.configure(str(tmp_path / "indicators.db"))
    try:
        indicators.store_points(
            [
                indicators.IndicatorPoint(indicator="fts_funding_received_usd", value=1000.0, meta=meta, **common),
                indicators.IndicatorPoint(
                    indicator=indicators.FTS_DONOR_INDICATOR, value=800.0, meta=donor_meta, **common
                ),
            ]
        )
        payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
        (appeal,) = payload["funding_by_appeal"]
        assert appeal["received_usd"] == 1000.0
        assert appeal["donors"]["total_usd"] == 800.0
        assert appeal["donors"]["top"] == [{"name": "Donor A", "amount_usd": 200.0, "share_pct": 25.0}]
        assert "shared_usd" not in appeal["donors"] and "others_usd" not in appeal["donors"]
        assert "own date" in payload["funding_note"]
        raw = {p["indicator"] for p in payload["data"]}
        assert "fts_funding_received_usd" in raw
        assert indicators.FTS_DONOR_INDICATOR not in raw
    finally:
        indicators.configure("")


# ── Evidence coverage rows in build_sitrep_bundle ─────────────────────────


@pytest.fixture()
def isolated_indicator_store(tmp_path):
    from datasources import indicators as ind_store

    ind_store.configure(str(tmp_path / "indicators_coverage.db"))
    yield
    ind_store.configure("")


def test_build_sitrep_bundle_places_ten_evidence_coverage_rows_after_gaps(
    app_with_sudan_corpus, isolated_indicator_store
):
    from sightline_read import evidence_coverage

    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    rows = bundle["evidence_coverage"]
    assert [row["topic"] for row in rows] == [topic.key for topic in evidence_coverage.EVIDENCE_TOPICS]
    assert len(rows) == 10
    keys = list(bundle)
    assert keys.index("evidence_coverage") == keys.index("coverage_gaps") + 1
    assert keys.index("evidence_coverage") < keys.index("evidence")


def test_build_sitrep_bundle_unresolved_country_rates_every_topic_unknown(app_with_corpus, isolated_indicator_store):
    bundle = _call(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "QQQ"})["data"][0]
    assert bundle["evidence_coverage"]
    assert all(row["status"] == "unknown" for row in bundle["evidence_coverage"])
    steps = {step["step"]: step for step in bundle["pipeline"]}
    assert steps["rate evidence coverage"]["detail"] == "coverage could not be checked for 10 of 10 topics"


def test_build_sitrep_bundle_instructions_describe_evidence_coverage(app_with_sudan_corpus, isolated_indicator_store):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    sentence = (
        "evidence_coverage rates the evidence held per topic before writing, by fixed rules; it is not a severity "
        "rating. Where status is weak or none, say in that section that Sightline's evidence is limited; where it "
        "is unknown, say coverage could not be checked. Describe this in words: do not quote the table's counts. "
    )
    text = bundle["instructions"]
    assert sentence in text
    assert text.index("coverage_gaps lists") < text.index(sentence) < text.index("external_context describes")


def test_build_sitrep_bundle_loads_reports_once(app_with_sudan_corpus, isolated_indicator_store, monkeypatch):
    from sightline_read import external_context

    real_load = external_context.load_reports
    calls = []

    def counting_load(countries, conn=None):
        calls.append(list(countries))
        return real_load(countries, conn)

    monkeypatch.setattr(external_context, "load_reports", counting_load)
    _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})
    assert len(calls) == 1


def test_build_sitrep_bundle_rate_step_detail_counts_weak_or_none_topics(
    app_with_sudan_corpus, isolated_indicator_store
):
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    steps = {s["step"]: s for s in bundle["pipeline"]}
    weak = sum(1 for row in bundle["evidence_coverage"] if row["status"] in ("weak", "none"))
    assert steps["rate evidence coverage"]["detail"] == f"{weak} of 10 topics weak or none"


def test_build_sitrep_bundle_rate_step_says_when_official_figures_are_unavailable(
    app_with_sudan_corpus, isolated_indicator_store, monkeypatch
):
    from sightline_read import indicators as read_indicators

    monkeypatch.setattr(read_indicators, "newest_core_dates", lambda country_iso3, names: None)
    bundle = _call(app_with_sudan_corpus, "build_sitrep_bundle", {"country_iso3": "SDN"})["data"][0]
    steps = {s["step"]: s for s in bundle["pipeline"]}
    assert steps["rate evidence coverage"]["detail"].endswith("topics weak or none; official figures unavailable")
    assert all(row["official_figures"] is None for row in bundle["evidence_coverage"])


def test_build_sitrep_bundle_evidence_coverage_survives_fit_with_long_sections(
    app_with_corpus, isolated_indicator_store, monkeypatch
):
    from sightline_read import sitrep_bundle

    def heavy_section(topic, *, focus, countries, now):
        return [
            {
                "title": f"{topic} report {n} " + "t" * 230,
                "url": f"https://example.org/{topic[-2:]}/{n}",
                "date": "2026-12-01",
                "source": "ReliefWeb",
                "snippet": "s" * 400,
                "report_id": n,
                "chunk_id": n,
            }
            for n in range(5)
        ]

    monkeypatch.setattr(sitrep_bundle, "gather_section", heavy_section)
    sections = "; ".join(f"section {n:02d} " + "word " * 19 for n in range(12))
    text = _raw(app_with_corpus, "build_sitrep_bundle", {"country_iso3": "SDN", "sections": sections})
    assert len(text) <= 24_000
    bundle = json.loads(text)["data"][0]
    assert len(bundle["evidence_coverage"]) == 10
    assert bundle["omitted"]["evidence_passages"] > 0
