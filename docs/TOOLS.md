# Tool Inventory

Sightline defines 46 native tools and 28 MCP tools. The default deployment activates
**60 tools** (40 native + 20 MCP); availability depends on environment keys and feature
flags. Admin check: `GET /api/agent/capabilities` with a Bearer token, or Admin >
Observability > Tool Usage.

## Native tools

| Group | Count | Requirement | Purpose |
|---|---|---|---|
| ReliefWeb | 11 | `RELIEFWEB_APPNAME` | `search_sitreps`, `search_knowledge_base`, `get_report` (summary, full text or PDF, by id or URL), `search_disasters` (by status or date range), `get_recent_updates` (headlines, analysis, summary), `search_sources`; plus 5 admin-only ingest/convert tools |
| HDX | 5 | `HDX_APP_IDENTIFIER` | Country overview, data availability, IPC phases, conflict events, WFP food prices |
| Displacement and funding | 2 | any of HDX, UNHCR, IDMC, FTS | `get_displacement` (HDX/IOM DTM, IDMC, UNHCR) and `get_funding` (HDX appeals, OCHA FTS plans), each source returned separately |
| NewsAPI | 2 | `NEWS_API_KEY` | News search, headlines |
| GDACS | 2 | none | Rapid-onset disaster alerts and event details |
| Weather | 3 | none | Forecast, geocoding, air quality |
| World Bank | 2 | none | Development indicators and country profiles |
| ACLED | 2 | `ACLED_EMAIL`+`ACLED_PASSWORD` or `ACLED_API_KEY` | Conflict event counts and searches |
| OSM/Overpass | 1 | none | Nearby infrastructure (hospitals, shelters, water points) |
| GIEWS | 2 | `GIEWS_ENABLED=true` | Food prices and crop forecasts (disabled until schema is verified) |
| UNHCR | 3 | `UNHCR_API_KEY` | Refugee population, demographics, nowcast |
| FIRMS | 1 | `FIRMS_MAP_KEY` | Active fire detections |
| SQL | 1 | local DB | Read-only database analytics (premium/admin) |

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

- `hdx_get_funding` returns one set of points per appeal (`scope: "per_appeal"`, with
  `round`, `label`, `appeal_code`) for the newest plan year; appeals are never summed.
- `fts_get_funding_plan` / `fts_get_funding_gap` serve locally only when the requested `year`
  has stored plans (the daily FTS sync stores the current year); other years stay live.
- `gdacs_get_alerts` and `eonet_events` read active events from the hourly hazard store
  (`live_hazards`) and serve them while the feed's last successful check is within its hard
  max age (24 h); an empty result from a fresh store is a valid "no active events" answer.
  `gdacs_get_event_detail` stays live.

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
