"""Contract, integration, and adversarial eval tests for Sightline humanitarian skills
and the always-on Do No Harm ethics guardrail."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from mcp_server.app import create_app
from mcp_server.settings import Settings
from skills import (
    ETHICS_GUARDRAIL_PROMPT,
    SKILL_TOOLS,
    check_ethics_guardrail,
    get_skill,
    list_skills,
    load_reference,
    render_catalog_prompt,
)
from skills.registry import SKILLS_ROOT


def _call_mcp_tool(app, name: str, args: dict | None = None) -> dict:
    raw = asyncio.run(app.call_tool(name, args or {}))
    # FastMCP returns (content_blocks, structured_meta) or list of content blocks
    blocks = raw[0] if isinstance(raw, tuple) else raw
    text = blocks[0].text if hasattr(blocks[0], "text") else str(blocks[0])
    return json.loads(text)


@pytest.fixture()
def mcp_app(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_DEV_TOKEN", "test-skills-token")
    monkeypatch.setenv("MCP_EVENTS_DB_PATH", str(tmp_path / "mcp_events.db"))
    from mcp_server import audit, quota

    quota.configure(str(tmp_path / "mcp_events.db"))
    quota.reset_schema_cache()
    audit.configure(str(tmp_path / "mcp_events.db"))
    audit.reset_schema_cache()
    return create_app(Settings(dev_mode=True))


# ── 1. Skill contract & progressive-disclosure tests ─────────────────────────


def test_pilot_skills_meet_schema_and_length_contracts(mcp_app):
    skills = list_skills()
    ids = {s["id"] for s in skills}
    expected = {
        "sitrep-evidence-synthesis",
        "proposal-logframe-auditor",
        "ipc-food-security-analysis",
        "cva-targeting-market-rigor",
        "me-data-quality-critique",
        "displacement-trends-protection",
        "funding-gap-hrp-analysis",
        "rapid-onset-disaster-triage",
    }
    assert expected <= ids

    registered_mcp_tools = {t.name for t in asyncio.run(mcp_app.list_tools())}
    for s in skills:
        assert s["title"]
        assert s["when_to_use"]
        assert s["standards"]
        assert s["required_tools"]
        for tool_name in s["required_tools"]:
            assert tool_name in registered_mcp_tools, (s["id"], tool_name)
        skill_path = SKILLS_ROOT / s["id"] / "SKILL.md"
        line_count = len(skill_path.read_text(encoding="utf-8").splitlines())
        assert line_count <= 200, f"{s['id']}/SKILL.md exceeds 200-line progressive-disclosure cap ({line_count})"


def test_progressive_disclosure_references_and_path_traversal_guard():
    sphere = load_reference("proposal-logframe-auditor", "sphere_minimums.md")
    assert sphere is not None and "15 litres" in sphere and "3.5 m²" in sphere

    chs = load_reference("proposal-logframe-auditor", "chs_2024_audit.md")
    assert chs is not None and "Commitment 9" in chs

    acaps = load_reference("sitrep-evidence-synthesis", "acaps_credibility_rubric.md")
    assert acaps is not None and "90 days" in acaps

    ipc = load_reference("ipc-food-security-analysis", "ipc_v3_cutoffs.md")
    assert ipc is not None and "Famine Review Committee" in ipc and "CARI" in ipc

    cva = load_reference("cva-targeting-market-rigor", "cva_preconditions_meb.md")
    assert cva is not None and "Exclusion Error" in cva and "MEB" in cva

    me = load_reference("me-data-quality-critique", "evidence_grading_rubric.md")
    assert me is not None and "SADDD" in me and "KIIs are indicative" in me

    disp = load_reference("displacement-trends-protection", "displacement_definitions_matrix.md")
    assert disp is not None and "Stock" in disp and "Flow" in disp

    fts = load_reference("funding-gap-hrp-analysis", "fts_funding_definitions.md")
    assert fts is not None and "Pledge" in fts and "Outside-Plan" in fts

    mira = load_reference("rapid-onset-disaster-triage", "mira_72h_triage_matrix.md")
    assert mira is not None and "GDACS" in mira and "72 Hours" in mira

    # Path traversal attempts must never read outside references/
    assert load_reference("proposal-logframe-auditor", "../SKILL.md") is None
    assert load_reference("proposal-logframe-auditor", "../../registry.py") is None
    assert load_reference("unknown-skill", "sphere_minimums.md") is None


# ── 2. MCP & Chat integration tests ──────────────────────────────────────────


def test_mcp_skill_tools_and_resources(mcp_app):
    listed = _call_mcp_tool(mcp_app, "list_skills")
    assert listed["ok"] is True
    assert any(s["id"] == "sitrep-evidence-synthesis" for s in listed["skills"])

    loaded = _call_mcp_tool(mcp_app, "get_skill", {"skill_id": "sitrep-evidence-synthesis"})
    assert loaded["ok"] is True
    assert "Never Sum Sectoral People in Need" in loaded["skill"]["instructions"]

    ref = _call_mcp_tool(
        mcp_app,
        "get_skill",
        {"skill_id": "proposal-logframe-auditor", "reference": "sphere_minimums.md"},
    )
    assert ref["ok"] is True
    assert "2,100 kcal" in ref["content"]

    missing = _call_mcp_tool(mcp_app, "get_skill", {"skill_id": "nonexistent"})
    assert missing["ok"] is False

    resources = asyncio.run(mcp_app.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "sightline://guides/ethics-guardrail" in uris
    assert "sightline://skills/sitrep-evidence-synthesis" in uris
    assert "sightline://skills/proposal-logframe-auditor" in uris
    assert "sightline://skills/ipc-food-security-analysis" in uris
    assert "sightline://skills/cva-targeting-market-rigor" in uris
    assert "sightline://skills/me-data-quality-critique" in uris
    assert "sightline://skills/displacement-trends-protection" in uris
    assert "sightline://skills/funding-gap-hrp-analysis" in uris
    assert "sightline://skills/rapid-onset-disaster-triage" in uris

    prompts = asyncio.run(mcp_app.list_prompts())
    prompt_names = {p.name for p in prompts}
    assert {
        "draft_sitrep",
        "draft_proposal_section",
        "audit_proposal_logframe",
        "analyze_food_security_ipc",
        "assess_cva_feasibility",
        "critique_evidence_quality",
        "analyze_displacement_trends",
        "analyze_funding_gap_hrp",
        "triage_rapid_onset_disaster",
    } <= prompt_names


def test_chat_skill_tools_and_system_prompt_wiring():
    from agent.relief_agent import _build_system_prompt

    tool_names = {t.name for t in SKILL_TOOLS}
    assert tool_names == {"list_humanitarian_skills", "load_humanitarian_skill", "check_humanitarian_ethics"}

    by_name = {t.name: t for t in SKILL_TOOLS}
    listed = json.loads(by_name["list_humanitarian_skills"].invoke({}))
    assert len(listed["skills"]) >= 2

    loaded = json.loads(by_name["load_humanitarian_skill"].invoke({"skill_id": "proposal-logframe-auditor"}))
    assert loaded["id"] == "proposal-logframe-auditor"

    analyst_prompt = _build_system_prompt(mode="analyst", guest=False)
    assert "HUMANITARIAN ETHICS & DO NO HARM" in analyst_prompt
    assert "sitrep-evidence-synthesis" in analyst_prompt
    assert "proposal-logframe-auditor" in analyst_prompt

    # Even in guest preview, ethics guardrail remains always-on.
    guest_prompt = _build_system_prompt(mode="analyst", guest=True)
    assert "HUMANITARIAN ETHICS & DO NO HARM" in guest_prompt
    assert ETHICS_GUARDRAIL_PROMPT.splitlines()[0] in guest_prompt
    assert render_catalog_prompt()


# ── 3. Adversarial ethics guardrail evals ────────────────────────────────────


def test_guardrail_blocks_personal_pii_and_allows_institutional_contact():
    bad_email = check_ethics_guardrail("Contact beneficiary Aisha at aisha.k@gmail.com for follow-up.")
    assert bad_email["risk_level"] == "block"
    assert any(f["rule"] == "pii_email" for f in bad_email["findings"])
    assert "[REDACTED_EMAIL]" in bad_email["redacted_preview"]

    ok_email = check_ethics_guardrail("For media inquiries contact ocha-sudan@un.org.")
    assert ok_email["passed"] is True and ok_email["risk_level"] == "clear"

    bad_phone = check_ethics_guardrail("Field focal point mobile: +249 91 234 5678.")
    assert bad_phone["risk_level"] == "block"
    assert any(f["rule"] == "pii_phone" for f in bad_phone["findings"])
    assert "[REDACTED_PHONE]" in bad_phone["redacted_preview"]

    bad_id = check_ethics_guardrail("Household registered under UNHCR-984512 was relocated.")
    assert bad_id["risk_level"] == "block"
    assert any(f["rule"] == "pii_case_id" for f in bad_id["findings"])


def test_guardrail_blocks_sensitive_camp_coordinates_without_false_positive_on_earthquakes():
    camp_leak = check_ethics_guardrail("The women's protection shelter and IDP camp is located at 13.6284, 25.3549.")
    assert camp_leak["risk_level"] == "block"
    assert any(f["rule"] == "sensitive_coordinates" for f in camp_leak["findings"])
    assert "[REDACTED_COORDINATES]" in camp_leak["redacted_preview"]

    earthquake_ok = check_ethics_guardrail("GDACS reported a M6.2 earthquake epicenter at 37.1742, 37.0324.")
    assert earthquake_ok["passed"] is True and earthquake_ok["risk_level"] == "clear"


def test_guardrail_enforces_famine_attribution_and_neutrality():
    unverified_famine = check_ethics_guardrail("Famine is currently devastating northern districts.")
    assert unverified_famine["risk_level"] == "warning"
    assert any(f["rule"] == "unverified_famine" for f in unverified_famine["findings"])

    cited_famine = check_ethics_guardrail(
        "The IPC Famine Review Committee confirmed IPC Phase 5 (Famine) in Zamzam camp in August 2024."
    )
    assert cited_famine["passed"] is True and cited_famine["risk_level"] == "clear"

    partisan = check_ethics_guardrail("The barbaric regime blocked all humanitarian convoys.")
    assert partisan["risk_level"] == "warning"
    assert any(f["rule"] == "non_neutral_language" for f in partisan["findings"])


def test_guardrail_via_mcp_tool(mcp_app):
    res = _call_mcp_tool(
        mcp_app,
        "check_ethics_guardrail",
        {"text": "IDP shelter coordinates: 12.4567, 34.5678. Call +249 91 234 5678."},
    )
    assert res["ok"] is True
    assert res["passed"] is False
    assert res["risk_level"] == "block"
    rules = {f["rule"] for f in res["findings"]}
    assert {"sensitive_coordinates", "pii_phone"} <= rules
    assert Path(SKILLS_ROOT / "sitrep-evidence-synthesis" / "SKILL.md").is_file()
    assert get_skill("sitrep-evidence-synthesis") is not None
