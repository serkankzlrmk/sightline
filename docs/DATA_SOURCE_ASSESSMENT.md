# Unconnected sources: what they hold, how good they are, how to wire them

> **Historical document.** These are probe results of 2 December 2026; GDELT, Copernicus EMS and IDMC have been integrated since. For the current state see [PROJECT_STATUS.md](PROJECT_STATUS.md).

Status snapshot for the sources that are declared in the registry but not
integrated yet, plus the ones that resisted a keyless probe. Each entry says
what the data actually contains, how trustworthy it is, what Sightline would use
it for, and the concrete connection path.

## Probe results (2026-12-02)

| Source | Probe | Verdict |
|---|---|---|
NASA FIRMS | **working** with the owner's MAP_KEY after fixing the URL (area API takes a bbox, not a radius) and adding multi-feed fallback (VIIRS was empty while MODIS had 100 detections) | **integrated** |
UNHCR Refugee Data Finder | **working** keyless (`coo` filter + year required) | **integrated** |
WHO GHO | **working** keyless OData | **integrated** |
IFRC GO | **working** keyless (`country__iso3`, `search` filters) | **integrated** |
GDELT 2.0 | API answers with a rate-limit notice / empty body from our IP | declared — needs throttled client or BigQuery |
IODA | current v2 paths returned 404 (API moved) | declared — endpoint discovery needed |
Copernicus EMS | RSS feed returned empty | declared — needs portal scrape/RSS retry |
IMF PortWatch | ArcGIS service asks for a token | declared — find the open layer or CSV |
IDMC (GIDD) | not probed to a working endpoint yet | declared — high value, CSV release path |
UNHCR Refugees MCP | superseded by the direct keyless UNHCR population API | skip |

## What each unconnected source contains

### GDELT 2.0 — global news events (tier_3 signal)
- **Data**: every 15 minutes, events (who did what to whom, with CAMEO codes),
  mentions, and the Global Knowledge Graph (themes, people, organisations,
  locations) across 100+ languages.
- **Quality**: enormous coverage, low precision. Geocoding can be wrong, source
  quality varies, duplicates are common. It is a *signal* source, never a fact
  source.
- **Use for Sightline**: "media attention is spiking around X", narrative
  shift detection, early warning — always labelled tier_3 and "awaiting field
  verification".
- **How to wire**: DOC 2.0 API `api.gdeltproject.org/api/v2/doc/doc` with a
  5-second throttle and a cache; or the BigQuery public dataset (better for
  volume, needs a GCP project). Estimated effort: half a day including
  throttling and tests.

### IODA — internet outages (tier_3 telemetry)
- **Data**: BGP, active probing and darknet signals at 5-minute granularity per
  country/ASN, used to detect internet shutdowns and outages.
- **Quality**: academic-grade, strong for connectivity; a proxy for conflict
  impact, not a humanitarian outcome.
- **Use**: "connectivity collapsed in region X" as a live operational signal
  alongside conflict events.
- **How to wire**: find the current v2 endpoint (the documented
  `/v2/signals/raw` returned 404) or download the InfluxDB export; then a
  client + one tool. Effort: half a day of endpoint discovery, then trivial.

### Copernicus EMS Rapid Mapping (tier_1 for rapid onset)
- **Data**: satellite-derived damage assessments and impact estimates for
  activated events (floods, fires, earthquakes), with affected-area geometry and
  population estimates.
- **Quality**: very high (EU official), but **activation-based**: only events
  that were activated appear, so coverage is event-driven, not continuous.
- **Use**: the best available rapid-onset impact layer once an activation exists.
- **How to wire**: poll the activations page/RSS (the `/activations-rapid/feed`
  path returned empty; the HTML list page works) or use the EMS API if access is
  granted; parse activation code, country, event type, date and the product
  links. Effort: 1 day including a parser and a failure-tolerant poller.

### IMF PortWatch (tier_2 context)
- **Data**: daily port calls and chokepoint transit volumes (Suez, Panama,
  Bab el-Mandeb...), plus disruption events such as drought-driven transit cuts.
- **Quality**: high (IMF), but the public ArcGIS layer we probed requires a
  token; dashboards are public.
- **Use**: food/fuel import disruption context for country briefs.
- **How to wire**: locate the open ArcGIS FeatureServer (some layers are public)
  or the CSV download behind the dashboard; then a cached client + one tool.
  Effort: half a day of discovery.

### IDMC / GIDD (tier_1, high value)
- **Data**: global internal displacement estimates — conflict and disaster,
  country-year and event-level, with methodology notes. This is the reference
  dataset for IDPs where DTM/HDX are silent.
- **Quality**: very high (official global IDP data), annual/quarterly cadence.
- **Use**: fill IDP gaps and cross-check DTM/HDX/UNHCR.
- **How to wire**: the GIDD data is published as downloadable CSVs (annual
  release) and via the IDMC data API; a loader that ingests the latest release
  into the indicator store (`idmc_idps_conflict`, `idmc_idps_disaster`) would be
  the cleanest. Effort: 1 day (schema mapping is the real work).

## How connecting works in general

Every source follows the same four steps, which is why adding them is cheap once
the endpoint is known:

1. **Client** (`reliefweb_api/<source>_client.py`): session with a contact user
   agent, TTL cache, rate limiting, structured `{ok, items, error}` results,
   failures never cached.
2. **Tool** (`reliefweb_api/<source>_tools.py`): one or two `@tool` functions
   with tier-labelled docstrings (tier_1 quote as fact, tier_3 signal only), then
   registered in `agent/relief_agent.py`.
3. **Ingest** (`datasources/ingest.py`): only for sources that produce numeric
   series; writes `IndicatorPoint`s with `source_tier`, `as_of_date` and `unit`,
   and becomes a weekly/daily CLI source.
4. **Verification**: a live call in production, a hermetic test with a fake
   session, a registry entry flipped to `integrated`, and the source appears on
   the data-quality scorecard.

## What the owner still has to provide

| Source | What is needed |
|---|---|
ACLED | `ACLED_EMAIL` + `ACLED_PASSWORD` (registered account) |
UNHCR API | `UNHCR_API_KEY` (direct API; the keyless population API already covers refugees/IDPs) |
IPC | `IPC_API_KEY` |
UCDP | `UCDP_API_TOKEN` |
ACAPS | `ACAPS_API_KEY` |
IATI | `IATI_API_KEY` |
FEWS NET | `FEWSNET_TOKEN` |
Cloudflare Radar | `CLOUDFLARE_RADAR_TOKEN` |

The moment a key lands in `/opt/reliefagent/data/.env` and a deploy runs, the
source can be wired and verified the same day.
