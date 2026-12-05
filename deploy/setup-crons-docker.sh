#!/bin/bash
# ============================================================
# setup-crons-docker.sh — Install cron jobs for Sightline (Docker)
#
# The content-product crons (weekly bulletin, country summaries,
# deep dives, newsletter, Search Console sync) are ARCHIVED, not
# installed here — their generate_*.py scripts were removed from
# main. The ONLY path to restore them is deploy/restore-content-crons.sh
# (which copies the archived /etc/cron.d files back into place; the
# job code itself lives on branch `archive/content-products`).
#
# What this script owns:
#   1. Daily ingest (06:00 UTC) — NO host cron: owned by the
#      sightline-daily-ingest scheduler container (see note below)
#   2. Daily backup (03:00 UTC) — backup.sh against the live volumes.
#      backup.sh execs backup_run.py, which writes the run manifest to
#      /opt/reliefagent/backups/latest.json (offsite R2 upload happens
#      INSIDE that same job — there is deliberately no second cron).
#      stdout/stderr go to /var/log/reliefagent/backup.log, which is
#      logrotate-friendly (one file path, no per-run files).
#
# Idempotency: the cron file is rewritten every run, so re-running this
# script (deploy.yml does, on every deploy) never duplicates entries.
#
# Usage:
#   sudo bash deploy/setup-crons-docker.sh
# ============================================================

set -euo pipefail

LOG_DIR="/var/log/reliefagent"
mkdir -p "$LOG_DIR"

# ── 1. Daily Ingest — owned by the sightline-daily-ingest container ──
# The deploy pipeline runs a dedicated scheduler container whose
# daily_scheduler.sh fires daily ingest at 06:00 UTC (enrichment is
# gated off via SKIP_DIGESTS=1). A host cron here would duplicate that
# run (the scheduler's mkdir lock is per-container and cannot dedupe
# across containers), so NO host cron is installed for ingest.
echo "[1/2] Daily ingest: owned by sightline-daily-ingest container — no host cron installed."

# ── 2. Daily Backup Cron ────────────────────────────────────────
# The ONLY cron entry this script installs. backup_run.py writes
# /opt/reliefagent/backups/latest.json on every run and performs the
# offsite upload inside the same invocation — do not add an offsite
# cron here.
echo "[2/2] Installing daily backup cron (03:00 UTC)..."
cat > /etc/cron.d/reliefagent-backup << 'EOF'
# Sightline — Daily Backup (live Docker volumes)
# backup_run.py writes /opt/reliefagent/backups/latest.json; offsite upload
# runs inside this same job (no separate offsite cron).
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
0 3 * * * root /opt/reliefagent/current/deploy/backup.sh >> /var/log/reliefagent/backup.log 2>&1
EOF
chmod 644 /etc/cron.d/reliefagent-backup
echo "  ✓ Installed /etc/cron.d/reliefagent-backup"

# ── Summary ─────────────────────────────────────────────────────
echo ""
echo "============================================================"
echo "  ✓ Cron jobs installed (Docker mode)!"
echo "============================================================"
echo ""
echo "  Daily ingest:        06:00 UTC → sightline-daily-ingest container"
echo "  Daily backup:        03:00 UTC → backup.sh (live volumes)"
echo "  Backup manifest:     /opt/reliefagent/backups/latest.json"
echo "  Backup log:          /var/log/reliefagent/backup.log"
echo "  Offsite upload:      inside the same backup job (no second cron)"
echo ""
echo "  Content-product crons (bulletin / country summaries / deep"
echo "  dives / newsletter / Search Console) are archived — restore"
echo "  with: sudo bash deploy/restore-content-crons.sh"
echo ""
echo "  Logs: /var/log/reliefagent/"
echo "============================================================"
