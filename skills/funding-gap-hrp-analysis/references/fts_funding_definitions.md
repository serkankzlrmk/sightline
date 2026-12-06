# OCHA FTS Funding Definitions & Coverage Reference

Use this reference when auditing humanitarian appeal numbers and funding gaps.

## 1. FTS Flow Status Hierarchy

| Status | Definition | Included in Official FTS "% Funded"? | Analyst Rule |
|---|---|---|---|
| **Paid / Disbursed** | Cash transferred from donor to implementing agency. | **Yes** | Highest certainty; note disbursement delays to frontline partners. |
| **Commitment** | Binding legal agreement/contract signed; cash transfer pending or partial. | **Yes** | Standard FTS numerator = `Paid + Commitment`. |
| **Pledge** | Non-binding political or conference announcement. | **No** | Report strictly on a separate line; never merge into funded total. |
| **Carry-over** | Unspent funds from a prior appeal year applied to the current year. | **Depends on FTS tagging** | Flag if carry-over inflates early-year funding figures. |

## 2. Inside-Plan vs. Outside-Plan Boundary

- **Appeal Coverage (%)** = `(Inside-Plan Paid + Inside-Plan Commitments) / Appeal Requirements × 100`
- **Unmet Requirements (USD)** = `max(0, Appeal Requirements − Inside-Plan Funded)`
- **Outside-Plan Funding:** Report separately as *total humanitarian funding outside the coordinated appeal*. Never add it to the appeal numerator.

## 3. Interpretive Coverage Bands (Mid-to-Late Year Context)

| Coverage Band | Operational Interpretation |
|---|---|
| **< 25% funded** | **Critical shortfall** — high risk of pipeline breaks, ration reductions, and closure of life-saving services. |
| **25% – 49% funded** | **Severe gap** — prioritization/de-scoping of non-food clusters (Protection, WASH, Shelter) typically underway. |
| **50% – 74% funded** | **Moderate gap** — core life-saving response partially sustained; resilience/early recovery underfunded. |
| **≥ 75% funded** | **Relatively well-funded** — still inspect cluster-level distribution and direct local-partner pass-through (Grand Bargain 25% localization benchmark). |

## 4. Mandatory Caveats

1. **Voluntary reporting lag:** FTS relies on donor and agency self-reporting; mid-quarter figures can lag actual disbursements by weeks.
2. **Double-counting risk in pass-through grants:** Count either the original donor → pooled fund (CERF/CBPF) flow OR the pooled fund → implementing partner allocation, never both in the same sum.
3. **Currency & inflation:** Appeal budgets are denominated in nominal USD; FX volatility and local inflation erode real purchasing power even when nominal USD rises.
