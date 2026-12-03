#!/bin/sh
set -eu

# Run daily_ingest + daily visual enrichment once at 06:00 UTC.
# A mkdir lock prevents overlap.
while :; do
  now=$(date -u +%s)
  next=$(date -u -d 'tomorrow 06:00' +%s 2>/dev/null || true)
  [ -n "$next" ] || next=$((now + 86400))
  sleep_seconds=$((next - now))
  [ "$sleep_seconds" -gt 0 ] || sleep_seconds=60
  sleep "$sleep_seconds"
  if mkdir /tmp/sightline-daily-ingest.lock 2>/dev/null; then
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
