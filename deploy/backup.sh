#!/bin/bash
# ============================================================
# backup.sh — Daily backup for Sightline (Docker deployment)
#
# The live databases live in Docker VOLUMES (deploy.yml mounts
# reliefweb_db -> /app/data, chroma_data -> /app/reliefweb_chroma,
# output_data -> /app/output), NOT under /opt/reliefagent/data —
# that path only holds stale copies from an old layout and must
# never be treated as the source of truth.
#
# SQLite files are copied with the .backup API (consistent even
# under WAL). Host sqlite3 is expected; if absent we fall back to
# a plain copy taken during the low-traffic 03:00 window.
#
# Crontab (installed by setup-crons-docker.sh):
#   0 3 * * * /opt/reliefagent/current/deploy/backup.sh
# ============================================================

set -euo pipefail
umask 077  # Restrictive permissions for backup files (contain user PII)

VOL_ROOT="/var/lib/docker/volumes"
DATA_DIR="$VOL_ROOT/reliefweb_db/_data"        # reliefweb.db, chats.db, growth.db, errors.db
CHROMA_DIR="$VOL_ROOT/chroma_data/_data"       # vector store
OUTPUT_DIR="$VOL_ROOT/output_data/_data"       # reports, SITREPs, data-quality reports
# MCP state: OAuth tokens (hashed), quota counters, audit events. Losing it
# forces every connected assistant to re-authorize, so it is backed up too.
MCP_STATE_DIR="$VOL_ROOT/mcp_state/_data"
BACKUP_DIR="/opt/reliefagent/backups"
DATE=$(date +%Y%m%d_%H%M)
MAX_BACKUPS=14  # Keep 2 weeks of backups

mkdir -p "$BACKUP_DIR"

backup_db() {
    # backup_db <source file> <backup name> — consistent .backup copy
    local src="$1"
    local name="$2"
    local dst="$BACKUP_DIR/${name}_$DATE.db"
    [ -f "$src" ] || { echo "[$DATE] WARN: $src missing — skipping"; return 0; }
    if command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 "$src" ".backup '$dst'" || cp "$src" "$dst"
    else
        cp "$src" "$dst"
    fi
    echo "[$DATE] backed up $name <- $src"
}

echo "[$DATE] Backing up live databases from Docker volumes..."
backup_db "$DATA_DIR/reliefweb.db" reliefweb
backup_db "$DATA_DIR/chats.db"      chats
backup_db "$DATA_DIR/growth.db"     growth
backup_db "$DATA_DIR/errors.db"     errors 2>/dev/null || true
backup_db "$DATA_DIR/indicators.db" indicators 2>/dev/null || true
backup_db "$MCP_STATE_DIR/mcp_oauth.db"  mcp_oauth 2>/dev/null || true
backup_db "$MCP_STATE_DIR/mcp_events.db" mcp_events 2>/dev/null || true

# ChromaDB + output (bulletins/digests/deep-dives) — directory snapshots
if [ -d "$CHROMA_DIR" ]; then
    echo "[$DATE] Backing up ChromaDB..."
    cp -r "$CHROMA_DIR" "$BACKUP_DIR/reliefweb_chroma_$DATE"
fi
if [ -d "$OUTPUT_DIR" ]; then
    echo "[$DATE] Backing up output (bulletins/digests)..."
    tar -czf "$BACKUP_DIR/output_$DATE.tar.gz" -C "$OUTPUT_DIR" .
fi

# The production .env (API keys) — restrictive perms, no chmod relaxation
if [ -f /opt/reliefagent/data/.env ]; then
    cp /opt/reliefagent/data/.env "$BACKUP_DIR/env_$DATE"
    chmod 600 "$BACKUP_DIR/env_$DATE"
fi

# BYOK master key — agent/credentials.py stores credential_master.key in the
# data volume next to the SQLite DBs (fallback path <cwd>/data, which is the
# reliefweb_db volume under CONTAINER_MODE). Losing it makes every stored
# user API key permanently undecryptable, so it ships with every backup run.
# Umask 077 + explicit chmod 600 keep it as restrictive as the .env copy.
if [ -f "$DATA_DIR/credential_master.key" ]; then
    cp "$DATA_DIR/credential_master.key" "$BACKUP_DIR/byok_master_key_$DATE"
    chmod 600 "$BACKUP_DIR/byok_master_key_$DATE"
    echo "[$DATE] backed up BYOK master key"
fi

# Compress old backups
echo "[$DATE] Compressing old backups..."
# Each find may legitimately exit nonzero (it can re-stat a directory its
# own -exec rm just removed, e.g. after tar+rm of an old chroma snapshot).
# Under set -e that must not abort the run before retention executes.
find "$BACKUP_DIR" -name "*.db" -mtime +1 -exec gzip -f {} \; || true
find "$BACKUP_DIR" -name "reliefweb_chroma_*" -type d -mtime +1 -exec tar -czf {}.tar.gz -C {} . \; -exec rm -rf {} \; || true
# Chroma snapshots (dirs until compressed, *.tar.gz afterwards) are large:
# age-prune anything older than the same 2-week window the DB families use.
find "$BACKUP_DIR" -maxdepth 1 -name "reliefweb_chroma_*" -mtime +14 -exec rm -rf {} + || true

# Retention: keep the newest MAX_BACKUPS per family (mirrors every prefix
# created above: DBs, chroma snapshots, output tarballs, .env, master key)
for prefix in reliefweb_ chats_ growth_ errors_ indicators_ mcp_oauth_ mcp_events_ output_ env_ byok_master_key_; do
    ls -1t "$BACKUP_DIR"/${prefix}* 2>/dev/null | tail -n +$((MAX_BACKUPS + 1)) | while read -r f; do
        rm -f "$f"
    done
done

chmod 600 "$BACKUP_DIR"/* 2>/dev/null || true
echo "[$DATE] Backup complete!"
# TODO: Encrypt backups with gpg --symmetric --cipher-algo AES256 before offsite transfer
# TODO: Push offsite via rclone/rsync to S3/B2 with lifecycle policy
