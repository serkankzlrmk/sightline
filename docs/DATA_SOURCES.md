# Data sources — current state and how to add one

Single source of truth: [`datasources/registry.py`](../datasources/registry.py).
Tier contract and storage layout: [docs/DATA_INTEGRATION_PLAN.md](DATA_INTEGRATION_PLAN.md).
The registry feeds the admin view (`GET /api/admin/sources`) and this document.
Adding a source updates one declaration; nothing else drifts.

Check live state any time:

```bash
curl -s https://sightlinehumanitarian.com/api/admin/sources \
  -H "Authorization: Bearer <admin id token>" | python -m json.tool
```

## Current matrix (integrated sources)

`tier_1_core` = deterministic numbers SITREP may quote; `tier_2_context` = analytical background; `tier_3_telemetry` = unverified early-warning signals (always a separate, labelled block).

| Key | Label | Category | Auth | Rate limit | Feeds |
|---|---|---|---|---|---|
| `reliefweb` | ReliefWeb | corpus | `RELIEFWEB_APPNAME` | 1000 req/day | Report corpus (SQLite + chunks) — the ingestion channel; `reports.source` stores the publishing org |
| `hdx` | HDX (HAPI) | statistics | `HDX_APP_IDENTIFIER` | 60 req/min client limit | Refugees, IDPs, funding, conflict, food, risk. Indicator cache: `hdx_idps_total`, `hdx_refugees_hosted`, `hdx_refugees_origin` (tier_1 stock, weekly); `hdx_returnees_total` (tier_1 **flow**: returns during the year, split by population group in meta; weekly); per-appeal `hdx_funding_required_usd`, `hdx_funding_received_usd`, `hdx_funding_gap_usd`, `hdx_funding_coverage_pct` (tier_1, `round` = appeal code, daily; the fallback for appeals OCHA FTS does not answer). Per-source freshness windows: FTS 45d, HDX/DTM 420d (`DQ_SOURCE_STALE_DAYS`). |
| `wfp_vam` | WFP VAM (via HDX HAPI) | statistics | `HDX_APP_IDENTIFIER` | 60 req/min client limit (HDX HAPI) | Staple commodity market prices (`wfp_price_<commodity>_<currency>_<unit>`, tier_1 index, median across reporting markets); direct WFP DataBridges OAuth2 optional |
| `calp_network` | CALP Network | reference | keyless | — (curated pack + ReliefWeb) | CVA Minimum Standards (2024), Glossary, MEB decision guidance (`skills/cva-targeting-market-rigor/references/`) |
| `acled` | ACLED | statistics | `ACLED_EMAIL`+`ACLED_PASSWORD` | plan quota | Conflict events/fatalities |
| `fts` | OCHA FTS | statistics | keyless (optional client ID and password) | hourly keyless cap (unpublished) | Primary appeal funding: requirement, received, pledged, sectors per plan |
| `unhcr` | UNHCR | statistics | `UNHCR_API_KEY` | key quota | Refugee statistics |
| `gdacs` | GDACS | context | keyless | — (15 min cache) | Real-time disaster alerts |
| `weather` | Open-Meteo | context | keyless | — | Forecast, geocoding, air quality |
| `firms` | NASA FIRMS | context | `FIRMS_MAP_KEY` | — | Active fires |
| `overpass` | OSM Overpass | context | keyless | 2 mirrors | Nearby infrastructure |
| `worldbank` | World Bank | statistics | keyless | — | Macro indicators (baseline) |
| `giews` | FAO GIEWS | statistics | keyless + `GIEWS_ENABLED` | — | Food prices (schema pending → off) |
| `news` | NewsAPI | media | `NEWS_API_KEY` | plan quota | News search/headlines |
| `unhcr_population` | UNHCR Refugee Data Finder | statistics | keyless | — (24 h cache) | Official refugees/asylum-seekers/IDPs/returns by origin |
| `who_gho` | WHO Global Health Observatory | statistics | keyless | — (24 h cache) | Life expectancy, under-5 mortality, physicians |
| `ifrc_go` | IFRC GO | statistics | keyless | — (30 min cache) | Emergency appeals, requested/funded amounts, beneficiaries |
| `idmc` | IDMC GIDD | statistics | keyless | — (1 week cache) | IDPs and new displacements (conflict/disaster), official reference dataset |
| `iom_dtm` | IOM DTM Data (MCP) | statistics | keyless (remote MCP) | — | Admin-2 IDP baseline (`dtm_idp_caseload`, tier_1 stock); rounds are never summed |
| `ipc_hapi` | IPC (via HDX HAPI) | statistics | `HDX_APP_IDENTIFIER` | 60 req/min client limit (HDX HAPI) | IPC food-insecurity phase populations (tier_1 stock) from HDX HAPI; the direct `ipc` API stays declared |
| `frankfurter` | Frankfurter FX | statistics | keyless | — (1 h cache) | ECB reference FX for MPCA/procurement; aggregated keyless fallback for currencies the ECB does not cover (SDG, SOS, AFN…), labelled tier_2 |
| `eonet` | NASA EONET | context | keyless | — (15 min cache) | Satellite natural events — tier_3 early warning only |
| `gdelt` | GDELT 2.0 DOC | media | keyless | ~1 req / 5 s (client spaces requests 10 s) | Hourly news headlines for `GDELT_COUNTRIES` matched to humanitarian terms, stored 14 days in `news_signals` (indicators.db) — tier_3 media signal only |
| `usgs` | USGS Earthquakes | context | keyless | — (hourly) | Earthquakes of magnitude 5.0 and above — tier_3 |
| `emsc` | EMSC Earthquakes | context | keyless | — (hourly) | Earthquakes from magnitude 4.5, strongest for Türkiye and the Mediterranean; duplicates of USGS events are dropped — tier_3 |
| `copernicus_ems` | Copernicus EMS Rapid Mapping | context | keyless | — (hourly) | Emergency satellite-mapping activations with links to their damage maps — tier_2 |
| `imf_datamapper` | IMF DataMapper | statistics | keyless | — (24 h cache) | GDP growth, GDP, inflation, population (projections separated); IMF's WAF requires a contact-URL bot user agent |


### OCHA FTS (appeal funding)

`fts` is the primary funding source. HDX HAPI (`hdx_funding`) is the fallback for appeals FTS does not answer.

- One plan-list call per year, then one flow call per plan (`/v1/public/fts/flow`, grouped by cluster).
  Flows are never read with `year=` or `groupby=plan`, which net out money passed on outside the plan.
- Received is paid plus commitments; pledges are stored as a separate indicator. A plan whose flow fails
  keeps its requirement as a row with no received figure. The run is `partial`, with error class
  `country_skipped` when fewer than half the flow calls failed and the upstream class otherwise.
- Flow calls are paced at about 0.5 s, and a run stops after 420 s. Any 429 stops every further flow
  call in the run (`rate_limit`), with or without `Retry-After`; the plans not reached keep their
  requirement only.
- A partial run is replayed without calling OCHA again for a manual run without `--force`; `--force`
  refetches at once. The scheduler always forces and waits until the next daily run, because a partial
  run that stored rows counts as delivered.
- Optional credentials: `FTS_CLIENT_ID` and `FTS_CLIENT_PASSWORD` are sent as HTTP Basic only when both
  are set. OCHA returns 200 for bad credentials as well, so no log line says "authenticated".
- Donors: each daily run also reads the donor breakdown (`/v1/public/fts/flow`, grouped by organization,
  source side of `report1`) for at most ceil(plans / 7) coded plans, the oldest or never-fetched first,
  inside the same run budget. The stored indicator is `fts_funding_donors_usd` (`round` = appeal code, value =
  donor total, top 10 donors and the rest in `meta`). A donor failure never rejects a plan or changes the
  run status. Donor rows are never returned as figures; they are read only inside a funding answer.
- Closing year (`window` year after the plan year, from January to March): each run refreshes the cluster
  flows of ceil(plans / 7) plans, oldest or never-fetched first, instead of every plan. Plans not scheduled
  that day are not failures. Failed flows and donor calls are remembered in the run cursor
  (`flow_failed_at`, `donor_failed_at`) so that a failed plan is moved back by at most two days while its stored row is usable, and queues by failure time after that.
- Reader windows (`sightline_read.indicators._funding_window`): a donor row, and an FTS row of a plan year
  before the current UTC year, stay usable for 10 days with an 8-day freshness target. Other FTS rows keep
  the registry values (24 h target, 72 h hard limit).

- SITREP appeal funding (`sightline_read.indicators.current_funding`): one line per appeal, never summed
  across appeals or plan years. Only plan years up to the current UTC year, country appeals only, without
  donor or sector detail. When the store has no appeal, the HDX HAPI funding rows of the country are used,
  newest plan year only, and the line names the source (OCHA FTS or HDX HAPI). The SITREP cites OCHA FTS
  for these lines and HDX for the other figures.

## Freshness SLA

Every locally stored source gets a freshness verdict from its **sync clock** (`fetched_at` for indicators and hazards, `ingested_at` for the ReliefWeb corpus), computed by `datasources/freshness.py`. The observation date (as-of / event / report date) is reported as `latest_observation` and never changes the status. TTLs live on `SourceSpec` (`freshness_ttl_s`, `hard_max_age_s`); `0/0` means the source is not tracked.

| Source key | `freshness_ttl_s` | `hard_max_age_s` |
|---|---|---|
| `fts` | 86400 (24 h) | 259200 (72 h) |
| `hdx`, `unhcr_population`, `idmc`, `iom_dtm`, `ipc_hapi` | 604800 (7 d) | 2592000 (30 d) |
| `wfp_vam` | 604800 (7 d) | 1814400 (21 d) |
| `gdacs`, `eonet`, `usgs`, `emsc`, `copernicus_ems` | 10800 (3 h) | 86400 (24 h) |
| `gdelt` | 10800 (3 h) | 86400 (24 h) |
| `reliefweb` | 93600 (26 h) | 259200 (72 h) |

Statuses, in precedence order:

1. `failing` - the run ledger's last attempt for the source was `failed` or `partial` (overrides age; `last_error_class` carries the class only).
2. `never` - no fetch recorded (or an unparseable timestamp, or the store could not be read).
3. `fresh` - `age_s < freshness_ttl_s`.
4. `aging` - `age_s < hard_max_age_s`.
5. `stale` - otherwise.

Cadence note: live hazards (GDACS, NASA EONET, USGS, EMSC, Copernicus EMS, and NASA FIRMS when `FIRMS_MAP_KEY` is set) refresh hourly on their own loop in `scripts/daily_scheduler.sh` (`HAZARDS_REFRESH_INTERVAL_S`, default 3600; `0` moves the refresh back into the daily run). Their TTLs are 3 h fresh / 24 h hard max, so a stopped loop shows as `aging` within hours. ReliefWeb refreshes three times a day: in the 06:00 UTC daily cycle and in corpus-only runs at 12:05 and 18:05 UTC (`RELIEFWEB_EXTRA_INGEST_TIMES`); its TTLs stay 26 h / 72 h. Each hazard refresh is recorded per feed in the run ledger (scope `global`, one window per UTC hour): a fetch error is `failed` (so the feed reads `failing`), and zero events is `empty`, a successful check whose `last_success_at` keeps the feed fresh even though no rows are written.

GDELT media signals run as the `gdelt` job of the per-source scheduler (`datasources/scheduler.py`, hourly cadence, ledger source `gdelt`, scope `global`). One run queries each country in `GDELT_COUNTRIES` (default `SDN,SSD,COD,SOM,ETH,YEM,SYR,AFG,HTI,MMR`) for the last `GDELT_WINDOW_HOURS` (default 3) with at most `GDELT_MAX_RECORDS` (default 25) articles, waiting `GDELT_MIN_INTERVAL_S` (default 10, minimum 5) between requests and retrying a 429 or a dropped connection up to twice with a longer wait. GDELT resets connections whose User-Agent contains "bot", so the client sends a neutral one. A run that loses some countries is `partial` with error class `country_skipped`; rows older than `GDELT_RETENTION_DAYS` (default 14) are purged. Manual run: `python -m datasources.gdelt --refresh`.

## Declared sources (roadmap, not wired yet)

Declared in the registry so the admin view and docs show the target shape; each becomes `integrated` when its client/tools/tests land.

| Key | Tier | Transport | Access |
|---|---|---|---|
| `unhcr_refugees_mcp` | tier_1_core | mcp | keyless (open-source MCP) |
| `ipc` | tier_1_core | rest | `IPC_API_KEY` (application) |
| `ucdp` | tier_1_core | rest | `UCDP_API_TOKEN` |
| `acaps` | tier_2_context | rest | `ACAPS_API_KEY` |
| `imf_portwatch` | tier_2_context | rest | keyless (ArcGIS) |
| `iati` | tier_2_context | rest | `IATI_API_KEY` |
| `fewsnet` | tier_2_context | rest | `FEWSNET_TOKEN` |
| `cloudflare_radar` | tier_3_telemetry | mcp | `CLOUDFLARE_RADAR_TOKEN` (CC BY-NC) |
| `ioda` | tier_3_telemetry | rest | keyless |

MCP servers are separate (runtime-configurable): `arxiv`, `sequential_thinking`,
`brave_search` (`BRAVE_API_KEY`), `tavily` (`TAVILY_API_KEY`), plus anything in
`MCP_SERVERS_JSON`. Apply with `POST /api/admin/mcp/reload`.

## Adding a source — checklist

A new source is **five files touched, one of them tiny**:

1. **Registry entry** — [`datasources/registry.py`](../datasources/registry.py):
   add a `SourceSpec(key=..., label=..., category=..., auth_env=..., rate_limit=...,
   corpus_key=...)`. This immediately shows up in the admin view.
2. **Client** — `reliefweb_api/<key>_client.py`:
   - module-level `SimpleCache` (copy the TTL-cache from `fts_client.py`),
   - `_rate_limit()` that sleeps **outside** the lock (see `gdacs_client.py`),
   - cache **only successful** results (errors must not poison the TTL),
   - `init_<key>_client(...) -> bool` that degrades gracefully without keys,
   - typed data accessors returning `{"ok": bool, ...}`.
3. **Tools** — `reliefweb_api/<key>_tools.py`: LangChain `@tool` functions with
   docstrings that tell the agent *when* to use them (see `hdx_tools.py`).
   Register in `agent/relief_agent.py`'s tool groups so role/mode filtering and
   observability pick them up.
4. **Tests** — `tests/test_<key>.py`: cache success-only, rate-limit math,
   graceful no-key init, tool docstring presence. Mock HTTP; never hit the network.
5. **Docs** — add the row to the matrix above and the tool to `docs/TOOLS.md`
   (and `docs/BYOK.md` §5 if the agent tools change externally).

Acceptance for a new source: appears in `/api/admin/sources` as configured,
one end-to-end agent call exercised in a test, no secret value in logs, and the
SITREP prompt aware of it when it is a statistics source.

## Ingest run ledger (A04)

Every indicator feed runs through the ledger. Run state is recorded in `indicators.db`
(`datasources/indicators.py` owns the schema; `datasources/source_runs.py` is the API),
and `datasources/adapters.py` holds one adapter per feed plus the generic runner
(`run_source`) that applies the contract below:

| CLI name (`--source`) | Ledger source / scope | Cadence |
|---|---|---|
| `fts` | `fts` / `year=<YYYY>` | daily |
| `hdx_funding` | `hdx` / `funding` | daily |
| `hdx` | `hdx` / `displacement` | weekly |
| `unhcr` | `unhcr_population` / `global` | weekly |
| `idmc` | `idmc` / `global` | weekly |
| `dtm` | `iom_dtm` / `global` | weekly |
| `ipc` (`python -m datasources.ipc_hapi --refresh`) | `ipc_hapi` / `global` | weekly |
| `gdelt` (`python -m datasources.gdelt --refresh`) | `gdelt` / `global` | hourly |
| `wfp_prices` (own runner, one page per country) | `wfp_vam` / per run | weekly |
| hazards (`python -m datasources.hazards --refresh`) | one source per feed / `global` | hourly |

Scheduling: `datasources/scheduler.py` owns the cadences in the table above (except
hazards, which keep their hourly loop, and the ReliefWeb corpus). The ledger is the
clock: a feed is due when its last success is older than its cadence (minus one hour of
slack), a feed with no history is due at once, and a failed feed is retried after
`SYNC_RETRY_BASE_MINUTES` (default 60) doubling per consecutive failure, capped at the
cadence and at one day. Feeds whose last attempt failed run after the others. Each feed
runs in its own child process with a time limit (`SYNC_JOB_TIMEOUT_S`, default 2700): a
feed that hangs is stopped, a feed that is killed is noticed, both are recorded as
`interrupted` (`job_timeout`, `process_exit`), and the next feed runs. A partial run that stored rows counts as a success for scheduling.
`scripts/daily_scheduler.sh` runs `python -m datasources.scheduler run-due` every
`SYNC_INTERVAL_S` seconds (default 900; `0` leaves only the daily cycle's call), and the
06:00 UTC cycle runs `run-due --wait` before the indicator purge and the Sunday quality
report. Overrides: `SYNC_CADENCE_HOURS_<NAME>` (e.g. `SYNC_CADENCE_HOURS_HDX=72`) and
`SYNC_DISABLED=dtm,ipc`. `python -m datasources.scheduler status` prints each feed's
next due time and why.

Upstream budget: `datasources/budget.py` keeps one request budget per provider in
`sync_state.db` (next to the indicator store), shared by the web workers, the MCP server
and the ingest container, instead of a separate in-memory limiter per process. Each
budget has a `sync` lane (the ingest container sets `UPSTREAM_BUDGET_LANE=sync`) and an
`interactive` lane (chat and MCP); a lane always gets its reserved share and may use
spare capacity beyond it, minus a small headroom kept for the other lane. HDX HAPI is
enforced (60 requests per minute, 67% reserved for sync); ReliefWeb (1000 per day) starts
in observe mode, which records requests past the cap without refusing them. Requests,
refusals and provider 429s are recorded, and `scripts/alert_check.py` alerts on refused
requests, repeated 429s, a daily cap above 90%, and on any feed with three consecutive
failed runs. The budget fails open: if the state file is unusable, requests go ahead.

The contract:

- deterministic run key `<source>:<scope>:<scheduled window YYYY-MM-DD>` + attempt;
- a single live lease per source/scope (expired leases are reclaimed and the
  interrupted attempt is marked); overlapping schedules are recorded as `blocked`;
- atomic page + cursor commit (`source_run_pages`, `source_cursors`) — the cursor
  only advances after the rows are durable;
- accepted / rejected / duplicate / corrected / collision counts, upstream status
  and a sanitised `error_class` (rate_limit, server, network, timeout | client,
  parse, validation, no_data, identity_collision, ...);
- bounded retries with backoff for retryable errors; permanent errors are not
  retried;
- a repeat run of the same window replays the durable page without refetching
  (`--force` refetches);
- explicit `ok` / `empty` / `partial` / `failed` / `blocked` / `interrupted`
  outcomes; `last_attempt_at/status`, `last_success_at`, `cursor` and the stored
  `observation_max` are separate facts (broken download vs stale observation).

Most fetchers return an empty list when the upstream call fails, so an adapter
fetch that yields no rows is recorded as `failed` with `error_class=no_data`
instead of a quiet success. FTS is the exception: a plan year with no plans yet
is a legitimate `empty`. IOM DTM reports failed calls with their own class
(`timeout`, `server`, `network`, `client`), so there `no_data` means that the
server answered and had no figures.

The existing quality report (`datasources/quality.py`), `/api/ingest/status`,
`/api/admin/sources`, `/api/admin/sources/indicators`, the freshness view and the
weekly quality artifact expose the run state; the corpus daily marker
(`.last_daily_run`) is untouched.

To add a feed: write a fetch function that returns `IndicatorPoint`s, wrap it in a
`SourceAdapter` factory in `datasources/adapters.py`, register it in `ADAPTERS`, and
use the registry key as the adapter `key` so freshness overlays the run outcome.

## Candidate sources (owner research — fill priority here)

| Candidate | Relevance | Access | Notes |
|---|---|---|---|
| OCHA 3W / Who-does-What-Where | response mapping | API/CSV | Who operates where — pairs well with SITREP |
| ACAPS severity / CrisisInSight | severity scoring | licensed | May require agreement; check redistribution terms |
| IPC / FSIN (direct) | food-security phases | API/CSV | IPC phases already arrive through HDX HAPI (`ipc_hapi`) |
| INFORM Risk/Index | composite risk | CSV/API | Country risk baseline |
| WFP HungerMap | food access | API/CSV | Food consumption scores; market prices already arrive through HDX HAPI (`wfp_vam`) |
| UNHCR deeper endpoints | demographics | API | Extend beyond current summary calls |
| HDX dataset search | discovery | API | Find datasets the agent cannot see yet |

Priority rule of thumb: **keyless and machine-readable first**, licensed second,
scraping last (fragile and often disallowed).

## Provider record — WFP VAM Market Prices (A06 Pilot)

| Field | Specification |
|---|---|
| **Provider & license** | World Food Programme (WFP) VAM Market Monitor redistributed via OCHA HDX HAPI v2 (`CC BY-IGO` / HDX terms of use; attribution: *WFP VAM Market Monitor via HDX HAPI*). |
| **Geography & grain** | Country-level (`country_iso3`, e.g. `SDN`) median across reporting sub-national markets (`admin1`/`admin2`/`market_name` retained in `meta.markets`, `meta.markets_reporting`, `meta.observations`). |
| **Series identity & tier** | `tier_1_core`, `measure_type="index"`, canonical key `wfp_price_<commodity>_<currency>_<unit>` (e.g. `wfp_price_sorghum_sdg_3_kg`). Currency and unit are part of the key so `SDG/KG`, `USD/KG`, `SDG/3 KG`, and `SDG/90 KG` never collide on `indicator_points.UNIQUE`. |
| **Dates & pagination** | Readers follow HDX HAPI offsets in pages of 10,000 and keep each series' rows at its own newest `reference_period_end`. At most 10 series per country become indicators, chosen across commodity categories so staples and fuel are covered (`wfp_prices.select_series`); every market row stays available in `wfp_market_prices`. A failed continuation leaves stored observations intact and marks the run partial (`period_start` and `period_end` stored in `meta`). |
| **Cadence & budget** | Upstream WFP Market Monitor updates monthly; recommended scheduled ingest is **weekly** (not daily) within the HDX client's rate limit (`HDX_RATE_LIMIT_REQUESTS`, default 60/min) and 30s request timeout. Scheduled weekly by `datasources/scheduler.py` (`wfp_prices`); reads are bounded by a 365-day `start_date` window and market-level rows are kept 12 months in `wfp_market_prices`. |
| **Credentials & rollback** | Reuses `HDX_APP_IDENTIFIER` (no secrets logged). Missing credentials or upstream outage record `status="failed"` in A04 `source_runs` while preserving the **last good observation** with its original `as_of_date`. Rollback disables `wfp_prices` independently without affecting FTS/HDX/UNHCR. |
| **Revision & missing data** | Corrected upstream prices update the matching `(source, indicator, country_iso3, as_of_date)` row idempotently; rows with `price is None` or `price <= 0` are skipped (never coerced to `0`). Legacy `wfp_price_<commodity>` rows are migrated by `reconcile_wfp_price_series()`. |
| **Read paths & citation** | Internal Chat tool `hdx_get_wfp_food_prices` and indicator store reader `query_indicators` (both surface `period_start`, `period_end`, `currency`, `unit`, `aggregation`, `markets_reporting`, `markets`, `resource_hdx_id`, and resolvable `source_url`). |
| **Reuse vs. source-specific** | **Reusable:** A04 `source_runs` ledger (`begin_run`, `durable_page`, `call_with_retries`, `record_page`, `finish_run`), `indicator_points` tier/provenance contract, `query_indicators` provenance projection. **Source-specific:** HDX ascending-date `limit=10000` fetch, `(commodity, currency, unit)` key encoding, cross-market median aggregation. |

## Data License & Redistribution Matrix

> **Important:** Sightline's code license (AGPL-3.0 / commercial dual license) applies only to Sightline's software and **does not override** upstream data licenses or redistribution terms. Downstream users and deployments remain responsible for complying with each provider's attribution, non-commercial, and redistribution requirements.

| Source | Upstream License / Terms | Attribution Required | Redistribution / Commercial Notes |
|---|---|---|---|
| **ReliefWeb** | CC BY 4.0 (OCHA API/metadata); individual reports keep publisher license | Yes (`reports.source` + ReliefWeb URL) | Metadata openly redistributable; verify original publisher terms for full-text reuse |
| **HDX HAPI / WFP VAM** | CC BY-IGO (HDX Terms of Use; WFP VAM Market Monitor via HDX HAPI) | Yes (*WFP VAM Market Monitor via HDX HAPI*) | Open redistribution permitted under CC BY-IGO with attribution |
| **OCHA FTS** | CC BY-IGO / UN OCHA Open Data Terms | Yes (*OCHA Financial Tracking Service*) | Open redistribution permitted with attribution |
| **UNHCR** | CC BY 4.0 (UNHCR Refugee Data Finder / Population Statistics) | Yes (*UNHCR*) | Open redistribution permitted with attribution |
| **IDMC** | CC BY 4.0 / IDMC GIDD Terms of Use | Yes (*Internal Displacement Monitoring Centre*) | Open redistribution permitted with attribution |
| **IOM DTM** | CC BY-IGO / IOM DTM Terms of Use | Yes (*IOM Displacement Tracking Matrix*) | Open redistribution with attribution; honour dataset-level sensitivity caveats |
| **ACLED** | ACLED Terms of Use (non-commercial / research by default) | Yes (*ACLED*) | **Restricted:** commercial use and bulk redistribution require a separate ACLED license |
| **GDACS** | Public domain / EU JRC & UN OCHA open alert feeds | Recommended (*GDACS*) | Open redistribution permitted; early-warning telemetry requires verification |
| **World Bank** | CC BY 4.0 (World Bank Open Data Terms of Use) | Yes (*World Bank*) | Open redistribution permitted with attribution |
| **CALP Network** | CC BY-NC / CALP Network publication terms (per-document) | Yes (*CALP Network*) | Humanitarian/non-commercial reference use; verify terms before commercial redistribution |

