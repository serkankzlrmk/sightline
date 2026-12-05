# Directory form answers (ready to paste)

Copy-paste answers for Claude, ChatGPT and Gemini submission forms. Facts here
are verified against production on 2026-12-03; re-check before submitting if the
release has moved.

## Identity

| Field | Answer |
|---|---|
| App / connector name | Sightline Humanitarian |
| Tagline (≤100 chars) | Cited humanitarian evidence, funding and displacement data for AI assistants. |
| Category | Research & reference / Humanitarian data / Non-profit |
| Website | https://sightlinehumanitarian.com |
| Onboarding | https://sightlinehumanitarian.com/connect |
| Privacy | https://sightlinehumanitarian.com/privacy |
| Terms | https://sightlinehumanitarian.com/terms |
| Support email | support@sightlinehumanitarian.com |
| Security contact | security@sightlinehumanitarian.com (also `/.well-known/security.txt`) |
| Status page | https://sightlinehumanitarian.com/status |
| Server URL | https://sightlinehumanitarian.com/mcp |
| Transport | Streamable HTTP (MCP 2025-06-18) |
| Auth | OAuth 2.1 + PKCE S256, dynamic client registration; static client for clients without DCR |
| Scopes | `sightline:read` |
| Tool count | 17, all read-only |

## Long description

Sightline connects an AI assistant to 5,000+ humanitarian reports, standardized
funding and displacement indicators (OCHA FTS, IOM DTM, HDX, UNHCR), country
briefs and existing SITREP artifacts. Every figure carries a source URL and a
tier label. The server does not write anything: there is no write, update,
delete or raw-SQL path, and the database is opened read-only. Assistants can also
request a SITREP evidence bundle and have their own model write the report, then
run deterministic citation and quality checks before delivering it.

## Data questions (typical security review)

**What user data do you store?**
Only what is needed to run the connector: the user's Firebase uid, OAuth client
identifiers and hashed tokens, and per-call audit rows (tool name, timestamp,
argument *lengths*/filters, result counts, latency). The conversation text is
never sent to Sightline and is never stored. Draft reports are scored locally on
the server but only the numeric scores are retained, not the text.

**How long do you retain it?**
OAuth tokens: until expiry/revocation (access 1 h, refresh rotating). Audit rows:
retained for quota integrity and abuse review (currently 90 days by policy, pruned
by the daily job). API keys: until revoked, shown once at creation (SHA-256 hash
stored).

**Where is data processed and stored?**
A single Hetzner Cloud server in the EU (Germany). SQLite databases on an
encrypted-at-rest volume (provider-level), reached by the web and MCP containers
on a private Docker network. TLS everywhere via Caddy (HSTS, TLS 1.2+).

**Subprocessors**
Hetzner (hosting), GitHub (CI/CD, container registry), Google (Firebase auth,
optional GA4), OpenRouter/the configured LLM provider only for Sightline's own
in-app generation (not for MCP tool calls), ReliefWeb/HDX/UNHCR/IFRC/WHO/IMF for
source data. Full list in the privacy policy.

**Any data resold or used for model training?**
No. Sightline does not train models on user data; tool responses are source data
from public humanitarian feeds with attribution.

## Security questions

**Authentication**: OAuth 2.1 authorization code flow with mandatory PKCE S256,
rotating refresh tokens, family revocation on revoke; API keys (`sk_sl_…`) as an
alternative bearer credential, SHA-256 hashed at rest, 5 active per account.

**Transport / origin protection**: TLS only; DNS-rebinding protection with an
allowlist of hosts and origins; strict CSP on the public pages; `X-Frame-Options:
DENY`, `X-Content-Type-Options: nosniff`.

**Isolation**: separate MCP service container; corpus volume mounted read-only for
the MCP process (the WAL file needs write access; the application opens SQLite
`mode=ro`). No shell access from tools.

**Abuse protection**: per-account daily quotas per group, 30 req/min burst limit,
per-upstream budget breaker, structured audit log, admin-unmetered tier, token
revocation endpoint (RFC 7009).

**Prompt-injection handling**: retrieved content is wrapped as untrusted data with
an explicit instruction; tool descriptions state the citation contract; a
deterministic citation checker flags numeric claims without sources.

**Vulnerability reporting**: `security@sightlinehumanitarian.com`; policy and
expiry published at `/.well-known/security.txt`. No bounty programme currently.

**Incident response**: health + uptime checks every 15 minutes from GitHub
Actions; the owner is alerted on failure; runbooks in `docs/SRE_RUNBOOK.md`;
database and MCP state backed up nightly with a documented restore procedure.

## Tools to declare (all read-only)

`search_evidence`, `browse_corpus`, `list_reports`, `get_report`,
`list_indicators`, `get_funding_and_displacement`, `get_country_brief`,
`list_sitreps`, `get_sitrep`, `get_index_status`, `get_quota_status`,
`build_sitrep_bundle`, `check_sitrep_citations`, `score_sitrep_draft`,
`get_proposal_template`, `check_smart_indicators`, `check_section_consistency`.

## Test credentials and sample prompts

| Item | Value |
|---|---|
| Reviewer key | issued privately (uid `directory-reviewer`, key id 19, `sightline:read`) |
| Reviewer demo account (email/password, no 2FA) | `reviewer@sightlinehumanitarian.com` · password issued privately · tier `verified_org` |
| Endpoint | https://sightlinehumanitarian.com/mcp |
| Header | `Authorization: Bearer sk_sl_…` + `Accept: application/json` |

Sample calls (expected results in parentheses):

1. `get_country_brief {"country":"SDN"}` — country card with report counts, themes,
   sources and 6 indicator rows.
2. `search_evidence {"query":"cholera Sudan","limit":3}` — 3 cited passages with
   reliefweb.int URLs.
3. `get_funding_and_displacement {"country_iso3":"UKR"}` — funding requirement and
   displacement rows with `source_tier` and `as_of_date`.
4. `build_sitrep_bundle {"country_iso3":"SDN"}` — visible pipeline steps, cited
   section evidence, tiered indicators and the SITREP format (one per day on
   free; reviewer tier has five).
5. `check_sitrep_citations {"text":"…"}` — uncited numeric sentences and a score.

## What makes the listing trustworthy

- Every figure carries a source URL; unsourced numbers are flagged.
- Tier labels separate official figures from context and unverified telemetry.
- Read-only by construction, revocable at any time.
- Public data-quality scorecard, security contact and status page.
