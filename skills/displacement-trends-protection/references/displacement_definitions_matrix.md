# Displacement Definitions & Stock vs. Flow Matrix (EGRISS / UNHCR / IDMC / DTM)

Use this reference to prevent category conflation and stock/flow double-counting.

## 1. Population Categories & Primary Sources

| Category | Legal / Statistical Definition | Primary Authoritative Source | Common LLM Error to Block |
|---|---|---|---|
| **Refugee** | Outside country of nationality/habitual residence due to well-founded fear of persecution, conflict, or generalized violence (1951 Convention / OAU / Cartagena). | UNHCR (mid-year / year-end statistics; operational portals) | Mixing refugees *hosted in* a country with refugees *from* that country. |
| **Asylum-Seeker** | Crossed an international border seeking international protection; claim not yet finally decided. | UNHCR | Silently merging into "refugees" without noting pending status. |
| **IDP (Internally Displaced Person)** | Forced to flee home due to conflict, violence, human rights violations, or disasters, **without crossing an international border** (Guiding Principles, 1998). | IOM DTM, IDMC, UNHCR (protection cluster), national authorities | Calling IDPs "refugees" or adding IDPs + refugees without noting distinct locations/mandates. |
| **Returnee** | Former refugee or IDP who has returned to their country or area of origin (often still with acute reintegration/protection needs). | UNHCR, IOM DTM | Counting returnees simultaneously as active IDPs/refugees in the same total. |
| **Stateless Person** | Not considered a national by any State under the operation of its law. | UNHCR | Omitting stateless populations or misclassifying them as refugees. |

## 2. Stock vs. Flow Reconciliation Rules

| Metric Type | What It Measures | Examples | Can You Sum Across Time? |
|---|---|---|---|
| **Stock** | Point-in-time headcount of people currently displaced on date $T$. | UNHCR total refugees as of 31 Dec; IOM DTM Round 14 IDP headcount. | **No.** Compare snapshots across dates to compute net change; never sum Round 13 + Round 14. |
| **Flow (Movements)** | Cumulative displacement *events* between $T_1$ and $T_2$. | IDMC annual "Internal Displacements"; UNHCR weekly border arrivals. | **Only within non-overlapping periods** — and always note that repeat displacements of the same person are counted multiple times. |

## 3. Protection-Sensitive Reporting Checklist

- **No pinpoint site coordinates:** Keep IDP/refugee settlement locations at Admin-1 or Admin-2 level.
- **No beneficiary PII:** Strip names, registration numbers (UNHCR/ProGres IDs), phone numbers, and household lists.
- **Flag coverage blind spots:** State explicitly when IOM DTM or UNHCR cannot access conflict-contested districts (avoid implying zero displacement where no assessment occurred).
- **Check SADDD:** Note whether children, women, older persons, and persons with disabilities are disaggregated in the cited source.
