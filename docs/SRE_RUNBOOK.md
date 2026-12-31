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

## Chunk page backfill (one-off)

PDF chunks ingested before page tracking have `page_start` / `page_end` NULL.
`scripts/backfill_chunk_pages.py` re-downloads those PDFs from ReliefWeb, checks
that the stored chunks match a fresh extraction, and only then writes the page
range. Differences in whitespace only (a newer pypdf places spaces and line breaks
differently) are accepted. Content, chunk ids and the FTS index are not changed. Each run is recorded
in the source run ledger as `reliefweb_pages`.

```bash
# Coverage: PDF chunks with and without pages, and the saved cursor
sudo docker exec sightline-daily-ingest python scripts/backfill_chunk_pages.py --status

# Pilot: download and compare, write nothing
sudo docker exec sightline-daily-ingest nice -n 10 python scripts/backfill_chunk_pages.py --dry-run --max-reports 200

# Pilot limited to recent reports (published on or after the given date)
sudo docker exec sightline-daily-ingest nice -n 10 python scripts/backfill_chunk_pages.py --dry-run --since 2026-12-14 --max-reports 500

# Real run, detached (newest reports first; resumes from the saved cursor)
sudo docker exec sightline-daily-ingest sh -c 'nohup nice -n 10 python scripts/backfill_chunk_pages.py --since 2026-12-14 --max-reports 3000 > /app/data/page_backfill.log 2>&1 &'
```

- Roll out by date window: start with the last week, check the results, then
  widen `--since` (for example to the last month). A wider window continues from
  the saved cursor. Reports older than the retention window
  (`CORPUS_RETENTION_DAYS`) are purged anyway, so a full backfill is optional.

- Repeat the real run until `remaining` is 0 in the output. Reports counted as
  `mismatch` keep NULL pages and stay listed by `--status`; they are not retried
  automatically (use `--from-start` after a fix). Start it after the 03:00 UTC backup has finished.
- A deploy stops the background process. Rerun the same command; it resumes from
  the cursor, so nothing is processed twice.
- `status` `failed` in the ledger means no PDF could be downloaded or the upstream
  metadata request failed; the cursor is kept. `partial` means some downloads
  failed; those reports are skipped in this pass (use `--from-start` to retry them,
  which only re-examines reports that still have NULL pages).
- Mismatches are logged by report id and reason (with the first chunk that does not
  fit) and left NULL.

## Daily ingest scheduling

`daily_scheduler.sh` runs the ingest at 06:00 UTC and **catches up**: if the
container is recreated after 06:00 (deploys do this) or a few minutes before it,
the scheduler runs today's ingest immediately instead of waiting a full day. The
last run date is stored at `/app/data/.last_daily_run` so one day never runs
twice. If the ingest log is silent, check that file first.

On top of that cycle, the ReliefWeb corpus ingest alone runs again at 12:05 and
18:05 UTC (`RELIEFWEB_EXTRA_INGEST_TIMES`, space-separated UTC `HH:MM` slots;
empty disables them). These runs share the ingest lock with the daily cycle,
skip the other sources, the purge and enrichment, and add only reports that
are not stored yet (existing rows, including `ingested_at`, are left as is). A
missed slot is not replayed: the next run's window starts at the high-water
mark, so it picks up everything since. Their log lines start with
`[reliefweb-extra]`.

### Tables from report PDFs

A separate loop runs `scripts/ingest_tables.py` every `TABLES_INTERVAL_S` seconds
(default 3600; `0` disables it). Each run takes at most `TABLES_MAX_REPORTS` (100)
reports of the last `TABLES_DAYS` (7) days whose tables were not read yet, newest
first. Raising `TABLES_DAYS` reads older reports too. It does not take the ingest lock.

- Each PDF is downloaded again, read in a child process (300 s, 1.5 GB, low priority)
  and never stored. A failed report is tried three times, at least
  6 hours apart.
- Counts: `python scripts/ingest_tables.py --status`. Runs are in the run ledger
  (source `reliefweb_tables`); log lines start with `[tables]`. After a deployment in
  the middle of a run the next run can read `blocked` until the old lease ends (30 min).
- When the reader changes its results, raise `READER_VERSION` in
  `reliefweb_api/pdf_tables.py`: reports inside the window are then read again.

To read older reports once, for example the last 30 days, start a detached run in the ingest
container. Do not deploy while it runs: a deploy stops it. The same command continues where it
stopped, and the run is complete when its last log line says `"remaining": 0`.

```bash
sudo docker exec sightline-daily-ingest sh -c 'nohup nice -n 10 python scripts/ingest_tables.py --days 30 --max-reports 3000 > /app/data/tables_30d.log 2>&1 &'
```

### Indicator feeds that stop refreshing

```bash
sudo docker exec sightline-daily-ingest python -m datasources.scheduler status
sudo docker logs --since 2h sightline-daily-ingest 2>&1 | grep '\[sync\]'
```

- `status` shows for each feed when it is due and why, and its consecutive failures. The log
  should show a `run-due` line about every 15 minutes (`SYNC_INTERVAL_S`).
- One stale feed points to its provider: read its error class in Admin > Data.
- Several feeds that go stale together point to the scheduler: look for a traceback above the
  `run-due rc=` line.
- Force one feed with `python -m datasources.ingest --source <name> --force`; the names, and the
  own commands of `ipc` and `gdelt`, are in [DATA_SOURCES.md](DATA_SOURCES.md#ingest-run-ledger-a04).

## Backups

The recovery point is the **nightly host backup**. It runs on the host (not in a
container) because it reads the live Docker volumes; nothing in the application
creates backups.

### Current job

```
/etc/cron.d/reliefagent-backup          03:00 UTC daily (root)
  └─ /opt/reliefagent/current/deploy/backup.sh       thin, executable wrapper
       └─ exec python3 .../backup_run.py             implementation
            └─ /opt/reliefagent/backups/             artifacts + manifests
```

- `deploy/setup-crons-docker.sh` installs that cron entry (only that one — daily
  ingest is owned by the `sightline-daily-ingest` container). The deploy ships the
  backup scripts from the release image to
  `/opt/reliefagent/current/deploy/`, marks them executable and re-runs the cron
  installer on every release; a copy/chmod failure aborts the deploy.
- A **pre-deploy backup gate** runs the same `backup.sh` after the release image
  is pulled and the host scripts are refreshed from it, but **before any
  container is stopped or replaced**; it aborts unless the backup exits 0
  (skipped only on a fresh host where the `reliefweb_db` volume does not exist
  yet). The gate must execute the *new* runner, not last release's script — see
  [Release survival contract](#release-survival-contract).
- The run is exclusive (`fcntl` lock on `.backup.lock`, 600 s wait) and refuses to
  start when the backup directory has less than 4 GiB free
  (`BACKUP_MIN_FREE_BYTES`). Exit codes: `0` for `ok`/`warn`, `1` for `failed`,
  `2` for a config/preflight problem.
- The pre-deploy gate inherits this exit-code contract but runs with
  `--no-offsite`: only the nightly cron uploads, so an R2 outage does not fail the
  gate. A deploy that starts while the nightly run is still uploading waits up to
  600 s for the backup lock and then aborts; re-run it after the backup finishes.
- To pause offsite uploads, set `R2_BACKUP_ENABLED=false` in the live `.env`. Do not
  edit the cron entry: every deploy rewrites it.
- `scripts/alert_check.py` carries two backup rules (local run and offsite age),
  but the deploy installs only the backup cron. Schedule `alert_check.py` (and
  health/monitoring) separately on the host or an external monitor; see
  [Backup alerting and checks](#backup-alerting-and-checks).
- Logs: `/var/log/reliefagent/backup.log` (logrotate daily, 14 kept, compressed).
  A healthy run ends with `Backup complete!`; a failed run ends with
  `Backup FAILED!` and `status: failed` in the manifest.
- Manual run (safe; the `df`/lock/offsite logic is the same as cron):

```bash
sudo /opt/reliefagent/current/deploy/backup.sh --dry-run     # resolved paths + free space, writes nothing
sudo /opt/reliefagent/current/deploy/backup.sh               # full run
sudo /opt/reliefagent/current/deploy/backup.sh --no-offsite  # local only
```

### Artifact manifest and completion marker

`/opt/reliefagent/backups/latest.json` (mode 600) is the **completion marker** and
the only input for alerting, restore and the deploy gate: no manifest, no verified
backup. `manifest_<run_id>.json` is kept per run (90 kept, `BACKUP_MANIFEST_KEEP`).

Stable schema, `schema: 1` — summary:

| Field | Meaning |
|---|---|
| `status` | `ok` / `warn` / `failed` — `failed` means a required store or upload failed |
| `run_id`, `started_at`, `finished_at`, `duration_seconds` | run identity and freshness |
| `release`, `host`, `backup_dir`, `disk` | context and free-space result |
| `stores` | DB families: `artifact`, `status`, `required`, `bytes`, `sha256`, `method: sqlite-backup`, `integrity`, `rows` |
| `directories`, `files` | Chroma/output/proposal/eval snapshots and env/Firebase/usage/state files |
| `retention` | `deleted`, `kept`, `errors` |
| `offsite` | `status` (`ok` / `failed` / `skipped` / `not_configured`), `reason`, uploaded `objects`, `bytes_uploaded` |
| `offsite_state` | `enabled`, `since`, `last_success` (`run_id`, `finished_at`); carried across runs, so a local-only deploy run does not hide an old offsite copy |
| `failures` | `{store, stage, error}` for every entry that did not complete |

`warn` means optional artifacts were missing or offsite is not configured; only
`failed` is a broken recovery point (exit 1). Retention is per family: the newest
5 entries of each family (`BACKUP_KEEP`) plus 90 manifests; DB artifacts older
than a day are gzipped (`BACKUP_GZIP_AFTER_DAYS`), old Chroma directory snapshots
are tarred. `latest.json` and the lock file are never pruned. Pre-deploy backups
count towards the 5, so several deploys in one day shorten the local history; the
offsite copies (`R2_BACKUP_RETENTION_DAYS`) hold the older nights.

Machine check (also used by alerting and the deploy gate):

```bash
sudo python3 /opt/reliefagent/current/deploy/backup_status.py \
  --manifest /opt/reliefagent/backups/latest.json --json
# exit 0: fresh and status ok/warn
# exit 1: manifest missing, failed, stale, or offsite upload reported failed
# exit 2: usage error
```

### Coverage

**SQLite stores** — online `sqlite3.Connection.backup()` (consistent under WAL)
followed by `PRAGMA integrity_check` on the copy: `reliefweb.db` (reports, chunks,
FTS, views), `chats.db` (users, roles, chats, messages, BYOK ciphertext),
`errors.db`, `growth.db`, `indicators.db`, `obs.db` (turn telemetry, eval scores,
human labels), `proposal.db` (`proposals`, `proposal_v2_setups`), `mcp_oauth.db`,
`mcp_events.db`. A missing **required** source fails the run — it is never
silently skipped.

**Directories**: `chroma_data` (directory snapshot), `output_data` (`tar.gz`;
SITREPs, bulletins, country summaries, authored proposal PDFs),
`proposal_donors/`, `eval/`.

**Files**: the live `/opt/reliefagent/data/.env` (mode 600; all production
secrets including `SECRET_KEY` and `CREDENTIAL_MASTER_KEY`; a missing file is
warn-only for the backup but must be supplied separately for a full restore),
`firebase-service-account.json`, `proposal_usage.jsonl`, `ingest_status.json`,
`.last_daily_run`, and `credential_master.key` when present (absent =
`not_applicable`; the key material then lives in the backed-up `.env` as
`CREDENTIAL_MASTER_KEY`).

**Not covered**: Caddy TLS/config state (`caddy_data`, `caddy_config` —
certificates are re-issuable and the Caddyfile ships in the release), the release
directory (`/opt/reliefagent/current` — git), Docker images (registry), and
journals/logs.

**Sensitivity**: `chats.db` holds account/chat PII, the Chroma snapshot contains
`agent_memory` (uid/chat-linked), and `env_*` holds every production secret. The
backup directory is root-only (`umask 077`, mode 600 per artifact), manifests
contain paths and counts only, and offsite objects are encrypted.

### Offsite copy (R2, encrypted)

The same nightly run hands its artifacts to `scripts/backup_offsite.py`, which:

- encrypts every artifact with GPG symmetric AES256 (`BACKUP_ENCRYPTION_KEY` on
  stdin, no plaintext temp file left behind) and verifies a decrypt round-trip on
  one object before uploading;
- uploads to `<R2_BACKUP_PREFIX>/<run_id>/<artifact>.gpg` (directory snapshots
  become `<artifact>.tar.gz.gpg`). The manifest follows last, as plaintext
  `<R2_BACKUP_PREFIX>/<run_id>/manifest.json` (it has no secrets), and only when
  every artifact was uploaded: a run without `manifest.json` is incomplete;
- records per-object `sha256`/bytes and the total under `offsite` in
  `latest.json`;
- prunes run-id prefixes older than `R2_BACKUP_RETENTION_DAYS` (default 30) after a
  complete upload in the same nightly call, never the newest run. A failed run
  prunes nothing. Keys outside a run-id prefix (for example `source-pdfs/`) are
  never touched.

Deploy runs are local only.

Configuration is read from the live `.env` (never from the repo):
`R2_BACKUP_ENABLED=true`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
`R2_BUCKET`, `R2_ENDPOINT_URL`, `R2_BACKUP_PREFIX`,
`R2_BACKUP_RETENTION_DAYS`, `BACKUP_ENCRYPTION_KEY`. Without them the manifest
records `offsite.status="not_configured"` (`warn`, not a failed run). If offsite
is enabled by env and the upload fails, the run is `failed`; local artifacts are
kept.

**Key custody**: store `BACKUP_ENCRYPTION_KEY` outside the host (password manager
or secret vault). Without it the offsite objects are unreadable; with it alone,
whoever reaches the bucket can decrypt every object. Rotating `.env` keys does not
re-encrypt existing offsite objects — plan key rotation as its own step.

**Source PDFs are not part of the backup.** `SOURCE_PDF_ARCHIVE_ENABLED` (default
`false`) separately controls whether ingest stores each source PDF, unencrypted and
without expiry, under `<R2_BACKUP_PREFIX>/source-pdfs/`.

#### Setup

1. Deploy a release that contains this section before setting `BACKUP_ENCRYPTION_KEY`:
   once the key and the `R2_*` values are present, the next nightly run uploads.
2. Check the host tools: `python3 -c "import boto3"` and `gpg --version`. If one is
   missing, install the `python3-boto3` / `gnupg` system packages.
3. Create a private bucket for backups only, with a token limited to object
   read/write on that bucket. For an EU-jurisdiction bucket the endpoint is
   `https://<account-id>.eu.r2.cloudflarestorage.com`.
4. Add a bucket lock of 7 days on the backup prefix, so that a compromised host cannot
   delete the newest copies. The lock must stay shorter than
   `R2_BACKUP_RETENTION_DAYS`; otherwise pruning fails and marks the run `failed`.
5. Generate `BACKUP_ENCRYPTION_KEY` (`openssl rand -base64 48`), store it outside the
   host first, then add it and the `R2_*` values to the live `.env`. The host job reads
   the file on every run, so no restart is needed.
6. Check the plan without uploading, then run a full backup instead of waiting for the
   night. If an upload fails partway, run `backup.sh` again: it creates a new run id,
   so it does not collide with locked objects.

```bash
cd /opt/reliefagent/current/deploy
sudo python3 backup_offsite.py --dry-run --manifest /opt/reliefagent/backups/latest.json \
  --backup-dir /opt/reliefagent/backups --env-file /opt/reliefagent/data/.env
sudo ./backup.sh    # latest.json must then show offsite.status="ok"
```

   The dry run fails when boto3 or gpg is missing.
7. Run the [offsite restore drill](#offsite-restore-drill).

### Hard limits

- **Nightly copies only** — no point-in-time recovery, no WAL archiving. The RPO
  is the last completed 03:00 run; writes after it are lost in a restore.
- **Corpus content lag is structural**: ingest runs 06:00 UTC and the backup 03:00
  UTC, so the previous day's reports are never in that night's snapshot
  (21–45 h content lag, measured).
- `sha256` proves *integrity against corruption*, not *authenticity*: anyone who
  can write the backup directory can rewrite the manifest and artifacts together.
- Local artifacts share the host and disk with the live data. Only the encrypted
  offsite copy survives host/disk loss. An automated test covers upload, fetch and
  restore, and a drill with production data passed on 2026-12-27 (fetch and isolated
  restore, no row-count differences). Repeat it periodically.
- The Chroma snapshot is a live directory copy, not crash-consistent, and has not
  been read back with the current image's ChromaDB (ARM64 crash risk). Corpus
  retrieval does not depend on Chroma (SQLite FTS), so restoring it is optional.
- `latest.json` is written before the offsite upload and rewritten after it. If
  the process is killed mid-upload the manifest can still show the local state
  (`offsite: skipped/not attempted`); check the log for the missing
  `Backup complete!` line.
- Retention is bounded but not free-space-adaptive: the `df` gate only refuses to
  start below 4 GiB, it does not grow the disk or prune on demand.
- `obs.db` retention is configured (`OBS_RETENTION_DAYS=90`) but pruning is manual,
  so its history grows until an operator prunes it.

### Restore procedure (nightly format)

"A successful restore is a fact, not a hope": every step ends in a check that can
fail. The only supported source is a manifest produced by `backup_run.py`.

**1. Choose and verify the manifest**

```bash
ls -t /opt/reliefagent/backups/manifest_*.json | head -3
sudo python3 /opt/reliefagent/current/deploy/backup_status.py \
  --manifest /opt/reliefagent/backups/latest.json --json
# require: exit 0, "ok": true, a fresh age_hours. offsite=skipped is normal after a
# deploy: offsite_state.last_success in latest.json names the newest offsite copy
```

For an offsite restore, fetch the run first (see the
[offsite restore drill](#offsite-restore-drill)) and use the fetched
`manifest.json` in the steps below; the same sha256 checks apply.

**2. Prove the restore into an isolated directory first**

```bash
sudo python3 /opt/reliefagent/current/deploy/restore_backup.py \
  --manifest /opt/reliefagent/backups/latest.json \
  --output-dir /tmp/restore-check-$(date -u +%Y%m%dT%H%M%S)
# writes restore_report.json (mode 600); exit 0 = every sha256 matched, integrity
# ok, counts validated; exit 1 = validation failure; exit 2 = checksum/usage/safety refusal
```

`--manifest PATH --verify-only` checks checksums and DB integrity without writing
files. An existing, non-empty output directory needs `--confirm`; `--stores a,b,c`
restricts the restore, and `--allow-partial` restores only the ok entries when the
manifest status is `failed` (use it deliberately). The isolated tree keeps the
manifest artifact names, so this is also where the non-SQLite artifacts (Chroma,
output, proposal, env/Firebase) are proven.

**3. Stop the writers**

```bash
sudo docker stop sightline sightline-mcp sightline-daily-ingest
```

Caddy can stay up; it will return 502 until the app is back.

**4. Delete stale WAL files next to the target DBs** — restoring over a database
that still has a `-wal` lets old frames replay over the restored file. (The restore
tool also clears `-wal`/`-shm` per restored DB, but do this first so nothing can
replay if the restore is interrupted or done by hand.)

```bash
sudo rm -f /var/lib/docker/volumes/reliefweb_db/_data/*-wal \
           /var/lib/docker/volumes/reliefweb_db/_data/*-shm \
           /var/lib/docker/volumes/mcp_state/_data/*-wal \
           /var/lib/docker/volumes/mcp_state/_data/*-shm
```

**5. Restore the SQLite stores into the live volume data directories.** Live mode
works on ONE data directory per invocation and restores SQLite stores only:

```bash
# data volume: reliefweb, chats, errors, growth, indicators, obs, proposal
sudo python3 /opt/reliefagent/current/deploy/restore_backup.py \
  --manifest /opt/reliefagent/backups/latest.json \
  --stores reliefweb,chats,errors,growth,indicators,obs,proposal \
  --into-live /var/lib/docker/volumes/reliefweb_db/_data \
  --confirm-live --replace

# MCP state volume: OAuth + quota/audit
sudo python3 /opt/reliefagent/current/deploy/restore_backup.py \
  --manifest /opt/reliefagent/backups/latest.json \
  --stores mcp_oauth,mcp_events \
  --into-live /var/lib/docker/volumes/mcp_state/_data \
  --confirm-live --replace
```

`--into-live` refuses without `--confirm-live`, refuses if the target DB looks
open (stop the containers first), removes stale `-wal`/`-shm` for each restored
DB, and refuses to overwrite an existing live DB unless `--replace` is given. With
`--replace` it always writes a timestamped `<db>.<timestamp>.pre-restore.bak`
first and swaps the DB atomically.

**Restore the non-SQLite artifacts from the isolated tree** (live mode skips them
by design and warns loudly): inspect step 2's tree, then copy the directory
snapshots into their volumes and leave Caddy alone:

```bash
ls /tmp/restore-check-<ts>/
# e.g. reliefweb_chroma_<ts>/ (or .tar.gz), output_<ts>/, proposal_donors_<ts>/ ...
sudo rsync -a /tmp/restore-check-<ts>/reliefweb_chroma_<ts>/ /var/lib/docker/volumes/chroma_data/_data/
sudo rsync -a /tmp/restore-check-<ts>/output_<ts>/          /var/lib/docker/volumes/output_data/_data/
```

Restore `env_<ts>` / `firebase_sa_<ts>` only if the live copies are lost (e.g. a
rebuilt host): copy over `/opt/reliefagent/data/.env` (mode 600) and
`firebase-service-account.json`, and compare their sha256 with the manifest first.

**6. Start the web container and rebuild derived data if the artifact predates
the FTS build** — old snapshots (2026-12-01 and earlier) have no `chunks_fts`, so
search would silently fall back to `LIKE`:

```bash
sudo docker start sightline
sudo docker exec sightline python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5001/api/health').status)"
sudo docker exec sightline python scripts/prepare_corpus.py --check   # exit 1 => incomplete
sudo docker exec sightline python scripts/prepare_corpus.py           # idempotent: views, indexes, FTS from chunks
```

**7. Start MCP then ingest** (they share volumes and the OAuth DB)

```bash
sudo docker start sightline-mcp
sudo docker start sightline-daily-ingest
```

**8. Verify — the checklist is the definition of success**

| Check | Command | Pass |
|---|---|---|
| sha256 | `restore_backup.py --verify-only` (step 2) | every artifact matches the manifest |
| integrity | `docker exec sightline python -c "import sqlite3; con=sqlite3.connect('file:/app/data/reliefweb.db?mode=ro', uri=True); print(con.execute('PRAGMA integrity_check').fetchone()[0])"` | `ok` |
| corpus counts | same container: `SELECT COUNT(*) FROM reports` / `FROM chunks` | `4,830` / `232,123` on the 2026-12-05 corpus |
| FTS | same container: `SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'displacement'` | `25,713` on the same corpus |
| views/indexes | `docker exec sightline python scripts/prepare_corpus.py --check` | exit 0 |
| app smoke | `/api/health` → 200 with `db`/`vector` true; `/api/map/countries` returns data; `/api/db/stats` (with a token) reports the same report/chunk counts | as stated |
| MCP | authenticated `search_evidence` call over `http://127.0.0.1:8000/mcp` with an MCP API key | ranked results, not an error |
| SITREP listing | `curl -s http://127.0.0.1:5001/api/sitrep/reports` | JSON list of generated reports |

Counts drift with the daily ingest; the numbers above are the reference values of
the 2026-12-05 snapshot. A restore with far lower counts, a missing FTS table, or
an app smoke failure is **not** a successful restore — stop and re-check the
manifest/artifact before serving traffic.

Record the run: `restore_report.json`, the manifest `run_id`, timings and every
check result in the incident log; remove the `/tmp/restore-*` directories. Then
let the next nightly run complete (or run `backup.sh` manually) so alerting
clears.

### RPO/RTO

Measured facts (production host, 2026-12-05 capture; evidence in
`audit/A03/evidence/prod_host_restore_timing.txt`):

| Metric | Value |
|---|---|
| Newest artifact age at capture | 12 h 40 m (03:00 run → 15:40 capture; 12.9 h at drill start) |
| Normal-case RPO | ≤24 h for chats/errors/MCP/quota and the Chroma snapshot; **21–45 h** for the report corpus (ingest runs after the backup) |
| Failure-case RPO before alerting | previously unbounded (8 silent nights, Nov 2026); now bounded by the backup alert (fires within one 5-minute cycle once the 26 h limit is crossed) |
| RTO, data layer (production host, corpus) | copy 0.89–1.38 s + `integrity_check` 5.78–8.29 s + counts/FTS/views 0.13–0.14 s ≈ **6.8–9.8 s** for the 615 MB corpus |
| RTO, all stores + validators + app boot (audit box) | **27.5 s** full drill |
| RTO, full service | not drilled (container stop/start, volume cutover, Chroma compatibility, `prepare_corpus`, health) |

**Target: TBD — owner decision.** No RPO/RTO objective has been committed by the
owner. The audit proposes, *as a proposal only, not committed*: RPO 24 h (nightly
cadence) and RTO 30 min for data + service.

### Backup alerting and checks

- `scripts/alert_check.py` carries the backup alert (cron every 5 minutes;
  schedule it where the manifest is readable — a host cron entry next to the
  backup cron). The backup rule reads
  `BACKUP_MANIFEST_PATH` (default `/opt/reliefagent/backups/latest.json`) and
  `ALERT_BACKUP_MAX_AGE_HOURS` (default 26), and alerts when the manifest is
  missing/unreadable, `status="failed"`, the age exceeds 26 h, or
  `offsite.status="failed"`. The message includes the run status, `finished_at`
  and age, the failed store names and the offsite status. Delivery and cooldown
  are unchanged (`ALERT_WEBHOOK_URL`, Telegram, `ALERT_COOLDOWN_MIN=30`).
- Cron dependency: the rule is only as good as the backup cron. If 03:00 does not
  run, the alert fires after the 26 h threshold. Verify on the host:
  `cat /etc/cron.d/reliefagent-backup` and
  `tail -5 /var/log/reliefagent/backup.log`.
- `scripts/backup_status.py` is the operator/exit-code view (`0` fresh ok/warn,
  `1` missing/stale/failed, `2` usage error).
- Offline integrity check (no network): `restore_backup.py --verify-only` against
  the manifest re-hashes every artifact — `ls -t` alone proves nothing.
- Offsite age: the separate rule `backup_offsite` (`warning`) fires when offsite is
  enabled and the last successful upload, or the moment offsite was enabled if none
  succeeded, is older than `ALERT_OFFSITE_MAX_AGE_HOURS` (default 50).
- Offsite check: `backup_offsite.py --list-runs` shows the runs in the bucket; the
  newest should have `has_manifest: true`.

### Offsite restore drill

Run it after setup and repeat it periodically. It writes only to the two directories
named here and needs free space for the decrypted run twice.

```bash
cd /opt/reliefagent/current/deploy
sudo python3 backup_offsite.py --list-runs --env-file /opt/reliefagent/data/.env
sudo python3 backup_offsite.py --fetch latest --output-dir /root/offsite-fetch \
  --env-file /opt/reliefagent/data/.env
sudo python3 restore_backup.py --manifest /root/offsite-fetch/manifest.json \
  --output-dir /root/offsite-restore
```

Pass: exit 0, and every row count in `restore_report.json` equals the one under
`stores.*.rows` in that run's manifest (the report covers only the main tables). Then delete both directories: they hold decrypted secrets and
personal data. `--fetch` also accepts a run id, does not need
`R2_BACKUP_ENABLED=true`, and works on a new host with only the `R2_*` values and
`BACKUP_ENCRYPTION_KEY`. `latest` is the newest complete run whose status is not
`failed`.

### Source freshness alert

- `scripts/alert_check.py` also carries a freshness rule (`key="source_freshness"`,
  severity `warning`, title `Tier-1 source past hard max age`). It evaluates the
  sync-clock verdicts from `datasources/freshness.py` and alerts when a
  `tier_1_core` source's age is at or past its hard max, whatever its status
  (a `failing` source with old data still alerts). The detail lists each one as
  `<source> <age>d (max <hard max>d)`, sorted by source, e.g.
  `fts 4.0d (max 3.0d)`. Tier-2 and tier-3 sources never alert.
- Status is driven only by the sync clock (`fetched_at` for indicators and
  hazards, `ingested_at` for the corpus), never by the observation date. `stale`
  means that clock is past the source's `hard_max_age_s`: the last successful
  fetch is older than the hard limit, so the data is no longer trustworthy as
  current. `aging` means past the TTL but within the hard limit; `failing` means
  the most recent attempt failed (the error is reported only as its class);
  `never` means nothing is stored for the source yet, or its store could not be read.
- TTLs (`datasources/registry.py`): `fts` 24 h (hard max 72 h); `hdx`, `unhcr_population`, `idmc`,
  `iom_dtm`, `ipc_hapi` 7 d (hard max 30 d); `wfp_vam` 7 d (hard max 21 d).
  The hourly feeds (`gdacs`, `eonet`, `usgs`, `emsc`, `copernicus_ems`, `gdelt`) use
  3 h / 24 h, and `reliefweb` uses 26 h / 72 h.
- The alert_check cron runs on the host, so it must have `DB_PATH` /
  `INDICATORS_DB_PATH` pointing at the data volume; otherwise it opens an empty
  `indicators.db` in its cwd and every source reads `never`. A second alert,
  `source_freshness_blind` (warning, "Source freshness check cannot see the data
  stores"), fires when any store is unavailable (`unavailable stores: corpus,
  hazards`) or every tier-1 source reads `never`.
- Where to look: `GET /api/status/sources` (public JSON, cached 60 s), the
  `/status` page (same data as a table), `GET /api/ingest/status` for the ingest
  run ledger, and the MCP `get_index_status` tool (`freshness` key). Run
  `python scripts/alert_check.py --dry-run` to see the current verdicts that
  would alert.
- A failure inside the freshness rule itself raises a `Source freshness check
  error` warning instead of silencing the other alerts; inspect the
  `alert_check.py` output when that appears.

### Release survival contract

A release or image rollback must never touch data. `deploy.yml` and
`deploy/rollback.sh` recreate the app containers (`sightline`, `sightline-mcp`,
`sightline-daily-ingest`) with the same named volumes and the same `--env-file`
(Caddy is restarted, not recreated); neither creates, deletes or restores a volume.
**Rollback is image-only** — it recovers from a bad release, never from data loss;
data recovery is the restore procedure above, from a verified manifest.

Must survive every release:

- **Volumes**: `reliefweb_db` (corpus + all state DBs + `proposal_*` + marker
  files + `credential_master.key` when present), `chroma_data`, `output_data`,
  `mcp_state` (`mcp_oauth.db`, `mcp_events.db`). `mcp_cache`/`npm_cache` are
  disposable caches.
- **Host files**: `/opt/reliefagent/data/.env` (secrets; containers start with it
  via `--env-file`), `firebase-service-account.json`, the `firebase-config.js`
  bind mount and `/opt/reliefagent/current/proposal`.
- **Host tooling**: `/opt/reliefagent/current/deploy/*` — shipped from each
  release by `deploy.yml` and kept executable. The backup/restore scripts are
  release-agnostic: rolling the app image back must never roll them back.

Rules: never `docker volume rm`, never `docker system prune --volumes`, never
delete `/opt/reliefagent/data`; take/confirm a backup before any migration or
schema change; treat a rollback as code-only and use the restore procedure for
data.

### Stale `.env*` copies and secret hygiene

`/opt/reliefagent/data` holds the live `.env` plus **7 stale copies** left by
earlier operator work (`.env.backup-*`, `.env.bak*`, `.env.pre-*`); two were
world-readable (mode 644). They duplicate `SECRET_KEY`, provider keys and
`CREDENTIAL_MASTER_KEY`, sit outside the live configuration, and are a
single-point loss/exposure risk. Clean them up with the dry-run-first helper:

```bash
sudo bash deploy/cleanup-env-copies.sh           # dry run: lists copies, deletes nothing
sudo bash deploy/cleanup-env-copies.sh --delete --force
```

Run it from the release checkout (or with the script copied to the host); the
deploy never runs it. The helper lists `.env*` files in `/opt/reliefagent/data`
excluding the live `.env`; `--delete` requires `--force`, and a successful
(`ok`/`warn`) backup manifest must exist — `--force` overrides only the 24 h
freshness window, never a missing/failed manifest. After deleting the copies,
**rotate** any key that could have been exposed (a new `SECRET_KEY` invalidates
sessions; provider/BYOK keys must be re-issued at the source) and record the
rotation. Re-run the dry run afterwards; only the live `.env` should remain.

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
6. `python scripts/post_deploy_verify.py` (also run by the deploy) repeats the
   public surface checks. It additionally reports the backup manifest when the
   manifest path is visible (host run): status must be `ok`/`warn`, age < 26 h and
   the newest corpus artifact ≥ 100 MB. From CI the manifest is absent, so the
   script prints `backup manifest unavailable` and does not fail; on the host add
   `--require-backup` (or `BACKUP_VERIFY_STRICT=1`) to make it a hard gate. The
   `--allow-stale-backup` escape exists only for the first deploy after a
   backup-format change.
