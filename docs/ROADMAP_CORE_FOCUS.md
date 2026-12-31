# Sightline — Core-Focus Pivot (roadmap)

> **Historical document.** This is the roadmap of the December 2026 pivot; counts and scores below are from that time. For the current state see [PROJECT_STATUS.md](PROJECT_STATUS.md).

Date: 2026-12-01 · Decision owner: project owner · Status: **in progress (Phase 0)**

## Objective

Shrink Sightline from a "content-products platform" to a **focused humanitarian
intelligence engine**, then grow outward from that core:

1. **SITREP engine** — depth and quality of situation reports.
2. **Data sources + database** — more sources, better data quality, queryable corpus.
3. **Agentic chat** — the assistant as the primary interface.
4. **MCP / API access** — external agents and users reach the corpus and tools with
   their own LLM + a Sightline-issued key.

Everything that produced editorial-style publications (daily digests, weekly bulletins,
deep dives, newsletter emails, ad-funded SEO pages) is **paused, not deleted** — the full
surface is preserved in git:

- tag `archive/v1.3-content-products`
- branch `archive/content-products`

Restoring the old behavior = `git checkout archive/content-products` and re-enable the
archived crons (`deploy/restore-content-crons.sh` on the server).

## Scope decision matrix

| Surface | Decision | Notes |
|---|---|---|
| `/app` SPA (map, chat, database, SITREP, admin) | **Keep** | Becomes the only product surface |
| Landing page, legal pages | **Keep** | Marketing + compliance |
| `/api/*` (agent, sitrep, db, admin, credentials) | **Keep** | MCP/API work builds on this |
| `/crisis`, `/countries`, `/sitreps`, `/bulletins`, `/digest`, `/deep-dive`, `/solutions/*`, `/map`, `/demo` | **Remove from main** | Renamed SEO surface may return later, SITREP-first |
| `/ads.txt`, AdSense loader/slots, consent plumbing | **Remove** | No ad surface left |
| Newsletter (signup, confirm, unsubscribe, Brevo broadcast) | **Remove from main** | Subscribers list preserved in prod DB; broadcast cron paused |
| Daily digest generation (`daily_content_enrichment.py`) | **Pause** | Archived; restorable |
| Weekly bulletin / deep dives / country summaries | **Pause** | Archived; restorable |
| GSC sync, IndexNow relay | **Pause** | Archived; tied to SEO surface |
| Daily ingest + visual pipeline | **Keep** | Feeds the report corpus / chunk store (SITREP + agent + DB) |
| DB backup cron | **Keep** | Non-negotiable |

## Phases

### Phase 0 — Freeze & archive (this step)
- [x] Archive tag + branch pushed (full content-product surface).
- [x] Content-product crons paused on prod; `deploy/restore-content-crons.sh` restores them.
- [x] This document.
- Acceptance: prod still ingests daily (corpus grows); SITREP + chat unaffected; no
  content-product job runs.

### Phase 1 — Data platform + database quality  *(in progress — owner is researching sources)*
- [x] `datasources/` declarative registry: every source declared once
  (`SourceSpec`), feeding `/api/admin/sources` (config state, corpus coverage,
  MCP state). Adding a source = one registry entry + client + tools + test.
- [x] `docs/DATA_SOURCES.md`: current matrix, 5-file checklist, candidate list.
- [x] **Tiered indicator store** (`indicators.db`) + `docs/DATA_INTEGRATION_PLAN.md`:
      three tiers enforced in code, mandatory metadata (source_tier, as_of_date,
      measure_type, place), idempotent upserts, tier-conflict/staleness quality
      report, admin surfaces. 30 sources declared (12 integrated, 18 roadmap).
- [x] **Data-quality gates** (`datasources/quality.py`, `scripts/data_quality_report.py`,
      `GET /api/admin/data-quality`): corpus freshness, publisher diversity, content
      extraction, chunk coverage, duplicate-title surplus, orphan chunks, FTS index
      completeness, indicator staleness and tier conflicts — env-tunable thresholds,
      exit code 1 on failure (usable as an ingest/deploy gate).
- [x] **Schema/index review + curated views**: `docs/DATA_MODEL.md` documents every
      store and its owner; `sightline_read/views.py` adds four read-only views
      (`v_reports_dashboard`, `v_corpus_monthly`, `v_chunk_coverage`,
      `v_publisher_stats`) plus the justified `reports(date, source)` index;
      `scripts/prepare_corpus.py` applies/checks them (exit 1 when incomplete).
- [x] `docs/DATA_MODEL.md` + data-quality report in admin (`/api/admin/data-quality`).
- [x] Agent SQL tool re-scoped to curated read-only views (no raw tables)
  (2026-12-07): `reliefweb_api/sql_tools.py` attaches the corpus read-only
  behind TEMP copies of the `sightline_read/views.py` views; raw tables,
  `sqlite_*` catalogues and PRAGMA functions are denied by the authorizer.
  New view `v_report_countries` (one row per report and country).
- Acceptance: registry reports every source truthfully; schema documented;
  quality report visible; SQL scope cannot leave curated views.

### Phase 2 — More data sources  *(owner research drives the list)*
- Candidates and access notes: docs/DATA_SOURCES.md §Candidate sources.
- [x] **Data quality scorecard** (2026-12-02): `datasources/scorecard.py`
  grades each indicator source A-D on coverage (30-country caseload),
  freshness, validity, tier discipline and duplication; CLI with CI exit code,
  admin endpoint and `docs/DATA_QUALITY.md`. Production baseline after the
  coverage runs: FTS 89.5 (A), HDX 86.0 (A), IOM DTM 79.0 (B) — overall 84.8 (B);
  DTM coverage raised 6 -> 12 countries.
- [x] **Country overview & freshness views** (2026-12-02):
  `v_country_indicator_overview` pivots funding/IDP/refugee/returnee per country;
  `v_indicator_freshness` exposes per-indicator age and feeds a new
  `indicator_row_staleness` gate. Freshness is now per source (FTS 45d,
  HDX/DTM 420d) because displacement data is published quarterly/annually.
- [x] **IDMC GIDD** (2026-12-03): the official internal-displacement reference
  dataset is integrated as tier_1 — conflict/disaster IDP stocks and
  new-displacement flows, weekly XLSX ingest (openpyxl), agent tool
  `idmc_displacement`. UKR 2024: 3.665M conflict IDPs / 306k new displacements.
  Integrated sources 19 -> 20, tools 47 -> 48.
- [x] **Quality operations** (2026-12-03): weekly quality report script
  (`weekly_quality_report.py`: gates + scorecard + SITREP scores + access
  requests, JSON+Markdown, exit 1 on failure) wired into the Sunday scheduler;
  admin panel now shows quota tiers, premium/tier assignment, per-group
  overrides, quota-increase requests and SITREP draft quality; HDX displacement
  country list widened from 18 to 30.
- [x] **Keyless backlog wired** (2026-12-02): UNHCR Refugee Data Finder
  (keyless population API — official refugees/IDPs/returns, weekly ingest),
  WHO GHO (health context) and IFRC GO (emergency appeals). Integrated sources
  16 -> 19, native tools 44 -> 47. Live checks: UKR 5,224,131 refugees +
  3,712,000 IDPs + 579,000 returned IDPs (UNHCR 2025); UKR life expectancy 71.5
  (WHO 2023); SDN appeals include a 50M USD complex emergency (IFRC GO).
  GDELT/IODA/Copernicus were probed and left declared: their public endpoints
  rate-limit or 404 from server contexts.
- [x] **Returnees** added to the HDX ingest (`hdx_returnees_total`), verified
  live: UKR 718,251 returnees; 110 indicator rows across 34 countries.
- [x] **Displacement coverage** (2026-12-02): HDX HAPI ingested weekly as
      tier_1 stock — `hdx_idps_total`, `hdx_refugees_hosted`, `hdx_refugees_origin`
      for 18 caseload countries; fills the UKR gap (3.48M IDPs, 5.82M refugees by
      origin). New view `v_country_displacement`. HDX quirks learned: `offset`
      paging drops the country filter (5.8M -> 14.2M inflation) and admin1 rows
      double count, so the ingest uses one capped request per country and keeps
      country-level rows only.
- [x] **New sources live**: IOM DTM (remote MCP) + OCHA FTS write tier_1
      indicators; three keyless additions are wired into the agent —
      **Frankfurter FX** (tier_1 rate), **NASA EONET** (tier_3 telemetry) and
      **IMF DataMapper** (tier_2 index; projections separated from observed
      years). 14 hermetic tests; live calls verified (USD→TRY 50.833 on
      2026-12-01; SDG via aggregated fallback 454.36 labelled tier_2; EONET
      wildfire event; IMF SDN growth 7.0 for 2026). IMF's WAF rejects plain
      'Sightline/1.3' agents — a contact-URL bot UA is required and now used.
- **Done:** IOM DTM (remote MCP) + OCHA FTS are ingesting tier_1 points into
  `indicators.db`; the agent has tier-aware read tools (`query_indicators`).
- Keyless/machine-readable first (OCHA 3W, INFORM, IPC/FSIN, DTM…), licensed second.
- Every source: client + tools + tests + docs row; statistics sources wired into
  the SITREP prompt.
- Acceptance: +4 sources live and agent-visible; zero network calls in tests.

### Phase 3 — Strip the content/SEO surface from main  *(done 2026-12-02)*
- [x] Removed `seo_bp` (22 publication routes), publication templates
  (crisis/seo detail/list/digest/solution), AdSense (snippet, loader, `/ads.txt`,
  config), newsletter (public signup/confirm/unsubscribe, admin stats/test/send,
  Brevo module, landing form, SPA cards) and GSC/IndexNow scripts + crons.
- [x] `/` landing now points at `/app` and `/connect`; new `site_bp` keeps only
  `sitemap.xml` (core pages) and `robots.txt` (SPA excluded).
- [x] Every retired path answers **410 Gone** (explicit rules, no catch-all).
- [x] README / SYSTEM_DESIGN / AGENTS.md / SRE_RUNBOOK updated; tests rewritten
  around the slim surface (removed-surface tests deleted, `tests/test_site_surface.py`
  added).
- Acceptance: tests green (SSR/newsletter tests removed with their features),
  image builds, `/app` + `/api/health` + SITREP + chat verified live.

### Phase 4 — SITREP specialization
- [x] **Eval harness** (`sitrep_eval/`, `scripts/sitrep_eval.py`,
      `docs/SITREP_EVAL.md`): 9 deterministic checks, weighted 0-100 score,
      directory regression mode, exit code 1 below threshold. Baseline: the real
      Afghanistan artifact scores 97.1/100 (numeric grounding 22/26).
- Quality bar: evidence-bound citations, structured sections, country coverage
  matrix, regression eval on a fixed country set.
- SITREP eval harness (quality + grounding), stored results, admin view.
- Acceptance: scorecard with baseline; citation/grounding checks in CI.

### Phase 5 — External access: MCP server + per-user API keys
- [x] **API keys**: hashed (`sk_sl_...`), 5 active/user, immediate revocation,
      `/api/keys` CRUD, MCP bearer accepts keys without OAuth, docs/API_KEYS.md,
      `mcp_e2e_smoke.py --api-key`. Live-verified create → MCP 200 → revoke → 401.
The owner's requirement: a user signs up with email, receives a key, and can
point their own agent/LLM at Sightline — including read-only database queries.
Architecture:
1. **API keys** — `POST /api/keys` (authenticated) issues `sk_sl_<random>`; only a
   SHA-256 hash is stored (`api_keys`: uid, label, key_hash, scopes, created_at,
   last_used_at, revoked_at). Scopes: `read:sitrep`, `read:corpus`, `read:sql`.
   Revocation/rotation in `/app` settings.
2. **MCP server** — one tool module, two transports:
   - `stdio`: `sightline-mcp` (Claude Desktop, Cursor, local agents)
   - HTTP/SSE: `POST /mcp` authenticated with the API key (hosted agents)
   Tools: `search_reports`, `get_report`, `get_country_overview`, `query_sql`
   (curated views), `list_sitrep_reports`, `generate_sitrep` (premium scope).
3. **Email onboarding** — Firebase sign-in provides the identity; key issuance is
   a one-click page in `/app` with a copy-to-clipboard MCP config snippet.
- Acceptance: MCP tools usable from an external client with a real key; SQL
  cannot escape curated views; keys revocable; usage logged.

### Phase 6 — Possible content revival (later, SITREP-first)
Monthly or country-based publications only if they reuse SITREP output; the
archived branch is the starting point.
