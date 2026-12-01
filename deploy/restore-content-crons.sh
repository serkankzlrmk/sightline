#!/bin/bash
# ============================================================
# restore-content-crons.sh — restore the paused content-product cron jobs
#
# Phase 0 of the core-focus pivot (docs/ROADMAP_CORE_FOCUS.md) paused the
# content-product crons by moving them out of /etc/cron.d. This script puts
# them back — the full code surface lives on branch `archive/content-products`
# (tag `archive/v1.3-content-products`).
#
# Usage (on the production host):
#   sudo bash deploy/restore-content-crons.sh
#
# NOTE: the container scheduler (sightline-daily-ingest) still runs the daily
# ingest. Its digest-enrichment step is gated by SKIP_DIGESTS (set to 1 for the
# pivot); to regenerate digests again, unset it in the ingest container env.
# ============================================================
set -euo pipefail

ARCHIVE_DIR="/etc/cron.d-archived"
LOG_DIR="/var/log/reliefagent"
mkdir -p "$LOG_DIR"

restore() {
    local name="$1"
    if [ -f "$ARCHIVE_DIR/$name" ]; then
        cp "$ARCHIVE_DIR/$name" "/etc/cron.d/$name"
        chmod 644 "/etc/cron.d/$name"
        echo "  restored /etc/cron.d/$name"
    else
        echo "  WARN: $ARCHIVE_DIR/$name not found (already restored?)" >&2
    fi
}

echo "Restoring content-product crons from $ARCHIVE_DIR ..."
restore reliefagent-bulletin
restore sightline-deep-dives
restore reliefagent-newsletter
restore reliefagent-country-summaries
restore sightline-search-console

echo ""
echo "Restored. Reminder: the code for these jobs lives on branch"
echo "  archive/content-products (tag archive/v1.3-content-products)."
echo "Deploy that branch before expecting the jobs to succeed."
