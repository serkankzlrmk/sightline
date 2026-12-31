# Data model

Which store holds what, who may write it, and which read path is sanctioned.
Companion docs: [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) (architecture),
[DATA_INTEGRATION_PLAN.md](DATA_INTEGRATION_PLAN.md) (tiers + indicators).

## Stores at a glance

| Store | Owner (writes) | Readers | Purpose |
|---|---|---|---|
| `reliefweb.db` | web + daily-ingest | web, MCP (read-only mount) | Qualitative report corpus: `reports`, `chunks`, `report_tables`, `table_scans`, and the unused `document_pages` and `visual_units` |
| `sync_state.db` | web, MCP, daily-ingest | same | Shared request budget per provider (`datasources/budget.py`); disposable |
| `growth.db` | web | web (admin) | Access requests and leads |
| `indicators.db` | ingest/scripts (`datasources.ingest`) | web, MCP (read-only mount) | Typed, dated, tier-labelled numbers (`indicator_points`), WFP market prices, live hazards, GDELT headlines and the ingest run ledger |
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
| `page_start`, `page_end` | 1-based physical PDF page range of the chunk. NULL for HTML chunks and for PDF chunks ingested before page tracking (not yet backfilled) |

Indexes: `idx_chunks_report_id`; the unique constraint covers
`(report_id, chunk_index)`.

### `chunks_fts` — FTS5 index (derived)

`USING fts5(content, report_id UNINDEXED, chunk_index UNINDEXED, tokenize='porter')`
with insert/delete triggers and an update trigger on `chunks`. The update trigger
(`chunks_au`) fires only on `UPDATE OF content, report_id, chunk_index`, so
setting `page_start` / `page_end` (the page backfill) does not rewrite FTS rows.
Databases built before that scope was added are upgraded in place by
`sightline_read.corpus.ensure_fts`. Maintained by
`scripts/prepare_corpus.py` / `scripts/build_fts_index.py`; searched by
`sightline_read.corpus.search` (BM25) with a LIKE fallback when absent.

### Tables from report PDFs

- `report_tables`: one row per table read from a report PDF: `report_id`, `position`,
  `page` (1-based PDF page), `title` (may be empty), `header` and `rows` (JSON; the first
  cell of a row is its label), `row_count`. Only tables the reader is certain about are
  stored, so a report can hold tables that are missing here.
- `table_scans`: one row per report that was looked at: `status` (`read`, `no_pdf`,
  `too_large`, `unreadable`, `failed`), `reader_version`, `attempts`, number of `tables`,
  `rejected` (JSON: reason and count), `skipped_pages`, `scanned_at`.

Both are filled by `scripts/ingest_tables.py` and purged together with their report.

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
| `source_url` | https citation URL (point-level, else the registry `citation_url`); never carries credentials |
| `reference_period_start`, `reference_period_end` | YYYY-MM-DD validity window (defaults to `as_of_date`) |
| `fetched_at` | ISO 8601 UTC, when the upstream last confirmed the value (sync/freshness clock) |
| `ingested_at` | ISO timestamp of the local write |

Migration v2 (`indicator_provenance`, `PRAGMA user_version=2`) adds the four
provenance columns with `ALTER TABLE ... ADD COLUMN ... NOT NULL DEFAULT ''`
and backfills them once: `fetched_at` from `ingested_at`, the reference period
from `meta.period_start`/`period_end` (else `as_of_date`), and `source_url`
from a safe `meta.source_url` (else the registry citation URL). It is additive:
an older image can still read and write the table; rows it writes are filled
on read and flagged `provenance_complete: false`. Rules:
[DATA_INTEGRATION_PLAN.md §2](DATA_INTEGRATION_PLAN.md#2-mandatory-metadata-per-data-point).

Indexes: `idx_ind_lookup(indicator, country_iso3, as_of_date DESC)`,
`idx_ind_source`, `idx_ind_tier`, `idx_ind_country`.

View: `v_latest_indicator` — newest point per (source, indicator, place, round).

### Funding rounds (`round` = appeal code)

For funding indicators `round` is the appeal code: the FTS plan version code (for example `HSDN26`),
`plan-<id>` when the plan has none, and the HDX appeal code for `hdx_funding_*` rows. Legacy `fts` rows
written with the plan id as `round` are removed by `reconcile_fts_rounds()` once the same plan has a row
with an appeal code; rows of other plans are kept.

FTS received rows carry in `meta`: `plan_id`, `plan_name`, `plan_type`, `appeal_code`, `countries`,
`required_usd`, `sectors` (name, `required_usd`, `received_usd`, `coverage_pct`), `sectors_shared_usd`,
`sectors_not_specified_usd` and a note that received is paid plus commitments with pledges excluded.
Shared and unspecified money is never split across sectors.

FTS donors are stored as `fts_funding_donors_usd` (one row per coded plan, `round` = appeal code). The value is
the plan's donor total, and `meta` holds `plan_id`, `appeal_code`, `donors` (top 10 named donors with
`amount_usd`), `donor_count`, `others_usd`, `shared_usd` (may be null or negative) and `not_specified_usd`.
A zero total is stored too, so the weekly rotation advances. The row has its own `fetched_at`.

Year selection (`sightline_read.indicators.appeal_funding`): for each appeal the FTS row wins over HDX
before any year is chosen. Then the years are chosen once per scope (country or regional) across both
sources: an explicit `year` returns that year only; otherwise the newest year up to the current
one is shown, plus any later year already listed by a source, plus the year before it from January to March (UTC), while the closing year's final figures are still reported.
Every row carries its plan `year`, so rows of two plan years can appear early in the year and must not be
added together.

### Other tables in `indicators.db`

| Table | Content | Retention |
|---|---|---|
| `wfp_market_prices` | WFP prices per market, commodity, currency and unit | 365 days |
| `live_hazards` | Active events from GDACS, EONET, USGS, EMSC, Copernicus EMS and FIRMS; `event_key` is unique | until `expires_at` |
| `news_signals` | GDELT headlines per country, tier 3 | 14 days (`GDELT_RETENTION_DAYS`) |
| `source_runs`, `source_run_pages`, `source_cursors`, `source_leases` | Run ledger of every scheduled fetch; see [DATA_SOURCES.md](DATA_SOURCES.md#ingest-run-ledger-a04) | — |

## mcp_oauth.db / mcp_events.db

`oauth_clients`, `oauth_requests`, `oauth_codes`, `oauth_tokens` (all
code/token values stored **hashed**), plus `mcp_quota_daily`, `mcp_burst`,
`mcp_upstream_daily` and `mcp_events` in the events DB.

Both live in the `mcp_state` volume shared by the web and mcp containers:
the web app mints consent codes, the MCP service exchanges them. **Do not delete
this volume without revoking connections** — clients would have to re-authorize.

## Retention and backup

### Corpus retention (180 days)

**Ingest window and state.** The scheduled run lists reports by ReliefWeb
posting time (`date.created`), not original date: from the high-water mark in
`ingest_state` (`key = 'high_water_mark'`, end of the last successful window)
minus a 2 h overlap, up to now, in ≤24 h slices. The mark only moves after the
listing succeeds, so a missed or failed run is caught up by the next one. Reports
whose ingest fails go to `ingest_failures` (`report_id`, `attempts`,
`first_failed_at`, `last_failed_at`, `last_error`, `gave_up`) and are retried on
later runs (at most every 6 h, `INGEST_MAX_ATTEMPTS` = 5, then `gave_up = 1`;
`--retry-gave-up` re-arms them). `--backfill` walks the retention window by
posting time with a saved cursor (`backfill_cursor`, `backfill_end`) and a
per-run budget. Both tables are created on first use (`CREATE TABLE IF NOT
EXISTS`, `reliefweb_api/ingest_state.py`).

`reports`, `chunks`, `report_tables` and `table_scans` are **purged after 180 days**: `PURGE_DAYS =
config.CORPUS_RETENTION_DAYS` (default 180, env `CORPUS_RETENTION_DAYS`;
`scripts/daily_ingest.py`), applied on `reports.date`. The daily ingest runs with
`--no-purge` and the scheduler then runs the purge as its own step —
`python scripts/daily_ingest.py --purge-only` — followed by a
`wal_checkpoint(TRUNCATE)` so freed pages reach the main file. The purge deletes
the old report ids from SQLite first (authoritative) and then their vectors from
ChromaDB. There is no `VACUUM`: purged pages stay in the freelist (~34 MB measured
on the 2026-12-05 artifact). `--purge-days` can override the window manually, but
the scheduled default is fixed in code; changing the retention horizon is an
owner decision that has not been made.

### Indicator retention (12 months)

`indicator_points` in `indicators.db` keeps a rolling **365-day window** on
`as_of_date` (`INDICATOR_RETENTION_DAYS`, default 365; `0` disables). The
scheduler runs `python -m datasources.indicators --purge` daily after the
indicator sources. A point is deleted only when it is older than the cutoff
**and** a newer point exists for the same source, indicator, country and admin
area, so the latest reading of a slow-moving series (annual UNHCR or IDMC
figures, for example) is always kept. `--dry-run` reports the count without
deleting. WFP market prices have their own 365-day purge in
`datasources/wfp_markets.py`.

There is **no stored report body**. `chunks.content` is the only copy of the
extracted text. Ingest is in-memory; `reports.source_object_key` is set only when the
optional source-PDF archive is on (`SOURCE_PDF_ARCHIVE_ENABLED`, default off), and
nothing reads the archived files. Chunks therefore
cannot be regenerated locally: a rebuild means re-fetching each report from
ReliefWeb by `report_id` and re-running extraction. Treat `chunks` as the
authoritative retrieval corpus, not as a rebuildable cache.

### Nightly backup (host job)

`/etc/cron.d/reliefagent-backup` runs
`/opt/reliefagent/current/deploy/backup.sh` (→ `scripts/backup_run.py`) at 03:00
UTC as root, reading the live Docker volumes. Coverage:

- **SQLite**, via online `.backup` (consistent under WAL) and `integrity_check` on
  the copy: `reliefweb.db` (reports/chunks/FTS/views), `chats.db`
  (users/roles/chats/BYOK ciphertext), `errors.db`, `growth.db`, `indicators.db`,
  `obs.db` (turn telemetry, eval scores, human labels), `proposal.db`
  (`proposals`, `proposal_v2_setups`), `mcp_oauth.db`, `mcp_events.db`.
- **Directories**: `chroma_data` (directory snapshot), `output_data` (`tar.gz`),
  `proposal_donors/`, `eval/`.
- **Files**: the live `/opt/reliefagent/data/.env` (secrets, mode 600; missing
  file is warn-only for the backup but must be available for a real restore),
  `firebase-service-account.json`, `proposal_usage.jsonl`, `ingest_status.json`,
  `.last_daily_run`, and `credential_master.key` when present (absent =
  `not_applicable`; the key material then lives in `.env` as
  `CREDENTIAL_MASTER_KEY`).

The run writes `/opt/reliefagent/backups/latest.json` (the completion marker,
mode 600) and `manifest_<run_id>.json` per run (90 kept). Manifest schema
(`schema: 1`): run `status` (`ok`/`warn`/`failed`), `run_id`, `started_at`/
`finished_at`, `backup_dir`, `disk`, `stores`/`directories`/`files` (each with
`artifact`, `status`, `required`, `bytes`, `sha256`, plus `integrity` and row
`counts` for SQLite), `retention`, `offsite`, `offsite_state` and a `failures` list. Manifests
contain paths and counts, never secret values. Retention: 5 newest artifacts per
family, 90 manifests, DB artifacts gzipped after one day.

When `R2_BACKUP_ENABLED=true` and `BACKUP_ENCRYPTION_KEY` is set, the nightly run
GPG-encrypts the artifacts (AES256) and uploads them to
`<R2_BACKUP_PREFIX>/<run_id>/…`; `offsite.status` records
`ok`/`failed`/`skipped`/`not_configured` and `R2_BACKUP_RETENTION_DAYS` (default
30) governs pruning, which follows each complete nightly upload. Backups taken
before a deploy stay local; `offsite_state.last_success` names the newest offsite copy. Backups contain secrets and
PII, so the backup directory is root-only and offsite objects are encrypted.

### Derived and disposable data

- `chunks_fts` and the `v_*` views: derived from `chunks`, rebuilt by
  `scripts/prepare_corpus.py` (or `scripts/build_fts_index.py` for the index
  alone). The read layer falls back to `LIKE` when the FTS table is absent.
- ChromaDB: the `reliefweb_chunks` collection is derived from `chunks` and is
  **stale and partial** — 11,806 text vectors (5.1 % of 232,123 chunks; 13,189
  embeddings including 1,383 visual captions), corpus embeddings frozen since
  2026-08-22, and the retrieval path uses SQLite/FTS, not Chroma. The same volume
  also holds `agent_memory` (agent turns, PII-bearing, lossy, last written
  2026-12-01), preserved only inside the Chroma directory snapshot.
- `output/`: mixed — regenerable LLM output (SITREPs, bulletins, country
  summaries), derived caches, and authored `prop_*.pdf` files that exist nowhere
  else.

### Known gaps and decisions

- **Chroma is frozen at ~5.1 % of the corpus** (above). The owner decision on its
  fate (keep for `agent_memory` vs drop) is pending — do not treat Chroma as a
  recovery dependency.
- **`visual_units` / `document_pages` are dead schema**: `visual_units` holds
  1,415 orphaned rows from an August 2026 pipeline with no reader or writer in
  this checkout; `document_pages` is empty. Both ride inside the `reliefweb.db`
  backup and nothing else.
- **`obs.db` retention is manual**: `OBS_RETENTION_DAYS=90` is configured but
  pruning only happens through the admin `POST /api/admin/obs/prune` endpoint —
  no scheduled purge. The nightly job does back the store up.
- The legacy Chroma purge path is best-effort and effectively a no-op
  (`where={"report_id": str(rid)}` against integer metadata), and Chroma ingest is
  skipped by default (`INGEST_SKIP_VECTORSTORE=true`, ARM64 SIGSEGV guard), so the
  corpus Chroma collection neither grows nor shrinks reliably.
- `errors.db` uses `ERRORS_RETENTION_DAYS=90`; its `prune()` runs opportunistically
  when the store is first used in a process, not on a schedule.
- The corpus window is 180 days (`CORPUS_RETENTION_DAYS`); the archival horizon
  is not implemented.
