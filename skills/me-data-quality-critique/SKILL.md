---
id: me-data-quality-critique
title: M&E & Humanitarian Evidence Quality Critique
domain: me-and-evidence-quality
when_to_use: Auditing the methodological rigor, sampling validity, bias, or causality claims of humanitarian assessments, evaluations, or secondary reports.
standards:
  - ALNAP Evaluation of Humanitarian Action (EHA) Guide
  - OCHA Centre for Humanitarian Data — Data Responsibility Guidelines (2025)
  - ACAPS Qualitative & Quantitative Needs Assessment Techniques
required_tools:
  - get_index_status
  - search_evidence
  - get_report
  - get_report_passages
  - verify_claims
  - check_ethics_guardrail
---

# M&E & Humanitarian Evidence Quality Critique (ALNAP EHA + OCHA 2025)

Use this workflow whenever critically appraising humanitarian reports, survey findings, needs assessments, or evaluation claims. Never treat convenience samples or key-informant interviews (KIIs) as statistically representative population estimates.

## 1. Mandatory Tool Sequence

1. **Retrieve primary report text:** Call `search_evidence` and `get_report_passages` to inspect the actual methodology, sample size, dates, and geographic coverage of the cited document (do not judge from a snippet alone).
2. **Load grading rubric on demand:** Call `get_skill("me-data-quality-critique", reference="evidence_grading_rubric.md")` to attach an explicit 4-tier evidence grade (`High` / `Moderate` / `Low` / `Unverified`) to each major claim.
3. **Run ethics & data responsibility check:** Call `check_ethics_guardrail` before delivering the critique.
4. **Confirm quoted figures:** Call `verify_claims` on the figures being critiqued to confirm the cited source contains them before grading.

## 2. Mandatory Methodological Red Flags (ALNAP EHA)

Always audit retrieved claims for these five chronic humanitarian data defects:
1. **Conflating KIIs / Purposive Samples with Representative Surveys:** Flag any statement like *"70% of respondents reported..."* when the underlying method is key-informant interviews, focus groups, or convenience sampling. Never generalize non-probability samples to the whole district or country.
2. **Missing Methodology Metadata:** If sample size (`n`), data collection dates, weighting, or geographic scope are missing, attach an explicit methodological caveat beside the figure.
3. **Attribution vs. Contribution Error:** Flag causal impact claims (*"Program X reduced malnutrition by 30%"*) that lack a baseline, comparison group, or counterfactual — recommend reframing as **contribution** unless rigorous evaluation evidence exists.
4. **Access & Survivorship Bias:** Check whether data was collected only in accessible urban centers, secure camps, or among aid recipients while hard-to-reach populations were omitted.
5. **Disaggregation & Data Responsibility Gaps (OCHA 2025):** Flag missing disaggregation by **sex, age, and disability (SADDD)** and check that data minimization / non-disclosure protections are respected.

## 3. Required Output Structure

1. **Evidence Quality Summary Table:** Claim, Source & Date `[[n]](url)`, Method/Sample, Evidence Grade (`High` / `Moderate` / `Low` / `Unverified`), and Key Caveat.
2. **Methodological Red Flags Identified:** Specific sampling, bias, causality, or recency defects found in the source text.
3. **Safe Analytical Framing:** Rewritten, defensible phrasing for decision-makers that preserves accuracy without overstating certainty.
