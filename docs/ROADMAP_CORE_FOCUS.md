# Sightline — Core-Focus Pivot (roadmap)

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

### Phase 1 — Strip the content/SEO surface from main
- Remove SSR blueprints/routes (`seo_bp`), publication templates, AdSense integration,
  newsletter/growth routes, GSC/IndexNow scripts from `main`.
- `/` landing becomes a single-page intro pointing at `/app`; `/app` becomes the product.
- Old URLs return `410 Gone` (explicit) so search engines drop them cleanly.
- Update README / SYSTEM_DESIGN / SRE_RUNBOOK / AGENTS to the core product.
- Acceptance: 480+ tests green (SSR/newsletter tests removed with their features), image
  builds, `/app` + `/api/health` + SITREP + chat verified live.

### Phase 2 — Database & data quality
- Schema review: indexes on hot query paths (reports by date/country, chunks by
  report/country, SITREP runs), integrity checks, dedupe rules.
- Data-quality gates: per-source freshness, record counts, null/format validation, a
  daily `data_quality` report surfaced in admin.
- Query layer: the agent's SQL tool re-scoped to curated views (no raw table access).
- Acceptance: documented schema (docs/DATA_MODEL.md), query latency baseline, quality
  report in admin.

### Phase 3 — More data sources
- Candidates (priority order, each with client + tool + tests):
  OCHA 3W/Who-does-What-Where, ACAPS severity, IPC/FSIN food-security, INFORM risk,
  UNHCR deeper endpoints, WFP/VAM, IOM DTM, HDX dataset search expansion.
- Every source: keyless where possible, rate-limit aware, documented in docs/TOOLS.md.
- Acceptance: +4 sources live, agent tool coverage updated, SITREP prompt uses them.

### Phase 4 — SITREP specialization
- Public SITREP quality bar: evidence-bound citations, structured sections, country
  coverage matrix, regression eval on a fixed country set.
- SITREP eval harness (quality + grounding), stored results, admin view.
- Acceptance: SITREP eval scorecard with baseline; citation/grounding checks in CI.

### Phase 5 — External access: MCP server + per-user API keys
The owner's requirement: *a user signs up with email, receives a key, and can point their
own agent/LLM at Sightline — including read-only database queries.*

Architecture:
1. **API keys** — `POST /api/keys` (authenticated) issues `sk_sl_<random>`; only a SHA-256
   hash is stored (`api_keys` table: uid, label, key_hash, scopes, created_at,
   last_used_at, revoked_at). Scopes: `read:sitrep`, `read:corpus`, `read:sql`.
   Revocation + rotation in the user's `/app` settings.
2. **MCP server** — two transports from one tool module:
   - `stdio`: `sightline-mcp` (for Claude Desktop, Cursor, local agents)
   - HTTP/SSE: `POST /mcp` authenticated with the API key (for hosted agents)
   Tools: `search_reports`, `get_report`, `get_country_overview`, `query_sql`
   (curated read-only views), `list_sitrep_reports`, `generate_sitrep` (premium scope).
3. **Email onboarding** — Firebase sign-in already provides email; key issuance is a
   one-click page in `/app` with copy-to-clipboard MCP config snippet.
- Acceptance: MCP tools usable from an external client with a real key; SQL scope cannot
  escape curated views; keys revocable; usage logged.

### Phase 6 — Possible content revival (later, SITREP-first)
Monthly or country-based publications only if they reuse SITREP output; the archived
code is the starting point.

## Risks / guardrails
- **AdSense**: removing public SSR pages ends the ad surface; account/verification state
  is preserved for a future surface.
- **Newsletter**: existing confirmed subscribers stay in the DB; sending stops with the
  cron. A win-back email is only sent when products return.
- **SEO**: old URLs get 410; sitemap/robots simplified. Expect a traffic drop — accepted
  trade-off for the core-focus goal.
- **Reversibility**: nothing is deleted from git history; prod crons are restorable with a
  single script.
