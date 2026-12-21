---
id: ipc-food-security-analysis
title: IPC & Food Security Rigor Analysis
domain: food-security
when_to_use: Analyzing acute or chronic food insecurity, IPC phases, famine risk, malnutrition (GAM), or WFP CARI assessments from Sightline evidence.
standards:
  - IPC Technical Manual Version 3.1
  - WFP CARI Technical Guidance (2021) & Tulane/WFP CARI-IPC Alignment Study (2025)
  - FEWS NET Food Security Classification Protocol
required_tools:
  - get_index_status
  - get_country_brief
  - search_evidence
  - get_report
  - get_report_passages
  - verify_claims
  - check_ethics_guardrail
---

# IPC & Food Security Rigor Analysis (IPC v3.1 + WFP CARI)

Use this workflow whenever interpreting food security reports, nutrition surveys, or famine warnings. Loose terminology in food security analysis is a high-severity defect.

## 1. Mandatory Tool Sequence

1. **Verify recency:** Call `get_index_status` to check corpus freshness.
2. **Pull country context & reports:** Call `get_country_brief`, then `search_evidence` specifically for `"IPC"`, `"FEWS NET"`, `"CARI"`, `"GAM"`, `"acute food insecurity"`, and `"nutrition"` in the target country, and inspect full details with `get_report_passages`.
3. **Load quantitative cutoffs on demand:** Call `get_skill("ipc-food-security-analysis", reference="ipc_v3_cutoffs.md")` (or `load_humanitarian_skill` in Chat) before interpreting FCS, rCSI, HHS, FIES, GAM, or CDR thresholds.
4. **Run ethics check:** Call `verify_claims` on each figure you quote (each must be `supported`), then `check_ethics_guardrail` before delivering the final output.

## 2. Non-Negotiable Methodological Rules

### A. Strict "Famine" (IPC Phase 5) Prohibition
- **Never** declare "Famine" or "IPC Phase 5" unless an official **IPC**, **Famine Review Committee (FRC)**, or **FEWS NET** document retrieved from Sightline explicitly publishes that classification with its exact **date** and **geographic unit** (Admin-2 / camp / district).
- Distinguishing **IPC Phase 5 (Catastrophe — household level)** from **IPC Phase 5 (Famine — area level)** is mandatory: households in Catastrophe can exist in an area classified as Phase 3 or Phase 4. Area Famine requires convergence of evidence across all three outcomes (food consumption, acute malnutrition >= 30% GAM WHZ, and crude death rate >= 2/10,000/day).
- If no official IPC/FRC/FEWS NET classification exists in Sightline, write: *"No official IPC or FEWS NET classification is present in indexed Sightline reports as of [date]."*

### B. Acute vs. Chronic Food Insecurity
- Never conflate **Acute Food Insecurity** (short-term shock-driven threat to lives/livelihoods, e.g., IPC AFI Phases 1–5) with **Chronic Food Insecurity** (persistent structural poverty/stunting, IPC CFI Levels 1–4). State which scale each cited figure belongs to.

### C. WFP CARI vs. IPC Boundary
- **WFP CARI** is an algorithmic household-level classification derived from a single survey (FCS/rCSI + livelihood coping + economic capacity).
- **IPC** is an area-level multi-agency technical consensus synthesizing multiple indicators and contributing factors.
- Never equate CARI "severely food insecure" percentages directly with IPC Phase 4/5 populations. When only CARI survey data is available, explicitly caveat that CARI reflects household survey snapshots and may diverge from official IPC area classifications.

## 3. Required Output Structure

1. **Classification Status Banner:** Official IPC / FEWS NET phase, publication date, projection window, and geographic scope (or explicit *"No official IPC classification indexed"* notice).
2. **Outcome Evidence Summary:** Food consumption (FCS/rCSI/HHS/FIES), acute malnutrition (GAM/SAM), and mortality (CDR/U5DR) — each cited inline `[[n]](url)` with collection date.
3. **Methodology & Caveats:** Acute vs. chronic distinction, CARI vs. IPC caveats, and access/sampling blind spots.
4. **Sources:** Full URLs and dates.
