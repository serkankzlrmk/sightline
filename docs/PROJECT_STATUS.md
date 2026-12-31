# Project status

State of Sightline on **31 December 2026** (release `832f342`): what works today, what
changed most recently, which limits are known, and what to know before changing it.
Start here, then follow the links. Update this page when a change makes it wrong.

## What is live

| Area | State | Detail |
|---|---|---|
| Web app | Crisis map, chat agent, SITREP generation, report database, admin panel | [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) |
| MCP server | 24 read-only tools, answered from Sightline's own stores; OAuth 2.1 or API key | [MCP_ONBOARDING.md](MCP_ONBOARDING.md), [MCP_CLIENTS.md](MCP_CLIENTS.md) |
| API keys | Users create and revoke their own keys under **Profile → API keys** | [API_KEYS.md](API_KEYS.md) |
| Report corpus | 9,442 reports from 412 publishers, 446,574 indexed passages, 180-day retention | [DATA_MODEL.md](DATA_MODEL.md) |
| Indicators | Funding, displacement, food insecurity and market prices, 12-month retention | [DATA_SOURCES.md](DATA_SOURCES.md) |
| Hazards and media | GDACS, NASA EONET, USGS, EMSC, Copernicus EMS and GDELT, refreshed hourly | [DATA_SOURCES.md](DATA_SOURCES.md) |
| Report tables | Numeric tables read from report PDFs, stored for the reports of the last days | [below](#report-tables) |
| Backups | Nightly host backup: 5 local copies, plus an encrypted offsite copy kept 30 days | [SRE_RUNBOOK.md](SRE_RUNBOOK.md#backups) |

The figures come from the MCP tool `get_index_status`, which always gives the current ones.

## What changed in December 2026

**Data foundation**

- Every feed runs through one run ledger and a per-source scheduler with its own cadence,
  retries and time limit. A feed that fails or hangs no longer stops the others.
- Providers with a request limit share one budget across chat, MCP and ingest.
- Chat and MCP answer from the local stores first (`LOCAL_FIRST_TOOLS`, on by default).
- OCHA FTS is read directly and is the main source for appeal funding, with the top donors
  of each plan. HDX fills the gaps. Appeals are never added together.
- New feeds: EMSC, Copernicus EMS and GDELT.
- The ReliefWeb corpus is refreshed three times a day.

**Evidence and verification**

- `get_report_passages` reads a report's full stored text; passages carry PDF page numbers.
- `get_report_tables` returns the tables of a report.
- `verify_claims` checks a figure against the passage, page or table cell it cites, and
  reports a conflict when the words around the figure disagree with the claim.
- `build_sitrep_bundle` rates the evidence held per topic (`evidence_coverage`), and
  `score_sitrep_draft` counts per section how many figures stand in their cited source
  (`figure_check`). See [MCP_SITREP_BUNDLE.md](MCP_SITREP_BUNDLE.md).
- Outside sources have their own SITREP section, built with `add_external_context` and
  required by the final check.
- Country filters match exactly, so "Sudan" no longer returns South Sudan.

**Product and operations**

- The chat agent's tools were reduced from 52 to 32. See [TOOLS.md](TOOLS.md).
- Profile page for API keys, and an admin **Data** tab with counts, freshness and errors.
- Offsite backups are encrypted and were verified with a restore drill.
- The privacy page states retention periods, and a daily job enforces them.

## Known limits

### Report tables

- The reader stores a table only when it is certain about it, so missing tables are the weak
  side, not wrong ones. On a hand-checked sample of unseen reports it read about 47% of the
  pages that hold a table.
- Figures, charts and scanned pages are not read. Some very large PDFs exceed the reader's
  1.5 GB memory limit.
- The hourly job covers the last 7 days (`TABLES_DAYS`). Older reports need the one-off run in
  the [runbook](SRE_RUNBOOK.md#tables-from-report-pdfs).

### Verification

- Checks are textual and use no model. `supported` means that the figure stands in the source;
  the excerpt still has to be read.
- A figure grouped with plain spaces (`915 377`) is read as one number inside a sentence, but
  can be missed at the start of a sentence, between capitalised words or in a flattened table row.
- Figures that share a sentence also share its citations.

### Sources

- OCHA FTS answers without credentials, under an hourly limit that is not published. Client
  credentials are optional (`FTS_CLIENT_ID`, `FTS_CLIENT_PASSWORD`).
- Donor breakdowns and closing plan years are refreshed on a weekly rotation, not daily.
- GDELT often limits requests, so a run can skip some countries. It then reads `failing` with
  `country_skipped` although recent headlines are stored.
- `last_error_class: validation` on a `fresh` source means that single rows were rejected (for
  FTS, a plan without a country), not that the feed is down.
- ACLED, the UNHCR API, NASA FIRMS and NewsAPI need keys and stay off without them.

### Evaluation

- No SITREP evaluation runs in CI, and part of the search relevance labels is still missing.
  See [SITREP_EVAL.md](SITREP_EVAL.md) and [EVALUATION.md](EVALUATION.md).

### Platform

- One web worker and SQLite. More workers need shared state first.

## Before you change something

- A push to `main` that touches code deploys to production. A push that changes only
  Markdown files, `docs/` or `LICENSES/` does not.
- For the same reason, a change that touches only the prompts in `agent/prompts/*.md` or the
  skills in `skills/**/*.md` is not deployed by itself. Start the Deploy workflow by hand.
- A deploy recreates the ingest container and stops any one-off job inside it (page backfill,
  table read). Do not merge code while one runs.
- A change to `requirements.txt` rebuilds a large image. The deploy needs at least 2 GB of free
  disk and the nightly backup 4 GiB.
- A new source goes through `datasources/registry.py`, an adapter and the run ledger. Follow the
  [checklist](DATA_SOURCES.md#adding-a-source--checklist).
- Tests must not reach real services.

## Where to look

| Question | Document |
|---|---|
| How do the parts fit together? | [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) |
| Which store holds what, and for how long? | [DATA_MODEL.md](DATA_MODEL.md) |
| Where does a figure come from, and how fresh is it? | [DATA_SOURCES.md](DATA_SOURCES.md), [DATA_QUALITY.md](DATA_QUALITY.md) |
| Which tools exist? | [TOOLS.md](TOOLS.md) |
| How is a SITREP written and checked over MCP? | [MCP_SITREP_BUNDLE.md](MCP_SITREP_BUNDLE.md) |
| What are the quotas? | [MCP_QUOTAS.md](MCP_QUOTAS.md) |
| Something is broken, or needs a restore | [SRE_RUNBOOK.md](SRE_RUNBOOK.md) |
| How do I work on the code? | [CLAUDE.md](../CLAUDE.md), [DEV_WORKFLOW.md](DEV_WORKFLOW.md), [CONTRIBUTING.md](../CONTRIBUTING.md) |

These documents record earlier plans and are kept for their reasoning. They do not describe the
current state: [MCP_SERVER_PLAN.md](MCP_SERVER_PLAN.md),
[ROADMAP_CORE_FOCUS.md](ROADMAP_CORE_FOCUS.md),
[LOCAL_FIRST_ROADMAP_TR.md](LOCAL_FIRST_ROADMAP_TR.md),
[DATA_SOURCE_ASSESSMENT.md](DATA_SOURCE_ASSESSMENT.md) and `docs/superpowers/plans/`.
