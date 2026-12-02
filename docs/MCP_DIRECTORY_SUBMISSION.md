# MCP directory submission — assets and checklist

Prepared material for the Claude connector directory and ChatGPT (developer mode /
connector programme). Fill the placeholders only after the production endpoint passes
`docs/MCP_ONBOARDING.md` → "For operators".

## Common assets

| Asset | Value / status |
|---|---|
| Name | Sightline Humanitarian |
| Short description (≤100 chars) | Cited humanitarian evidence, funding and displacement data for AI assistants. |
| Long description | Sightline connects your AI assistant to a curated corpus of humanitarian reports (ReliefWeb), standardized displacement and funding indicators (IOM DTM, OCHA FTS, HDX, UNHCR), country briefs and situation reports. Read-only, OAuth-secured, no inference cost to you. |
| Server URL | `https://sightlinehumanitarian.com/mcp` |
| Transport | Streamable HTTP |
| Auth | OAuth 2.1 + PKCE (dynamic client registration supported) |
| Scopes | `sightline:read` |
| Privacy policy | `https://sightlinehumanitarian.com/privacy` |
| Terms | `https://sightlinehumanitarian.com/terms` |
| Onboarding page | `https://sightlinehumanitarian.com/connect` |
| Support contact | *(set before submission)* |
| Icon | 512×512 PNG under `static/` *(export from logo before submission)* |
| Categories | Research & reference · Humanitarian data · Non-profit |

## Tool inventory to declare

`search_evidence`, `get_funding_and_displacement`, `get_country_brief`, `list_reports`,
`get_report`, `list_sitreps`, `get_sitrep`, `get_index_status`, `get_quota_status`,
`get_proposal_template`, `check_smart_indicators`, `check_section_consistency`.
All annotated read-only; no destructive tools.

## Claude submission checklist

- [ ] Production `/mcp` public checks pass (`docs/MCP_ONBOARDING.md` operator section)
- [ ] Custom connector test completed with a real account (consent, tool call, disconnect)
- [ ] Privacy policy states tool-call logging and that chat content is not received
- [ ] Support email monitored
- [ ] Screenshots: connector setup, consent screen, sample cited answer
- [ ] Submit via the Claude connectors directory form (recheck current URL before submitting)

## ChatGPT — what is actually possible (checked 2026-12-02)

- **Developer mode is the working path today**: ChatGPT → Settings → Connectors
  → Advanced/Developer mode → add a custom MCP connector with the URL
  `https://sightlinehumanitarian.com/mcp` and OAuth. That is what the owner is
  testing; no directory approval is needed for personal/testing use.
- **Public discovery ("search Sightline in ChatGPT") is a separate programme**
  whose availability depends on the OpenAI plan/region and changes frequently.
  We cannot guarantee or promise a listing; check the current Connectors/Apps
  docs in the ChatGPT UI before relying on it.
- The server side is already compatible: OAuth metadata discovery, DCR for
  `chatgpt.com`/`chat.openai.com` callbacks, PKCE, and JSON responses for
  `Accept: application/json` clients.

## ChatGPT submission checklist

- [ ] Verify the current OAuth redirect URI from OpenAI docs; add it to
      `MCP_OAUTH_REDIRECT_PATTERNS` / the DCR allowlist if not already covered
- [ ] Developer-mode connector test (connect, call `search_evidence`, revoke)
- [ ] Confirm rate limits and quota messages are surfaced correctly to the model
- [ ] Submit through the current connector programme (availability changes; recheck)

## Post-launch

- Monitor `GET /api/admin/mcp/usage` (calls by tool, quota rejections, p95 latency).
- Watch `mcp_events` for error spikes per client.
- Keep `scripts/build_fts_index.py --check` green after each ingest.
