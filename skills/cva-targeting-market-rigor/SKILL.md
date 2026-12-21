---
id: cva-targeting-market-rigor
title: Cash & Voucher Assistance (CVA) Targeting & Market Rigor
domain: cash-and-markets
when_to_use: Evaluating or designing Cash and Voucher Assistance (CVA), Multipurpose Cash (MPCA), modality selection (cash vs. vouchers vs. in-kind), targeting, or transfer values (MEB).
standards:
  - CALP Network CVA Minimum Standards (2024)
  - CALP / Plan CVA Programming Guidelines (2021)
  - ICRC / IFRC Cash in Emergencies Toolkit
required_tools:
  - get_index_status
  - get_country_brief
  - get_funding_and_displacement
  - list_indicators
  - search_evidence
  - get_report
  - get_report_passages
  - verify_claims
  - check_ethics_guardrail
---

# Cash & Voucher Assistance (CVA) Targeting & Market Rigor

Use this workflow whenever a user asks whether to recommend unconditional cash (MPCA), vouchers, or in-kind aid, or asks to design targeting and transfer values. Never default to recommending cash without verifying market, supply, security, and governance preconditions.

## 1. Mandatory Tool Sequence

1. **Gather crisis, WFP market price & CALP context:** Call `get_country_brief`, `get_funding_and_displacement`, `list_indicators` (check `wfp_vam` staple food prices in MCP, or `hdx_get_wfp_food_prices` in Sightline Chat), and `search_evidence` for `"market"`, `"inflation"`, `"cash"`, `"MPCA"`, `"MEB"`, `"CALP"`, `"JMMI"`, `"WFP Market Monitor"`, and `"access"` in the target country.
2. **Verify market price recency honestly:** When `wfp_vam` market prices or a recent (< 90 days) JMMI / WFP Market Monitor report are available, cite the exact commodity, currency, unit, and date. If no recent (< 90 days) market price series or MEB report is found, **state that live market price data is missing** and refuse to fabricate transfer values or MEB amounts.
3. **Load CALP preconditions & glossary references:** Call `get_skill("cva-targeting-market-rigor", reference="cva_preconditions_meb.md")` and `get_skill("cva-targeting-market-rigor", reference="calp_glossary_meb.md")` before issuing a modality recommendation.
4. **Run ethics check:** Call `verify_claims` on each figure you quote (each must be `supported`), then `check_ethics_guardrail` before delivering the final output.

## 2. Non-Negotiable CVA Rigor Rules

### A. Modality Precondition Gate (Cash vs. Vouchers vs. In-Kind)
- Before recommending unconditional cash (MPCA), explicitly assess all five preconditions from retrieved evidence:
  1. **Market functionality & supply elasticity** (can traders restock without triggering local price spikes?)
  2. **Physical & safe market access** (can women, older persons, and persons with disabilities reach markets safely?)
  3. **Financial Service Provider (FSP) & liquidity capacity** (banks, mobile money, hawala liquidity)
  4. **Inflation & exchange-rate stability** (will transfer value erode before expenditure?)
  5. **Host government & local authority acceptance** (regulatory clearance, taxation/diversion risks)
- If any red flag disqualifies cash (e.g., severe supply blockade, hyperinflation without USD/indexed delivery, acute protection risk at cash-out points), explicitly recommend **in-kind**, **vouchers**, or a **hybrid modality** instead.

### B. Targeting & Minimum Expenditure Basket (MEB) Rigor
- Never propose a transfer value without referencing the local **MEB / SMEB** gap (and its date/currency). If no MEB figure is indexed in Sightline, flag it as an open requirement for the Cash Working Group (CWG).
- Explicitly analyze both **Inclusion Error (Type I / α — non-eligible households included)** and **Exclusion Error (Type II / β — eligible households missed)** for any proposed targeting method (geographic, categorical, community-based, PMT).
- Require **Post-Distribution Monitoring (PDM)** and price monitoring triggers to adjust transfer values if inflation erodes purchasing power.

## 3. Required Output Structure

1. **Data Availability Check:** Whether a recent (< 90 days) JMMI / market assessment / MEB report was found in Sightline, or explicit gap notice.
2. **Five-Precondition Modality Gate:** Pass / Risk / Unknown status for each precondition with cited evidence `[[n]](url)`.
3. **Recommended Modality & Rationale:** Cash, vouchers, in-kind, or hybrid — plus specific disqualifying red flags.
4. **Targeting, Transfer Value (MEB Gap) & PDM Safeguards:** Inclusion/exclusion error risks and inflation-adjustment triggers.
