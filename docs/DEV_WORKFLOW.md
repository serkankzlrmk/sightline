# Development workflow — local loop vs production checkpoints

Decision (2026-12-01): work in a **two-lane** flow. No separate staging
container for now — production has ~zero live traffic, automatic rollback, and
is the only place with real API keys, the real report corpus and the crons.
A second container would add RAM pressure (3.7 GB host, ChromaDB + MCP
subprocesses) for little benefit.

## The rule

| Lane | Where | What goes there | Gate |
|---|---|---|---|
| **Local** (default) | dev machine / this checkout | All code, clients, parsers, tests, UI, prompt/logic changes | `./scripts/check.sh` |
| **Checkpoint → prod** | pull request merged to `main` | Completed, verified changes only | `./scripts/check.sh` green + live verification after deploy |

**Pushing to `main` deploys to production** (`.github/workflows/deploy.yml`:
test → ARM64 build → SSH deploy → health check → automatic rollback).
Work on a branch and merge only when the change is ready to go live. Pushes that
change only Markdown files, `docs/**` or `LICENSES/**` do not deploy.

## Local commands

```bash
./scripts/check.sh              # ruff + pytest + eslint + bundle build
./scripts/check.sh --fast       # skip frontend build (no JS/CSS touched)
SERVER_HOST=127.0.0.1 DESKTOP_MODE=true SERVER_DEBUG=true .venv/bin/python server.py
```

## What local CAN and CANNOT validate

| Capability | Local | Reason |
|---|---|---|
| Unit tests, clients with mocked HTTP, parsers, tier validation | ✅ | No network needed |
| Keyless sources end-to-end (IOM DTM MCP, UNHCR Refugees MCP, FTS, GDACS, Overpass, World Bank) | ✅ | No keys required |
| Keyed sources (ACLED, NewsAPI, ACLED/UNHCR API, ACAPS, IPC, UCDP, FEWS NET, Cloudflare) | ❌ | Real keys live only on prod `.env` |
| Real corpus / RAG / SITREP quality | ❌ | full report corpus + ChromaDB live on prod |
| Cron chain, ingest scheduler, volumes, backups | ❌ | Production-only machinery |

Therefore: **keyless work iterates locally**, keyed integrations are validated
with a checkpoint deploy (flip `integrated=True` only after the live call
succeeds).

## Checkpoint procedure

1. `./scripts/check.sh` → all green.
2. Commit locally (conventional message, English).
3. Open a pull request, merge it when CI is green, and watch the Deploy workflow.
4. Verify on prod: `RELEASE_SHA` matches, `/api/health` ok, the new surface
   responds (`/api/admin/sources`, admin panels, agent tool).
5. If broken: the workflow auto-rolls back; otherwise
   `docs/SRE_RUNBOOK.md` manual rollback (restores web **and** daily-ingest).

## Production data is not a test fixture

Never point a checkpoint at a destructive operation without a backup:
`deploy/backup.sh` runs nightly (03:00 UTC) from live Docker volumes; run it
manually before schema migrations that rewrite data.

## Archived content products

Digests, bulletins, deep dives, newsletter and the SSR/SEO surface are paused
and preserved on `archive/content-products` (tag
`archive/v1.3-content-products`); restore with `deploy/restore-content-crons.sh`
plus a checkout of that branch. See `docs/ROADMAP_CORE_FOCUS.md`.
