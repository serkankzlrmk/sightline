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
    assert cva is not None and "Exclusion Error" in cva and "MEB" in cva and "calpnetwork.org" in cva

    calp_glossary = load_reference("cva-targeting-market-rigor", "calp_glossary_meb.md")
    assert calp_glossary is not None and "SMEB" in calp_glossary and "Conditionality" in calp_glossary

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

    # Verify WFP VAM and CALP Network are registered in datasources registry
    from datasources.registry import SOURCES

    source_keys = {s.key for s in SOURCES}
    assert {"wfp_vam", "calp_network"} <= source_keys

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


def test_guardrail_flags_terrorist_labels_in_the_writers_own_voice():
    labelled = check_ethics_guardrail("Famine has been confirmed in Kadugli. The RSF terrorists blocked the convoy.")
    neutral = [f for f in labelled["findings"] if f["rule"] == "non_neutral_language"]
    assert [f["excerpt"] for f in neutral] == ["RSF terrorists"]
    assert neutral[0]["severity"] == "warning"

    for text in ("Terrorists attacked the market in Gao.", "A terror group claimed the attack."):
        result = check_ethics_guardrail(text)
        assert any(f["rule"] == "non_neutral_language" for f in result["findings"]), text


def test_guardrail_allows_quoted_attributed_or_designated_terrorist_labels():
    allowed = (
        "Al-Shabaab, designated a terrorist organization by the United States, controls the area.",
        'Residents said "the terrorists came at night".',
        "The government described the RSF as terrorists.",
        "Counter-terrorism legislation restricts aid to areas held by the group.",
        "Armed men attacked the convoy near El Fasher.",
    )
    for text in allowed:
        result = check_ethics_guardrail(text)
        assert result["risk_level"] == "clear", (text, result["findings"])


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


def test_wfp_food_prices_adapter_and_tool(monkeypatch):
    from types import SimpleNamespace

    from datasources.ingest import wfp_food_price_points
    from reliefweb_api import hdx_tools

    sample_rows = [
        {
            "commodity_name": "Sorghum",
            "commodity_category": "cereals and tubers",
            "currency_code": "SDG",
            "unit": "KG",
            "price": 1200.0,
            "market_name": "Port Sudan",
            "reference_period_end": "2026-10-31",
        },
        {
            "commodity_name": "Sorghum",
            "commodity_category": "cereals and tubers",
            "currency_code": "SDG",
            "unit": "KG",
            "price": 1800.0,
            "market_name": "Kassala",
            "reference_period_end": "2026-10-31",
        },
        {
            "commodity_name": "Sorghum",
            "commodity_category": "cereals and tubers",
            "currency_code": "SDG",
            "unit": "KG",
            "price": 900.0,
            "market_name": "Old Snapshot",
            "reference_period_end": "2026-08-31",
        },
        {
            "commodity_name": "Wheat flour",
            "commodity_category": "cereals and tubers",
            "currency_code": "SDG",
            "unit": "KG",
            "price": 2500.0,
            "market_name": "Port Sudan",
            "reference_period_end": "2026-10-31",
        },
    ]

    class _FakeHDX:
        def get_food_prices_sync(self, location_code=None, limit=100, **_kw):
            return SimpleNamespace(success=True, data=sample_rows)

    pts = wfp_food_price_points(countries=("SDN",), client=_FakeHDX())
    assert len(pts) == 2
    by_ind = {p.indicator: p for p in pts}
    assert by_ind["wfp_price_sorghum_sdg_kg"].value == 1500.0
    assert by_ind["wfp_price_sorghum_sdg_kg"].as_of_date == "2026-10-31"
    assert by_ind["wfp_price_sorghum_sdg_kg"].source == "wfp_vam"
    assert by_ind["wfp_price_sorghum_sdg_kg"].source_tier == "tier_1_core"
    assert by_ind["wfp_price_sorghum_sdg_kg"].unit == "SDG/KG"
    assert by_ind["wfp_price_sorghum_sdg_kg"].meta["markets_reporting"] == 2
    assert by_ind["wfp_price_sorghum_sdg_kg"].meta["aggregation"] == "median_across_markets"
    sorghum = by_ind["wfp_price_sorghum_sdg_kg"]
    assert sorghum.source_url == sorghum.meta["source_url"]
    assert sorghum.reference_period_start == sorghum.meta["period_start"]
    assert sorghum.reference_period_end == sorghum.meta["period_end"] == sorghum.as_of_date

    assert any(t.name == "hdx_get_wfp_food_prices" for t in hdx_tools.HDX_TOOLS)
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: _FakeHDX())
    raw = hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "sdn", "commodity": "wheat", "limit": 10})
    parsed = json.loads(raw)
    assert parsed["tier"] == "tier_1_core"
    assert parsed["source"].startswith("WFP VAM")
    assert parsed["latest_period_end"] == "2026-10-31"
    assert parsed["count"] == 1
    assert parsed["data"][0]["commodity_name"] == "Wheat flour"
    assert parsed["series_summary"][0]["median_price"] == 2500.0


def test_wfp_price_series_identity_reverse_order_correction_and_reconcile(tmp_path, monkeypatch):
    """A06 defect regression: same country/commodity/date with different currency or unit
    must never overwrite each other across forward, reverse, repeat, or corrected ingests."""
    from types import SimpleNamespace

    from datasources import indicators as ind_mod
    from datasources.ingest import reconcile_wfp_price_series, wfp_food_price_points
    from reliefweb_api.indicator_tools import query_indicators

    db_file = tmp_path / "indicators_a06.db"
    ind_mod.configure(str(db_file))
    try:
        fixture_rows = [
            # Currency 1: SDG / KG
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "KG",
                "price": 4800.0,
                "price_type": "Retail",
                "market_name": "Kassala",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            # Currency 2: USD / KG (same country, commodity, date)
            {
                "commodity_name": "Sorghum",
                "currency_code": "USD",
                "unit": "KG",
                "price": 1.85,
                "price_type": "Retail",
                "market_name": "Port Sudan",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            # Unit size 2: SDG / 3 KG (two markets -> median)
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "3 KG",
                "price": 14000.0,
                "price_type": "Retail",
                "market_name": "Al Fashir",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "3 KG",
                "price": 15250.0,
                "price_type": "Retail",
                "market_name": "Kosti",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            # Unit size 3: SDG / 90 KG
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "90 KG",
                "price": 410000.0,
                "price_type": "Wholesale",
                "market_name": "El Obeid",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            # Missing / invalid observations must be skipped cleanly
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "KG",
                "price": None,
                "market_name": "MissingPriceMarket",
                "reference_period_end": "2026-11-14T23:59:59",
            },
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "KG",
                "price": 0,
                "market_name": "ZeroPriceMarket",
                "reference_period_end": "2026-11-14T23:59:59",
            },
        ]

        class _FakeClient:
            def __init__(self, rows):
                self._rows = rows

            def get_food_prices_sync(self, location_code=None, limit=10000, **_kw):
                return SimpleNamespace(success=True, data=list(self._rows))

        # 1. Forward ingest
        pts_fwd = wfp_food_price_points(countries=("SDN",), client=_FakeClient(fixture_rows))
        res_fwd = ind_mod.store_points(pts_fwd)
        assert res_fwd["stored"] == 4 and res_fwd["skipped"] == 0

        # 2. Reverse-order repeat ingest — all 4 series & values survive, zero duplicates
        pts_rev = wfp_food_price_points(countries=("SDN",), client=_FakeClient(list(reversed(fixture_rows))))
        res_rev = ind_mod.store_points(pts_rev)
        assert res_rev["stored"] == 4

        stored_rows = ind_mod.latest(country_iso3="SDN", source="wfp_vam")
        by_key = {r["indicator"]: r for r in stored_rows}
        assert set(by_key.keys()) == {
            "wfp_price_sorghum_sdg_kg",
            "wfp_price_sorghum_usd_kg",
            "wfp_price_sorghum_sdg_3_kg",
            "wfp_price_sorghum_sdg_90_kg",
        }
        assert by_key["wfp_price_sorghum_sdg_kg"]["value"] == 4800.0
        assert by_key["wfp_price_sorghum_usd_kg"]["value"] == 1.85
        assert by_key["wfp_price_sorghum_sdg_3_kg"]["value"] == 14625.0
        assert by_key["wfp_price_sorghum_sdg_90_kg"]["value"] == 410000.0

        # 3. Correction to one existing series (SDG/3 KG) updates only that series
        corrected = [dict(r) for r in fixture_rows]
        corrected[2]["price"] = 15000.0
        corrected[3]["price"] = 16000.0
        ind_mod.store_points(wfp_food_price_points(countries=("SDN",), client=_FakeClient(corrected)))
        after_corr = {r["indicator"]: r["value"] for r in ind_mod.latest(country_iso3="SDN", source="wfp_vam")}
        assert after_corr["wfp_price_sorghum_sdg_3_kg"] == 15500.0
        assert after_corr["wfp_price_sorghum_usd_kg"] == 1.85
        assert after_corr["wfp_price_sorghum_sdg_kg"] == 4800.0

        # 4. Legacy row reconciliation
        ind_mod.store_points(
            [
                ind_mod.IndicatorPoint(
                    source="wfp_vam",
                    indicator="wfp_price_millet",
                    country_iso3="SDN",
                    measure_type="index",
                    value=3200.0,
                    unit="SDG/KG",
                    source_tier="tier_1_core",
                    as_of_date="2026-10-31",
                    meta={"commodity": "Millet", "currency": "SDG", "unit": "KG"},
                )
            ]
        )
        rec = reconcile_wfp_price_series()
        assert rec["migrated"] == 1
        migrated_keys = {r["indicator"] for r in ind_mod.latest(country_iso3="SDN", source="wfp_vam")}
        assert "wfp_price_millet_sdg_kg" in migrated_keys
        assert "wfp_price_millet" not in migrated_keys

        # 5. Agent read path (query_indicators) surfaces period, currency, unit, markets & source_url
        q_raw = query_indicators.invoke({"country_iso3": "SDN", "tier": "tier_1_core", "limit": 20})
        q_data = json.loads(q_raw)
        assert q_data["ok"] is True
        sorghum_3kg = next(p for p in q_data["points"] if p["indicator"] == "wfp_price_sorghum_sdg_3_kg")
        assert sorghum_3kg["value"] == 15500.0
        assert sorghum_3kg["unit"] == "SDG/3 KG"
        assert sorghum_3kg["provenance"]["period_start"] == "2026-10-15"
        assert sorghum_3kg["provenance"]["period_end"] == "2026-11-14"
        assert sorghum_3kg["provenance"]["markets_reporting"] == 2
        assert sorghum_3kg["provenance"]["markets"] == ["Al Fashir", "Kosti"]
        assert "hapi.humdata.org" in sorghum_3kg["provenance"]["source_url"]
    finally:
        ind_mod.configure("")


def test_wfp_prices_a04_ledger_replay_outage_and_last_good_observation(tmp_path, monkeypatch):
    """A06 acceptance: WFP prices run through A04 source_runs supports durable replay,
    records provider outage and missing credentials cleanly, and preserves last good data."""
    from types import SimpleNamespace

    from datasources import indicators as ind_mod
    from datasources.ingest import run_wfp_prices_source

    db_file = tmp_path / "indicators_a06_ledger.db"
    ind_mod.configure(str(db_file))
    try:
        rows = [
            {
                "commodity_name": "Sorghum",
                "currency_code": "SDG",
                "unit": "3 KG",
                "price": 14625.0,
                "price_type": "Retail",
                "market_name": "Kosti",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
            {
                "commodity_name": "Sorghum",
                "currency_code": "USD",
                "unit": "KG",
                "price": 1.85,
                "price_type": "Retail",
                "market_name": "Port Sudan",
                "reference_period_start": "2026-10-15T00:00:00",
                "reference_period_end": "2026-11-14T23:59:59",
                "resource_hdx_id": "502190c6-0d3d-4b84-977e-ef062f053662",
            },
        ]

        calls = {"n": 0}

        class _OkClient:
            def get_food_prices_sync(self, location_code=None, limit=10000, **_kw):
                calls["n"] += 1
                return SimpleNamespace(success=True, status_code=200, data=rows)

        # 1. First run stores both series cleanly
        r1 = run_wfp_prices_source(
            countries=("SDN",), scheduled_for="2026-12-06", client=_OkClient(), sleep=lambda _: None
        )
        assert r1["status"] == "ok"
        assert r1["replayed"] is False
        assert r1["accepted"] == 2 and r1["collisions"] == 0
        assert calls["n"] == 1

        # 2. Replay on same scheduled window uses durable page without refetching provider
        r2 = run_wfp_prices_source(
            countries=("SDN",), scheduled_for="2026-12-06", client=_OkClient(), sleep=lambda _: None
        )
        assert r2["status"] == "ok"
        assert r2["replayed"] is True
        assert r2["retry_attempts"] == 0
        assert calls["n"] == 1

        # 3. Provider outage on next window fails loudly while preserving last good observations
        class _OutageClient:
            def get_food_prices_sync(self, location_code=None, limit=10000, **_kw):
                return SimpleNamespace(success=False, status_code=503, error="HTTP 503 Service Unavailable", data=None)

        r3 = run_wfp_prices_source(
            countries=("SDN",),
            scheduled_for="2026-12-13",
            client=_OutageClient(),
            max_attempts=2,
            sleep=lambda _: None,
        )
        assert r3["status"] == "failed"
        assert r3["error_class"] == "server"
        assert r3["points"] == 0

        # 4. Missing credentials records config failure cleanly without losing last good data
        monkeypatch.setenv("HDX_APP_IDENTIFIER", "")  # Keep local .env from supplying a real key.
        r4 = run_wfp_prices_source(
            countries=("SDN",),
            scheduled_for="2026-12-20",
            client=None,
            max_attempts=1,
            sleep=lambda _: None,
        )
        assert r4["status"] == "failed"
        assert r4["error_class"] == "config"

        # Last good observations still intact with original freshness date
        latest_rows = {r["indicator"]: r for r in ind_mod.latest(country_iso3="SDN", source="wfp_vam")}
        assert set(latest_rows.keys()) == {"wfp_price_sorghum_sdg_3_kg", "wfp_price_sorghum_usd_kg"}
        assert latest_rows["wfp_price_sorghum_sdg_3_kg"]["value"] == 14625.0
        assert latest_rows["wfp_price_sorghum_sdg_3_kg"]["as_of_date"] == "2026-11-14"
        assert latest_rows["wfp_price_sorghum_usd_kg"]["value"] == 1.85
    finally:
        ind_mod.configure("")


def test_wfp_latest_period_spans_pages_and_partial_fetch_preserves_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from datasources import indicators
    from datasources.ingest import run_wfp_prices_source
    from reliefweb_api import hdx_tools, wfp_prices

    base = {"commodity_name": "Sorghum", "currency_code": "SDG", "unit": "KG"}
    old = dict(base, reference_period_end="2026-10-01", market_name="M1", price=1)
    latest = dict(old, reference_period_end="2026-11-01", price=10)
    source = [old, latest, dict(latest, market_name="M2", price=30), old]
    offsets = []
    fail_continuation = False

    class Paged:
        def get_food_prices_sync(self, location_code, limit, offset=0, **_kw):
            assert location_code == "SDN"
            offsets.append(offset)
            if offset and fail_continuation:
                return SimpleNamespace(success=False, status_code=503, error="unavailable")
            return SimpleNamespace(success=True, data=source[offset : offset + limit])

    client = Paged()
    monkeypatch.setattr(wfp_prices, "PAGE_SIZE", 2)
    monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: client)

    def read_chat():
        return json.loads(hdx_tools.hdx_get_wfp_food_prices.invoke({"country_code": "SDN", "commodity": "sorghum"}))

    def ingest(day):
        return run_wfp_prices_source(countries=("SDN",), scheduled_for=day, client=client, max_attempts=1)

    indicators.configure(str(tmp_path / "prices.db"))
    try:
        # Nothing ingested yet: the chat tool reads HDX live, across pages.
        live = read_chat()
        summary = live["series_summary"][0]
        assert live["served_from"] == "live"
        assert offsets == [0, 2, 4]
        assert (summary["period_end"], summary["median_price"], summary["markets"]) == ("2026-11-01", 20, ["M1", "M2"])

        # A live read that fails mid-way reports a partial error, never a half summary.
        fail_continuation = True
        error = read_chat()
        assert error["error"] and error["details"]["partial"] and "series_summary" not in error
        fail_continuation = False

        offsets.clear()
        run = ingest("2026-12-01")
        assert offsets == [0, 2, 4]
        assert (run["status"], run["rows_seen"], run["accepted"]) == ("ok", 4, 1)
        assert run["market_rows_stored"] == 4
        saved = indicators.latest(country_iso3="SDN", source="wfp_vam")
        assert len(saved) == 1 and saved[0]["value"] == 20
        assert saved[0]["as_of_date"] == "2026-11-01"

        # After the ingest the chat tool answers from our DB, even while HDX fails.
        fail_continuation = True
        offsets.clear()
        local = read_chat()
        assert offsets == []
        assert local["served_from"] == "local" and local["local_fetched_at"]
        assert local["series_summary"][0]["median_price"] == 20
        partial_run = ingest("2026-12-02")
        assert (partial_run["status"], partial_run["points"]) == ("partial", 0)
        assert indicators.latest(country_iso3="SDN", source="wfp_vam") == saved

        fail_continuation = False
        source[2] = dict(latest, market_name="M2", price=40, reference_period_end="2026-12-01")
        assert ingest("2026-12-02")["accepted"] == 1
    finally:
        indicators.configure("")


@pytest.mark.parametrize(
    "skill",
    [
        "sitrep-evidence-synthesis",
        "me-data-quality-critique",
        "ipc-food-security-analysis",
        "rapid-onset-disaster-triage",
        "cva-targeting-market-rigor",
    ],
)
def test_figure_skills_require_verify_claims(skill):
    text = (Path(__file__).resolve().parent.parent / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "required_tools:" in text
    assert "  - verify_claims" in text
