# Connecting Sightline from any MCP client

Sightline exposes one remote MCP endpoint:

```
https://sightlinehumanitarian.com/mcp
```

It supports two authentication styles, so almost every MCP client can connect:

| Style | When to use | How |
|---|---|---|
| **OAuth 2.1** (dynamic registration + PKCE) | clients that open a browser (Claude, ChatGPT personal/developer, Cursor, VS Code, Cline) | add the URL, choose OAuth, sign in, Allow |
| **API key** (`Authorization: Bearer sk_sl_…`) | CLIs, agents, scripts, clients without OAuth | create a key in `/app`, send the header |

The server answers POSTs with plain JSON (`Accept: application/json` works) and also
serves SSE clients. Redirect URIs for dynamic clients are limited to Claude/ChatGPT
hosts plus any Google-hosted callback for the static Gemini client.

## Workspace policy note (ChatGPT)

ChatGPT organises accounts into **workspaces**. Custom connectors / MCP can be
disabled for a workspace by its administrator, and the brand-new "plugin creator"
GPT is not the right tool for connecting an MCP server. Two correct routes:

1. **Personal ChatGPT account** (no workspace): Settings → Connectors →
   *Advanced / Developer mode* → *Add custom connector* → paste the URL → OAuth.
   Availability depends on plan and region.
2. **Managed workspace**: the administrator enables connectors / apps (MCP
   access) in the workspace admin settings first, then members can add it.

Neither route is guaranteed by OpenAI; if both are unavailable, use one of the
clients below — they speak the same protocol.

## Client snippets

### Cursor (desktop)

`~/.cursor/mcp.json` (or Settings → MCP → Add):

```json
{
  "mcpServers": {
    "sightline": {
      "url": "https://sightlinehumanitarian.com/mcp"
    }
  }
}
```

Cursor opens the browser for the OAuth consent page on first use.

### VS Code (Copilot agent mode, MCP support)

`.vscode/mcp.json` in the workspace:

```json
{
  "servers": {
    "sightline": {
      "type": "http",
      "url": "https://sightlinehumanitarian.com/mcp"
    }
  }
}
```

### Cline / Roo Code (VS Code extensions)

MCP settings → *Remote servers* → add `https://sightlinehumanitarian.com/mcp`
with transport `streamable HTTP`; choose OAuth when prompted.

### Claude Code / Claude Desktop / Claude web

- Web/desktop: Settings → Connectors → Add custom connector → the URL.
- Claude Code: `claude mcp add --transport http sightline https://sightlinehumanitarian.com/mcp`

### Google Gemini

Gemini's connector dialog does not support dynamic registration. Use the
organisation's static client credentials (`sightline-gemini` + secret from the
admin panel); see `docs/MCP_ONBOARDING.md`.

### Scripts / agents / n8n / LangGraph

Use an API key — no browser round-trip:

```bash
curl -s https://sightlinehumanitarian.com/mcp \
  -H "Authorization: Bearer sk_sl_…" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Or with the MCP Python SDK:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client(
    "https://sightlinehumanitarian.com/mcp",
    headers={"Authorization": "Bearer sk_sl_…"},
) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
```

## Full read access, zero write access

The connector can see the whole dataset — every indexed report, every chunk via
search, every indicator row — through curated read-only tools:

| Tool | What it reads |
|---|---|
`browse_corpus` | every report, newest first, with filters (country, publisher, theme, dates), pagination and corpus stats |
`search_evidence` | every chunk (BM25 over 241k chunks) with citations |
`get_report` | metadata, URL and chunk count of one report by id |
`get_report_passages` | the stored text of one report in order, or only the passages matching a query, with chunk ids for citation |
`list_indicators` | every tiered indicator row (funding, IDPs, refugees, returnees) |
`get_country_brief`, `get_funding_and_displacement`, `list_sitreps`, `get_sitrep` | country cards, indicator summaries, existing analyses |
`build_sitrep_bundle` | the evidence bundle for a report, with visible pipeline steps |
`check_sitrep_citations` | deterministic citation audit of a draft |
`verify_claims` | checks that the cited passage or report contains each figure in a claim (textual presence, deterministic) |

Passages and figure checks carry `page_start` and `page_end`: the 1-based PDF page
numbers from text extraction (the page a PDF viewer shows, which can differ from the
printed page label). They are `null` for HTML text and for PDF reports ingested before
the page backfill ran, so a client cites a page only when it is set.

There is **no write, update, delete or raw-SQL path** anywhere in the connector:
the database is opened read-only, so "see everything, change nothing, cite
everything" is enforced by construction rather than by policy.

## Support matrix

| Client | Path | Notes |
|---|---|---|
| Claude (web/desktop/Code) | OAuth | verified end-to-end |
| ChatGPT | OAuth | **verified with a personal account** (developer mode); managed workspaces need admin enablement |
| Gemini | static client | organisation-level credentials |
| Cursor / VS Code / Cline | OAuth or API key | standard remote MCP |
| Scripts, agents, n8n | API key | keyed, quota-limited, revocable |

## What to say when a user is blocked

Ask which of these three is true: (a) the assistant has no connector UI at all,
(b) the UI exists but the workspace admin disabled it, (c) the client asked for a
client id/secret. (a) → use another client from this page; (b) → admin enables
connectors, or use a personal account; (c) → Gemini static client credentials.
