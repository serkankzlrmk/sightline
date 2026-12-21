---
id: rapid-onset-disaster-triage
title: Rapid-Onset Disaster & 72-Hour Triage
domain: emergency-triage
when_to_use: Triaging sudden-onset natural disasters (earthquakes, floods, cyclones, wildfires) or acute escalation flashes in the first 72 hours using MIRA, GDACS, IFRC GO, and early-warning telemetry.
standards:
  - IASC Multi-Cluster/Sector Initial Rapid Assessment (MIRA) Guidance
  - GDACS Global Disaster Alert and Coordination System Protocol
  - IFRC Emergency Needs Assessment & DREF 72-Hour Triage Standards
  - UNOSAT Satellite Damage Assessment Verification Boundaries
required_tools:
  - get_index_status
  - get_country_brief
  - list_indicators
  - search_evidence
  - get_report
  - get_report_passages
  - verify_claims
  - check_ethics_guardrail
---

# Rapid-Onset Disaster & 72-Hour Triage (MIRA / GDACS / IFRC)

Use this workflow during sudden-onset emergencies (earthquakes, flash floods, tropical cyclones, wildfires, or acute displacement flashes) when field verification is incomplete and satellite/telemetry signals dominate early reporting.

## 1. Mandatory Tool Sequence

1. **Verify freshness:** Call `get_index_status` to check how recently reports and telemetry indicators were ingested.
2. **Pull country baseline & live signals:** Call `get_country_brief` and `list_indicators` (checking both `tier_1_core` baselines and `tier_3_telemetry` alerts such as GDACS, FIRMS, EONET, weather, and IFRC GO).
3. **Pull flash updates & rapid reports:** Call `search_evidence` for `"Flash Update"`, `"DREF"`, `"GDACS"`, `"MIRA"`, `"earthquake"`, `"flood"`, `"cyclone"`, or `"rapid assessment"`, and read key reports with `get_report_passages`.
4. **Load 72-hour triage matrix on demand:** Call `get_skill("rapid-onset-disaster-triage", reference="mira_72h_triage_matrix.md")` (or `load_humanitarian_skill` in Chat) before prioritizing sectors or interpreting GDACS alert tiers.
5. **Run ethics check:** Call `verify_claims` on each figure you quote (each must be `supported`), then `check_ethics_guardrail` before delivering the final triage brief.

## 2. Non-Negotiable Methodological Rules

### A. Strict Tier-3 Telemetry Quarantine
- Satellite/sensor feeds (GDACS alert scores, NASA FIRMS thermal anomalies, EONET events, weather models, unverified news flashes) are **tier_3_telemetry**.
- **Mandatory label:** Always present telemetry in a dedicated block labeled **"Live operational signals — awaiting field verification"** and NEVER merge modelled exposed population into verified casualty or displaced totals.

### B. Separate the 4 Impact Funnel Stages
Never conflate these four numbers:
1. **Modelled Exposed Population** (e.g., GDACS/PAGER population inside shaking or flood footprint) — *not* affected or displaced.
2. **Initial Affected Estimate** (civil defense / OCHA Flash Update / Red Cross preliminary count).
3. **Confirmed Displaced / Casualties** (verified by local authorities, health facilities, or joint assessment).
4. **People in Immediate Need** (requires multi-sector triage; do not equate 100% of exposed population with PiN).

### C. MIRA 72-Hour Priority Sequence
Structure rapid triage in strict operational order:
1. **Life-saving priorities (0–72h):** Search & rescue, trauma/emergency health, safe drinking water (Sphere minimum 7.5–15 L/p/d), emergency shelter/NFIs, protection of unaccompanied children.
2. **Access & critical lifelines:** Road/bridge cuts, airport/port status, power/telecoms outages, hospital functionality.
3. **Secondary hazard cascade:** Aftershocks, landslides, dam/river surge, acute watery diarrhea (AWD)/cholera risk, winterization/heat exposure.
4. **Unassessed & cut-off pockets:** Explicitly list Admin-2 districts with communications blackouts or blocked roads so the epicenter does not mask rural needs.

### D. Coordinate Safety Distinction
- Publishing **hazard coordinates** (earthquake epicenter, storm track, wildfire polygon) is permitted and useful.
- Publishing **pinpoint coordinates of evacuation shelters, IDP camps, clinics, or vulnerable groups** is forbidden — report humanitarian sites at Admin-1/Admin-2 level only.

## 3. Required Output Structure

1. **Event & Verification Status Banner:** Hazard type, event timestamp, GDACS/IFRC alert level, data cutoff, and explicit telemetry vs. field-verified status.
2. **Impact Funnel Table:** Modelled Exposed vs. Preliminary Affected vs. Verified Displaced/Casualties (with source and timestamp per cell).
3. **72-Hour Triage Priorities:** Life-saving needs, access/lifelines, secondary hazard risks, and cut-off/unassessed areas with inline citations `[[n]](url)`.
4. **Live Operational Signals (Awaiting Field Verification):** Quarantined `tier_3_telemetry` block.
5. **Sources:** Full URLs and publication timestamps.
