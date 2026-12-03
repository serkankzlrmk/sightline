#!/bin/sh
set -eu

# Run daily_ingest + daily visual enrichment once at 06:00 UTC, with catch-up.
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
  if mkdir /tmp/sightline-daily-ingest.lock 2>/dev/null; then
    echo "$(date -u +%F)" > "$LAST_RUN_FILE"
    yesterday=$(date -u -d 'yesterday' +%F 2>/dev/null || date -u -v-1d +%F 2>/dev/null || true)
    if [ -z "$yesterday" ]; then
      yesterday=$(date -u +%F)
    fi
    echo "[daily] ingesting text for $yesterday"
    # Do NOT gate the downstream steps on the ingest exit code. Enrichment has
    # its own ingest-success gate (_ingest_succeeded_recently), and a single
    # flaky report previously aborted the whole day's digests via `set -e`/if.
    # Tier-1 funding indicators (keyless OCHA FTS plans) — daily.
    python -m datasources.ingest --source fts || true

    # Displacement is slower and rate-limited: weekly, Sundays only.
    if [ "$(date +%u)" = "7" ]; then
      python -m datasources.ingest --source hdx || true
      python -m datasources.ingest --source unhcr || true
      python -m datasources.ingest --source idmc || true
      python scripts/weekly_quality_report.py --write || true
      python -m datasources.ingest --source dtm \
        --countries "${DTM_INGEST_COUNTRIES:-AFG,SDN,SSD,UKR,SYR,YEM,COD,ETH,NGA,SOM,PAK,PSE,MMR,HTI,MLI,NER,TCD,KEN}" || true
    fi

    if python scripts/daily_ingest.py --date "$yesterday" --no-purge; then
      ingest_status=ok
    else
      ingest_status=failed
      echo "[daily] ingest reported failure — downstream steps will decide with their own gates" >&2
    fi

    if [ "$ingest_status" = "ok" ] && [ -f scripts/daily_visual_pipeline.py ]; then
      echo "[daily] visual enrichment for $yesterday"
      python scripts/daily_visual_pipeline.py --date "$yesterday" --r2-required || true
    fi
    # Daily content enrichment (ACAPS-style digests) — PAUSED during the
    # core-focus pivot (docs/ROADMAP_CORE_FOCUS.md): set SKIP_DIGESTS=1 on the
    # ingest container. The code lives on branch archive/content-products.
    if [ "${SKIP_DIGESTS:-0}" != "1" ] && [ -f scripts/daily_content_enrichment.py ]; then
      echo "[daily] content enrichment for $yesterday (ingest: $ingest_status)"
      python scripts/daily_content_enrichment.py --date "$yesterday" || true
    else
      echo "[daily] content enrichment SKIPPED (SKIP_DIGESTS=${SKIP_DIGESTS:-0})"
    fi
    rmdir /tmp/sightline-daily-ingest.lock 2>/dev/null || true
  fi
done
