# Data integration plan — 3-tier data model

Derived from the owner's research brief (`docs/DATA_SOURCES_BRIEF_TR.md`, kept
out of git by design). This document is the engineering contract: what must be
true for every number that reaches SITREP or the agent.

## 1. The hard rule: three tiers, never blended

| Tier | Meaning | Sources (target set) | How reports may use it |
|---|---|---|---|
| `tier_1_core` | Deterministic numbers | IOM DTM, UNHCR (API + Refugees MCP), HDX HAPI, CH-IPC, OCHA FTS, UCDP, Copernicus EMS, Frankfurter, IFRC GO, IDMC | The ONLY tier allowed to supply exact population, budget, damage and FX figures. |
| `tier_2_context` | Analytical background / cause-effect | ACAPS, IMF DataMapper, IMF PortWatch (7/14-day smoothed), World Bank, FEWS NET, IATI, WHO GHO | Explains context, severity, supply-chain and funding patterns. Never the headline number alone. |
| `tier_3_telemetry` | Unverified early-warning signals | Cloudflare Radar, IODA, NASA FIRMS, NASA EONET, GDELT, NewsAPI | Must appear in a separate **"Live operational signals"** block, explicitly marked **"awaiting field verification"**. Never mixed into the numbers. |

Everything is enforced in code, not by convention:
- `datasources/registry.py` declares each source with its `tier` and
  `measure_type`; `/api/admin/sources` exposes the classification.
- `datasources/indicators.py` refuses to store a point without a valid
  `source_tier`, `as_of_date`, `measure_type` and place code.
- `quality_report()` flags tier conflicts: the same indicator/place/date
  reported by different tiers is surfaced for human adjudication instead of
  being silently averaged.
- `source_discrepancies()` flags different publishers' tier_1 figures for the
  same quantity (e.g. IDPs from DTM, HDX, UNHCR and IDMC) that disagree by more
  than `DQ_SOURCE_DISCREPANCY_PCT` (default 15%). Each figure stays tier_1; the
  MCP funding/displacement tool and the agent's `query_indicators` return the
  readings side by side so none is quoted as "the" number.

## 2. Mandatory metadata per data point

```
source_tier   tier_1_core | tier_2_context | tier_3_telemetry   (required)
as_of_date    YYYY-MM-DD, the observation/validity date          (required)
measure_type  stock | flow | index | signal | rate               (required)
country_iso3  ISO3 (SDN, UKR…; WLD/GLOBAL/REG for aggregates)     (required)
admin_pcode   Admin-1/2 p-code when the source provides it       (optional)
round         survey round / report period identity              (optional)
unit          individuals | cases | USD | % | km | ha …          (required for numbers)
source_url    https citation URL, record- or dataset-level       (required)
reference_period_start / _end  YYYY-MM-DD validity window        (required)
fetched_at    ISO 8601 UTC, when the upstream last confirmed it  (required)
```

Provenance rules (`datasources/provenance.py`, enforced on every write; a
violating point is rejected, never coerced):

- `source_url` must be `https`, at most 2048 characters, and must not carry a
  credential query parameter (`app_identifier`, `appname`, `api_key`,
  `apikey`, `key`, `token`, `access_token`, `password`, `secret`,
  `client_secret`). When a point has none, the registry's `citation_url`
  for the source is used; a source with neither is rejected.
- `reference_period` defaults to `as_of_date` on both ends; start must not
  be after end. Ends in the future are allowed (annual plans, projections).
- `fetched_at` defaults to the write time; naive timestamps are read as UTC;
  values more than 300 s ahead of the write clock are rejected.
- `fetched_at` drives sync and freshness TTLs; the reference period and
  `as_of_date` drive the "this data is old" warning. The two clocks are never
  mixed.

Read paths (`series()`, `query_indicators`, MCP
`get_funding_and_displacement` and `list_indicators`) return `source_url`,
`reference_period: {start, end}`, `fetched_at` and `provenance_complete`.
`provenance_complete` means "all four fields are stored on the row":

- Rows that existed before migration v2 were backfilled by the migration
  (`fetched_at` = `ingested_at`, dataset-level citation URL where no record URL
  was known) and read as complete.
- Rows written after v2 by an older image (rollback) keep the columns empty;
  the read path fills them from the registry citation URL, `as_of_date` and
  `ingested_at` and flags them `provenance_complete: false`.

Identity = `(source, indicator, country_iso3, admin_pcode, round, as_of_date)`;
writes are idempotent updates, so re-ingesting a feed never duplicates rows.

## 3. Storage layout

| Store | Purpose |
|---|---|
| `reliefweb.db` | Qualitative corpus: reports, chunks (pg. text for RAG) |
| `chats.db` | Users, chats, rate limits, events, BYOK credentials |
| `indicators.db` *(new)* | Structured numeric facts, tiered and dated — `indicator_points` + `v_latest_indicator` |
| `obs.db` / `errors.db` | Telemetry, evaluation, error monitoring |
| `output_data` volume | Generated SITREP/bulletin artifacts (content products paused) |

`indicators.db` is deliberately separate: different write pattern (upsert-heavy,
small rows), different retention, and reports/chunks must never be scanned to
answer "what is the IDP count in Sudan?".

## 4. Source rules that must be encoded in prompts/tools

These come straight from the brief and are easy to get wrong:

- **IOM DTM** — survey rounds are not additive (`round` is part of identity);
  HNA percentages must never be multiplied into exact people counts
  (`measure_type=index` for HNA, `stock` for baseline counts).
- **UNHCR** — `stock` vs `flow` and `individuals` vs `cases` never combined;
  ISO3 required.
- **HDX** — HAPI v2 only (no raw HDX search), aggressive caching against
  throttling (already implemented: `hdx_client` rate limit + TTL cache).
- **IMF PortWatch** — daily series are noisy; use 7/14-day moving averages
  (`measure_type=index`, pre-smoothed upstream).
- **Cloudflare Radar** — CC BY-NC 4.0: licence check before commercial use.
  IODA is the licence-clean cross-validation source.
- **GDACS vs Copernicus EMS** — GDACS is the warning, EMS is the measured
  physical damage; both allowed, different tiers.

## 5. MVP sequence (from the brief §4)

1. **IOM DTM (MCP) + UNHCR Refugees (MCP) + OCHA FTS** — the core numbers.
2. **Copernicus EMS + IODA + IMF PortWatch** — damage and telemetry.
3. **ACAPS + CH-IPC + UCDP + Frankfurter** — severity, food phases, conflict
   baseline, FX for MPCA.
4. **FEWS NET + IATI + IFRC GO + IDMC + WHO GHO** — depth.
5. **Cheap telemetry sweep** — EONET, GDELT, Cloudflare Radar (licence-gated).

Each step ships as: registry entry → client → tools → tests → docs row →
admin view showing it as `integrated`.

## 6. Status

- [x] Registry with tiers, declared-vs-integrated split (30 sources: 12
      integrated, 18 declared).
- [x] `indicators.db` with mandatory metadata validation, idempotent upserts,
      latest view, tier-conflict + staleness quality report.
- [x] Admin surfaces: `/api/admin/sources`, `/api/admin/sources/indicators`,
      `/api/admin/sources/indicators/latest`.
- [x] **IOM DTM (remote MCP) wired**: streamable-HTTP server enabled by
      default with a 6-tool allowlist; `datasources/ingest.py` stores
      `dtm_idp_caseload` as tier_1 stock with the real observation date and
      round; live-verified AFG 3,061,922 (2026-01-31, round 3) and
      NGA 2,368,731 (2026-03-31, round 52). "No data" responses are skipped,
      never stored as zero.
- [x] **OCHA FTS wired**: 72 plan-level requirement points across 33 countries,
      tier_1 flow in USD, as-of anchored to the plan period end (edit
      timestamps are not observation dates); multi-country plans land on REG
      and are never split per country.
- [x] **Agent read path**: `query_indicators` + `indicator_availability` tools
      (tier-aware, warn on mixed tiers).
- [ ] Wire UNHCR Refugees MCP (needs the published npx package name verified).
- [x] SITREP prompt: use tier-1 numbers only; separate "live signals" block for
      tier 3 (2026-12-07, `sitrep/tiered_context.py`): national tier-1 points
      feed a "Verified figures" block; tier-3 points and active live hazards
      feed "Live operational signals (awaiting field verification)" in both
      the executive-summary prompt and the saved report; tier 2 is left out.
- [x] Agent tool `query_indicators` (tier-aware) so chat can read the store
      (shipped with the agent read path above; this line was stale).
