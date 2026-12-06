---
id: displacement-trends-protection
title: Displacement Trends & Protection Analysis
domain: displacement-protection
when_to_use: Analyzing refugee, asylum-seeker, IDP, stateless, or returnee trends, displacement drivers, or protection risks using UNHCR, IDMC, and IOM DTM data.
standards:
  - EGRISS International Recommendations on Refugee Statistics (IRRS)
  - EGRISS International Recommendations on IDP Statistics (IRIS)
  - UNHCR 1951 Refugee Convention & Protection Data Standards
  - IDMC Global Report on Internal Displacement (GRID) Methodology
  - IOM Displacement Tracking Matrix (DTM) Methodological Framework
required_tools:
  - get_index_status
  - get_country_brief
  - get_funding_and_displacement
  - list_indicators
  - search_evidence
  - check_ethics_guardrail
---

# Displacement Trends & Protection Analysis (UNHCR / IDMC / IOM DTM)

Use this workflow whenever quantifying forced displacement, comparing cross-border vs. internal displacement, or assessing protection risks. Conflating legal categories or summing stock and flow figures invalidates humanitarian planning.

## 1. Mandatory Tool Sequence

1. **Verify freshness:** Call `get_index_status` first to confirm corpus and indicator snapshot dates.
2. **Pull authoritative displacement indicators:** Call `get_funding_and_displacement` and `list_indicators` (filtering for `tier_1_core` UNHCR, IDMC, and IOM DTM series) plus `get_country_brief`.
3. **Pull qualitative protection & driver context:** Call `search_evidence` for recent protection monitoring, access constraints, secondary displacement, and return conditions.
4. **Load statistical definitions on demand:** Call `get_skill("displacement-trends-protection", reference="displacement_definitions_matrix.md")` (or `load_humanitarian_skill` in Chat) before reconciling UNHCR, IDMC, and DTM numbers.
5. **Run ethics check:** Always call `check_ethics_guardrail` before delivering the final analysis.

## 2. Non-Negotiable Methodological Rules

### A. Never Conflate Legal & Population Categories
- Keep **Refugees** (crossed an international border; UNHCR mandate), **Asylum-Seekers** (pending determination), **IDPs** (displaced inside their own country; national responsibility + IOM DTM / IDMC / UNHCR tracking), **Stateless persons**, and **Returnees** strictly separated.
- Always specify **directionality**: distinguish *refugees hosted in Country X* (country of asylum) from *refugees originating from Country X* (country of origin).

### B. Never Sum Stock with Flow (Double-Counting Rule)
- **Stock** = total number of displaced individuals living in displacement at a specific date (e.g., UNHCR year-end refugees, DTM round snapshot of IDPs).
- **Flow (Internal Displacements / New Arrivals)** = cumulative movement *events* recorded over a period (e.g., IDMC annual internal displacements). One person displaced three times in a year counts as **3 flows** but **1 stock**.
- **Forbidden:** Never add IDMC annual flow counts to DTM/UNHCR stock totals, and never add IDP counts from different DTM rounds without reconciling overlap or returnees.

### C. Separate Conflict vs. Disaster Drivers
- State whether displacement figures reflect **conflict/violence**, **sudden-onset/slow-onset disasters**, or **combined drivers** (IDMC reports these separately). Never attribute disaster evacuations to conflict or vice versa.

### D. Protection & Do No Harm Boundaries
- Never publish exact GPS coordinates or street-level locations of active IDP settlements, refugee camps, transit sites, women's safe spaces, or unregistered border crossings. Report at Admin-1 / Admin-2 level only.
- Flag missing **SADDD** (Sex, Age, Disability Disaggregated Data) and unassessed/hard-to-reach populations as explicit coverage gaps.

## 3. Required Output Structure

1. **Data Scope & Freshness Banner:** Source agency (UNHCR / IDMC / IOM DTM), reference date, stock vs. flow type, and geographic coverage limits.
2. **Disaggregated Displacement Table:** Separate rows for Refugees (origin vs. asylum), Asylum-Seekers, IDPs (conflict vs. disaster), and Returnees — each with source, date, and metric type (`Stock` or `Flow`).
3. **Drivers, Protection Risks & Access Constraints:** Secondary displacement, camp congestion, refoulement/eviction risks, and hard-to-reach blind spots with inline citations `[[n]](url)`.
4. **Methodology Caveats & Sources:** Reconciliation notes and full source URLs with dates.
