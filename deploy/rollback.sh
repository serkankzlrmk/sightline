#!/bin/bash
# ============================================================
# rollback.sh — Roll back the Sightline containers to a previous image
#
# The historical releases-symlink rollback was removed with the old
# deploy layout (commit 664de3e); this rewrite implements the same
# contract for the current Docker-image deploy model (deploy.yml):
#
#   1. Resolve the previous image (explicit arg → the image deploy.yml
#      persisted before its pull → newest older local image)
#   2. Re-tag it locally so it is visible in `docker images`
#   3. Re-run the three containers deploy.yml manages (sightline,
#      sightline-daily-ingest, sightline-mcp) with the SAME flags —
#      proposal-studio is a separate image/checkout and is left alone
#   4. Restore the image's Caddyfile and health-check the web app
#
# RECOVERY CONTRACT (A03/B7):
#   * This script only swaps the APP image (recovery from a bad release).
#     It does NOT restore database/chroma/output data, and it deliberately
#     does not touch /opt/reliefagent/current/deploy/* — backup.sh,
#     backup_run.py, backup_offsite.py, restore_backup.py, backup_status.py,
#     rollback.sh and setup-crons-docker.sh are host-side, release-agnostic
#     tooling shipped by deploy.yml. Rolling the app back must never roll
#     the backup/restore tooling back with it.
#   * Data restore is a SEPARATE, explicit procedure from a verified backup
#     manifest (scripts/restore_backup.py, shipped by deploy.yml to
#     /opt/reliefagent/current/deploy/restore_backup.py):
#         python3 scripts/restore_backup.py --manifest <latest.json> \
#             --output-dir <scratch-dir>       # safe isolated restore first
#     `--into-live` requires the explicit confirmation flags. See
#     docs/SRE_RUNBOOK.md. Never restore data as part of a rollback.
#
# Usage (on the production host):
#   sudo bash deploy/rollback.sh                 # previous image
#   sudo bash deploy/rollback.sh <image-id>      # specific image (also
#                                                # accepts a digest/ref)
#   sudo bash deploy/rollback.sh --list          # list rollback candidates
# ============================================================

set -euo pipefail

IMAGE="ghcr.io/serkankzlrmk/sightline:latest"
PREV_IMAGE_FILE="/opt/reliefagent/previous_image"  # written by deploy.yml pre-pull
HEALTH_URL="http://127.0.0.1:5001/api/health"
HEALTH_RETRIES=10
HEALTH_INTERVAL=3

# ── List mode ───────────────────────────────────────────────────
if [ "${1:-}" = "--list" ]; then
    echo "Rollback candidates:"
    echo "─────────────────────────────────"
    if [ -f "$PREV_IMAGE_FILE" ]; then
        echo "  persisted previous image ($(basename "$PREV_IMAGE_FILE")): $(cat "$PREV_IMAGE_FILE")"
    else
        echo "  persisted previous image: none (deploy.yml has not recorded one yet)"
    fi
    echo ""
    echo "  Local images of $IMAGE (newest first):"
    docker images --format '  {{.ID}}  {{.Repository}}:{{.Tag}}  created {{.CreatedSince}}' \
        "${IMAGE%%:*}" 2>/dev/null || echo "  (none)"
    exit 0
fi

# ── Resolve the target image ────────────────────────────────────
TARGET="${1:-}"
if [ -z "$TARGET" ]; then
    if [ -s "$PREV_IMAGE_FILE" ]; then
        TARGET=$(cat "$PREV_IMAGE_FILE")
        echo "Rolling back to persisted previous image: $TARGET"
    else
        # Fallback: newest local image that is NOT the one running now.
        RUNNING_ID=$(docker inspect sightline --format='{{.Image}}' 2>/dev/null || true)
        TARGET=$(docker images --format '{{.ID}}' "${IMAGE%%:*}" 2>/dev/null \
            | grep -v "^${RUNNING_ID#sha256:}$" | head -n1 || true)
        [ -n "$TARGET" ] || { echo "✗ No rollback candidate found (no persisted previous image, no older local image)"; exit 1; }
        echo "Rolling back to newest older local image: $TARGET"
    fi
fi

docker image inspect "$TARGET" >/dev/null 2>&1 || {
    echo "✗ Image not available locally: $TARGET — run: docker pull <digest>"
    exit 1
}

# Retag so the rollback image is clearly identifiable in `docker images`.
docker tag "$TARGET" "${IMAGE%%:*}:rollback" >/dev/null 2>&1 || true
TARGET_REF="${IMAGE%%:*}:rollback"

# ── Stop current containers (same set deploy.yml manages) ───────
docker stop sightline 2>/dev/null || true
docker rm sightline 2>/dev/null || true
docker stop sightline-daily-ingest 2>/dev/null || true
docker rm sightline-daily-ingest 2>/dev/null || true
docker stop sightline-mcp 2>/dev/null || true
docker rm sightline-mcp 2>/dev/null || true

# ── Start the rollback containers with deploy.yml's exact flags ─
docker run -d --name sightline \
  --network current_default \
  --network-alias app \
  --env-file /opt/reliefagent/data/.env \
  -e DB_PATH=/app/data/reliefweb.db \
  -e CHATS_DB_PATH=/app/data/chats.db \
  -e CHROMA_DIR=/app/reliefweb_chroma \
  -e CONTAINER_MODE=true \
  -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db \
  -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
  -v mcp_state:/app/mcpdata \
  -v reliefweb_db:/app/data \
  -v chroma_data:/app/reliefweb_chroma \
  -v output_data:/app/output \
  -v mcp_cache:/tmp/uv-cache \
  -v npm_cache:/tmp/npm-cache \
  -v /opt/reliefagent/data/firebase-service-account.json:/app/firebase-service-account.json:ro \
  -v /opt/reliefagent/current/static/firebase-config.js:/app/static/firebase-config.js:ro \
  -v /opt/reliefagent/current/proposal:/app/proposal:ro \
  --restart unless-stopped \
  -p 127.0.0.1:5001:5001 \
  "$TARGET_REF"

# Daily ingest scheduler on the same rollback image (scheduler, not a web
# server — health is the scheduler process, not an HTTP probe).
docker run -d --name sightline-daily-ingest \
  --network current_default \
  --env-file /opt/reliefagent/data/.env \
  -e DB_PATH=/app/data/reliefweb.db \
  -e CHATS_DB_PATH=/app/data/chats.db \
  -e CHROMA_DIR=/app/reliefweb_chroma \
  -e CONTAINER_MODE=true \
  -e DESKTOP_MODE=false \
  -e SKIP_DIGESTS=1 \
  --health-cmd 'grep -q daily_scheduler /proc/[0-9]*/cmdline 2>/dev/null || exit 1' \
  --health-interval 5m \
  -v reliefweb_db:/app/data \
  -v chroma_data:/app/reliefweb_chroma \
  -v output_data:/app/output \
  -v mcp_cache:/tmp/uv-cache \
  -v npm_cache:/tmp/npm-cache \
  -v /opt/reliefagent/data/firebase-service-account.json:/app/firebase-service-account.json:ro \
  --restart unless-stopped \
  "$TARGET_REF" \
  sh /app/scripts/daily_scheduler.sh

# MCP server on the same rollback image.
docker run -d --name sightline-mcp \
  --network current_default \
  --env-file /opt/reliefagent/data/.env \
  -e MCP_HOST=0.0.0.0 -e MCP_PORT=8000 -e MCP_DEV_MODE=0 \
  -e SITE_URL=https://sightlinehumanitarian.com \
  -e MCP_CONSENT_URL=https://sightlinehumanitarian.com/app/consent \
  -e MCP_ALLOWED_HOSTS=sightlinehumanitarian.com,www.sightlinehumanitarian.com,sightline-mcp:8000,localhost:8000,127.0.0.1:8000 \
  -e DB_PATH=/app/data/reliefweb.db \
  -e INDICATORS_DB_PATH=/app/data/indicators.db \
  -e MCP_CORPUS_DB_PATH=/app/data/reliefweb.db \
  -e MCP_INDICATORS_DB_PATH=/app/data/indicators.db \
  -e MCP_OUTPUT_DIR=/app/output \
  -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db \
  -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
  -v reliefweb_db:/app/data \
  -v output_data:/app/output:ro \
  -v mcp_state:/app/mcpdata \
  --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  "$TARGET_REF" \
  python -m mcp_server

# Restore the rollback image's Caddyfile (bind-mounted inode needs a restart).
docker create --name caddyfile-rb "$TARGET_REF" >/dev/null 2>&1 || true
docker cp caddyfile-rb:/app/Caddyfile /opt/reliefagent/current/Caddyfile 2>/dev/null || true
docker rm -f caddyfile-rb >/dev/null 2>&1 || true
docker restart sightline-caddy || true

# ── Health check ────────────────────────────────────────────────
for i in $(seq 1 "$HEALTH_RETRIES"); do
    if curl -sf "$HEALTH_URL" 2>/dev/null | grep -q '"ok"'; then
        echo "✓ Rollback healthy: $TARGET (attempt $i)"
        exit 0
    fi
    sleep "$HEALTH_INTERVAL"
done

echo "✗ Health check failed after rollback to $TARGET"
docker ps --format '  {{.Names}}: {{.Status}}' | grep sightline || true
docker logs --tail 20 sightline 2>&1 || true
exit 1
