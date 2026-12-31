# Sightline: instructions for Claude Code

Sightline is a humanitarian intelligence platform: a Flask web app with an
in-app LangGraph agent, a public read-only MCP server, and scheduled ingest
that keeps local SQLite stores current. The chat agent and the MCP tools
answer from those local stores first and fall back to live upstream APIs only
when local data is missing or stale.

**Pushing to `main` deploys to production** (`.github/workflows/deploy.yml`:
test, image build, SSH deploy, health check, automatic rollback). Only merge
work that passes the local quality gate.

## Repository layout

| Path | What lives there |
|------|------------------|
| `server.py`, `config.py`, `auth.py` | Flask app entry point, settings (all env vars), auth |
| `blueprints/` | HTTP routes (`agent_bp` chat stream, `admin_bp` admin API, `public_bp`, `mcp_status_bp`, ...) |
| `agent/` | LangGraph agent (`relief_agent.py`), prompts, model/provider selection, tool resilience |
| `mcp_server/` | Public MCP server: tools, OAuth 2.1, API keys, quotas, audit |
| `sightline_read/` | Shared read layer used by both the agent and MCP (`local_first.py`, briefs, corpus, indicators) |
| `datasources/` | Local data foundation: source registry, ingest, indicators, hazards, WFP markets, run ledger, freshness, admin data overview |
| `reliefweb_api/` | Upstream clients and their tool wrappers (`*_client.py`, `*_tools.py`), ReliefWeb ingest pipeline |
| `sitrep/`, `sitrep_eval/` | SITREP generation pipeline and its evaluation harness |
| `observability/`, `growth/` | Metrics, error tracking, privacy retention; access requests and leads |
| `static/`, `templates/` | Plain-JS frontend and Jinja templates; bundle built into `static/dist` |
| `scripts/` | Scheduler (`daily_scheduler.sh`), ingest/backfill, eval, backup, deploy checks |
| `deploy/` | Production release, rollback, backup and cron scripts |
| `docs/` | System design, data model, data sources, runbooks |
| `tests/` | pytest suite |

## Data model in brief

Start with `docs/PROJECT_STATUS.md` for the current state and known limits. See
`docs/DATA_MODEL.md` and `docs/DATA_SOURCES.md` for detail.

- `reliefweb.db`: report corpus, chunks and the tables read from report PDFs
  (`report_tables`, `table_scans`). Rolling retention (`CORPUS_RETENTION_DAYS`,
  default 180).
- `indicators.db`: `indicator_points` (12-month retention,
  `INDICATOR_RETENTION_DAYS`, the newest reading per series is always kept),
  `wfp_market_prices`, `live_hazards`, `news_signals` (GDELT, 14 days), and the
  run ledger tables (`source_runs`, `source_cursors`, `source_leases`).
- `sync_state.db`: the request budget per provider, shared by web, MCP and ingest
  (`datasources/budget.py`).
- Appeal funding comes from OCHA FTS first, HDX second. Appeals and plan years are
  never added together.
- `datasources/registry.py` is the single list of sources: tier, auth env vars,
  TTLs and whether each is integrated. Freshness (`datasources/freshness.py`)
  and the admin Data tab (`datasources/overview.py`) read from it.
- Every scheduled fetch records a run with `source_runs.begin_run` and
  `finish_run` (status `ok`, `empty`, `partial` or `failed`). Do not add an
  ingest path that bypasses the ledger.
- Source tiers: `tier_1_core` may be stated as fact, `tier_2_context` as
  context, `tier_3_telemetry` only as unverified live signals.

## Scheduling

`scripts/daily_scheduler.sh` runs in the `sightline-daily-ingest` container:

- a daily cycle at 06:00 UTC (ReliefWeb, due indicator feeds, purges);
- ReliefWeb-only runs at 12:05 and 18:05 UTC (`RELIEFWEB_EXTRA_INGEST_TIMES`);
- a hazards loop (`HAZARDS_REFRESH_INTERVAL_S`, default 3600);
- the indicator sync loop (`SYNC_INTERVAL_S`, default 900), which runs the feeds
  that `datasources/scheduler.py` finds due, each in its own process;
- the report table loop (`TABLES_INTERVAL_S`, default 3600).

A new indicator feed is a job in `datasources/scheduler.py`. Other scheduled work
goes into the script, with a test in `tests/test_scheduler_ordering.py`.

## Secrets and keyed sources

- Production secrets live only in the server's `.env` file. Never commit keys,
  never put them in tests, docs or logs, and never ask for them in chat.
- Containers read `.env` only when they are created, so a new key takes effect
  after the next deploy, not after a restart.
- A keyed source must degrade gracefully when its key is missing: log a
  warning, return no rows, and keep the rest of the run working.

## Commands

```bash
./scripts/check.sh                    # full gate: ruff + pytest + eslint + bundle
./scripts/check.sh --fast             # skip frontend lint/build (no JS/CSS changes)
pytest tests/test_<name>.py -q        # one test file
ruff check . && ruff format --check . # Python lint
npm run lint && npm run build         # frontend lint and bundle
```

## Conventions

- All code, comments, docs, commit messages and PR descriptions are in English.
  The repository is public: keep outward-facing text professional and free of
  internal planning notes.
- One branch and one pull request per logical change.
- Each PR description starts with a `## Summary` section (what changed, why,
  how it was tested, steps needed after merge), followed by technical details.
- Tests mock all network calls. A test that reaches a real upstream API is a
  bug.

## Agent workflow

Three project subagents live in `.claude/agents/`:

| Agent         | Model | Role                                          | Edits files |
|---------------|-------|-----------------------------------------------|-------------|
| `architect`   | opus  | Plans the change and makes design decisions   | No          |
| `implementer` | haiku | Writes code and tests for one plan step       | Yes         |
| `reviewer`    | opus  | Reviews the diff, runs tests, reports issues  | No          |

The main session is the orchestrator and has the final say: it hands work to
the subagents, checks their reports, and asks the user when a decision is the
user's to make.

For features, bug fixes that touch more than one file, and refactors, use the
subagents without waiting to be asked:

1. Send the task to `architect` for a plan. If the plan has open questions,
   ask the user before going further.
2. For each plan step, in order, send that step (with the plan's file list,
   decisions and test command) to `implementer`.
3. After the steps are done, send the plan and the list of changed files to
   `reviewer`.
4. If the verdict is CHANGES REQUESTED, send the blocking findings back to
   `implementer`, then review again. Repeat until APPROVE.
5. Before reporting completion, the main session runs the test suite itself.

Do small work directly, without subagents: questions, explanations, one-line
fixes, typos, config tweaks.

## Gotchas

- Pushes that change only `**.md`, `docs/**` or `LICENSES/**` do not deploy. This
  includes `agent/prompts/*.md` and `skills/**/*.md`, which the app does use: after
  a change to only those files, start the Deploy workflow by hand.
- A deploy recreates the ingest container and kills one-off jobs running in it
  (page backfill, table read). Do not merge code while one runs.
- `.gitattributes` routes `*.png` / `*.webp` to Git LFS, but some files in
  `static/` were committed as plain binaries. They can show up as modified
  right after checkout although their content is unchanged. Never use
  `git commit -a` or `git add .`: stage files explicitly, or the real images
  get replaced with LFS pointer files.
- The `*.db` files in a local checkout are development copies; production data
  lives on the server volume.
