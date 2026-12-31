# Data quality: gates and the source scorecard

Sightline's value is only as good as the evidence behind it. This page documents
how data quality is measured, what blocks a release, and how each source is
graded.

## Source fetch health (A04)

The quality report now contains two independent axes:

- **observation freshness** — the existing `indicator_freshness` /
  `indicator_row_staleness` gates (how old is the newest stored value?);
- **download/run health** — the new `source_fetch_health` gate over the ingest
  run ledger (`datasources/source_runs.py`): `failed`, `partial`, `missing`,
  `interrupted` and `fetch_stale` instrumented sources fail it; `running` is
  pass-but-noted; a completely empty ledger passes with an explicit note
  (first-run grace). The weekly report lists every instrumented source with its
  label, last-success age and error class.

A source can therefore be observation-fresh while its latest download is broken
and will be flagged, or observation-stale because the provider publishes rarely
while downloads are healthy. Do not merge the two gates.

## Two layers

1. **Corpus gates** (`scripts/data_quality_report.py`, run after every ingest):
   structural health of the report corpus and the indicator store.
2. **Source scorecard** (`scripts/data_quality_scorecard.py`): per-source
   usability grade — coverage, freshness, validity, duplication, tier discipline.

Both are exposed to admins at `/api/admin/data-quality` and
`/api/admin/data-quality/scorecard`.

## Corpus gates (12)

| Gate | What it means |
|---|---|
| `corpus_present` | at least 200 reports |
| `corpus_fresh` | newest report within 7 days |
| `publisher_diversity` | at least 20 distinct publishers |
| `content_extraction` | extraction success over **text-bearing** reports (image-only infographics/maps excluded and reported separately) |
| `chunk_coverage` | at least 80% of reports carry chunks |
| `duplicate_titles` | duplicate-title ratio ≤ 5% |
| `no_orphan_chunks` | every chunk belongs to a report |
| `curated_views_present` | `v_*` views and indexes exist (`scripts/prepare_corpus.py`) |
| `search_index_complete` | FTS index covers every chunk |
| `indicator_freshness` | per-source freshness windows (FTS 45d, HDX/DTM 420d) |
| `indicator_row_staleness` | no individual indicator older than 365 days |
| `indicator_tier_conflicts` | no country/indicator reported in two tiers without adjudication |

Run locally: `python scripts/data_quality_report.py --write`. Exit code 1 when a
gate fails.

## Scorecard grades

Each source is scored 0-100 from five weighted components:

| Component | Weight | Detail |
|---|---|---|
| Coverage | 35% | distinct priority countries (30-country caseload list) |
| Freshness | 25% | newest row vs the source's freshness window |
| Validity | 20% | share of rows with a non-null value |
| Tier discipline | 10% | a source reports in one tier only |
| Duplication | 10% | repeated `(indicator, country, round, as_of)` keys |

Grades: **A** ≥ 85, **B** ≥ 70, **C** ≥ 50, **D** below. The CLI exits 1 below
`--min-score` (default 70), so CI/cron can alert on a degraded source.

### Reading the numbers honestly

- `priority_coverage_pct` compares against a 30-country caseload list; a source
  covering 6/30 is not “broken”, it is narrow — the gap line says so.
- Multiple rows for `REG` with different `round` values are different funding
  plans, not duplicates: the duplicate key includes `round`.
- Image-only PDFs (infographics, maps) cannot yield text; the extraction gate
  separates them from the failure count.

## Known gaps (tracked, not hidden)

- HDX displacement covers a curated country list (18 default, env-tunable).
- IOM DTM covers 12 countries after the coverage run (18 requested; the remote
  MCP dataset simply has no caseload for the rest); HDX fills the refugee/IDP gaps.
- HDX humanitarian-needs rows have no country-level record (admin1/2 only), so
  people-in-need is deliberately not ingested rather than publishing a
  double-counted total.
- 18 of 35 countries have two or more independent sources; the scorecard
  reports the exact overlap so the limitation is visible, not implied.
- Production scorecard, measured early December 2026: FTS 89.5 (A), HDX 86.0 (A), IOM DTM 79.0 (B),
  UNHCR population 77.8 (B) — overall 83.1 (B). HDX displacement now requests
  30 priority countries weekly (backfill runs after deploy).
