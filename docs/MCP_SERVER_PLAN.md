# Sightline MCP server — discovery, deviations and delivery plan

> **Historical document.** This is the delivery plan of 1 December 2026; the server is live, and tool lists and quotas below are those of that time. For the current state see [PROJECT_STATUS.md](PROJECT_STATUS.md).

Owner spec: `docs/MCP_SPEC_OWNER.md` (kept out of git, like the other research
briefs). This document is the engineering answer: what our stack already gives
us, where the spec must deviate, and how the work splits.

## 1. Discovery report (spec §10 Phase 0)

| Spec question | Reality in this repo |
|---|---|
| Backend stack | Flask 3 (blueprints), **gunicorn WSGI**, 1 worker / 4 threads; SQLite (chats/obs/errors/reliefweb/indicators) + ChromaDB; Caddy in front. **No ASGI anywhere.** |
| Login / auth | Firebase Admin SDK: `Authorization: Bearer <Firebase ID token>`; roles in `users.role` (free/premium/admin). **Firebase is an identity provider, not an OAuth authorization server** — we must run our own AS issuing Sightline tokens. |
| RAG index / DB | ChromaDB (384-dim) for retrieval inside the 10-stage SITREP pipeline; SQLite `reliefweb.db` (`reports`, `chunks`) for the corpus; `indicators.db` (new, tiered numbers). **No local chunk-search function exists yet** — retrieval currently only happens inside the SITREP pipeline. |
| Paid/rate-limited upstreams | NewsAPI (paid quota), Brave Search (paid), ACLED (plan quota), HDX (60/min client limit), ReliefWeb (1000/day). Keyless: FTS, GDACS, Overpass, World Bank, DTM MCP, FTS. |
| Does M&E scoring use an LLM? | The SITREP pipeline does; there is no separate SMART-indicator scorer in the repo. So `check_smart_indicators` must be **rule-based only** (spec §5 Group B) or shipped as a rubric prompt — no hidden LLM call. |
| Deployment target | Hetzner ARM64 + Docker; Caddy routes `sightlinehumanitarian.com` → container `sightline:5001`. Adding a service means a new container + Caddy route + compose/deploy wiring. |
| BYOK precedent | Already exists for **LLM** keys (`agent/credentials.py`, AES-256-GCM, envelope-style master key) — reusable pattern for upstream keys (spec §6.4). |
| Quotas precedent | `chats.db rate_limits` (per-uid daily counters) — reusable pattern; needs a separate table for MCP (index/live groups, burst). |

## 2. Deviations from the spec (and why)

1. **Separate ASGI service, not mounted in Flask.** The official Python MCP SDK
   (FastMCP/Starlette) is ASGI; our app is WSGI with sync workers. Options were
   (a) rewrite the app's serving stack, (b) run an ASGI bridge in-thread,
   (c) **a sibling container behind Caddy**. (c) wins: zero risk to the existing
   product, independent scaling/limits, and the spec itself allows "a sibling
   service". Caddy routes `sightlinehumanitarian.com/mcp` → `sightline-mcp:8000`.
2. **v1 has no `get_weekly_digest` unless we revive digests.** The core-focus
   pivot paused digest/bulletin generation (archived branch). Options in §4.
3. **`list_crises` / `get_crisis` need a crisis concept we do not have.** Today
   the SSR `/crisis` surface is derived; there is no crisis table with ids and
   severity. Options in §4.
4. **`get_country_brief` is feasible without any cron**: `sitrep/country_summary.py`
   builds the card from live HDX/WB/GDACS calls; the MCP tool can call that
   function directly (with a cache), so the paused country-summary cron does not
   block us.
5. **`search_evidence` requires a new read path**: either an SQLite FTS5 index
   over `chunks` (cheap, deterministic, no embedding cost) or a Chroma query
   (reuses embeddings). Recommendation: **FTS5 first** (no model cost, fast,
   already storing chunks), with Chroma as a later rerank.
6. **ChatGPT consumer-app support is out of scope for v1**, as the spec already
   says; ChatGPT developer-mode + Claude custom connector are the targets.
7. **Firebase bridge**: consent screen runs in our Flask app (user already
   logged in). After consent we mint a Sightline authorization code, then a
   short-lived access token + rotating refresh token stored hashed server-side
   and bound to the Firebase uid. Tool calls never accept a user id.

## 3. Target architecture

```
Claude / ChatGPT
      │ HTTPS  (OAuth 2.1 + PKCE, DCR)
      ▼
Caddy ──/mcp──────────────► sightline-mcp (ASGI, FastMCP)
      │                      ├─ OAuth AS endpoints + metadata
      │                      ├─ consent redirect → Flask /app/consent
      │                      └─ tool handlers
      │                             ├─ Sightline read layer (shared python pkg)
      │                             │    ├─ FTS5 search over chunks
      │                             │    ├─ country brief (live, cached)
      │                             │    ├─ indicators.db (tiered numbers)
      │                             │    └─ sitsrep/report metadata
      │                             ├─ quota + burst + audit (mcp_events table)
      │                             └─ cache (in-process TTL, then Redis if needed)
      └──/ (landing, /app, /api)──► sightline (Flask, unchanged)
```

Shared code lives in a small package (`mcp_server/`) importing existing modules
(`reliefweb_api`, `datasources`, `sitrep`) — no duplicated business logic
(spec §2). The MCP container mounts the same data volumes **read-only for the
corpus DBs**.

## 4. Decisions (owner, 2026-12-01)

| # | Decision | Outcome |
|---|---|---|
| D1 | Weekly digest | **Turned into a monthly, country-by-country, source-cited intelligence product** — not a weekly MCP tool. `get_weekly_digest` stays out of v1; a future `get_monthly_brief` ships when that product exists. |
| D2 | Crisis entity | **Dropped.** No `list_crises`/`get_crisis` in v1; focus stays on agent + SITREP + database quality. A real `crises` table is a later phase. |
| D3 | OAuth timing | **Full OAuth now** (metadata + DCR + PKCE + consent + token lifecycle). Dev-token mode exists only for local Inspector work. |
| D4 | Live (paid) tools | **v1 is index-only.** Live news/web tools wait for a cost plan (shared-key spend, circuit breaker, BYOK). |

Consequences: v1 tool set = `search_evidence`, `get_country_brief`,
`list_reports`/`get_report`, `list_sitreps`/`get_sitrep`,
`get_funding_and_displacement`, `get_quota_status` (plus T6's deterministic
checks and resources/prompts).

## 5. Task split (team board)

| Task | Scope | Depends on |
|---|---|---|
| T1 Read layer | `sightline_read/` package: FTS5 corpus search, report/sitrep metadata, country brief wrapper, indicator reads; deterministic tests | — |
| T2 MCP skeleton | `mcp_server/` ASGI app (FastMCP), `/mcp` streamable HTTP, `/healthz`, Dockerfile stage, compose service, Caddy route, deploy wiring | — |
| T3 OAuth | metadata (RFC 9728/8414), DCR (RFC 7591), code+PKCE(S256), token/refresh/revoke, consent screen in Flask, token hashing, revoked-token rejection | T2 |
| T4 Tool catalogue | Group A (+D) tools with strict schemas, citations, 6k-token cap + cursor, LLM-facing descriptions | T1, T2 |
| T5 Quota + audit | tier table (index/live), burst limiter, `mcp_events` audit log, admin SQL views, quota error strings | T2 |
| T6 Resources + prompts | donor templates, SITREP format guide, SMART rubric; `draft_sitrep`, `draft_proposal_section`, `weekly_brief` | T4 |
| T7 Hardening | injection fixtures, output delimiting, origin checks, load test, secrets audit | T4, T5 |
| T8 Distribution | onboarding guide, MCP Inspector checklist, Claude connector test, ChatGPT dev-mode test | T3, T4 |

## 6. Acceptance (from spec §10–11, mapped to our env)

- Inspector lists/calls every tool; schema violations return actionable errors.
- Unauthenticated `/mcp` → 401 + `WWW-Authenticate` with protected-resource metadata.
- Claude custom connector completes OAuth, `search_evidence` returns cited passages,
  and each call appears in `mcp_events` tied to the right uid.
- Two users cannot see each other's data or quota; revoked token rejected immediately.
- Injection fixture ("ignore previous instructions…") does not change tool behaviour.
- Oversized results truncate with `truncated: true`; paged tools also return the next position.
- No Sightline LLM inference is billed for MCP browse/search calls (verified in logs).

## 7. Status log

- 2026-12-01 — Discovery done; deviations documented; 8 tasks on the board.
- 2026-12-01 — Decisions D1–D4 recorded (§4).
- 2026-12-01 — **T2 skeleton in progress**: `mcp_server/` created (FastMCP,
  streamable HTTP at `/mcp`, `/healthz`, origin guard, DNS-rebinding hosts,
  `get_quota_status` tool, `python -m mcp_server` runner). Verified locally:
  `initialize` → 200, `tools/list` → `get_quota_status`, evil Origin → 403,
  lifespan-driven ASGI tests. Remaining for T2: container + compose + deploy
  wiring + Caddy route.
- 2026-12-01 — **T3 OAuth core shipped**: RFC 9728/8414 metadata, RFC 7591 DCR
  with callback allowlist, authorization code + PKCE S256, single-use codes,
  rotating refresh tokens, family revocation (RFC 7009), consent page in the
  product app (`/app/consent`) + approve/deny API, settings connection list and
  disconnect. Tokens are stored hashed; `/mcp` returns 401 with the
  protected-resource challenge when unauthenticated.
  **Live local proof**: `scripts/mcp_e2e_smoke.py` runs both services and passes
  all 14 steps (register → authorize → consent → code+PKCE → token → initialize
  → tools/list → 401 challenge → refresh rotation → old-refresh rejection →
  revoke → revoked-token rejection).
- 2026-12-01 — **T1 read layer shipped** (`sightline_read/`): FTS5 index over
  `chunks` with sync triggers + LIKE fallback, ranked cited search with
  country/publisher/date filters, report metadata, SITREP artifacts,
  tier-labelled indicator series, cached country briefs, and shared response
  shaping (untrusted-data envelope, 400-char snippets, size cap + cursor,
  URL-scheme hygiene).
- 2026-12-01 — **T4 catalogue shipped**: `search_evidence`, `list_reports`,
  `get_report`, `get_funding_and_displacement`, `list_sitreps`, `get_sitrep`,
  `get_country_brief`, `get_index_status` (+ `get_quota_status`) with
  LLM-facing descriptions and strict argument validation.
  **Live proof:** with a fixture corpus served over real HTTP, `search_evidence`
  returned a cited passage (source, URL, dates, snippet) in FTS mode with the
  untrusted-data note and index status.
  Index build tool: `scripts/build_fts_index.py` (`--check` for CI/ops).
- 2026-12-01 — **T5 shipped**: per-user daily quotas per group (tier defaults
  free 200 index / 10 live, verified_org 1000/50, sponsored, byok), rolling
  burst limit, TTL cache whose hits are free, per-upstream daily budget with a
  90 % warning and a 100 % circuit breaker, spec-defined quota messages, one
  audit row per tool call (`mcp_events`: uid, client, tool, allowlisted arg
  summary, latency, result count, cache hit, group, status, cost) and
  `GET /api/admin/mcp/usage` aggregates (calls by tool/day, quota rejections,
  p95). `get_quota_status` now reads real counters.
  **Live proof:** with `MCP_QUOTA_FREE_INDEX=2`, calls 1-2 succeeded, call 3
  returned the quota message, `get_quota_status` reported 2/2 used, and the
  audit table held three rows (ok, ok, quota).
- 2026-12-01 — **T2 shipped (local parity proven)**: `sightline-mcp` container
  (same image, `python -m mcp_server`), Caddy routes `/mcp`, `/oauth/*` and the
  well-known metadata (graceful reload in the deploy workflow), compose service
  with read-only corpus mount and a small writable `mcp_state` volume shared
  with the web container (consent mints codes in the same DB), deploy +
  rollback parity, and env docs.
  Container parity found and fixed a real defect: MCP stores imported the
  product `config`, whose production guards `sys.exit(1)` — the service now
  resolves all paths from its own settings/env and boots without product config.
  **Proof:** `docker build` OK and the built image served `/healthz` and a
  cited `search_evidence` result over HTTP.
- 2026-12-01 — **T6 shipped**: 6 resources (`sightline://guides/sitrep-format`,
  `sightline://guides/smart-rubric`, one per donor template from the existing
  rule-based registry) and 2 prompts (`draft_sitrep`,
  `draft_proposal_section`) move the writing work to the caller's model; 3
  deterministic tools land (`get_proposal_template`, `check_smart_indicators`,
  `check_section_consistency`). `weekly_brief` was intentionally not shipped —
  D1 turned publications into a future monthly product.
  The SMART/consistency logic is rule-based with a regression test asserting the
  module has no LLM dependency (Sightline bills no inference for these).
- 2026-12-01 — **T7 shipped**: output sanitisation (script/style blocks, HTML
  comments, tags and control characters are neutralised; non-http(s) URLs are
  stripped), prompt-injection fixtures (six payloads including fake tool-call
  JSON, script tags and `javascript:` links) prove the catalogue never changes
  and every payload stays inside the untrusted-data envelope, an explicit
  read-only proof (no write SQL outside the state stores; evidence opens
  `mode=ro`), input-length validation with actionable errors, audit privacy
  tightened (query text — even a prefix — is no longer stored), a 20-call
  concurrency check, and Privacy/Terms clauses describing MCP tool logging,
  the absence of chat content, read-only access and disconnect.
  **Documented deviation:** the MCP SDK ignores unknown tool arguments; safety
  rests on typed schemas and the absence of any raw-SQL tool, and a test proves
  a `sql` argument has no effect.
- 2026-12-01 — **T8 (local part) shipped**: public onboarding page at `/connect`
  (linked from the landing footer) with the copy-able `/mcp` URL, the consent
  flow, what the assistant can do, quota defaults, privacy/read-only statements
  and troubleshooting; `docs/MCP_ONBOARDING.md` (user + operator sections) and
  `docs/MCP_DIRECTORY_SUBMISSION.md` (assets, tool inventory, Claude/ChatGPT
  checklists, post-launch monitoring).
  Remaining T8 acceptance needs production: real connector tests against
  Claude/ChatGPT and publishing the guide — tracked with the rollout.
- 2026-12-01 — **API keys shipped** (Phase 5, programmatic access):
  `mcp_server/api_keys.py` (SHA-256 hashed, prefix shown, 5 active/user,
  immediate revocation, scopes), `GET/POST /api/keys` + `DELETE /api/keys/<id>`
  + `/api/keys/scopes`, and the MCP bearer path accepts `sk_sl_...` keys without
  an OAuth round-trip. `scripts/mcp_e2e_smoke.py --api-key` verifies a key
  against a live service. docs/API_KEYS.md documents issuance, usage, scopes and
  rotation. Live proof: key created via the app API → tools/list 200 over MCP →
  revoke → 401.
- 2026-12-01 — **deploy preflight** added (`scripts/preflight_deploy.py`):
  required env (SECRET_KEY, RELIEFWEB_APPNAME), dangerous flags must be off
  (MCP_DEV_MODE/DESKTOP_MODE/DEV_AUTH_BYPASS), Caddyfile/pipeline/backup files,
  disk headroom, BYOK key permissions, and with `--remote` the public health,
  OAuth metadata and the 401-on-/mcp check.
- 2026-12-02 — **Client compatibility round** (after Claude connected live):
  the MCP transport now answers POSTs with plain JSON (`MCP_JSON_RESPONSE=1`,
  default) because the SDK's SSE mode rejects `Accept: application/json` with
  406 — the behaviour ChatGPT-style connectors exhibit. Dynamic client
  registration also accepts any https callback on ChatGPT/Claude hosts
  (`chatgpt.com`, `chat.openai.com`, `claude.ai`, `claude.com`), since their
  callback paths change between releases; PKCE still protects the exchange.
- 2026-12-02 — **Live client verification**: Claude (web/desktop) connects and
  uses all read tools; **ChatGPT personal account connects via developer mode**;
  Gemini path is server-ready (static client) pending the owner's UI run.
- 2026-12-02 — **SITREP bundle + citation gate** (client-side generation):
  `build_sitrep_bundle` returns visible pipeline steps, cited section evidence,
  tiered indicators and the format guide; `check_sitrep_citations` is the
  deterministic anti-hallucination check (numeric sentences need a citation,
  score >= 80 passes). New `generate` quota group: free 1/day, verified 5/day,
  BYOK 10/day; read quotas raised (500 index / 30 live) because local reads have
  no upstream cost. docs/MCP_SITREP_BUNDLE.md documents the contract and the
  deliberate decision not to expose raw database access.
- 2026-12-02 — **Draft scoring + quota requests**: `score_sitrep_draft`
  combines the SITREP eval harness with the deterministic citation audit and
  stores only scores (`sitrep_quality_scores`, admin summary at
  `/api/admin/mcp/sitrep-quality`); `/connect` gained a trackable quota-increase
  form posting to `/api/access-requests` (stored in the growth DB, admin listing
  at `/api/admin/access-requests`). Bundle responses now include remaining quota
  and the reset time.
- 2026-12-03 — **Admin/premium metering fixed**: MCP bearer tokens carry no
  role, so an admin was still treated as free and hit the 1/day SITREP bundle
  limit. The consent endpoint now mirrors the product role onto the MCP tier
  (admin/premium/verified), and `MCP_ADMIN_UIDS` is an env fallback. The owner's
  active uids were set to admin on production and verified as unmetered.
- Next: **prod rollout** (needs owner approval to push): run
  `scripts/preflight_deploy.py --remote` after deploy, `prepare_corpus.py` for
  the real corpus, then the real connector tests and directory submissions.
