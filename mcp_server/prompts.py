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

Follow this workflow with the Sightline tools:
1. `search_evidence` — 2-3 queries covering the country and period (situation, needs, response).
2. `get_funding_and_displacement` — fetch numbers for {country_iso3}.
3. `get_country_brief` — country orientation (if available).
4. Only if indexed evidence is insufficient: say so explicitly; do not invent data.

Then write the report using the Sightline SITREP format:
- Sections: situation overview, key figures, needs by sector, response and access, operational signals, sources.
- Cite every factual claim inline as [[n]](url) using the URLs returned by the tools.
- Numbers must come from tier_1_core indicator rows; include the as_of date.
- Put tier_3_telemetry (early-warning/news) ONLY in "Operational signals", labelled
  "awaiting field verification", never in the key figures.
- If a figure is missing, state "no verified data available" instead of estimating.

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
