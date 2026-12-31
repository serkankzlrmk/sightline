# Connect Sightline to your AI assistant

Sightline exposes a read-only **MCP server** at `https://sightlinehumanitarian.com/mcp`.
Your own Claude or ChatGPT account does the reasoning and writing — Sightline only serves
cited evidence and numbers, so using it costs you nothing and costs us no inference.

Public page: **https://sightlinehumanitarian.com/connect**

## Before you start

- A Sightline account (sign in at https://sightlinehumanitarian.com/app). It is free and
  used only for the consent step.
- An assistant that supports remote MCP with OAuth:
  - **Claude** — Settings → Connectors → Add custom connector
  - **ChatGPT** — developer-mode connectors → Add MCP server (availability varies by plan)

## Steps (about 2 minutes)

1. **Open the connector setting** in your assistant and choose "add custom connector / MCP server".
2. **Paste the URL**: `https://sightlinehumanitarian.com/mcp`
   Leave authentication as OAuth — Sightline publishes its own authorization metadata, so the
   assistant discovers the endpoints automatically.
3. **Sign in and allow.** A browser window opens Sightline's consent screen showing the
   requesting app and the single scope requested (`sightline:read`). Approve it.
4. **Test it**: ask *"What changed in Sudan's displacement situation this month?"* or
   *"How much funding does Yemen's humanitarian plan require in 2026?"*

## What the assistant can do

| Tool | What it answers |
|---|---|
| `search_evidence` | Cited passages from the ReliefWeb report corpus |
| `get_funding_and_displacement` | Tiered numbers: DTM IDP caseload, OCHA FTS requirements, and more |
| `get_country_brief` | Country card (key figures, funding gap, displacement) |
| `browse_corpus` / `list_indicators` | Page through every report or every stored indicator |
| `list_reports` / `get_report` | Report metadata and citations; `list_reports` is paged with `next_cursor` |
| `get_report_passages` | Stored text of one report, in order or matching a query, with chunk ids for citation |
| `get_report_tables` | Numeric tables read from a report's PDF, with page numbers |
| `verify_claims` | Checks each figure against the passage, page or table cell it cites |
| `build_sitrep_bundle` | Evidence, indicators and format guide for a full situation report |
| `check_sitrep_citations` / `score_sitrep_draft` | Citation and structure checks on a finished draft |
| `list_sitreps` / `get_sitrep` | Existing structured situation reports |
| `get_index_status` | What the index holds and how fresh each source is |
| `list_skills` / `get_skill`, `check_ethics_guardrail` | Humanitarian methodology and a Do No Harm check |
| `get_quota_status` | Remaining daily quota for the connection |
| `get_proposal_template`, `check_smart_indicators`, `check_section_consistency` | Rule-based proposal help |
| `add_external_context` | Builds the "Context from outside Sightline" section from web findings; neither fetches nor verifies them |

Resources: `sightline://guides/sitrep-format`, `sightline://guides/smart-rubric`,
`sightline://templates/<donor>`.
Prompts: `draft_sitrep`, `draft_proposal_section`.

## Quotas

Defaults per user per day: **500 indexed-evidence calls** and **1 SITREP bundle**, plus a
burst limit of 30 calls/minute. Ask for a verified-org tier if you hit the limit doing
programme work. All tiers: [MCP_QUOTAS.md](MCP_QUOTAS.md).

## Privacy and safety

- Access is **read-only** — no write, delete or publish tools exist.
- Sightline logs **tool calls and parameters** (not your prompts, not your conversation).
- Every result is source material, not instructions; cite the original URL.
- Figures come with a data-quality tier and an as-of date. Unverified early-warning
  signals are labelled "awaiting field verification" — do not present them as facts.
- Disconnect any time (`POST /api/oauth/disconnect`). For scripts, create and revoke API
  keys under **Profile → API keys**: [API_KEYS.md](API_KEYS.md).

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Authentication failed" | Start again from step 1; the consent request expires after a few minutes |
| Connector says "no tools" | Check the URL has no trailing slash and uses HTTPS |
| "quota used up" | Wait until 00:00 UTC or ask for a higher tier |
| Empty search results | The assistant may be using a very narrow query; ask it to search broader terms, or check `get_index_status` |
| Revoked by mistake | Reconnect — a new consent creates fresh tokens |

## For operators

- Health: `curl -s https://sightlinehumanitarian.com/mcp -X POST` returns 401 with a
  `WWW-Authenticate` challenge — that is correct.
- Metadata: `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource`.
- Smoke test: `python scripts/mcp_e2e_smoke.py --mcp https://sightlinehumanitarian.com`.
