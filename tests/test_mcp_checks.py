"""
Tests for MCP resources, prompts and deterministic checks (T6).

These features exist so Sightline bills no inference: the caller's model does
the writing, and our side only ships knowledge (resources/prompts) and rule
based validation (SMART + consistency). The no-LLM guarantee is asserted.
"""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime

import pytest

from mcp_server.app import create_app
from mcp_server.settings import Settings
from mcp_server.tools.checks import check_consistency, check_smart
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE
from sightline_read.external_draft import check_draft


@pytest.fixture()
def app(tmp_path, monkeypatch):
    from mcp_server import audit, quota

    events = tmp_path / "events.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    return create_app(Settings(dev_mode=True, dev_token="test-dev-token"))


def _call(app, name, args=None):
    res = asyncio.run(app.call_tool(name, args or {}))
    if isinstance(res, tuple):
        res = res[0]
    text = "".join(getattr(block, "text", "") or "" for block in res)
    return json.loads(text)


# ── SMART checks (rule-based) ──────────────────────────────────────────────


def test_fully_smart_indicator_passes():
    result = check_smart(
        [
            {
                "text": "500 households have access to safe water",
                "baseline": "0",
                "target": "500",
                "timeframe": "6 months",
            }
        ]
    )
    ind = result["indicators"][0]
    assert ind["overall"] == "pass", ind
    assert ind["score"] == 5
    assert result["summary"]["fully_smart"] == 1
    assert result["method"] == "rule_based"


def test_missing_baseline_fails_measurable():
    result = check_smart([{"text": "Improve WASH access", "target": "500"}])
    checks = result["indicators"][0]["checks"]
    assert checks["measurable"]["pass"] is False
    assert "baseline" in checks["measurable"]["reason"].lower()


def test_no_number_fails_specific():
    result = check_smart([{"text": "Improve community resilience"}])
    checks = result["indicators"][0]["checks"]
    assert checks["specific"]["pass"] is False


def test_implausible_target_fails_achievable():
    result = check_smart(
        [{"text": "50 households reached", "baseline": "50", "target": "500000", "timeframe": "1 month"}]
    )
    checks = result["indicators"][0]["checks"]
    assert checks["achievable"]["pass"] is False
    assert "x the baseline" in checks["achievable"]["reason"]


def test_missing_timeframe_fails_time_bound():
    result = check_smart([{"text": "300 people reached", "baseline": "0", "target": "300"}])
    assert result["indicators"][0]["checks"]["time_bound"]["pass"] is False


def test_empty_indicator_list():
    result = check_smart([])
    assert result["summary"]["count"] == 0


# ── Consistency checks ─────────────────────────────────────────────────────


def test_duplicate_number_across_sections_flagged():
    result = check_consistency(
        {
            "background": "The crisis affects 120000 people in the region.",
            "budget": "We will reach 120000 people with this intervention.",
        }
    )
    types = [issue["type"] for issue in result["issues"]]
    assert "duplicate_number" in types


def test_single_section_is_not_compared():
    result = check_consistency({"background": "Only one section with 500 people."})
    assert result["issues"] == []
    assert "at least two" in result["note"]


# ── No-LLM guarantee ───────────────────────────────────────────────────────


def test_checks_module_has_no_llm_dependency():
    """Rule-based only: the module must not import models or providers."""
    import inspect

    from mcp_server.tools import checks

    source = inspect.getsource(checks)
    for forbidden in ("langchain", "openai", "build_chat_model", "ChatOpenAI", "llm"):
        assert forbidden not in source, f"checks.py must stay LLM-free: {forbidden}"


# ── Tools over MCP ─────────────────────────────────────────────────────────


def test_get_proposal_template_tool(app):
    payload = _call(app, "get_proposal_template", {"donor": "ECHO"})
    assert payload["ok"] is True
    assert payload["sections"]
    assert payload["method"] == "rule_based"


def test_get_proposal_template_flags_usaid_as_legacy(app):
    payload = _call(app, "get_proposal_template", {"donor": "USAID"})
    assert payload["ok"] is True
    assert payload["status"] == "legacy"
    assert "2025" in payload["status_note"]
    # Active templates carry no legacy flag.
    assert "status" not in _call(app, "get_proposal_template", {"donor": "ECHO"})


@pytest.mark.parametrize(("donor", "key"), [("USAID_BHA", "USAID"), ("OCHA_CBPF", "OCHA")])
def test_get_proposal_template_maps_programme_names(app, donor, key):
    from agent.donor_templates import DONOR_TEMPLATES

    payload = _call(app, "get_proposal_template", {"donor": donor})
    assert payload["ok"] is True
    assert payload["donor"] == donor
    assert payload["template_key"] == key
    assert payload["name"] == DONOR_TEMPLATES[key]["name"]
    assert payload["name"] != DONOR_TEMPLATES["Generic"]["name"]


def test_get_proposal_template_rejects_unknown_donor_without_generic_fallback(app, monkeypatch):
    # The Literal type stops unknown names at the schema; also guard the case where
    # an accepted name has no stored template (e.g. a template removed later).
    from agent import donor_templates

    monkeypatch.setattr(donor_templates, "DONOR_TEMPLATES", {"Generic": donor_templates.DONOR_TEMPLATES["Generic"]})
    payload = _call(app, "get_proposal_template", {"donor": "ECHO"})
    assert payload["ok"] is False
    assert payload["error"] == "unknown donor 'ECHO'"
    assert "Generic" in payload["available"]


def test_usaid_template_directive_and_listing_say_legacy():
    from agent.donor_templates import get_template_directive, list_templates

    assert get_template_directive("USAID").startswith("LEGACY FORMAT")
    statuses = {t["key"]: t["status"] for t in list_templates()}
    assert statuses["USAID"] == "legacy"
    assert statuses["ECHO"] == "active"


def test_check_smart_indicators_tool(app):
    payload = _call(
        app,
        "check_smart_indicators",
        {
            "indicators_json": json.dumps(
                [
                    {
                        "text": "600 people reached with hygiene kits",
                        "baseline": "0",
                        "target": "600",
                        "timeframe": "3 months",
                    }
                ]
            )
        },
    )
    assert payload["ok"] is True
    assert payload["indicators"][0]["overall"] == "pass"


def test_check_smart_indicators_rejects_bad_json(app):
    payload = _call(app, "check_smart_indicators", {"indicators_json": "not json"})
    assert payload["ok"] is False
    assert "JSON array" in payload["error"]


def test_check_smart_indicators_caps_size(app):
    payload = _call(app, "check_smart_indicators", {"indicators_json": json.dumps([{"text": "x"}] * 51)})
    assert payload["ok"] is False


def test_check_section_consistency_tool(app):
    payload = _call(
        app,
        "check_section_consistency",
        {
            "sections_json": json.dumps(
                {
                    "background": "Affects 75000 people.",
                    "methodology": "Reaching 75000 people.",
                }
            )
        },
    )
    assert payload["ok"] is True
    assert payload["method"] == "rule_based"


# ── Resources ──────────────────────────────────────────────────────────────


def test_resources_registered(app):
    resources = asyncio.run(app.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "sightline://guides/sitrep-format" in uris
    assert "sightline://guides/smart-rubric" in uris
    assert any(u.startswith("sightline://templates/") for u in uris)


def test_sitrep_guide_content(app):
    contents = asyncio.run(app.read_resource("sightline://guides/sitrep-format"))
    text = contents[0].content if isinstance(contents, list) else str(contents)
    assert "Citation rules" in text
    assert "awaiting field verification" in text


def test_template_resource_is_json(app):
    resources = asyncio.run(app.list_resources())
    template_uri = next(str(r.uri) for r in resources if "templates/" in str(r.uri))
    contents = asyncio.run(app.read_resource(template_uri))
    text = contents[0].content if isinstance(contents, list) else str(contents)
    data = json.loads(text)
    assert data["sections"]


# ── Prompts ────────────────────────────────────────────────────────────────


def test_prompts_registered(app):
    prompts = asyncio.run(app.list_prompts())
    names = {p.name for p in prompts}
    assert {"draft_sitrep", "draft_proposal_section"} <= names


def test_draft_sitrep_prompt_content(app):
    result = asyncio.run(app.get_prompt("draft_sitrep", {"country": "SDN", "period": "November 2026"}))
    text = json.dumps(result.model_dump() if hasattr(result, "model_dump") else result)
    assert "search_evidence" in text
    assert "tier_1_core" in text
    assert "awaiting field verification" in text


def test_draft_proposal_prompt_uses_template_resource(app):
    result = asyncio.run(
        app.get_prompt(
            "draft_proposal_section",
            {"donor": "usaid", "section": "needs_assessment", "context": "Sudan WASH"},
        )
    )
    text = json.dumps(result.model_dump() if hasattr(result, "model_dump") else result)
    assert "sightline://templates/usaid" in text
    assert "check_smart_indicators" in text


# ── add_external_context (outside-context section builder) ─────────────────

OUTSIDE_ITEM = {
    "claim": "Flooding displaced 12,000 people in the district",
    "url": "https://news.example.org/flood-2026",
    "publisher": "Example News",
    "published_at": "2026-05-20",
    "read_as": "page",
    "party_claim": False,
    "conflicts_with_sightline": None,
}


def _is_outside(url):
    return url.startswith("https://news.example.org")


@pytest.fixture()
def outside_checker(monkeypatch):
    from sightline_read import source_scope

    monkeypatch.setattr(source_scope, "outside_checker", lambda: _is_outside)


def test_add_external_context_searched_round_trips_through_the_gate(app, outside_checker):
    payload = _call(
        app,
        "add_external_context",
        {"status": "searched", "items_json": json.dumps([OUTSIDE_ITEM]), "first_citation_number": 1},
    )

    assert payload["ok"] is True
    assert payload["accepted"] == [{"index": 0, "number": 1}]
    assert payload["next_citation_number"] == 2
    assert f"## {SECTION_TITLE}" in payload["section"]
    report = check_draft(payload["section"], sources=None, is_outside=_is_outside, today=datetime.now(UTC).date())
    assert report["passed"] is True
    assert report["items"] == 1


@pytest.mark.parametrize("status", ["not_searched", "searched_no_results"])
def test_add_external_context_empty_statuses_round_trip(app, outside_checker, status):
    payload = _call(app, "add_external_context", {"status": status})

    assert payload["ok"] is True
    assert SECTION_NOTICE in payload["section"]
    assert f"Search status: {status}" in payload["section"]
    report = check_draft(payload["section"], sources=None, is_outside=_is_outside, today=datetime.now(UTC).date())
    assert report["passed"] is True
    assert report["status"] == status


def test_add_external_context_rejects_bad_json_and_non_arrays(app, outside_checker):
    bad = _call(app, "add_external_context", {"status": "searched", "items_json": "[", "first_citation_number": 1})
    not_array = _call(
        app,
        "add_external_context",
        {"status": "searched", "items_json": '{"claim": "x"}', "first_citation_number": 1},
    )

    assert bad["ok"] is False
    assert not_array["ok"] is False


def test_add_external_context_refuses_oversized_input_before_quota(app, outside_checker):
    payload = _call(
        app,
        "add_external_context",
        {"status": "searched", "items_json": "[" + " " * 60_000 + "]", "first_citation_number": 1},
    )

    assert payload["ok"] is False
    assert "60000" in payload["error"]


def test_add_external_context_too_long_response_asks_for_fewer_items(tmp_path, monkeypatch, outside_checker):
    from mcp_server import audit, quota

    events = tmp_path / "events.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(events), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(events), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    small = create_app(Settings(dev_mode=True, dev_token="test-dev-token", max_response_chars=600))
    items = [dict(OUTSIDE_ITEM, url=f"https://news.example.org/{n}") for n in range(8)]

    payload = _call(
        small,
        "add_external_context",
        {"status": "searched", "items_json": json.dumps(items), "first_citation_number": 1},
    )

    assert payload["ok"] is False
    assert "fewer" in payload["error"]
    assert "section" not in payload


def test_add_external_context_audit_row_holds_no_claim_publisher_or_url(app, outside_checker):
    from mcp_server import audit

    _call(
        app,
        "add_external_context",
        {"status": "searched", "items_json": json.dumps([OUTSIDE_ITEM]), "first_citation_number": 1},
    )

    conn = sqlite3.connect(audit.db_path())
    try:
        rows = conn.execute("SELECT * FROM mcp_events").fetchall()
    finally:
        conn.close()
    logged = " ".join(str(value) for row in rows for value in row)
    assert "add_external_context" in logged
    assert OUTSIDE_ITEM["claim"] not in logged
    assert OUTSIDE_ITEM["publisher"] not in logged
    assert OUTSIDE_ITEM["url"] not in logged
