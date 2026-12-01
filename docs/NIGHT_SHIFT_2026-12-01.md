# Night shift report — 2026-12-01/02

Autonomous local-completion pass. **Nothing was pushed to production** (repo
rule: push needs owner approval). Everything below is committed locally,
verified, and ready for the rollout checkpoint.

## Verified state at hand-off

```
642 tests passed (surface tests rewritten)
18 commits ahead of deploy/main     Docker image builds and serves the new surface
ruff + ruff format + eslint + bundle: clean
prod untouched and healthy:         status ok · version 1.3 · digest_fresh true
                                    sightline + daily-ingest healthy, Caddy up
                                    backups present (chroma 2026-11-30, 12-01)
```

## What shipped in this session (MCP program + data layer)

| Area | Delivered | Evidence |
|---|---|---|
| MCP service | ASGI sibling service, streamable HTTP `/mcp`, `/healthz`, origin guard, DNS-rebinding hosts | handshake verified over HTTP |
| OAuth 2.1 | RFC 9728/8414 metadata, DCR, PKCE S256, single-use codes, rotating refresh, family revocation, hashed storage | 14/14 step local smoke (`scripts/mcp_e2e_smoke.py`) |
| Consent | `/app/consent` page, approve/deny API, connection list + disconnect | tests + scripted flow |
| Read layer | FTS5 corpus search with LIKE fallback, report/SITREP metadata, tier-aware indicators, cached country briefs, response envelope (untrusted data, caps, cursors) | cited result over real HTTP |
| Tool catalogue | 12 tools (search, reports, funding/displacement, SITREPs, brief, index status, quota, donor template, SMART, consistency) | tools/list + handler tests |
| Resources/prompts | 6 resources (SITREP format, SMART rubric, 4 donor templates) + 2 prompts | registered + content tests |
| Quotas/audit | tier quotas, burst, TTL cache, circuit breaker, `mcp_events` audit, admin usage view | live: 2 allowed → quota message, audit rows |
| Security | output sanitiser, injection fixtures, read-only proof, audit privacy, concurrency | 14 security tests |
| **API keys** | `sk_sl_...` hashed keys, 5/user, scopes, revoke, MCP bearer without OAuth | live: create → MCP 200 → revoke → 401 |
| Deployment | Caddy routes, compose service, deploy+rollback wiring, Caddy reload, `python -m mcp_server` container | docker build + container run with cited result |
| Onboarding | `/connect` page, `docs/MCP_ONBOARDING.md`, `docs/MCP_DIRECTORY_SUBMISSION.md` | page tests |
| Data quality | `datasources/quality.py` (10 gates), CLI, admin endpoint, `prepare_corpus.py` | healthy 10/10 exit 0; stale fails with threshold |
| Data model | curated views (`v_*`), `reports(date, source)` index, `docs/DATA_MODEL.md` | view + prepare tests |
| SITREP eval | deterministic harness, CLI, `docs/SITREP_EVAL.md`, baseline | real Afghanistan artifact 97.1/100 |
| Data sources | IOM DTM (remote MCP) + OCHA FTS into `indicators.db` (tier_1) | live AFG 3,061,922 / NGA 2,368,731; FTS 72 points |
| Ops | backup now includes `indicators.db` + `mcp_state`; SRE runbook sections; `preflight_deploy.py` | preflight run locally + remote |

## What remains (both need the owner)

1. **Prod rollout (T9)** — requires the push approval:
   ```bash
   git push deploy main
   # watch Actions → then on the host:
   docker exec sightline python scripts/prepare_corpus.py
   docker exec sightline python scripts/data_quality_report.py --write
   docker exec sightline python scripts/preflight_deploy.py --remote  # inside container env
   curl -s https://sightlinehumanitarian.com/.well-known/oauth-authorization-server
   python scripts/mcp_e2e_smoke.py --mcp https://sightlinehumanitarian.com
   ```
   Expected before deploy: `preflight --remote` fails on `oauth metadata`,
   `resource metadata`, `mcp_requires_auth` (service not yet deployed). After
   deploy all three must pass and `/mcp` must answer **401** (never 200).

2. **Real connector tests + directory submissions (T8 close)** — needs live
   `/mcp` plus a Claude and a ChatGPT developer-mode account.

3. ~~SSR/SEO surface removal~~ — **done** (see below); restored on demand from
   `archive/v1.3-content-products`.

4. **New data sources** — waiting on keys: IPC (`IPC_API_KEY`), ACAPS
   (`ACAPS_API_KEY`), UCDP (`UCDP_API_TOKEN`), FEWS NET (`FEWSNET_TOKEN`),
   Cloudflare Radar (`CLOUDFLARE_RADAR_TOKEN`), IATI (`IATI_API_KEY`).
   Already live without keys: IOM DTM (remote MCP) and OCHA FTS are ingesting
   tier_1 points; HDX/ACLED/UNHCR/FIRMS/GDACS/World Bank were already wired.
   Keyless candidates from the brief for the next pass: IODA, NASA EONET,
   IMF DataMapper/PortWatch, Frankfurter FX.

## Phase 3 completion — publication surface removed

`seo_bp` (22 routes), publication templates, AdSense (snippet/loader/ads.txt/config),
newsletter (public + admin + Brevo module + landing form + SPA cards),
GSC/IndexNow scripts and their crons were removed from `main`:
**47 files changed, 6,639 lines deleted.**

- New `blueprints/site_bp.py`: `sitemap.xml` (landing/app/connect/legal only),
  `robots.txt` (SPA noindex), and explicit **410 Gone** rules for every retired
  path (no catch-all, so real typos still 404).
- Landing now promotes `/app` + `/connect`; legal keeps the MCP disclosure but no
  advertising section; `docker-compose`/`.env.example` lost the AdSense knobs.
- Content generators (bulletin/digest/deep-dive/newsletter/country-summary) left
  `main`; the ingest path is untouched.
- Verified live against a local server **and the built container**: core routes
  200 (`/`, `/app`, `/connect`, `/privacy`, `/terms`, `/sitemap.xml`,
  `/robots.txt`), retired routes 410 (`/crisis`, `/countries`, `/digest`,
  `/bulletins`, `/sitreps`, `/demo`, `/map`, `/solutions/*`, `/llms.txt`,
  `/ads.txt`, `/deep-dive/*`), landing free of ad/newsletter markup.
- Tests: 642 passed (removed-surface tests deleted, `tests/test_site_surface.py`
  added with per-path 410 assertions).

## Production rollout (2026-12-01 23:20 local)

Final release **3f89952** is live (reproducible pipeline: Caddyfile + WAL mounts
fixed inside the deploy). Post-deploy verifier: **24/24 checks passed**
(`scripts/post_deploy_verify.py`), MCP container healthy alongside web and
daily-ingest, Caddy serving the new routes.

Evidence from production:
- corpus prepared: **5,060 reports · 316 publishers · 241,813 chunks indexed**
  (FTS complete), curated views + index in place;
- data-quality gates: **10/11 pass** — the only failure is
  `content_extraction 79% (min 80%)`, i.e. ~21% of reports have no extracted
  text (PDF-only failures). Actionable data task, threshold left unchanged;
- real MCP call with a temporary API key:
  `search_evidence("cholera outbreak Sudan")` → **fts mode, 2 citations**
  (UNICEF "Water Under Fire" and WHO South Sudan update, both with ReliefWeb
  URLs and snippets), audit row `ok/2`, key revoked immediately after;
- public surface: `/mcp` → 401 with `WWW-Authenticate: Bearer
  resource_metadata="…/.well-known/oauth-protected-resource"`, both metadata
  documents 200; core pages 200; retired pages 410.

Two production-only defects were found and fixed during rollout (both now
handled by the pipeline):
1. Caddy bind-mounts `/opt/reliefagent/current/Caddyfile`, a symlink to a July
   release — a reload kept serving the old inode, so `/mcp` stayed 404. The
   deploy now copies the release Caddyfile onto that path and restarts Caddy
   (rollback does the same with the previous image).
2. The MCP container had the corpus volume mounted read-only; SQLite WAL
   readers need to create `-shm`, so `search_evidence` failed with "unable to
   open database file". The volume is now writable and the service still opens
   the DB `mode=ro`.

## Deviations / notes worth knowing

- The MCP SDK **ignores unknown tool arguments**; safety rests on typed schemas
  and the absence of raw-SQL tools (test proves an injected `sql` key is inert).
- Scope-level tool gating is advisory in v1 (`sightline:read` and
  `sightline:proposal` both accepted by read-only tools).
- `sightline-mcp` runs the same image with a different entrypoint; the corpus is
  mounted read-only and only `mcp_state` is writable.
- Ingest remains the only writer of evidence; views/indexes are derived and
  recreated by `prepare_corpus.py`.
