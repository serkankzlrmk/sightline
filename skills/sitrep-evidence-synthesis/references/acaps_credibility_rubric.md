# ACAPS Secondary Data Review — Claim Credibility & Blind-Spot Rubric

Use this rubric when classifying claims from ReliefWeb, HDX, news, or partner updates in a SITREP.

## 1. Three-Level Claim Classification

| Level | Criteria | How to Report in Sightline |
|---|---|---|
| **Verified / Triangulated** | Corroborated by >= 2 independent credible sources (e.g., OCHA + IOM DTM, or WHO + MoH surveillance) with transparent collection date and geography. | May appear in **Key Figures** and **Situation Overview** with inline citation `[[n]](url)` and `as_of` date. |
| **Single-Source** | Reported by 1 credible institutional or operational source without independent corroboration, or based on rapid key-informant interviews (KIIs). | State explicitly *"According to [Source] (as of [date])..."* and note single-source / KII limitation; do not present as consensus. |
| **Unreliable / Unverified Telemetry** | Unsourced social media, unnamed local reports, outdated (>90 days) projections without refresh, or automated early-warning feeds (`tier_3_telemetry`). | Exclude from **Key Figures**. Place only in **Operational Signals** labelled *"awaiting field verification"*. |

## 2. Reconciling Conflicting Figures

When two credible sources disagree on displacement, casualties, or needs:
1. Check **collection date** (more recent assessment may reflect new movement).
2. Check **geographic & population scope** (Admin-1 vs. national; IDPs only vs. IDPs + returnees).
3. Check **methodology** (household registration vs. KII estimate vs. satellite modeling).
4. Report the most authoritative `tier_1_core` figure and state the discrepancy transparently in one sentence. Never average conflicting estimates.

## 3. Mandatory Blind-Spot Flagging

Always flag in **Information Gaps & Access Blind Spots** when any of these occur:
- No indexed report or indicator updated within the last **90 days**.
- Active conflict, flooding, or bureaucratic denial prevents assessments in named Admin-1/Admin-2 areas.
- Key disaggregations (sex, age, disability, displacement status) are absent from secondary sources.
