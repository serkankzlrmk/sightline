"""
mcp_server.prompts — user-invoked workflows executed by the caller's model.

Spec §7: prompts move the expensive reasoning to the user's own LLM. Each prompt
returns instructions plus the tool sequence to follow; Sightline bills no
inference for it.

Prompt text is deliberately explicit about citation rules and about not mixing
unverified telemetry into the numbers, because the model — not our server —
writes the final report.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_SITREP_PROMPT = """You are drafting a humanitarian situation report (SITREP) for {country} covering {period}.

Follow this workflow with the Sightline tools (read-only; Sightline never writes):
1. `build_sitrep_bundle` for {country_iso3} — one call returns the pipeline steps, cited
   section evidence (URLs), tiered indicator rows, coverage_gaps, evidence_coverage (how much
   evidence Sightline holds per topic), the SITREP format guide and the
   citation contract. The bundle is capped at one per day on the free tier.
2. Read the bundle and tell the user what each pipeline step produced (evidence counts,
   indicator rows) — the steps are visible by design.
3. If a section is empty in the bundle, run `search_evidence` yourself for that angle and
   cite what you find. You may also call `list_reports`, `get_report`, `get_report_passages`, `browse_corpus`,
   `list_indicators` and `get_country_brief` as much as needed — reading is generous.
4. Only if indexed evidence is genuinely missing: say so explicitly; do not invent data. Where
   evidence_coverage rates a topic weak or none, say in that section that Sightline's evidence is
   limited; where it is unknown, say coverage could not be checked. It rates evidence, not severity:
   describe it in words and do not quote its counts.
5. Outside context: the section is always required, even when nothing was searched. If the user has
   not restricted sources and web search is available, search only for the topics in coverage_gaps.
   Open each page before you cite it, and prefer primary sources over news reports. Put web findings
   only in the section "Context from outside Sightline", never in Key Figures; build that section with
   `add_external_context` from the pages you opened. Never overwrite a
   Sightline figure with a web figure: if they differ, show both with their dates. Attribute claims
   made by conflict parties. If you did not search, keep the status line "Search status: not_searched".
6. Draft the report, then run `check_sitrep_citations` on your draft and fix every uncited
   numeric sentence (score >= 80 required). Then run `verify_claims` with every key figure, its
   sentence, the chunk_id (or url) you cite and the page (or pages) when you cite one, and fix or
   remove any figure cited to Sightline that is not `supported`. A `context_conflict` figure is
   not supported: check its row. `verify_claims` returns `outside_corpus` for URLs outside Sightline:
   not checked, neither supported nor false, so keep those items. The URL of an indicator Sightline stores (such
   as an OCHA FTS or IDMC page it returned) gives `citation_not_found` with a reason; that alone is
   not a reason to remove its figure: check it with `get_funding_and_displacement` or `list_indicators`.

Then write the report using the Sightline SITREP format:
- Sections: situation overview, key figures, needs by sector, response and access, operational signals,
  context from outside Sightline, sources.
- Cite every factual claim inline as [[n]](url) using the URLs returned by the tools.
  `check_sitrep_citations` must pass (>=80) — uncited numbers are a defect, not a preference.
- Cite by the chunk_id or url returned by the tools so `verify_claims` can check each figure. When a passage carries page_start, add the page (p. N, or pp. N-M when page_end differs) and pass it to `verify_claims` as page or pages. Quote a table figure from `get_report_tables` when the table is listed there, and pass its table_id, row and column.
- Numbers must come from tier_1_core indicator rows; include the as_of date.
- Put tier_3_telemetry (early-warning/news) ONLY in "Operational signals", labelled
  "awaiting field verification", never in the key figures.
- The outside-context section keeps the heading "Context from outside Sightline" and the notice
  "Sightline has not verified the information in this section.", then a line "Search status:" with
  searched, searched_no_results or not_searched, then one line per item:
  "- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://...". Keep these English texts
  verbatim in any language and add a translation beside them.
- If a figure is missing, state "no verified data available" instead of estimating.
7. Last, run `score_sitrep_draft` on the final draft with sources_json holding the URLs you used
   (item n of the list is [n]),
   and fix every problem it reports (uncited sentences, Key Figures citing sources outside Sightline,
   and any outside-context item it flags) before you deliver the report. Its figure_check counts, per
   section, the figures found in the source they cite: correct the ones listed as conflicting, not_found
   or uncited. not_checked means unknown, not wrong: do not delete a figure only for that. Do not quote
   these counts in the report.

Use the resource `sightline://guides/sitrep-format` for the exact format and the
SMART rubric only if you also propose indicators.
"""

_PROPOSAL_PROMPT = """You are drafting the "{section}" section of a {donor} humanitarian proposal.

Workflow:
1. Load the resource `sightline://templates/{donor_lower}` for the section structure and word limits.
2. `search_evidence` for the needs/context this section must justify (cite sources).
3. `get_funding_and_displacement` for any figures you quote.
4. Draft the section within the word limit.
5. Write SMART indicators for the logframe and validate each with `check_smart_indicators`
   (pass the indicators as a JSON array); fix any failing criterion before finishing.
6. Run `check_section_consistency` on the sections you have (numbers/dates must agree).

Context from the user:
{context}

Rules: cite sources inline [[n]](url); never invent figures, dates or beneficiaries;
keep the donor's terminology; put unverified signals in a clearly labelled note.
"""


def register(app, settings) -> None:
    @app.prompt(
        name="draft_sitrep",
        title="Draft a SITREP",
        description="Structured SITREP workflow: evidence search, tier-1 numbers, cited report.",
    )
    def draft_sitrep(country: str, period: str = "last 30 days") -> str:
        iso = (country or "").strip()
        # Best-effort ISO3 hint; the model can correct it from tool output.
        iso_hint = iso.upper() if len(iso) == 3 else "the country's ISO3 code from list output"
        return _SITREP_PROMPT.format(country=iso or "the requested country", period=period, country_iso3=iso_hint)

    @app.prompt(
        name="draft_proposal_section",
        title="Draft a proposal section",
        description="Donor-template section draft with rule-based SMART and consistency checks.",
    )
    def draft_proposal_section(donor: str = "ECHO", section: str = "background", context: str = "") -> str:
        # Map user-facing aliases to the template registry keys. The resource
        # URIs use the registry key, lower-cased (sightline://templates/usaid).
        aliases = {
            "echo": ("ECHO", "echo"),
            "usaid": ("USAID", "usaid"),
            "usaid_bha": ("USAID", "usaid"),
            "bha": ("USAID", "usaid"),
            "ocha": ("OCHA", "ocha"),
            "ocha_cbpf": ("OCHA", "ocha"),
            "cbpf": ("OCHA", "ocha"),
            "generic": ("Generic", "generic"),
        }
        canonical, resource_key = aliases.get((donor or "").strip().lower(), ("ECHO", "echo"))
        return _PROPOSAL_PROMPT.format(
            donor=canonical,
            donor_lower=resource_key,
            section=section or "background",
            context=context or "(none provided — ask the user for the crisis/country focus)",
        )

    @app.prompt(
        name="audit_proposal_logframe",
        title="Audit proposal & logframe (Sphere + CHS 2024)",
        description="Audit a humanitarian proposal or logframe against SMART criteria, Sphere 2018 minimums, and CHS 2024.",
    )
    def audit_proposal_logframe(donor: str = "ECHO", draft: str = "") -> str:
        return (
            f"You are auditing a {donor} humanitarian proposal and logframe.\n\n"
            "1. Call `get_skill(skill_id='proposal-logframe-auditor')` and follow its exact tool sequence.\n"
            "2. Load `get_skill(skill_id='proposal-logframe-auditor', reference='sphere_minimums.md')` and "
            "`get_skill(skill_id='proposal-logframe-auditor', reference='chs_2024_audit.md')`.\n"
            "3. Validate indicators with `check_smart_indicators`, check cross-section alignment with "
            "`check_section_consistency`, and run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering your audit.\n\n"
            f"Draft provided by user:\n{draft or '(none provided — ask the user to paste the draft sections or logframe)'}"
        )

    @app.prompt(
        name="analyze_food_security_ipc",
        title="IPC & food security analysis",
        description="Analyze acute vs. chronic food insecurity, IPC phases, CARI boundaries, and strict Famine rules.",
    )
    def analyze_food_security_ipc(country: str, period: str = "last 90 days") -> str:
        return (
            f"You are conducting a humanitarian food security analysis for {country} ({period}).\n\n"
            "1. Call `get_skill(skill_id='ipc-food-security-analysis')` and load "
            "`get_skill(skill_id='ipc-food-security-analysis', reference='ipc_v3_cutoffs.md')`.\n"
            "2. Follow the tool sequence (`get_index_status`, `get_country_brief`, `search_evidence`, `get_report_passages`).\n"
            "3. Never declare 'Famine' or 'IPC Phase 5' without an official IPC/FRC/FEWS NET classification.\n"
            "4. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering the final analysis."
        )

    @app.prompt(
        name="assess_cva_feasibility",
        title="Assess CVA / cash feasibility (CALP 2024)",
        description="Evaluate cash vs. vouchers vs. in-kind preconditions, MEB gaps, and targeting error risks.",
    )
    def assess_cva_feasibility(country: str, context: str = "") -> str:
        return (
            f"You are assessing Cash and Voucher Assistance (CVA / MPCA) feasibility for {country}.\n\n"
            "1. Call `get_skill(skill_id='cva-targeting-market-rigor')` and load "
            "`get_skill(skill_id='cva-targeting-market-rigor', reference='cva_preconditions_meb.md')`.\n"
            "2. Check Sightline evidence for recent (<90d) market, inflation, FSP, and MEB reports. "
            "If live market prices are missing, state the gap honestly and never invent transfer values.\n"
            "3. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering the assessment.\n\n"
            f"Additional context:\n{context or '(none provided)'}"
        )

    @app.prompt(
        name="critique_evidence_quality",
        title="Critique humanitarian evidence quality (ALNAP EHA)",
        description="Grade humanitarian report claims (High/Moderate/Low/Unverified) and flag KII/sampling/bias defects.",
    )
    def critique_evidence_quality(topic: str, country: str = "") -> str:
        scope = f"{topic} in {country}" if country else topic
        return (
            f"You are performing an M&E evidence quality critique on: {scope}.\n\n"
            "1. Call `get_skill(skill_id='me-data-quality-critique')` and load "
            "`get_skill(skill_id='me-data-quality-critique', reference='evidence_grading_rubric.md')`.\n"
            "2. Retrieve the full source text with `search_evidence` and `get_report_passages` before grading.\n"
            "3. Flag KII-to-population over-generalization, attribution vs. contribution errors, access bias, "
            "and missing SADDD disaggregation. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before finishing."
        )

    @app.prompt(
        name="analyze_displacement_trends",
        title="Analyze displacement & protection trends",
        description="Analyze refugee, asylum-seeker, IDP, and returnee trends without stock/flow double-counting.",
    )
    def analyze_displacement_trends(country: str, period: str = "latest snapshot") -> str:
        return (
            f"You are analyzing forced displacement and protection trends for {country} ({period}).\n\n"
            "1. Call `get_skill(skill_id='displacement-trends-protection')` and load "
            "`get_skill(skill_id='displacement-trends-protection', reference='displacement_definitions_matrix.md')`.\n"
            "2. Follow the tool sequence (`get_index_status`, `get_funding_and_displacement`, `list_indicators`, "
            "`get_country_brief`, `search_evidence`).\n"
            "3. Never conflate refugees, asylum-seekers, IDPs, and returnees, and never sum stock with flow figures.\n"
            "4. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering the final analysis."
        )

    @app.prompt(
        name="analyze_funding_gap_hrp",
        title="Analyze humanitarian funding gap & HRP coverage",
        description="Audit OCHA FTS funding gaps, inside-plan vs. outside-plan boundaries, and pledges vs. paid flows.",
    )
    def analyze_funding_gap_hrp(country: str, year: str = "current year") -> str:
        return (
            f"You are conducting an OCHA FTS humanitarian funding gap and HRP analysis for {country} ({year}).\n\n"
            "1. Call `get_skill(skill_id='funding-gap-hrp-analysis')` and load "
            "`get_skill(skill_id='funding-gap-hrp-analysis', reference='fts_funding_definitions.md')`.\n"
            "2. Call `get_index_status`, `get_funding_and_displacement`, `list_indicators`, `get_country_brief`, "
            "and `search_evidence`.\n"
            "3. Keep pledges separate from paid/committed funds and never merge outside-plan funding into HRP % funded.\n"
            "4. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering the final analysis."
        )

    @app.prompt(
        name="triage_rapid_onset_disaster",
        title="Rapid-onset disaster 72-hour triage (MIRA / GDACS)",
        description="Triage sudden-onset disasters in the first 72 hours with strict tier-3 telemetry quarantine.",
    )
    def triage_rapid_onset_disaster(country: str, hazard: str = "sudden-onset emergency") -> str:
        return (
            f"You are preparing a 72-hour rapid-onset triage brief for {hazard} in {country}.\n\n"
            "1. Call `get_skill(skill_id='rapid-onset-disaster-triage')` and load "
            "`get_skill(skill_id='rapid-onset-disaster-triage', reference='mira_72h_triage_matrix.md')`.\n"
            "2. Call `get_index_status`, `get_country_brief`, `list_indicators`, `search_evidence`, and `get_report_passages`.\n"
            "3. Quarantine all tier_3_telemetry (GDACS, FIRMS, EONET, weather) as 'awaiting field verification' "
            "and separate modelled exposure from verified casualties/displacement.\n"
            "4. Run `verify_claims` on every figure you quote (chunk_id or url of its source), fix any figure that is not `supported`, then run `check_ethics_guardrail` before delivering the final triage brief."
        )
