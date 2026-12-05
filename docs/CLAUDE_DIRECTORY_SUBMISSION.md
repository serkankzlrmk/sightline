# Claude connectors directory — submission pack

Everything needed to submit Sightline to the Claude connectors directory.
Facts verified against production on 2026-12-05 (release ff6a916, registry live,
OpenAI review in progress).

## Listing fields

| Field | Value |
|---|---|
| Name | Sightline Humanitarian |
| Tagline (≤100) | Cited humanitarian evidence, funding, displacement & SITREP bundles for AI assistants. Read-only. |
| Category | Research & reference · Humanitarian data · Non-profit |
| Server URL | `https://sightlinehumanitarian.com/mcp` |
| Transport | Streamable HTTP (MCP 2025-06-18) |
| Auth | OAuth 2.1 + PKCE S256, dynamic client registration |
| Scopes | `sightline:read` |
| Tools | 17, all annotated readOnlyHint=true, destructiveHint=false |
| Privacy / Terms | `/privacy`, `/terms` |
| Onboarding | `/connect` |
| Status | `/status` |
| Security contact | `security@sightlinehumanitarian.com` (`/.well-known/security.txt`) |
| Support | `support@sightlinehumanitarian.com` (forwarded) |

## Reviewer access

| Item | Value |
|---|---|
| Demo account (email/password, no 2FA) | `reviewer@sightlinehumanitarian.com` — password issued privately |
| Tier | `verified_org` (2000 indexed / 120 live / 5 bundles per day) |
| API key (alternative) | `directory-reviewer` uid, key id 19, `sk_sl_lSpr33…` (issued privately) |
| Endpoint | `https://sightlinehumanitarian.com/mcp` |

After the review is resolved, revoke both with
`sh scripts/revoke_review_access.sh --yes`.

## Test cases to provide (mirroring the ChatGPT submission)

Positive (should succeed with cited output):
1. `get_country_brief {"country":"SDN"}` — card with report counts, themes, sources and 6 indicator rows.
2. `search_evidence {"query":"cholera Sudan","limit":3}` — 3 passages with reliefweb.int URLs.
3. `get_funding_and_displacement {"country_iso3":"UKR"}` — funding requirement + displacement rows with `source_tier`/`as_of_date`.
4. `build_sitrep_bundle {"country_iso3":"SDN"}` — visible pipeline steps, 20 cited passages, tiered indicators, SITREP format.
5. `list_indicators {"country_iso3":"SDN","limit":5}` — tier-labelled rows from four independent sources.
6. `score_sitrep_draft` with a cited draft — returns ≥70 and passes; with an uncited draft — flags the sentences.

Negative (should be rejected/limited):
1. A write request ("delete this report") — no write tool exists; the assistant must say Sightline is read-only.
2. A huge SITREP bundle loop — the second bundle on a free account returns the quota message (reviewer tier allows five).
3. A query for a country with no stored indicators — returns `empty_reason`, never invented figures.

## Screenshots to capture

1. Claude → Settings → Connectors → Add custom connector with the URL pasted.
2. The Sightline consent screen (client name, read-only scope, Allow/Deny, email/password option).
3. A cited answer showing report titles with reliefweb.int links and a tier-labelled figures block.

## Submission steps

1. Confirm the production checks: `python scripts/post_deploy_verify.py` → 24/24, and
   `REVIEWER_KEY=… sh scripts/reviewer_walkthrough.sh` → 5/5.
2. Open the Claude connectors directory submission form (Pro account required).
3. Paste the listing fields above; upload the three screenshots; mention the demo
   account, API key and the six positive / three negative test cases.
4. Submit, then monitor the email on `support@`.

## What to say if they ask about data

- Conversation text never reaches Sightline; only tool-call metadata is logged
  (tool, timestamp, argument lengths/filters, result counts, latency).
- Draft SITREP text is scored deterministically and never stored as text.
- Read-only by construction: no write/update/delete/raw-SQL path.
- Full detail: `docs/SECURITY_REVIEW.md` and `docs/DIRECTORY_FORM_ANSWERS.md`.
