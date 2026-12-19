#!/bin/sh
set -eu

# Run daily_ingest + daily visual enrichment once at 06:00 UTC, with catch-up,
# plus an hourly live-hazards refresh loop (see hazards_loop) and extra
# ReliefWeb-only corpus ingests at 12:05 and 18:05 UTC (see
# reliefweb_extra_ingest_loop).
#
# A plain "sleep until tomorrow 06:00" loses today's run whenever the container
# is recreated after 06:00 (frequent with deploys) or a few minutes before it.
# So: if today's 06:00 has already passed and today has not run yet, run now;
# otherwise sleep until the next 06:00. A marker file records the last run date.
# Marker lives on the data volume so a container recreate does not re-run the
# same day twice; fall back to /tmp when the volume is not writable.
LAST_RUN_FILE=/app/data/.last_daily_run
[ -w /app/data ] || LAST_RUN_FILE=/tmp/sightline-last-run-date

next_daily_run() {
  now=$(date -u +%s)
  today6=$(date -u -d 'today 06:00' +%s 2>/dev/null || true)
  if [ -z "$today6" ]; then
    today6=$((now))
  fi
  if [ "$now" -lt "$today6" ]; then
    echo "$today6"
  else
    date -u -d 'tomorrow 06:00' +%s 2>/dev/null || echo $((now + 86400))
  fi
}

# Hourly hazard refresh. Disaster alerts change within hours, and the feeds
# are keyless and cheap, so they run on their own loop beside the daily cycle.
# HAZARDS_REFRESH_INTERVAL_S (default 3600) sets the period; 0 disables the
# loop and moves the refresh back into the daily run. A failing refresh is
# logged and retried on the next tick; it never stops the loop.
HAZARDS_REFRESH_INTERVAL_S=${HAZARDS_REFRESH_INTERVAL_S:-3600}
case "$HAZARDS_REFRESH_INTERVAL_S" in
  ''|*[!0-9]*) HAZARDS_REFRESH_INTERVAL_S=3600 ;;
esac

hazards_loop() {
  while :; do
    hazards_rc=0
    python -m datasources.hazards --refresh || hazards_rc=$?
    echo "[hazards] refresh rc=$hazards_rc"
    sleep "$HAZARDS_REFRESH_INTERVAL_S"
  done
}

if [ "$HAZARDS_REFRESH_INTERVAL_S" -gt 0 ]; then
  hazards_loop &
  echo "[hazards] hourly loop started (every ${HAZARDS_REFRESH_INTERVAL_S}s)"
fi

# Extra ReliefWeb corpus ingests during the day, on top of the full 06:00 cycle.
# RELIEFWEB_EXTRA_INGEST_TIMES lists UTC HH:MM slots (default "12:05 18:05");
# empty disables them. Each slot runs only the corpus ingest (no other sources,
# no purge, no enrichment). daily_ingest.py lists reports from the high-water
# mark and skips any report already stored, so these runs add only new reports
# and never rewrite existing rows (ingested_at stays the first-ingest time).
# A missed slot (container recreated, lock busy) needs no catch-up: the next
# run's window starts at the high-water mark and picks up everything since.
RELIEFWEB_EXTRA_INGEST_TIMES=${RELIEFWEB_EXTRA_INGEST_TIMES-"12:05 18:05"}

next_extra_ingest_run() {
  now=$(date -u +%s)
  best=""
  for slot in $RELIEFWEB_EXTRA_INGEST_TIMES; do
    t=$(date -u -d "today $slot" +%s 2>/dev/null) || continue
    [ "$t" -gt "$now" ] || t=$(date -u -d "tomorrow $slot" +%s 2>/dev/null) || continue
    if [ -z "$best" ] || [ "$t" -lt "$best" ]; then
      best=$t
    fi
  done
  echo "$best"
}

reliefweb_extra_ingest_loop() {
  while :; do
    next=$(next_extra_ingest_run)
    if [ -z "$next" ]; then
      echo "[reliefweb-extra] no valid slot in RELIEFWEB_EXTRA_INGEST_TIMES; loop stopped" >&2
      return 0
    fi
    sleep_seconds=$((next - $(date -u +%s)))
    [ "$sleep_seconds" -gt 0 ] || sleep_seconds=1
    echo "[reliefweb-extra] next run in ${sleep_seconds}s"
    sleep "$sleep_seconds"
    # Same lock as the daily cycle, so two corpus ingests never overlap.
    if mkdir /tmp/sightline-daily-ingest.lock 2>/dev/null; then
      extra_rc=0
      python scripts/daily_ingest.py --no-purge || extra_rc=$?
      echo "[reliefweb-extra] ingest rc=$extra_rc"
      rmdir /tmp/sightline-daily-ingest.lock 2>/dev/null || true
    else
      echo "[reliefweb-extra] ingest lock busy; skipping this slot"
    fi
    # Step past the slot minute so the same slot is not picked again.
    sleep 61
  done
}

if [ -n "$(echo "$RELIEFWEB_EXTRA_INGEST_TIMES" | tr -d ' ')" ]; then
  reliefweb_extra_ingest_loop &
  echo "[reliefweb-extra] extra corpus ingests at ${RELIEFWEB_EXTRA_INGEST_TIMES} UTC"
fi

while :; do
  today=$(date -u +%F)
  today6=$(date -u -d 'today 06:00' +%s 2>/dev/null || echo 0)
  now=$(date -u +%s)
  last_run=$(cat "$LAST_RUN_FILE" 2>/dev/null || echo "")
  if [ "$last_run" != "$today" ] && [ "$now" -ge "$today6" ]; then
    echo "[daily] catch-up: today's 06:00 UTC run has not happened yet"
  else
    next=$(next_daily_run)
    sleep_seconds=$((next - now))
    [ "$sleep_seconds" -gt 0 ] || sleep_seconds=60
    echo "[daily] next run in ${sleep_seconds}s"
    sleep "$sleep_seconds"
  fi
  # Stale-lock recovery: a container crash mid-run leaves the lock dir behind
  # and would wedge every future run. A lock older than ~2h cannot belong to a
  # live ingest (the run takes minutes), so reclaim it. Guarded so a failure
  # here cannot kill the loop under `set -e`.
  if [ -d /tmp/sightline-daily-ingest.lock ]; then
    lock_mtime=$(stat -c %Y /tmp/sightline-daily-ingest.lock 2>/dev/null || echo "$now")
    lock_age_min=$(( (now - lock_mtime) / 60 ))
    if [ "$lock_age_min" -ge 120 ]; then
      echo "[daily] removing stale ingest lock (age ${lock_age_min} min)"
      rm -rf /tmp/sightline-daily-ingest.lock 2>/dev/null || true
    fi
  fi
  if mkdir /tmp/sightline-daily-ingest.lock 2>/dev/null; then
    yesterday=$(date -u -d 'yesterday' +%F 2>/dev/null || date -u -v-1d +%F 2>/dev/null || true)
    if [ -z "$yesterday" ]; then
      yesterday=$(date -u +%F)
    fi
    # Do NOT gate the downstream steps on the ingest exit code. Enrichment has
    # its own ingest-success gate (_ingest_succeeded_recently), and a single
    # flaky report previously aborted the whole day's digests via `set -e`/if.
    # Tier-1 funding indicators (keyless OCHA FTS plans) — daily.
    fts_rc=0
    python -m datasources.ingest --source fts || fts_rc=$?
    echo "[daily] fts rc=$fts_rc"
    # Funds received per appeal (HDX HAPI, sourced from FTS): the "funded" side
    # of the funding gap, which FTS's public API no longer serves — daily.
    hdx_funding_rc=0
    python -m datasources.ingest --source hdx_funding || hdx_funding_rc=$?
    echo "[daily] hdx_funding rc=$hdx_funding_rc"
    # Keyless live hazards (GDACS + NASA EONET + USGS) refresh on their own
    # hourly loop (hazards_loop below). Only when that loop is disabled
    # (HAZARDS_REFRESH_INTERVAL_S=0) do they fall back to this daily step.
    if [ "$HAZARDS_REFRESH_INTERVAL_S" -le 0 ]; then
      hazards_rc=0
      python -m datasources.hazards --refresh || hazards_rc=$?
      echo "[daily] hazards rc=$hazards_rc"
    fi
    # FTS run outcomes are recorded durably by the run ledger (datasources/source_runs.py).

    # Displacement is slower and rate-limited: weekly, Sundays only. Each source
    # captures its own exit code (`|| <name>_rc=$?` is `set -eu`-safe) so one
    # failing source can never abort the others or the corpus ingest below.
    if [ "$(date +%u)" = "7" ]; then
      hdx_rc=0
      python -m datasources.ingest --source hdx || hdx_rc=$?
      echo "[daily] hdx rc=$hdx_rc"
      unhcr_rc=0
      python -m datasources.ingest --source unhcr || unhcr_rc=$?
      echo "[daily] unhcr rc=$unhcr_rc"
      idmc_rc=0
      python -m datasources.ingest --source idmc || idmc_rc=$?
      echo "[daily] idmc rc=$idmc_rc"
      dtm_rc=0
      python -m datasources.ingest --source dtm \
        --countries "${DTM_INGEST_COUNTRIES:-AFG,SDN,SSD,UKR,SYR,YEM,COD,ETH,NGA,SOM,PAK,PSE,MMR,HTI,MLI,NER,TCD,KEN}" || dtm_rc=$?
      echo "[daily] dtm rc=$dtm_rc"
      wfp_rc=0
      python -m datasources.ingest --source wfp_prices \
        --countries "${WFP_PRICES_INGEST_COUNTRIES:-SDN,YEM,SOM,SSD,ETH,AFG,SYR,COD,NGA,HTI}" || wfp_rc=$?
      echo "[daily] wfp_prices rc=$wfp_rc"
      ipc_rc=0
      python -m datasources.ipc_hapi --refresh || ipc_rc=$?
      echo "[daily] ipc_hapi rc=$ipc_rc"
      # Weekly quality aggregation runs AFTER the intended source runs so the
      # artefact reflects this week's hdx/unhcr/idmc/dtm/wfp_prices outcomes; a failed
      # fetch gate is counted in its exit code but never aborts the day.
      weekly_rc=0
      python scripts/weekly_quality_report.py --write || weekly_rc=$?
      echo "[daily] weekly_quality_report rc=$weekly_rc"
    fi

    # Rolling indicator retention (INDICATOR_RETENTION_DAYS, default 365 days),
    # after all indicator sources have written. The newest reading of every
    # series is always kept. A failure must not abort the loop.
    indicator_purge_rc=0
    python -m datasources.indicators --purge || indicator_purge_rc=$?
    echo "[daily] indicator_purge rc=$indicator_purge_rc"

    # Personal-data retention (periods disclosed on /privacy; see
    # observability/privacy_retention.py). A failure must not abort the loop.
    privacy_rc=0
    python -m observability.privacy_retention || privacy_rc=$?
    echo "[daily] privacy_retention rc=$privacy_rc"

    # Corpus ingest lists reports by ReliefWeb *posting* time (date.created)
    # from the high-water mark stored in the corpus DB, so late posts and
    # missed/failed runs are caught up here; failed reports are retried later.
    echo "[daily] ingesting reports posted since the last successful run"
    if python scripts/daily_ingest.py --no-purge; then
      ingest_status=ok
      # Write the last-run marker only AFTER ingest succeeds: a failed run must
      # leave no marker so the next loop iteration retries the same day.
      # Guarded so a marker write failure cannot kill the loop under `set -e`.
      echo "$(date -u +%F)" > "$LAST_RUN_FILE" || echo "[daily] warning: could not write $LAST_RUN_FILE" >&2
    else
      ingest_status=failed
      echo "[daily] ingest reported failure — downstream steps will decide with their own gates" >&2
    fi

    # Rolling corpus purge (CORPUS_RETENTION_DAYS, default 180 days / 6 months),
    # scheduled as its own step right after ingest (the ingest call above runs
    # with --no-purge). daily_ingest logs the number of purged reports/chunks;
    # a purge failure must not abort the loop.
    if [ "$ingest_status" = "ok" ]; then
      purge_log=$(python scripts/daily_ingest.py --purge-only 2>&1) || purge_log="$purge_log [purge step failed]"
      echo "[daily] purge: $purge_log"
    else
      # No marker was written, so the next loop retries today's run; back off
      # briefly to avoid a hot retry loop against the API.
      echo "[daily] sleeping 300s before retry"
      sleep 300
    fi

    # Optional one-time backfill (INGEST_BACKFILL=1): each day ingests one
    # bounded, rate-limited slice of the retention window by posting time and
    # saves a cursor, so the backfill spreads over several days within the
    # ReliefWeb API quota. Once complete the step is a no-op; unset the flag.
    if [ "$ingest_status" = "ok" ] && [ "${INGEST_BACKFILL:-0}" = "1" ]; then
      backfill_rc=0
      python scripts/daily_ingest.py --backfill || backfill_rc=$?
      echo "[daily] backfill rc=$backfill_rc"
    fi

    if [ "$ingest_status" = "ok" ] && [ -f scripts/daily_visual_pipeline.py ]; then
      echo "[daily] visual enrichment for $yesterday"
      python scripts/daily_visual_pipeline.py --date "$yesterday" --r2-required || true
    fi
    # Daily content enrichment (ACAPS-style digests) was retired in A02 Slice 1.
    # To restore: recover scripts/daily_content_enrichment.py from branch
    # `archive/content-products` and run `sudo bash deploy/restore-content-crons.sh`.
    rmdir /tmp/sightline-daily-ingest.lock 2>/dev/null || true
  else
    # Lock held (e.g. an extra ReliefWeb ingest is running): wait instead of
    # spinning straight back into the catch-up branch.
    echo "[daily] ingest lock busy; retrying in 60s"
    sleep 60
  fi
done
