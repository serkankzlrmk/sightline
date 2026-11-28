#!/bin/bash
# ============================================================
# setup-crons-docker.sh — Install cron jobs for Sightline (Docker)
#
# Cron jobs run on the host but execute inside the Docker container
# via `docker exec sightline`.
#
# Installs:
#   1. Daily ingest (06:00 UTC) — fetches yesterday's reports
#   2. Weekly bulletin (Monday 06:30 UTC) — generates last week's bulletin
#   3. Weekly country summaries (Monday 07:00 UTC) — generates country cards
#   4. Weekly deep dives (Monday 06:45 UTC) — Tier C weekly analyses
#   5. Weekly Search Console sync (Monday 07:30 UTC)
#   6. Daily backup (03:00 UTC) — SQLite + ChromaDB backup
#
# Usage:
#   sudo bash deploy/setup-crons-docker.sh
# ============================================================

set -euo pipefail

LOG_DIR="/var/log/reliefagent"
mkdir -p "$LOG_DIR"

# ── 1. Daily Ingest — owned by the sightline-daily-ingest container ──
# The deploy pipeline runs a dedicated scheduler container whose
# daily_scheduler.sh fires daily_ingest + enrichment + IndexNow at 06:00 UTC.
# A host cron here would duplicate that run (the scheduler's mkdir lock is
# per-container and cannot dedupe across containers), so NO host cron is
# installed for ingest. Digest cron chain: container scheduler (06:00) →
# country summaries (06:15) → bulletin Mon 06:30 → deep dives Mon 06:45 →
# newsletter Mon 09:00.
echo "[1/6] Daily ingest: owned by sightline-daily-ingest container — no host cron installed."

# ── 2. Weekly Bulletin Cron ────────────────────────────────────
echo "[2/6] Installing weekly bulletin cron (Monday 06:30 UTC)..."
cat > /etc/cron.d/reliefagent-bulletin << 'EOF'
# Sightline — Weekly Bulletin Generation (Docker)
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
30 6 * * 1 root docker exec sightline python /app/scripts/generate_bulletin.py --last-week >> /var/log/reliefagent/bulletin.log 2>&1
EOF
chmod 644 /etc/cron.d/reliefagent-bulletin
echo "  ✓ Installed /etc/cron.d/reliefagent-bulletin"

# ── 3. Daily Country Summaries Cron ─────────────────────────────
echo "[3/6] Installing daily country summaries cron (06:15 UTC)..."
cat > /etc/cron.d/reliefagent-country-summaries << 'EOF'
# Sightline — Daily Country Intelligence Summaries (Docker)
# DB-derived fields refresh daily; HDX + World Bank respect a 30-day TTL.
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
15 6 * * * root docker exec sightline python /app/scripts/generate_country_summaries.py >> /var/log/reliefagent/country-summaries.log 2>&1
EOF
chmod 644 /etc/cron.d/reliefagent-country-summaries
echo "  ✓ Installed /etc/cron.d/reliefagent-country-summaries"

# ── 4. Weekly Deep Dives Cron ──────────────────────────────────
echo "[4/6] Installing weekly deep dives cron (Monday 06:45 UTC)..."
cat > /etc/cron.d/sightline-deep-dives << 'EOF'
# Sightline - Weekly Deep Dive Analyses (Docker)
# Runs after the 06:30 bulletin; reads the coverage week's report set.
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
45 6 * * 1 root docker exec sightline python /app/scripts/generate_deep_dives.py >> /var/log/reliefagent/deep-dives.log 2>&1
50 6 * * 1 root docker exec sightline python /app/scripts/notify_indexnow.py --days 14 >> /var/log/reliefagent/indexnow.log 2>&1
EOF
chmod 644 /etc/cron.d/sightline-deep-dives
echo "  Installed /etc/cron.d/sightline-deep-dives"

# ── 5. Weekly Search Console Cron ───────────────────────────────
echo "[5/7] Installing Search Console sync cron (Monday 07:30 UTC)..."
cat > /etc/cron.d/sightline-search-console << 'EOF'
# Sightline - Weekly Search Console Sync (Docker)
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
30 7 * * 1 root docker exec sightline python /app/scripts/sync_search_console.py >> /var/log/reliefagent/search-console.log 2>&1
EOF
chmod 644 /etc/cron.d/sightline-search-console
echo "  Installed /etc/cron.d/sightline-search-console"

# ── 6. Weekly Newsletter Cron ────────────────────────────────────
echo "[6/7] Installing weekly newsletter cron (Monday 09:00 UTC)..."
cat > /etc/cron.d/reliefagent-newsletter << 'EOF'
# Sightline - Weekly bulletin email to confirmed subscribers
# Monday 09:00 UTC: after 06:30 bulletin generation + 06:45 deep-dives.
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
0 9 * * 1 root docker exec sightline python /app/scripts/send_weekly_bulletin.py >> /var/log/reliefagent/newsletter.log 2>&1
EOF
chmod 644 /etc/cron.d/reliefagent-newsletter
echo "  ✓ Installed /etc/cron.d/reliefagent-newsletter"

# ── 7. Daily Backup Cron ────────────────────────────────────────
echo "[7/7] Installing daily backup cron (03:00 UTC)..."
cat > /etc/cron.d/reliefagent-backup << 'EOF'
# Sightline — Daily Backup (live Docker volumes)
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
0 3 * * * root /opt/reliefagent/current/deploy/backup.sh >> /var/log/reliefagent/backup.log 2>&1
EOF
chmod 644 /etc/cron.d/reliefagent-backup
echo "  ✓ Installed /etc/cron.d/reliefagent-backup"

# ── Summary ─────────────────────────────────────────────────────
echo ""
echo "============================================================"
echo "  ✓ All cron jobs installed (Docker mode)!"
echo "============================================================"
echo ""
echo "  Daily ingest:        06:00 UTC → sightline-daily-ingest container"
echo "  Country summaries:   daily 06:15 UTC → docker exec sightline"
echo "  Weekly bulletin:     Mon 06:30 UTC → docker exec sightline"
echo "  Weekly deep dives:   Mon 06:45 UTC → docker exec sightline"
echo "  Search Console:      Mon 07:30 UTC → docker exec sightline"
echo "  Weekly newsletter:   Mon 09:00 UTC → docker exec sightline"
echo "  Daily backup:        03:00 UTC → backup.sh (live volumes)"
echo ""
echo "  Logs: /var/log/reliefagent/"
echo "============================================================"
