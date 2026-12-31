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
`search_evidence` | every chunk (BM25 ranking) with citations, preferring several reports over many passages from one; with a country filter, `primary_country` marks an item whose report lists another country (or World) first |
`get_report` | metadata, URL and chunk count of one report by id |
`get_report_passages` | the stored text of one report in order, or only the passages matching a query, with chunk ids for citation |
`get_report_tables` | the numeric tables of a recent PDF report with their rows and columns, by query or page |
`list_indicators` | every tiered indicator row (funding, IDPs, refugees, returnees) |
`get_country_brief`, `get_funding_and_displacement`, `list_sitreps`, `get_sitrep` | country cards, indicator summaries, existing analyses |
`build_sitrep_bundle` | the evidence bundle for a report, with visible pipeline steps |
`check_sitrep_citations` | deterministic citation audit of a draft |
`score_sitrep_draft` | the final gate on a finished draft: structure, citations and the outside-context section |
`verify_claims` | checks that the cited passage or report contains each figure in a claim (textual presence, deterministic), and that the words next to each found figure agree with the claim (context) |
`add_external_context` | builds the "Context from outside Sightline" section from web findings the client opened; it neither fetches nor verifies them |

Paging: `list_reports`, `get_report_tables` and `get_report_passages` (without a query) continue with `next_cursor`; pass it back as `cursor`, and it is absent on the last page. `browse_corpus` and `list_indicators` continue with `next_offset`; pass it back as `offset`, and it is `null` on the last page. A page can hold fewer rows than `limit` when the response size limit is reached, so follow the position until it is absent or `null` rather than stopping at a short page. The `country` filter of `list_reports` and `browse_corpus` matches exactly: use an ISO3 code (e.g. `SDN`) or the full English country name (e.g. `Sudan`). When a country filter matches no report and the name is not a known country, the response carries a `country_note`, which lists similar names stored in the corpus (e.g. `Mayotte (France)` for `Mayotte`).

A finished SITREP ends with `score_sitrep_draft`. The section "Context from outside Sightline" is
always required, even when nothing was searched. The gate needs
its heading and notice verbatim, one `Search status:` line (`searched`, `searched_no_results` or
`not_searched`) and items as `- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://...`.
Web material never goes in Key Figures, and `Search status: not_searched` passes.
In `sources_json`, item n of the list is [n].

`verify_claims` returns `outside_corpus` for a URL outside Sightline: it is not checked, neither
supported nor false. The URL of an indicator Sightline stores (such as an OCHA FTS or IDMC page
it returned) gives `citation_not_found` with a reason; that alone is not a reason to remove its figure:
check it with `get_funding_and_displacement` or `list_indicators`. Build the outside-context
section with `add_external_context`.

Passages and figure checks carry `page_start` and `page_end`: the 1-based PDF page
numbers from text extraction (the page a PDF viewer shows, which can differ from the
printed page label). They are `null` for HTML text and for PDF reports ingested before
the page backfill ran, so a client cites a page only when it is set.

`verify_claims` accepts an optional `page` (one page) or `pages` (`"12"` or `"12-13"`)
for the page a claim cites. Each found number then carries `page_match`: `true` or
`false` when the passage's pages are known, `null` when they are not. A page mismatch
is a warning, not a failure, because printed page labels can differ from PDF page
numbers.

Each found number also carries `context` (`consistent`, `weak`, `conflicting` or
`unverified`), with `context_basis` (the layout it was read from, such as a table cell
or a sentence) and the claim words that were and were not found next to it. A
`conflicting` context means the source names a different group, sex, quarter or year
next to the figure; the item then has the status `context_conflict`, which is not
supported: check the row. `weak` is not a failure. The check is lexical, uses a short
list of qualifiers, and reads flattened PDF tables less reliably than pipe tables.

For a figure from a table, cite the `table_id` from `get_report_tables`, add `row` and
`column` (their full label texts; a note in brackets may be left out), and put one figure in
each claim. The figure is then looked up in the cells of that table, and each found number
carries the `row` and `column` it was found in. A figure that is only in another row or
column than the given one is a `context_conflict`. Labels named in the claim text are
compared too: in a claim with one figure, a different row or column than the named one is a
`context_conflict` (except the total row); in a claim with several figures it is `weak`,
because the name may belong to another figure. The context is also `weak` when the claim
names no row, names several, gives a label that the table repeats, or uses a word that only
the header of another column has. The check compares labels, not meaning: it does not notice
a negation ("not reached") or a place that is not in the table. A label that is not in
the table gives `citation_not_found` with similar labels. `table_id` values change when a
report's tables are read again, so take them from a fresh call.

`get_report_tables` covers reports whose PDF was read by the table job (recent reports).
A table whose rows or columns could not be told apart reliably is left out, so a missing
table does not mean that the report has none.

The check is deliberately cautious, because a false `context_conflict` demotes a correct
claim:

- **Generic and specific groups are related, not conflicting.** Refugee returnees is a
  specific kind of refugees, and IDP returnees of IDPs. A claim about refugees next to a
  source figure for refugee returnees (or the reverse) gives `weak`, with the reason
  "a related group is named near the figure". Refugee returnees against IDP returnees,
  or refugees against IDPs, still conflict.
- **A year or quarter elsewhere in a sentence is not a conflict.** In running text, a
  different year or quarter is often another figure's period, so it gives `weak`. A
  year or quarter conflicts only in a table cell, a table column, an aligned table
  value, or in a segment where two or more figures each have their own year or quarter.
- **A label before a figure does not decide its group on its own.** A figure with no
  other figure in its sentence is read against the whole sentence, so "Compared with host
  communities, 8% of refugee returnees ..." gives `weak`, not a conflict. Two or more
  figures are split only where the wording clearly separates them.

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
