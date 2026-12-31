---
id: sitrep-evidence-synthesis
title: Situation Report (SITREP) Evidence Synthesis
domain: situational-analysis
when_to_use: Drafting or auditing a humanitarian Situation Report (SITREP), crisis update, or needs overview from Sightline evidence.
standards:
  - IASC JIAF 2.0 Technical Manual
  - ACAPS Secondary Data Review Technical Brief
  - OCHA Situation Report Standards
required_tools:
  - get_index_status
  - get_country_brief
  - get_funding_and_displacement
  - search_evidence
  - get_report
  - get_report_passages
  - build_sitrep_bundle
  - check_sitrep_citations
  - verify_claims
  - add_external_context
  - check_ethics_guardrail
  - score_sitrep_draft
---

# SITREP Evidence Synthesis (JIAF 2.0 + ACAPS SDR)

Use this workflow whenever drafting a humanitarian Situation Report, flash update, or multi-sector needs overview. Never write a single figure from memory before running the tool sequence below.

## 1. Mandatory Tool Sequence

1. **Check corpus freshness first:** Call `get_index_status` (or inspect `as_of` dates in `build_sitrep_bundle`) to verify how recent the indexed reports and indicators are.
2. **Pull baseline & quantitative indicators:** Call `get_country_brief` and `get_funding_and_displacement` (or `build_sitrep_bundle` for a full SITREP draft).
3. **Fill sector & sub-national gaps:** Call `search_evidence` and `get_report_passages` for each sector (WASH, Health, Food Security, Shelter, Protection, Access) that lacks recent evidence. In a bundle, `evidence_coverage` rates the evidence held per topic by fixed rules: start with topics rated `weak` or `none`, and if they stay thin say in that section that Sightline's evidence is limited. It rates evidence, not severity; do not quote its counts.
4. **Audit citations & ethics before delivering:** Run `check_sitrep_citations` (must score >= 80), then `verify_claims` on every Key Figure (each figure cited to Sightline must be `supported`; a `context_conflict` figure is not supported, so check its row; `outside_corpus` is expected for URLs outside Sightline: not checked, neither supported nor false; the URL of an indicator Sightline stores (such as an OCHA FTS or IDMC page it returned) gives `citation_not_found` with a reason, and that alone is not a reason to remove its figure: check it with `get_funding_and_displacement` or `list_indicators`; read the excerpt to confirm it is the right row and population), and `check_ethics_guardrail` (must return `risk_level: "clear"`), then `score_sitrep_draft` on the final draft (structure, citations and the outside-context section; it must pass). Its `figure_check` counts, per section, the figures found in the source they cite: correct those listed as `conflicting`, `not_found` or `uncited`; `not_checked` means unknown, not wrong.

## 2. Non-Negotiable JIAF 2.0 & ACAPS Rules

### A. Never Sum Sectoral People in Need (PiN) Directly (JIAF 2.0)
- Individuals in crises experience **overlapping multisectoral needs** (e.g., the same household needs food, WASH, and shelter). Summing sectoral PiN figures directly causes severe double-counting and is strictly forbidden.
- When only secondary sectoral reports exist and no official JIAF 2.0 / HNO intersectoral PiN is published:
  1. Report each sector's PiN separately with its exact source and `as_of` date.
  2. Explicitly explain that sectoral figures overlap and cannot be summed.
  3. Quote an intersectoral PiN **only** if an official OCHA / JIAF 2.0 / HNO document in Sightline provides it.

### B. 90-Day Recency & Hard-to-Reach Blind-Spot Callout (ACAPS SDR)
- If the newest core indicator or report for the country is **older than 90 days**, or if specific sub-national regions (Admin-1/Admin-2) are inaccessible or absent from retrieved reports, place a visible **Information Gaps & Access Blind Spots** block at the top of the report before Key Figures.
- Never silently omit unassessed or hard-to-reach areas; name them explicitly as coverage gaps.

### C. Source Credibility & Conflicting Figures
- Load `references/acaps_credibility_rubric.md` when reconciling conflicting displacement, casualty, or needs numbers across agencies.
- Never silently average or merge conflicting figures (e.g., IOM DTM vs. government vs. local NGO). Present the primary `tier_1_core` figure first with its date, and note the divergence and methodology difference in one sentence.
- Keep `tier_3_telemetry` (early-warning alerts, unverified news) strictly inside **Operational signals**, labelled *"awaiting field verification"* — never mix them into Key Figures.

## 3. Required Output Structure

1. **Information Gaps & Access Blind Spots** *(mandatory whenever data > 90 days old or sub-national coverage is incomplete)*
2. **Situation Overview** (3–6 factual, neutral sentences on what changed since the last update)
3. **Key Figures** (`tier_1_core` only; every number paired with source name, `as_of` date, and inline `[[n]](url)`)
4. **Needs by Sector** (evidence-backed; no summed sectoral PiN)
5. **Response & Humanitarian Access** (operational presence, access constraints, funding gap)
6. **Operational Signals** (`tier_3_telemetry` only — explicitly labelled *"awaiting field verification"*)
7. **Context from outside Sightline** (always required, even when nothing was searched; heading `## Context from outside Sightline`, the notice "Sightline has not verified the information in this section.", a line `Search status: searched`, `searched_no_results` or `not_searched`, then one line per item: `- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://...`; keep these English texts verbatim, with any translation beside them)
8. **Sources** (numbered list with full URLs and publication dates; when a cited passage carries `page_start`, add its page as `p. N`, or `pp. N-M` when `page_end` differs)

## 4. Outside Context

1. Use Sightline first for humanitarian figures and reports. Then check `coverage_gaps` in the bundle. If the user has not restricted sources and web search is available, search only for those gaps.
2. Open the page before you cite it. Do not cite search extracts as pages you have read. Prefer primary sources over news reports: the publishing agency, the government or the data owner.
3. Put web findings only in "Context from outside Sightline", never in Key Figures.
4. Never overwrite a Sightline figure with a web figure. If they differ, show both, each with its date.
5. Attribute claims made by conflict parties to the party that made them.
6. If no search was done, say so with the status line `Search status: not_searched`. An honest `not_searched` section passes the gate; the section itself is always required, even when nothing was searched.
7. When you call `score_sitrep_draft`, pass `sources_json` with the URLs in the order of your Sources list: item n of the list is [n].
8. Build the section with `add_external_context` from the pages you opened: pass each finding as an item (claim, url, publisher, published_at, read_as, party_claim, conflicts_with_sightline) and use the returned section, sources and next citation number. It neither fetches nor verifies the findings; `read_as` is your own statement about how you read them.
