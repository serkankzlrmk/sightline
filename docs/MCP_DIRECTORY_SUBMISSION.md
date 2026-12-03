# Getting Sightline into the assistant marketplaces

Three different doors, three different processes. **Reality check (2026-12-03):**
the exact programme names, review criteria and submission forms change frequently
and some are region/plan dependent. Treat this page as the prepared pack plus the
honest status of each route — verify the current form in the vendor console
before submitting.

## 0) What is already ready (verified in production)

| Requirement | Status |
|---|---|
| Public streamable-HTTP MCP endpoint | `https://sightlinehumanitarian.com/mcp` |
| OAuth 2.1 + PKCE, dynamic client registration | working (Claude, ChatGPT personal) |
| Static client for clients without DCR (Gemini) | working |
| Read-only tool surface (17 tools), no writes/raw SQL | verified |
| Privacy policy + Terms with MCP clauses | `/privacy`, `/terms` |
| Onboarding page for humans | `/connect` |
| Security contact file (RFC 9116) | `/.well-known/security.txt` |
| Human status page | `/status` |
| Health endpoints | `/api/health`, MCP `/healthz` |
| Official MCP Registry manifest | `server.json` in the repo root |
| Quality evidence (gates + scorecard) | `docs/DATA_QUALITY.md`, admin APIs |
| Rate limits, quotas, audit log | documented in `docs/MCP_QUOTAS.md` |

Still needed before any submission: **512×512 icon PNG** (the current logo files
are placeholders), a monitored **support@ mailbox**, and a **reviewer test
account/key** (see §5).

## 1) Official MCP Registry (the easiest, no vendor review)

The registry at `registry.modelcontextprotocol.io` lists MCP servers; clients and
directories can consume it. Our `server.json` already follows the schema:

```bash
# namespace io.github.serkankzlrmk is verified through the GitHub account
npx @modelcontextprotocol/publisher@latest validate server.json
npx @modelcontextprotocol/publisher@latest publish server.json
```

If the CLI name has moved, publish from the registry's web flow with the same
`server.json`. This is the first thing to do: it is free, public and gives a
canonical listing other clients can index.

## 2) Claude (Anthropic)

- **Custom connectors** (what we use today) need no listing: any Claude user can
  add `https://sightlinehumanitarian.com/mcp` with OAuth.
- **Claude connectors directory** (public discovery) is a submission programme
  with review. Requirements we can meet and must document: OAuth flow, clear tool
  descriptions, privacy policy, support contact, no destructive tools, consented
  read-only access, and a reviewer walkthrough. Prepare: 3 screenshots (connector
  setup, consent screen, a cited answer), the listing copy below, and a reviewer
  account.
- Submit through the Anthropic connectors/developer console when the form is
  available to the account; recheck the current URL before sending.

## 3) ChatGPT (OpenAI)

- **Developer mode / custom connector** works today (personal account; managed
  workspaces need the admin to enable MCP). No listing required.
- **App/connector directory**: OpenAI's programme requires an app review and, in
  most cases, developer/organisation verification. Expect: security review of
  OAuth, data-handling disclosure, privacy policy, rate limits, support contact,
  and a working review build. Availability depends on plan and region — do not
  promise a date.
- The listing copy and tool inventory below are written to be reusable there.

## 4) Google Gemini

Two separate paths, neither is a consumer "marketplace":

- **Gemini CLI extensions**: an extension manifest (`gemini-extension.json`) plus
  docs; can be published to the Gemini CLI extension gallery.
- **Gemini Enterprise / Workspace connectors**: an admin installs the connector
  for the organisation. Google requires an OAuth client (we ship the static
  `sightline-gemini` client) and, for verification, domain ownership plus OAuth
  consent screen review.
- The consumer Gemini app's custom-connector UI asks for client id/secret — that
  is the path already supported (docs/MCP_ONBOARDING.md → Gemini).

## 5) Reviewer test access (required by every programme)

Reviewers must be able to exercise the tools without an organisation account:

1. Create a dedicated account `reviewer@sightline...` with the `verified_org`
   tier.
2. Issue a read-only API key (`sk_sl_…`) for it from the admin panel — API keys
   bypass OAuth and are instantly revocable.
3. Provide: the key, the endpoint, 3 example calls (search, country brief,
   SITREP bundle) and the expected shape of the answer (with citations).
4. Set a short expiry and revoke after review.

```bash
curl -s https://sightlinehumanitarian.com/mcp \
  -H "Authorization: Bearer sk_sl_…" \
  -H "Content-Type: application/json" -H "Accept: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"get_country_brief","arguments":{"country":"SDN"}}}'
```

## 6) Listing copy (reusable)

| Field | Value |
|---|---|
| Name | Sightline Humanitarian |
| Tagline (≤100) | Cited humanitarian evidence, funding and displacement data for AI assistants. |
| Long description | Sightline connects an AI assistant to 5,000+ humanitarian reports, tiered funding/displacement indicators (OCHA FTS, IOM DTM, HDX, UNHCR), country briefs and SITREP bundles. Read-only, OAuth-secured, every figure carries a source. |
| Categories | Research & reference · Humanitarian data · Non-profit |
| Website | `https://sightlinehumanitarian.com` |
| Onboarding | `https://sightlinehumanitarian.com/connect` |
| Privacy / Terms | `/privacy`, `/terms` |
| Support | `support@sightlinehumanitarian.com` (monitored) |
| Security contact | `security@sightlinehumanitarian.com` |

Tool inventory to declare (all read-only): `search_evidence`, `browse_corpus`,
`list_reports`, `get_report`, `list_indicators`, `get_funding_and_displacement`,
`get_country_brief`, `list_sitreps`, `get_sitrep`, `get_index_status`,
`get_quota_status`, `build_sitrep_bundle`, `check_sitrep_citations`,
`score_sitrep_draft`, `get_proposal_template`, `check_smart_indicators`,
`check_section_consistency`.

## 7) Pre-submission hardening checklist

- [x] OAuth 2.1 + PKCE, rotating refresh tokens, revocation
- [x] Static client for DCR-less clients (Gemini)
- [x] Read-only enforcement (no write/raw-SQL path)
- [x] Citation requirement + deterministic citation checker
- [x] Quotas, burst limits, audit log, admin unmetered + premium assignment
- [x] Privacy policy covering tool-call logging and no conversation access
- [x] `/.well-known/security.txt`, `/status` page
- [x] Official registry `server.json`
- [ ] 512×512 icon PNG (replace placeholder logo)
- [ ] `support@` / `security@` mailboxes monitored
- [ ] Reviewer account + API key created and documented
- [ ] Uptime monitor (external) + public incident note
- [ ] 3 screenshots + a 60–90 s demo recording for the listing

**What I can do next:** prepare the icon asset pipeline, the reviewer account
flow, and the extension manifests (`gemini-extension.json`, ChatGPT app
metadata) — all code-side work that does not depend on vendor forms.
