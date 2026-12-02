# Data model

Which store holds what, who may write it, and which read path is sanctioned.
Companion docs: [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) (architecture),
[DATA_INTEGRATION_PLAN.md](DATA_INTEGRATION_PLAN.md) (tiers + indicators).

## Stores at a glance

| Store | Owner (writes) | Readers | Purpose |
|---|---|---|---|
| `reliefweb.db` | web + daily-ingest | web, MCP (read-only mount) | Qualitative report corpus: `reports`, `chunks`, `document_pages`, `visual_units` |
| `indicators.db` | ingest/scripts (`datasources.ingest`) | web, MCP (read-only mount) | Typed, dated, tier-labelled numbers (`indicator_points`) |
| `chats.db` | web | web | Users, chats, messages, rate limits, events |
| `obs.db` | web | web | Turn telemetry, eval scores |
| `errors.db` | web | web | Error events, alerts |
| `mcp_oauth.db` | web (consent) + mcp | web, mcp | OAuth clients, requests, codes, hashed tokens |
| `mcp_events.db` | mcp | web (admin) | Quota counters, burst windows, per-call audit |
| `output/` volume | web + cron scripts | web, MCP (read-only) | Generated reports/SITREPs, data-quality reports |

Rule: evidence stores are written **only** by the ingest path; every service that
answers requests opens them read-only (`mode=ro` for SQLite).

## reliefweb.db

### `reports` — one row per ingested report

| Column | Notes |
|---|---|
| `report_id` PK | ReliefWeb id |
| `title`, `date`, `source`, `url` | `source` is the **publishing organization** (not the API channel) |
| `countries`, `themes` | JSON arrays stored as TEXT |
| `format_type`, `language` | e.g. `HTML`/`PDF` |
| `has_pdf`, `has_content`, `pdf_pages`, `total_chunks` | extraction state |
| `ingested_at` | ISO timestamp; used as citation `retrieved_at` |

Indexes: `idx_reports_date`, `idx_reports_source`,
`idx_reports_date_source` (date DESC, source) — serves publisher+date listings.

### `chunks` — retrieval passages

| Column | Notes |
|---|---|
| `id` PK | rowid also used as the FTS docid |
| `report_id` FK → reports | `UNIQUE(report_id, chunk_index)` |
| `chunk_index`, `source_type` (`pdf`/`html`), `content`, `char_count` | passage text |

Indexes: `idx_chunks_report_id`; the unique constraint covers
`(report_id, chunk_index)`.

### `chunks_fts` — FTS5 index (derived)

`USING fts5(content, report_id UNINDEXED, chunk_index UNINDEXED, tokenize='porter')`
with insert/update/delete triggers on `chunks`. Maintained by
`scripts/prepare_corpus.py` / `scripts/build_fts_index.py`; searched by
`sightline_read.corpus.search` (BM25) with a LIKE fallback when absent.

### Curated views

- `v_country_indicator_overview` — one row per country: funding requirements,
  IDPs (DTM/HDX), refugees hosted/origin, returnees, latest as-of and source count.
- `v_indicator_freshness` — per source/indicator: countries, latest as-of, age in days.
- `v_country_displacement` — newest row per country for displacement indicators
  (`dtm_idp_caseload`, `hdx_idps_total`, `hdx_refugees_hosted`, `hdx_refugees_origin`,
  `hdx_returnees_total`), used by the funding/displacement tool and the brief. (`sightline_read/views.py`)

| View | Purpose |
|---|---|
| `v_reports_dashboard` | report metadata + `missing_url` / `missing_date` / `missing_publisher` flags |
| `v_corpus_monthly` | report volume by month and publisher |
| `v_chunk_coverage` | per-report chunk count and character volume (reports without chunks included) |
| `v_publisher_stats` | publisher volume, first/latest report, content coverage |

Consumers must query these views (or the read layer) rather than raw tables.
`scripts/prepare_corpus.py --check` exits 1 when a view or index is missing.

## indicators.db

`indicator_points` — identity is
`UNIQUE(source, indicator, country_iso3, admin_pcode, round, as_of_date)`;
writes upsert, so re-ingesting a feed never duplicates rows.

| Column | Notes |
|---|---|
| `source`, `indicator` | e.g. `iom_dtm` / `dtm_idp_caseload` |
| `country_iso3` | ISO3 (`WLD`/`REG` for aggregates) |
| `admin_pcode` | Admin-1/2 p-code when the source provides it |
| `measure_type` | `stock` / `flow` / `index` / `signal` / `rate` |
| `source_tier` | `tier_1_core` / `tier_2_context` / `tier_3_telemetry` |
| `as_of_date`, `round`, `unit`, `value`, `value_text`, `meta` | observation date, survey round, unit, payload |

Indexes: `idx_ind_lookup(indicator, country_iso3, as_of_date DESC)`,
`idx_ind_source`, `idx_ind_tier`, `idx_ind_country`.
View: `v_latest_indicator` — newest point per (source, indicator, place, round).

## mcp_oauth.db / mcp_events.db

`oauth_clients`, `oauth_requests`, `oauth_codes`, `oauth_tokens` (all
code/token values stored **hashed**), plus `mcp_quota_daily`, `mcp_burst`,
`mcp_upstream_daily` and `mcp_events` in the events DB.

Both live in the `mcp_state` volume shared by the web and mcp containers:
the web app mints consent codes, the MCP service exchanges them. **Do not delete
this volume without revoking connections** — clients would have to re-authorize.

## Retention and backup

- Live Docker volumes are backed up nightly by `deploy/backup.sh`
  (`reliefweb_db`, `chroma_data`, `output_data`, prod `.env`).
- `mcp_state` (OAuth + usage) and `indicators.db` are included in
  `deploy/backup.sh` as of the MCP rollout preparation.
- `obs.db` / `errors.db` follow their own retention (`OBS_RETENTION_DAYS`).
- Chunks are rebuilt from reports; reports are rebuilt from ReliefWeb. The
  derived FTS index and views are disposable and recreated by
  `scripts/prepare_corpus.py`.
