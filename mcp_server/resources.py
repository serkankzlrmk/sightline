"""
mcp_server.resources — read-only knowledge the user's model can load directly.

Spec §7: shift work to the user's LLM. Resources are cacheable documents:
donor templates (from the existing rule-based template registry), the SITREP
format guide and the SMART rubric used by the deterministic checker.

Nothing here is generated per request; content is static or derived from local
configuration, so a resource read costs Sightline nothing beyond I/O.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

SITREP_FORMAT_GUIDE = """# Sightline SITREP format

Write the report with these sections, in this order. Keep the analyst voice:
short declarative sentences, no marketing tone, no speculation presented as fact.

1. **Situation overview** — what changed since the previous report, in 3-6 sentences.
2. **Key figures** — displacement, affected population, funding (funded/required),
   with the as-of date and the source name next to every number.
3. **Needs by sector** — WASH, health, food security, shelter, protection. State the
   evidence, not just the need.
4. **Response and access** — who is doing what, where access is constrained.
5. **Operational signals** — early-warning or unverified reports. Always label the
   block "awaiting field verification" and never mix these numbers into section 2.
6. **Context from outside Sightline** — always required, even when nothing was searched.
   Use this heading and notice exactly as written. The first sample is for a section where
   no search was made; the second is for a search that listed one item:

   ```
   ## Context from outside Sightline
   Sightline has not verified the information in this section.
   Search status: not_searched
   ```

   ```
   ## Context from outside Sightline
   Sightline has not verified the information in this section.
   Search status: searched
   - Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://...
   ```

   The status line has three values: `searched` (you searched and the items below
   are listed), `searched_no_results` (you searched and found nothing usable; no items)
   or `not_searched` (no search was made; no items). Each item is one line in the
   format shown, with a publication date and a URL. Web material goes only in this
   section, never in Key Figures.
   The English heading, notice, status line and item labels stay verbatim in every
   language; add any translation beside them, not in place of them.
7. **Sources** — full URLs with publication dates.

## Citation rules

- Every factual claim carries an inline citation: `[[n]](url)`.
- Numbers must come from the indicator tools (tier_1_core only). Tier_3 telemetry
  stays in section 5.
- Never invent a source, a URL, a date or a figure. If the evidence is missing, say
  "no verified data available for <indicator> as of <date>".
- Prefer the most recent source; state the publication date when sources disagree.
"""

SMART_RUBRIC = """# SMART indicator rubric (rule-based checks used by check_smart_indicators)

An indicator passes only if all five criteria hold:

- **Specific** — names a concrete quantity or measurable condition
  (e.g. "500 households with access to safe water", not "improve WASH").
- **Measurable** — has both a baseline and a target, or an explicit percentage.
- **Achievable** — the target magnitude is plausible against the baseline
  (more than ~20x or less than 5% of baseline needs a justification or phasing).
- **Relevant** — ties to an assessed need or a stated result (outcome/impact).
- **Time-bound** — states a period or deadline (months, quarters, "by <date>").

Typical failures and fixes:
| Failure | Fix |
|---|---|
| No baseline | Add the pre-intervention value (or "0" if genuinely zero) |
| Vague verb only | Add the count/percentage and the population group |
| Target looks impossible | Split into phases or justify capacity |
| No timeframe | Add "within 6 months of project start" |

This rubric is the same logic the tool applies, so a passing draft here will pass
the tool. Judgement about wording quality belongs to the drafting model.
"""


def _load_donor_templates() -> dict:
    try:
        from agent.donor_templates import DONOR_TEMPLATES

        return DONOR_TEMPLATES
    except Exception as exc:  # noqa: BLE001 — resources must never break startup
        logger.warning("MCP: donor templates unavailable for resources: %s", exc)
        return {}


def register(app, settings) -> None:
    @app.resource(
        "sightline://guides/sitrep-format",
        name="SITREP format guide",
        description="Sightline's SITREP section structure and citation rules.",
        mime_type="text/markdown",
    )
    def sitrep_format_guide() -> str:
        return SITREP_FORMAT_GUIDE

    @app.resource(
        "sightline://guides/smart-rubric",
        name="SMART indicator rubric",
        description="The rule-based rubric used by check_smart_indicators.",
        mime_type="text/markdown",
    )
    def smart_rubric() -> str:
        return SMART_RUBRIC

    templates = _load_donor_templates()
    for donor_key, template in templates.items():
        # Register a resource per donor so a model can load the structure before
        # drafting. Content is the same data get_proposal_template returns.
        def _make(donor=donor_key, data=template):
            def resource() -> str:
                return json.dumps(
                    {
                        "donor": donor,
                        "name": data.get("name"),
                        "full_name": data.get("full_name"),
                        "sections": data.get("sections", []),
                        "budget_categories": data.get("budget_categories", []),
                    },
                    ensure_ascii=False,
                    indent=2,
                )

            return resource

        try:
            app.resource(
                f"sightline://templates/{donor_key.lower()}",
                name=f"{template.get('name') or donor_key} template",
                description=("Donor proposal structure and word limits (rule-based template data)."),
                mime_type="application/json",
            )(_make())
        except Exception as exc:  # noqa: BLE001
            logger.warning("MCP: could not register template resource %s: %s", donor_key, exc)

    # Always-on ethics guardrail + progressive-disclosure humanitarian skills.
    try:
        from skills import ETHICS_GUARDRAIL_PROMPT
        from skills import get_skill as _get_skill
        from skills import list_skills as _list_skills

        @app.resource(
            "sightline://guides/ethics-guardrail",
            name="Humanitarian ethics & Do No Harm guardrail",
            description="Always-on Do No Harm, PII/coordinate protection, famine terminology and neutrality rules.",
            mime_type="text/markdown",
        )
        def ethics_guardrail_guide() -> str:
            return ETHICS_GUARDRAIL_PROMPT

        for item in _list_skills():
            sid = item["id"]

            def _make_skill(skill_id=sid):
                def _resource() -> str:
                    loaded = _get_skill(skill_id)
                    return loaded["instructions"] if loaded else ""

                return _resource

            app.resource(
                f"sightline://skills/{sid}",
                name=item["title"],
                description=item["when_to_use"] or f"Sightline humanitarian skill: {sid}",
                mime_type="text/markdown",
            )(_make_skill())
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP: could not register skill resources: %s", exc)
