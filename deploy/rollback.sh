#!/bin/bash
# ============================================================
# rollback.sh — Roll back the Sightline containers to a previous image
#
# The historical releases-symlink rollback was removed with the old
# deploy layout (commit 664de3e); this rewrite implements the same
# contract for the current Docker-image deploy model (deploy.yml):
#
#   1. Restore the persisted image ID separately for web, daily-ingest, MCP
#   2. Restore Caddyfile from the saved web image
#   3. Verify health for all three roles
#
# Rollback swaps code only; data restore is separate and uses the
# verified manifest path (`scripts/restore_backup.py`), never an old binary.
#
# Usage (on the production host):
#   sudo bash deploy/rollback.sh                 # previous image
#   sudo bash deploy/rollback.sh <image-id>      # specific image (also
#                                                # accepts a digest/ref)
#   sudo bash deploy/rollback.sh --list          # list rollback candidates
# ============================================================

set -euo pipefail

IMAGE="ghcr.io/serkankzlrmk/sightline:latest"
HEALTH_URL="http://127.0.0.1:5001/api/health"
HEALTH_RETRIES=10
HEALTH_INTERVAL=3

# The opt-in web-only release path has its own one-role rollback. It leaves
# daily-ingest, MCP, Caddy, and all shared data volumes untouched.
if [ "${1:-}" = "--role" ] && [ "${2:-}" = "web" ]; then
    shift 2
    TARGET="${1:-}"
    RELEASE_ROOT="${SIGHTLINE_RELEASE_ROOT:-/opt/reliefagent}"
    WEB_PREV_FILE="$RELEASE_ROOT/previous_web_image"
    WEB_STATE_DIR="$RELEASE_ROOT/release-state"
    ENV_FILE="$RELEASE_ROOT/data/.env"
    CONFIG_BASELINE_FILE="$WEB_STATE_DIR/runtime-config.sha256"
    FULL_DEPLOY_ID_FILE="$WEB_STATE_DIR/full-deploy-id"
    FIREBASE_ACCOUNT="$RELEASE_ROOT/data/firebase-service-account.json"
    FIREBASE_CONFIG="$RELEASE_ROOT/current/static/firebase-config.js"
    PROPOSAL_DIR="$RELEASE_ROOT/current/proposal"

    die() { echo "✗ web rollback aborted: $*" >&2; exit 1; }
    runtime_fingerprint() {
        local proposal_sha dirty
        [ -f "$ENV_FILE" ] && [ -f "$FIREBASE_ACCOUNT" ] && [ -f "$FIREBASE_CONFIG" ] || return 1
        proposal_sha=$(git -C "$PROPOSAL_DIR" rev-parse HEAD 2>/dev/null) || return 1
        dirty=$(git -C "$PROPOSAL_DIR" status --porcelain 2>/dev/null) || return 1
        [ -z "$dirty" ] || return 1
        {
            sha256sum "$ENV_FILE" "$FIREBASE_ACCOUNT" "$FIREBASE_CONFIG"
            printf 'proposal=%s\n' "$proposal_sha"
        } | sha256sum | cut -d ' ' -f1
    }
    scheduler_snapshot() {
        local status health id image restarts mounts env_hash command_hash
        id=$(docker inspect --format '{{.Id}}' sightline-daily-ingest 2>/dev/null) || return 1
        status=$(docker inspect --format '{{.State.Status}}' sightline-daily-ingest)
        health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' sightline-daily-ingest)
        image=$(docker inspect --format '{{.Image}}' sightline-daily-ingest)
        restarts=$(docker inspect --format '{{.RestartCount}}' sightline-daily-ingest)
        mounts=$(docker inspect --format '{{range .Mounts}}{{printf "%s|%s|%t|%s;" .Source .Destination .RW .Type}}{{end}}' sightline-daily-ingest)
        env_hash=$(docker inspect --format '{{json .Config.Env}}' sightline-daily-ingest | sha256sum | cut -d ' ' -f1)
        command_hash=$(docker inspect --format '{{json .Config.Entrypoint}}|{{json .Config.Cmd}}' sightline-daily-ingest | sha256sum | cut -d ' ' -f1)
        [ "$status" = running ] && [ "$health" = healthy ] || return 1
        printf '%s|%s|%s|%s|%s|%s|%s|%s\n' "$id" "$image" "$restarts" "$mounts" "$env_hash" "$command_hash" "$status" "$health"
    }
    run_web() {
        docker run -d --name sightline \
          --network current_default --network-alias app --env-file "$ENV_FILE" \
          -e DB_PATH=/app/data/reliefweb.db -e CHATS_DB_PATH=/app/data/chats.db \
          -e CHROMA_DIR=/app/reliefweb_chroma -e CONTAINER_MODE=true \
          -e RELEASE_SHA="$2" -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db \
          -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
          -e PROPOSAL_DONORS_DIR=/app/data/proposal_donors \
          -e PROPOSAL_USAGE_LEDGER_PATH=/app/data/proposal_usage.jsonl \
          -v reliefweb_db:/app/data -v chroma_data:/app/reliefweb_chroma \
          -v output_data:/app/output -v mcp_state:/app/mcpdata \
          -v mcp_cache:/tmp/uv-cache -v npm_cache:/tmp/npm-cache \
          -v "$FIREBASE_ACCOUNT":/app/firebase-service-account.json:ro \
          -v "$FIREBASE_CONFIG":/app/static/firebase-config.js:ro \
          -v "$PROPOSAL_DIR":/app/proposal:ro \
          --restart unless-stopped -p 127.0.0.1:5001:5001 "$1"
    }
    wait_web() {
        local sha="$1" i body
        for i in $(seq 1 "$HEALTH_RETRIES"); do
            body=$(curl -sf "$HEALTH_URL" 2>/dev/null || true)
            if printf '%s' "$body" | grep -q '"ok"' && { [ -z "$sha" ] || printf '%s' "$body" | grep -q "\"release\": *\"$sha\""; }; then
                return 0
            fi
            sleep "$HEALTH_INTERVAL"
        done
        return 1
    }
    metadata_value() {
        local file="$1" key="$2"
        sed -n "s/^${key}=//p" "$file" | head -n1
    }
    restore_current_web() {
        docker stop sightline >/dev/null 2>&1 || true
        docker rm -f sightline >/dev/null 2>&1 || true
        run_web "$CURRENT" "$CURRENT_SHA" >/dev/null || return 1
        wait_web "$CURRENT_SHA"
    }
    write_web_metadata() {
        local path="$1" image="$2" sha="$3" env_hash mounts_hash tmp
        env_hash=$(docker inspect --format '{{json .Config.Env}}' sightline | sha256sum | cut -d ' ' -f1)
        mounts_hash=$(docker inspect --format '{{range .Mounts}}{{printf "%s|%s|%t|%s;" .Source .Destination .RW .Type}}{{end}}' sightline | sha256sum | cut -d ' ' -f1)
        tmp="${path}.tmp.$$"
        printf 'role=web\nimage_id=%s\nrelease_sha=%s\nconfig_version=%s\nfull_deploy_id=%s\nconfig_env_sha256=%s\nmounts_sha256=%s\nschema_compat=unchanged-by-web-only-allowlist\n' "$image" "$sha" "$CONFIG_VERSION" "$FULL_DEPLOY_ID" "$env_hash" "$mounts_hash" > "$tmp"
        mv "$tmp" "$path"
    }

    BASELINE=$(scheduler_snapshot) || die "daily scheduler is missing, stopped, or unhealthy"
    CONFIG_VERSION=$(runtime_fingerprint) || die "runtime config/mount version is unknown or dirty"
    [ -s "$CONFIG_BASELINE_FILE" ] || die "runtime config baseline is missing"
    [ "$CONFIG_VERSION" = "$(cat "$CONFIG_BASELINE_FILE")" ] || die "runtime config/mount inputs changed since the full-role baseline"
    FULL_DEPLOY_ID=$(cat "$FULL_DEPLOY_ID_FILE" 2>/dev/null) || die "full-deploy baseline is missing"
    [ -n "$FULL_DEPLOY_ID" ] || die "full-deploy baseline is empty"
    CURRENT=$(docker inspect --format '{{.Image}}' sightline 2>/dev/null) || die "current web role is missing"
    [ -n "$TARGET" ] || TARGET=$(cat "$WEB_PREV_FILE" 2>/dev/null || true)
    [ -n "$TARGET" ] || die "no previous web image recorded; supply an explicit image ID/digest"
    docker image inspect "$TARGET" >/dev/null 2>&1 || die "target image is unavailable locally; pull it by immutable digest first"
    TARGET_IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$TARGET") || die "cannot resolve target image ID"
    CURRENT_SHA=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' sightline | sed -n 's/^RELEASE_SHA=//p' | head -n1)
    TARGET_SHA=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$TARGET" 2>/dev/null || true)
    [ -n "$CURRENT_SHA" ] || die "current web release SHA is unknown"
    [ -n "$TARGET_SHA" ] || die "target image has no release SHA label"

    CURRENT_META="$WEB_STATE_DIR/web-current.env"
    PREVIOUS_META="$WEB_STATE_DIR/web-previous.env"
    [ -s "$CURRENT_META" ] && [ -s "$PREVIOUS_META" ] || die "web release pairing metadata is missing"
    [ "$(metadata_value "$CURRENT_META" role)" = web ] || die "current metadata role is not web"
    [ "$(metadata_value "$PREVIOUS_META" role)" = web ] || die "previous metadata role is not web"
    [ "$(metadata_value "$CURRENT_META" image_id)" = "$CURRENT" ] || die "running web image does not match recorded current image; a full deploy may have intervened"
    [ "$(metadata_value "$CURRENT_META" release_sha)" = "$CURRENT_SHA" ] || die "running web SHA does not match recorded current release; a full deploy may have intervened"
    [ "$(metadata_value "$CURRENT_META" full_deploy_id)" = "$FULL_DEPLOY_ID" ] || die "full deploy intervened after this web release"
    [ "$(metadata_value "$PREVIOUS_META" full_deploy_id)" = "$FULL_DEPLOY_ID" ] || die "previous image belongs to a different full-deploy baseline"
    [ "$(metadata_value "$PREVIOUS_META" image_id)" = "$TARGET_IMAGE_ID" ] || die "requested target is not the recorded previous web image"
    [ "$(metadata_value "$PREVIOUS_META" release_sha)" = "$TARGET_SHA" ] || die "requested target SHA does not match recorded previous web SHA"
    [ "$(metadata_value "$CURRENT_META" config_version)" = "$CONFIG_VERSION" ] || die "running web config does not match recorded current config"
    [ "$(metadata_value "$PREVIOUS_META" config_version)" = "$CONFIG_VERSION" ] || die "previous web image was recorded with a different config"
    [ "$(metadata_value "$CURRENT_META" schema_compat)" = unchanged-by-web-only-allowlist ] || die "current image is not marked schema-compatible"
    [ "$(metadata_value "$PREVIOUS_META" schema_compat)" = unchanged-by-web-only-allowlist ] || die "previous image is not marked schema-compatible"
    TARGET="$TARGET_IMAGE_ID"

    if ! docker stop sightline >/dev/null; then
        die "could not stop current web role; previous container remains in place"
    fi
    if ! docker rm sightline >/dev/null; then
        if docker start sightline >/dev/null 2>&1 && wait_web "$CURRENT_SHA"; then
            die "could not remove web role; previous container restarted"
        fi
        restore_current_web || die "could not remove web role or restore previous image"
        die "could not remove web role; previous image recreated"
    fi
    if ! run_web "$TARGET" "$TARGET_SHA" >/dev/null || ! wait_web "$TARGET_SHA"; then
        restore_current_web || die "target rollback failed and prior web role could not be restored"
        die "target rollback failed; prior web image restored"
    fi

    AFTER=$(scheduler_snapshot) || die "daily scheduler is unhealthy after web rollback"
    if [ "$AFTER" != "$BASELINE" ]; then
        restore_current_web || die "scheduler changed and prior web image could not be restored"
        die "scheduler identity/image/config changed during web rollback; prior web image restored"
    fi
    mkdir -p "$WEB_STATE_DIR"
    printf '%s\n' "$CURRENT" > "${WEB_PREV_FILE}.tmp.$$"
    mv "${WEB_PREV_FILE}.tmp.$$" "$WEB_PREV_FILE"
    write_web_metadata "$WEB_STATE_DIR/web-previous.env" "$CURRENT" "$CURRENT_SHA"
    write_web_metadata "$WEB_STATE_DIR/web-current.env" "$TARGET" "$TARGET_SHA"
    echo "✓ Web rollback healthy: $TARGET; scheduler container/image/config unchanged"
    exit 0
fi

# ── List mode ───────────────────────────────────────────────────
if [ "${1:-}" = "--list" ]; then
    RELEASE_ROOT="${SIGHTLINE_RELEASE_ROOT:-/opt/reliefagent}"
    ROLE_STATE="$RELEASE_ROOT/release-state/full-previous.env"
    echo "Rollback candidates:"
    echo "─────────────────────────────────"
    if [ -s "$ROLE_STATE" ]; then
        for role in web ingest mcp; do
            image=$(sed -n "s/^${role}_image=//p" "$ROLE_STATE" | head -n1)
            sha=$(sed -n "s/^${role}_sha=//p" "$ROLE_STATE" | head -n1)
            echo "  $role: $image (release $sha)"
        done
    else
        echo "  persisted per-role images: none (no successful full deploy has recorded them yet)"
    fi
    echo ""
    echo "  Local images of $IMAGE (newest first):"
    docker images --format '  {{.ID}}  {{.Repository}}:{{.Tag}}  created {{.CreatedSince}}' \
        "${IMAGE%%:*}" 2>/dev/null || echo "  (none)"
    exit 0
fi

# Full rollback restores the saved image ID for each role. A single explicit
# image is ambiguous for a mixed-version deployment and must not create a
# blanket B/B/B rollback from a B/A/A baseline.
if [ -n "${1:-}" ]; then
    echo "✗ Full rollback accepts only the saved per-role image set; use --role web for a web-only target" >&2
    exit 1
fi
RELEASE_ROOT="${SIGHTLINE_RELEASE_ROOT:-/opt/reliefagent}"
[ -x "$RELEASE_ROOT/full_role_release.sh" ] || { echo "✗ per-role release helper is missing" >&2; exit 1; }
exec bash "$RELEASE_ROOT/full_role_release.sh" rollback-previous
