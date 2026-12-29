# Tool Inventory

The chat agent binds **32 native tools by default** for free and premium users (31 for free,
which have no `sql_query`), and 37 for admins, who also get the five ingest/convert tools.
Optional keyed sources (ACLED, UNHCR API, FIRMS, GIEWS) and MCP servers add more when they
are configured. The public MCP server has its own 23 read-only tools, all answered from
Sightline's stores (see `docs/MCP_ONBOARDING.md`). Admin check: `GET /api/agent/capabilities`
with a Bearer token, or Admin > Observability > Tool Usage.

Several chat tools are composites (`reliefweb_api/composite_tools.py`): they call the
per-source tools internally, so each source keeps its local-first path, live fallback and
provenance. The per-source tools stay importable and keep their names in `LOCAL_FIRST_TOOLS`.

## Native tools

| Group | Tool | Source | Notes |
|---|---|---|---|
| ReliefWeb | `search_sitreps` | live | Report search with country, theme, source, date filters |
| ReliefWeb | `search_knowledge_base` | local (FTS5) | Full-text search over the ingested corpus, preferring several reports over many passages from one; with a country filter, `primary_country` marks a report that lists another country first; `CHAT_KB_BACKEND=chroma` reverts |
| ReliefWeb | `get_report` | local corpus / live | One report by id or URL; `detail` = summary, full, pdf |
| ReliefWeb | `search_disasters` | live | By status, or by `start_date` / `end_date` |
| ReliefWeb | `get_recent_updates` | live | `kind` = headlines, analysis, summary |
| ReliefWeb | `search_sources` | live | Organisation lookup |
| ReliefWeb | `ingest_report_from_api`, `ingest_reports_batch`, `convert_report_to_markdown`, `convert_report_to_json`, `convert_reports_batch` | live, writes | Admin only |
| Displacement and funding | `get_displacement` | local first | HDX/IOM DTM and IDMC IDPs; HDX and UNHCR refugees; `kind`, `detail`, `year` |
| Displacement and funding | `get_funding` | local first | HDX appeal funding and OCHA FTS plans for a year |
| HDX | `hdx_get_country_overview`, `hdx_get_data_availability` | live | Needs `HDX_APP_IDENTIFIER` |
| HDX | `hdx_get_ipc_phases` | local first | IPC phase 3+ population |
| HDX | `hdx_get_conflict_events` | live | ACLED data via HDX |
| HDX | `hdx_get_wfp_food_prices` | local first | WFP market prices (`WFP_LOCAL_MAX_AGE_DAYS`) |
| Indicators | `query_indicators`, `indicator_availability` | local | Tiered indicator store |
| GDACS | `gdacs_get_alerts` | local first | Hourly hazard store; `event_id` returns one alert's detail (live) |
| Natural events | `eonet_events` | local first | NASA EONET via the hazard store |
| Media signals | `gdelt_news_signals` | local | GDELT headlines from the hourly `news_signals` store; unverified (tier 3) |
| IFRC | `ifrc_appeals` | live | Emergency appeals |
| News | `news_search`, `news_headlines` | live | Needs `NEWS_API_KEY` |
| Weather | `weather_get_forecast`, `weather_get_air_quality` | live | Place names are geocoded automatically |
| World Bank | `worldbank_country_profile` | live | `indicator_code` returns one indicator |
| IMF | `imf_indicator` | live | Macro series |
| WHO | `who_health_indicator` | live | Health indicators |
| FX | `fx_convert` | live | ECB rates via Frankfurter; amount 1 = the rate |
| OSM | `osm_query_nearby` | live | Nearby infrastructure |
| Skills | `list_humanitarian_skills`, `load_humanitarian_skill`, `check_humanitarian_ethics` | local | Methodology and Do No Harm check |
| SQL | `sql_query` | local | Premium and admin only |

Optional, when configured: ACLED (2 tools, `ACLED_EMAIL`+`ACLED_PASSWORD` or `ACLED_API_KEY`),
UNHCR API (3 tools, `UNHCR_API_KEY`), FIRMS (1 tool, `FIRMS_MAP_KEY`), GIEWS (2 tools,
`GIEWS_ENABLED=true`).

## MCP tools

| Server | Count | Requirement | Purpose |
|---|---|---|---|
| arXiv | 19 | `uvx` installed | Academic paper search, download, abstract, citation graph |
| sequential-thinking | 1 | `npx` installed | Structured reasoning for Deep Think mode |
| Brave Search | 8 | `MCP_BRAVE_ENABLED=true` + `BRAVE_API_KEY` | Web/news/image/video/local search, summarizer |

## Local-first tools

Ten chat tools can answer from Sightline's local stores (indicator store and hazard store)
instead of calling the live API. They fall back to the live API when local data is missing or past its
freshness limit. The `LOCAL_FIRST_TOOLS` environment variable controls them (default: all on):

| Value | Effect |
|---|---|
| unset, empty, `1`, `all`, `on` | All ten tools (default) |
| `0`, `off` | Disabled: every tool calls the live API |
| comma-separated tool names | Only the listed tools, e.g. `hdx_get_idps,unhcr_population` |

The covered tools are `hdx_get_idps`, `hdx_get_refugees`, `hdx_get_ipc_phases`,
`unhcr_population`, `idmc_displacement`, `hdx_get_funding`, `fts_get_funding_plan`,
`fts_get_funding_gap`, `gdacs_get_alerts` and `eonet_events`. The chat agent reaches the displacement and
funding ones through `get_displacement` and `get_funding`, which call them internally, so the flag values keep
the per-source names.

- `hdx_get_funding`, `fts_get_funding_plan` and `fts_get_funding_gap` serve per-appeal funding
  (`scope: "per_appeal"`, with `appeals` and `regional_appeals`). OCHA FTS is the primary source and HDX
  HAPI fills in appeals FTS does not answer. Appeals are never summed.
- An FTS appeal can carry a `donors` block: the top donors (name, amount and `share_pct` of the donor total),
  the donor count and the remainders (`others_usd`, `shared_usd`, `not_specified_usd`). It has its own
  `as_of_date` and is usable for 10 days. On a regional plan the donors describe the whole plan.
- The FTS tools serve locally for the requested `year` (`0` means the current year) and go live when
  nothing is stored for that year. The live path reads the plan list, fetches the flow of at most five
  plans, and stops on a rate limit.
- `gdacs_get_alerts` and `eonet_events` read active events from the hourly hazard store
  (`live_hazards`) and serve them while the feed's last successful check is within its hard
  max age (24 h); an empty result from a fresh store is a valid "no active events" answer.
  An alert's detail (`gdacs_get_alerts` with `event_id`) stays live.

- The three HDX tools accept `detail=true` to force the live path when you need the
  per-location breakdown. Local answers carry country totals only.
- `unhcr_population` serves locally only when `year` is `0` or matches the stored year. The
  global table (`iso3=""`) and `idmc_displacement` with `iso3=""` (global ranking) stay live.
- Local payloads are JSON whose first key is `served_from`: `local` (fresh) or `local_stale`
  (served with a warning because the source is past its freshness TTL). Local payloads also
  carry `scope: "country_totals"`, a `note`, and per-point `source_url`, `reference_period`
  and `fetched_at`.
- Measure the effect with `python scripts/tool_usage_report.py --days 7 [--tools a,b] [--json]`.
  It reads `obs.db` read-only and prints calls, error rate, p50/p95 latency and local share
  per tool.

## Enabling optional sources

Add keys to `.env` and restart the app container:

```env
ACLED_EMAIL=
ACLED_PASSWORD=
# or ACLED_API_KEY=
UNHCR_API_KEY=
FIRMS_MAP_KEY=
GIEWS_ENABLED=false
MCP_BRAVE_ENABLED=false
BRAVE_API_KEY=
```

`FTS` and `Overpass` require no key. `HDX` and `News` bind tools even when keys are absent,
but calls fail at runtime; configure keys for production use.

## Tool health

- Admin > Observability > Tool Usage: calls, error rate, p95 latency per tool.
- Admin > Errors (`kind=tool`): structured tool failures (auth, timeout, schema pending).
- Startup logs distinguish `initialized` from `disabled`.
- Tool calls are retried for transient timeout/429/5xx errors; repeated failures open a
  short circuit breaker per tool (`agent/tool_resilience.py`).
