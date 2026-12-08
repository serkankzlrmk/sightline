#!/usr/bin/env bash
# Opt-in web-only image promotion. The automatic push deploy remains the
# existing full-role path until the production rehearsal is accepted.
set -euo pipefail

IMAGE_REF="${1:?usage: web_release.sh IMAGE_REF RELEASE_SHA BASE_SHA RUN_ID}"
RELEASE_SHA="${2:?usage: web_release.sh IMAGE_REF RELEASE_SHA BASE_SHA RUN_ID}"
BASE_SHA="${3:?usage: web_release.sh IMAGE_REF RELEASE_SHA BASE_SHA RUN_ID}"
RUN_ID="${4:?usage: web_release.sh IMAGE_REF RELEASE_SHA BASE_SHA RUN_ID}"
RELEASE_ROOT="${SIGHTLINE_RELEASE_ROOT:-/opt/reliefagent}"
PREV_WEB_IMAGE_FILE="$RELEASE_ROOT/previous_web_image"
ENV_FILE="$RELEASE_ROOT/data/.env"
CONFIG_BASELINE_FILE="$RELEASE_ROOT/release-state/runtime-config.sha256"
FULL_DEPLOY_ID_FILE="$RELEASE_ROOT/release-state/full-deploy-id"
LAST_WEB_PROMOTION_ID_FILE="$RELEASE_ROOT/release-state/last-web-promotion-id"
FIREBASE_ACCOUNT="$RELEASE_ROOT/data/firebase-service-account.json"
FIREBASE_CONFIG="$RELEASE_ROOT/current/static/firebase-config.js"
PROPOSAL_DIR="$RELEASE_ROOT/current/proposal"

fail() { echo "web-only release aborted: $*" >&2; exit 1; }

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

image_id() { docker inspect --format '{{.Image}}' "$1"; }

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

assert_scheduler_unchanged() {
    local current
    current=$(scheduler_snapshot) || return 1
    [ "$current" = "$SCHEDULER_BASELINE" ]
}

run_web() {
    local image="$1" sha="$2"
    docker run -d --name sightline \
      --network current_default \
      --network-alias app \
      --env-file "$ENV_FILE" \
      -e DB_PATH=/app/data/reliefweb.db \
      -e CHATS_DB_PATH=/app/data/chats.db \
      -e CHROMA_DIR=/app/reliefweb_chroma \
      -e CONTAINER_MODE=true \
      -e RELEASE_SHA="$sha" \
      -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db \
      -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
      -e PROPOSAL_DONORS_DIR=/app/data/proposal_donors \
      -e PROPOSAL_USAGE_LEDGER_PATH=/app/data/proposal_usage.jsonl \
      -e HDX_RATE_LIMIT_REQUESTS=60 \
      -e MAX_TOOL_CALLS_PER_TURN=10 \
      -v reliefweb_db:/app/data \
      -v chroma_data:/app/reliefweb_chroma \
      -v output_data:/app/output \
      -v mcp_state:/app/mcpdata \
      -v mcp_cache:/tmp/uv-cache \
      -v npm_cache:/tmp/npm-cache \
      -v "$FIREBASE_ACCOUNT":/app/firebase-service-account.json:ro \
      -v "$FIREBASE_CONFIG":/app/static/firebase-config.js:ro \
      -v "$PROPOSAL_DIR":/app/proposal:ro \
      --restart unless-stopped \
      -p 127.0.0.1:5001:5001 \
      "$image"
}

wait_web_healthy() {
    local expected_sha="$1" i body
    for i in $(seq 1 10); do
        body=$(curl -sf http://127.0.0.1:5001/api/health 2>/dev/null || true)
        if printf '%s' "$body" | grep -q '"ok"'; then
            if [ -z "$expected_sha" ] || printf '%s' "$body" | grep -q "\"release\": *\"$expected_sha\""; then
                return 0
            fi
        fi
        sleep 3
    done
    return 1
}

web_metadata() {
    local image="$1" sha="$2" env_hash mounts_hash
    env_hash=$(docker inspect --format '{{json .Config.Env}}' sightline | sha256sum | cut -d ' ' -f1)
    mounts_hash=$(docker inspect --format '{{range .Mounts}}{{printf "%s|%s|%t|%s;" .Source .Destination .RW .Type}}{{end}}' sightline | sha256sum | cut -d ' ' -f1)
    printf 'role=web\nimage_id=%s\nrelease_sha=%s\nconfig_version=%s\nfull_deploy_id=%s\nconfig_env_sha256=%s\nmounts_sha256=%s\nschema_compat=unchanged-by-web-only-allowlist\n' \
      "$image" "$sha" "$CONFIG_CURRENT" "$FULL_DEPLOY_ID" "$env_hash" "$mounts_hash"
}

metadata_value() {
    local file="$1" key="$2"
    sed -n "s/^${key}=//p" "$file" | head -n1
}

write_metadata() {
    local destination="$1" image="$2" sha="$3" tmp
    tmp="${destination}.tmp.$$"
    web_metadata "$image" "$sha" > "$tmp"
    mv "$tmp" "$destination"
}

restore_previous_web() {
    docker stop sightline >/dev/null 2>&1 || true
    docker rm -f sightline >/dev/null 2>&1 || true
    run_web "$PREVIOUS_WEB_IMAGE" "$PREVIOUS_SHA" >/dev/null || return 1
    wait_web_healthy "$PREVIOUS_SHA"
}

# Capture and fail closed before touching the web role. The process-presence
# healthcheck is not treated as sufficient unless Docker reports healthy.
SCHEDULER_BASELINE=$(scheduler_snapshot) || fail "no healthy daily-ingest baseline; refusing web-only promotion"
WEB_STATUS=$(docker inspect --format '{{.State.Status}}' sightline 2>/dev/null || true)
WEB_HEALTH=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' sightline 2>/dev/null || true)
[ "$WEB_STATUS" = running ] && [ "$WEB_HEALTH" = healthy ] || fail "current web role is not running and healthy"
PREVIOUS_WEB_IMAGE=$(image_id sightline) || fail "cannot identify current web image"
docker image inspect "$PREVIOUS_WEB_IMAGE" >/dev/null 2>&1 || fail "current web image is unavailable for rollback"
PREVIOUS_SHA=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' sightline | sed -n 's/^RELEASE_SHA=//p' | head -n1)
if [ -z "$PREVIOUS_SHA" ]; then
    PREVIOUS_SHA=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$PREVIOUS_WEB_IMAGE" 2>/dev/null || true)
fi
[ -n "$PREVIOUS_SHA" ] || fail "current web release SHA is unknown; refusing to create an unverified rollback baseline"

FULL_DEPLOY_ID=$(cat "$FULL_DEPLOY_ID_FILE" 2>/dev/null) || fail "full-deploy baseline is missing"
[ -n "$FULL_DEPLOY_ID" ] || fail "full-deploy baseline is empty"

CONFIG_CURRENT=$(runtime_fingerprint) || fail "runtime config/mount version is unknown or dirty"
[ -s "$CONFIG_BASELINE_FILE" ] || fail "runtime config baseline is missing; run a full-role deployment to seed it"
CONFIG_BASELINE=$(cat "$CONFIG_BASELINE_FILE")
[ "$CONFIG_CURRENT" = "$CONFIG_BASELINE" ] || fail "runtime config/mount inputs changed since the last full-role baseline"

# A main workflow retry of the same UI commit is a no-op only when web is
# already serving the exact candidate image and the unchanged scheduler,
# runtime config, and MCP health checks all pass.
CANDIDATE_IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_REF") || fail "candidate image is unavailable locally"
MCP_STATE=$(docker inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' sightline-mcp 2>/dev/null || true)
if [ "$PREVIOUS_SHA" = "$RELEASE_SHA" ] && [ "$PREVIOUS_WEB_IMAGE" = "$CANDIDATE_IMAGE_ID" ]; then
    if [ "$MCP_STATE" = 'running|healthy' ] && wait_web_healthy "$RELEASE_SHA" && assert_scheduler_unchanged; then
        echo "web release $RELEASE_SHA already serves the candidate image; web/ingest/MCP swap skipped"
        exit 0
    fi
    fail "candidate SHA is already configured but web, scheduler, or MCP is not healthy; refusing a second swap"
fi
if [ "$PREVIOUS_SHA" = "$RELEASE_SHA" ] && [ "$PREVIOUS_WEB_IMAGE" != "$CANDIDATE_IMAGE_ID" ]; then
    fail "same Git SHA has a different image identity; refusing an implicit web-only rebuild promotion"
fi

[ "$PREVIOUS_SHA" = "$BASE_SHA" ] || fail "base_sha does not match the currently deployed web SHA"

# Validate the candidate with the deployed env and mount shape before stopping
# the live web container. This is a preflight, not a second live web instance.
docker run --rm --network current_default \
  --env-file "$ENV_FILE" \
  -e DB_PATH=/app/data/reliefweb.db \
  -e CHATS_DB_PATH=/app/data/chats.db \
  -e CHROMA_DIR=/app/reliefweb_chroma \
  -e CONTAINER_MODE=true \
  -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db \
  -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
  -e PROPOSAL_DONORS_DIR=/app/data/proposal_donors \
  -e PROPOSAL_USAGE_LEDGER_PATH=/app/data/proposal_usage.jsonl \
  -e HDX_RATE_LIMIT_REQUESTS=60 \
  -e MAX_TOOL_CALLS_PER_TURN=10 \
  -v reliefweb_db:/app/data \
  -v chroma_data:/app/reliefweb_chroma \
  -v output_data:/app/output \
  -v mcp_state:/app/mcpdata \
  -v "$FIREBASE_ACCOUNT":/app/firebase-service-account.json:ro \
  -v "$FIREBASE_CONFIG":/app/static/firebase-config.js:ro \
  -v "$PROPOSAL_DIR":/app/proposal:ro \
  "$IMAGE_REF" python scripts/preflight_deploy.py

assert_scheduler_unchanged
tmpfile="${PREV_WEB_IMAGE_FILE}.tmp.$$"
printf '%s\n' "$PREVIOUS_WEB_IMAGE" > "$tmpfile"
mv "$tmpfile" "$PREV_WEB_IMAGE_FILE"
mkdir -p "$RELEASE_ROOT/release-state"
write_metadata "$RELEASE_ROOT/release-state/web-previous.env" "$PREVIOUS_WEB_IMAGE" "$PREVIOUS_SHA"

if ! docker stop sightline >/dev/null; then
    fail "could not stop current web role; previous container remains in place"
fi
if ! docker rm sightline >/dev/null; then
    if docker start sightline >/dev/null 2>&1 && wait_web_healthy "$PREVIOUS_SHA"; then
        fail "could not remove stopped web container; previous container restarted"
    fi
    restore_previous_web || fail "could not remove stopped web container or restore previous image"
    fail "could not remove stopped web container; previous image recreated"
fi

if ! run_web "$IMAGE_REF" "$RELEASE_SHA" >/dev/null; then
    echo "candidate web failed to start; restoring previous web image" >&2
    restore_previous_web || fail "candidate failed and previous web image could not be restored"
    assert_scheduler_unchanged || fail "scheduler changed while restoring previous web image"
    exit 1
fi

if ! wait_web_healthy "$RELEASE_SHA"; then
    echo "candidate web failed health check; restoring $PREVIOUS_WEB_IMAGE" >&2
    restore_previous_web || fail "candidate failed and previous web image could not be restored"
    assert_scheduler_unchanged || fail "scheduler changed while restoring previous web image"
    exit 1
fi

if ! assert_scheduler_unchanged; then
    echo "scheduler fingerprint changed; restoring previous web image" >&2
    restore_previous_web || fail "scheduler changed and previous web image could not be restored"
    assert_scheduler_unchanged || fail "scheduler remains changed after restoring previous web image"
    exit 1
fi

write_metadata "$RELEASE_ROOT/release-state/web-current.env" "$(image_id sightline)" "$RELEASE_SHA"
printf '%s\n' "$RUN_ID" > "$LAST_WEB_PROMOTION_ID_FILE.tmp.$$"
mv "$LAST_WEB_PROMOTION_ID_FILE.tmp.$$" "$LAST_WEB_PROMOTION_ID_FILE"
echo "web-only promotion healthy at $RELEASE_SHA; scheduler container/image/config unchanged"
