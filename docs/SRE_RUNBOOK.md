# Operations Runbook

## First checks

```bash
curl -s https://example.com/api/health
docker ps --filter name=sightline
docker logs --tail 200 sightline
```

`/api/health` reports booleans (`db`, `vector`, `llm`, data/digest freshness) and the
`release` commit. A `degraded` status usually points to a missing environment variable,
volume or provider key.

## Triage

| Symptom | Likely cause | Action |
|---|---|---|
| 5xx increase | deploy regression, DB lock, upstream outage | check recent release, inspect Admin > Errors, roll back if needed |
| `ERR-capacity` 503 | chat thread pool saturated | retry after a short delay; inspect `CHAT_MAX_CONCURRENT` and load |
| Tool error increase | upstream 429/5xx/timeout, auth failure | check tool error classes, disable failing source, fall back |
| Health degraded | DB/Chroma/LLM key/volume | inspect logs and container mounts |
| Disk usage high | output/Chroma growth | retention/cleanup, backup verification |
| High latency | CPU/RAM/DB locks | run load test, consider vertical upgrade or Redis |

## Error dashboard and audit

- `/app > Admin > Errors`: grouped fingerprints, recent events, request ids, resolve.
- `GET /api/admin/audit?days=30`: administrative actions with actor and target.
- `GET /api/admin/obs/health`: telemetry store and MCP readiness.

## Alerts and canary

```bash
python scripts/alert_check.py --dry-run --health-url https://example.com
python scripts/alert_check.py --health-url https://example.com
python scripts/canary.py --base-url https://example.com
```

Schedule alert checks every five minutes and canaries every ten minutes in the host
crontab. Configure `ALERT_WEBHOOK_URL` and/or Telegram credentials in the container
environment.

## Rollback

The deploy workflow stores the previous image tag and restores it when the health check
fails (it recreates BOTH the web container and the `sightline-daily-ingest` scheduler).
Manual rollback must do the same — restoring only the web container silently stops
daily ingest/digest/enrichment:

```bash
docker pull ghcr.io/<owner>/sightline:<previous-sha>
docker rm -f sightline sightline-daily-ingest
docker run -d --name sightline ... ghcr.io/<owner>/sightline:<previous-sha>          # env/mounts per deploy.yml
docker run -d --name sightline-daily-ingest \
  --env-file /opt/reliefagent/data/.env -e DESKTOP_MODE=false \
  --health-cmd 'grep -q daily_scheduler /proc/[0-9]*/cmdline 2>/dev/null || exit 1' \
  ... --restart unless-stopped \
  ghcr.io/<owner>/sightline:<previous-sha> sh /app/scripts/daily_scheduler.sh
curl -sf http://127.0.0.1:5001/api/health
docker ps --filter name=sightline-daily-ingest   # scheduler healthy (process check)
```

## Corpus preparation (views, indexes, search index)

```bash
docker exec sightline python scripts/prepare_corpus.py --check   # exit 1 if incomplete
docker exec sightline python scripts/prepare_corpus.py           # apply (idempotent)
docker exec sightline python scripts/prepare_corpus.py --index-only
```

Run after ingest changes or before exposing a new consumer. Consumers read the
`v_*` views and the read layer, never raw tables (docs/DATA_MODEL.md).

## Daily ingest scheduling

`daily_scheduler.sh` runs the ingest at 06:00 UTC and **catches up**: if the
container is recreated after 06:00 (deploys do this) or a few minutes before it,
the scheduler runs today's ingest immediately instead of waiting a full day. The
last run date is stored at `/app/data/.last_daily_run` so one day never runs
twice. If the ingest log is silent, check that file first.

## Backups

`deploy/backup.sh` runs nightly at 03:00 UTC from the host and must stay in sync
with the release (it reads the live Docker volumes, so it cannot run inside the
container). The deploy copies the release's `deploy/backup.sh` onto
`/opt/reliefagent/current/deploy/backup.sh` and the next run picks it up.

Backed up: `reliefweb`, `chats`, `growth`, `errors`, `indicators` (from the data
volume), `mcp_oauth` + `mcp_events` (from `mcp_state`), the Chroma directory, the
output directory and the production `.env`. Verify with:

```bash
sudo bash /opt/reliefagent/current/deploy/backup.sh
ls -t /opt/reliefagent/backups | head -8    # expect indicators_*, mcp_*_*.db
```

## Data quality gates

Run after every ingest or before a deploy that touches data paths:

```bash
docker exec sightline python scripts/data_quality_report.py          # human summary
docker exec sightline python scripts/data_quality_report.py --json   # machine output
docker exec sightline python scripts/data_quality_report.py --write  # persist for the admin view
curl -s https://sightlinehumanitarian.com/api/admin/data-quality      # admin JSON
```

Exit code 1 means a gate failed; the failing check names its threshold in the
detail (e.g. `corpus_fresh: newest report 2026-11-01 (30 days old, max 7)`).
Thresholds: `DQ_MAX_STALE_DAYS`, `DQ_MIN_PUBLISHERS`, `DQ_MIN_CONTENT_RATIO`,
`DQ_MIN_CHUNK_COVERAGE`, `DQ_MAX_DUP_TITLES`, `DQ_MAX_INDICATOR_STALE_DAYS`.

## MCP service (sightline-mcp)

The public agent endpoint is a **separate ASGI container** behind Caddy:

```
docker logs --tail 100 sightline-mcp
docker restart sightline-mcp
curl -s http://127.0.0.1:8000/healthz | python -m json.tool
curl -s https://sightlinehumanitarian.com/.well-known/oauth-authorization-server
```

| Symptom | Check |
|---|---|
| `/mcp` returns 502/503 | `docker ps --filter name=sightline-mcp`; if down, recreate it from the current image (same env as deploy.yml) |
| `/mcp` returns 404 while the container is healthy | Caddy is serving a stale Caddyfile: `/opt/reliefagent/current` is an old symlink; the deploy copies the release Caddyfile there and restarts Caddy. Fix manually: `docker cp` the new Caddyfile to `sightline-caddy:/etc/caddy/Caddyfile` and `docker restart sightline-caddy` |
| `search_evidence` errors with "unable to open database file" | the corpus volume is mounted read-only; SQLite WAL readers need the `-shm` file. Mount `reliefweb_db` writable (the service still opens it `mode=ro`) |
| 401 with `resource_metadata` | Expected without a token — clients must run OAuth |
| OAuth `invalid_grant` on exchange | OAuth state lives in `mcp_state` volume; ensure `MCP_OAUTH_DB_PATH` matches between web and mcp containers |
| `search_evidence` returns 0 results | `docker exec sightline-mcp python scripts/build_fts_index.py --check` (index built into the corpus volume by the web container's ingest, or run it there) |
| Quota denied unexpectedly | `GET /api/admin/mcp/usage?days=1` (admin) shows counters; limits are env vars (`MCP_QUOTA_*`) |
| Dev mode warning in logs | `MCP_DEV_MODE=1` is set — **turn it off** on a public deployment |
| `/mcp` returns 406 "Client must accept both application/json and text/event-stream" | A client sent `Accept: application/json` only. `MCP_JSON_RESPONSE=1` (default) makes the transport answer plain JSON; if disabled, SSE-mode clients must send both types |
| Consent page buttons do nothing | The site CSP is `script-src 'self'` (no `unsafe-inline`): inline JS is silently blocked. The consent logic must stay in `/static/consent.js` and the request id must travel via `data-consent-req`. Verify: `curl -s https://sightlinehumanitarian.com/app/consent?req=x | grep -c /static/consent.js` |

OAuth tables (`mcp_oauth.db`) and usage/audit (`mcp_events.db`) live in the
`mcp_state` volume. Never delete it without revoking connections first; losing
it forces every client to re-authorize.

## Post-deploy checks

1. `/api/health` returns 200 with the new release.
2. `/app` loads and admin pages are reachable.
3. `/api/map/countries` returns data (warm cache).
4. Run the canary and one admin chat; verify Turns/Feedback in Observability.
5. Inspect Admin > Errors for new fingerprints.
