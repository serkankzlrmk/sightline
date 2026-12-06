---
id: funding-gap-hrp-analysis
title: Humanitarian Funding Gap & HRP Analysis
domain: humanitarian-financing
when_to_use: Analyzing humanitarian appeal funding gaps, OCHA FTS flows, HRP/HNRP coverage ratios, donor pledges vs. disbursements, or sectoral funding imbalances.
standards:
  - OCHA Financial Tracking Service (FTS) Reporting Guidelines
  - IASC Humanitarian Programme Cycle (HPC) & HNRP Standards
  - Grand Bargain Quality Funding & Localization Commitments
required_tools:
  - get_index_status
  - get_country_brief
  - get_funding_and_displacement
  - list_indicators
  - search_evidence
  - check_ethics_guardrail
---

# Humanitarian Funding Gap & HRP Analysis (OCHA FTS / HPC)

Use this workflow whenever analyzing humanitarian funding levels, appeal shortfalls, donor contributions, or cluster/sector financing gaps. Mixing pledges with paid funds or inside-plan with outside-plan flows systematically distorts funding coverage.

## 1. Mandatory Tool Sequence

1. **Verify snapshot freshness:** Call `get_index_status` first to establish the exact data cutoff date.
2. **Pull authoritative funding data:** Call `get_funding_and_displacement` and `list_indicators` (OCHA FTS `tier_1_core` series) plus `get_country_brief`.
3. **Pull operational impact of funding gaps:** Call `search_evidence` for recent HNRP/HRP revisions, ration cuts, cluster pipeline breaks, or CERF/CBPF allocations.
4. **Load FTS definitions on demand:** Call `get_skill("funding-gap-hrp-analysis", reference="fts_funding_definitions.md")` (or `load_humanitarian_skill` in Chat) before computing coverage ratios or comparing years.
5. **Run ethics check:** Always call `check_ethics_guardrail` before delivering the final analysis.

## 2. Non-Negotiable Methodological Rules

### A. Never Conflate Pledges, Commitments, and Paid Funding
- **Pledge:** Non-binding public announcement of intent to fund. **Never** include unpaid pledges in the official "% funded" ratio unless explicitly presented as a separate *"if all pledges materialize"* sensitivity line.
- **Commitment:** Legally binding grant agreement or contract.
- **Paid / Disbursed:** Actual cash transferred. OCHA FTS headline "% funded" combines **Commitments + Paid** (excluding pledges). State this explicitly.

### B. Separate Inside-Plan (HNRP / Flash Appeal) vs. Outside-Plan Funding
- **Inside-Plan Funding** counts ONLY contributions aligned to the active HNRP, HRP, RRP, or Flash Appeal.
- **Outside-Plan Funding** includes bilateral aid, Red Cross/Red Crescent flows, and non-appeal NGO grants.
- **Forbidden:** Never divide *(Inside-Plan + Outside-Plan)* by *HNRP Requirements* — doing so artificially inflates the appeal coverage percentage.

### C. Fair Year-over-Year & Per-Capita Comparisons
- Always report **Funding Required (USD)**, **Funding Received (USD)**, **Unmet Gap (USD)**, and **% Funded** together with the exact **FTS as-of date** (`as of YYYY-MM-DD`).
- When comparing across years, check whether the appeal requirement or targeted population changed (e.g., mid-year appeal revision) and compute **USD per targeted person** when both figures are verified.
- Note **FTS voluntary reporting lag**: funding to local/national NGOs, private foundations, and non-traditional donors is frequently under-reported or delayed on FTS.

### D. Highlight Sectoral Imbalances
- Headline appeal coverage masks severe cluster disparities. Whenever cluster data is available, contrast well-funded clusters (often Food Security / Logistics) against chronically underfunded clusters (frequently Protection, GBV, WASH, Shelter, Education).

## 3. Required Output Structure

1. **FTS Snapshot Banner:** Appeal name, year, FTS as-of date, inside-plan vs. outside-plan scope, and reporting-lag caveat.
2. **Headline Funding Summary Table:** Required (USD), Funded inside-plan (Commitments + Paid), Unmet Gap (USD), % Funded, Pledges (separate row), and Outside-Plan funding (separate row).
3. **Sectoral & Operational Impact Analysis:** Underfunded clusters, documented service/ration cuts, and per-targeted-person trends with inline citations `[[n]](url)`.
4. **Methodology Caveats & Sources:** Full URLs and dates.
