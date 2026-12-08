#!/usr/bin/env bash
# Save and restore each full-deploy role independently. Run on the Docker host.
set -euo pipefail

ROOT="${SIGHTLINE_RELEASE_ROOT:-/opt/reliefagent}"
STATE="$ROOT/release-state"
CURRENT="$STATE/full-current.env"
PREVIOUS="$STATE/full-previous.env"
PROMOTION_ID_FILE="$STATE/last-full-promotion-id"
ENV_FILE="$ROOT/data/.env"
FIREBASE_ACCOUNT="$ROOT/data/firebase-service-account.json"
FIREBASE_CONFIG="$ROOT/current/static/firebase-config.js"
PROPOSAL_DIR="$ROOT/current/proposal"

die() { echo "✗ full-role release aborted: $*" >&2; exit 1; }
role_image() { docker inspect --format '{{.Image}}' "$1" 2>/dev/null; }
role_sha() {
    local v
    v=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null | sed -n 's/^RELEASE_SHA=//p' | head -n1)
    if [ -z "$v" ]; then
        v=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$2" 2>/dev/null || true)
    fi
    printf '%s' "$v"
}
runtime_config() {
    local proposal_sha proposal_dirty
    [ -f "$ENV_FILE" ] && [ -f "$FIREBASE_ACCOUNT" ] && [ -f "$FIREBASE_CONFIG" ] || return 1
    proposal_sha=$(git -C "$PROPOSAL_DIR" rev-parse HEAD 2>/dev/null) || return 1
    proposal_dirty=$(git -C "$PROPOSAL_DIR" status --porcelain 2>/dev/null) || return 1
    [ -z "$proposal_dirty" ] || return 1
    { sha256sum "$ENV_FILE" "$FIREBASE_ACCOUNT" "$FIREBASE_CONFIG"; printf 'proposal=%s\n' "$proposal_sha"; } | sha256sum | cut -d ' ' -f1
}
capture() {
    local web ingest mcp web_sha ingest_sha mcp_sha config tmp
    for name in sightline sightline-daily-ingest sightline-mcp; do
        [ "$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null || true)" = running ] || die "$name is not running; refusing a full swap without a rollback baseline"
        [ "$(docker inspect --format '{{.State.Health.Status}}' "$name" 2>/dev/null || true)" = healthy ] || die "$name is unhealthy; refusing a full swap without a healthy rollback baseline"
        image=$(role_image "$name") || die "cannot resolve $name image"
        [ -n "$image" ] && docker image inspect "$image" >/dev/null 2>&1 || die "$name image is not locally available"
    done
    web=$(role_image sightline); ingest=$(role_image sightline-daily-ingest); mcp=$(role_image sightline-mcp)
    web_sha=$(role_sha sightline "$web"); ingest_sha=$(role_sha sightline-daily-ingest "$ingest"); mcp_sha=$(role_sha sightline-mcp "$mcp")
    [ -n "$web_sha" ] && [ -n "$ingest_sha" ] && [ -n "$mcp_sha" ] || die "one or more running role SHAs are unknown"
    config=$(runtime_config) || die "runtime config version is unknown/dirty; refusing to overwrite rollback metadata"
    mkdir -p "$STATE"
    tmp="$PREVIOUS.tmp.$$"
    printf 'web_image=%s\nweb_sha=%s\ningest_image=%s\ningest_sha=%s\nmcp_image=%s\nmcp_sha=%s\nconfig_version=%s\n' "$web" "$web_sha" "$ingest" "$ingest_sha" "$mcp" "$mcp_sha" "$config" > "$tmp"
    mv "$tmp" "$PREVIOUS"
    echo "Saved rollback roles: web=$web/$web_sha ingest=$ingest/$ingest_sha mcp=$mcp/$mcp_sha"
}
read_value() { sed -n "s/^$1=//p" "$2" | head -n1; }
# Build the complete protected set before removing even one repository tag.
clean_images() {
    local candidate="$1" repository=ghcr.io/serkankzlrmk/sightline
    local file key role ref id tags tag listed_id protected_ids
    local -a refs=("$candidate")
    for role in sightline sightline-daily-ingest sightline-mcp; do
        id=$(role_image "$role") || return 1
        refs+=("$id")
    done
    for file in "$PREVIOUS" "$CURRENT"; do
        [ -e "$file" ] || continue
        for key in web_image ingest_image mcp_image; do
            refs+=("$(read_value "$key" "$file")")
        done
    done
    for file in "$STATE/web-previous.env" "$STATE/web-current.env"; do
        [ -e "$file" ] || continue
        refs+=("$(read_value image_id "$file")")
    done
    for file in "$ROOT"/previous{,_web,_ingest,_mcp}_image; do
        [ -e "$file" ] || continue
        refs+=("$(cat "$file")")
    done
    protected_ids=''
    for ref in "${refs[@]}"; do
        if [[ "$ref" =~ ^sha256:[a-f0-9]{64}$ ]]; then
            id=$ref
        else
            id=$(docker image inspect --format '{{.Id}}' "$ref") || return 1
        fi
        [[ "$id" =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
        protected_ids+=" $id "
    done

    tags=$(docker image ls --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$repository") || return 1
    while read -r tag listed_id; do
        [[ "$tag" == "$repository:"* && "$tag" != *":<none>" ]] || continue
        [[ "$listed_id" =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
        [[ "$protected_ids" == *" $listed_id "* ]] && continue
        docker image rm "$tag" || return 1
    done <<< "$tags"
    return 0
}
write_current() {
    local web ingest mcp config tmp
    web=$(role_image sightline); ingest=$(role_image sightline-daily-ingest); mcp=$(role_image sightline-mcp)
    config=$(runtime_config) || die "runtime config version is unknown/dirty after release"
    tmp="$CURRENT.tmp.$$"
    printf 'web_image=%s\nweb_sha=%s\ningest_image=%s\ningest_sha=%s\nmcp_image=%s\nmcp_sha=%s\nconfig_version=%s\n' \
      "$web" "$(role_sha sightline "$web")" "$ingest" "$(role_sha sightline-daily-ingest "$ingest")" \
      "$mcp" "$(role_sha sightline-mcp "$mcp")" "$config" > "$tmp"
    mv "$tmp" "$CURRENT"
}
run_role() {
    local role="$1" image="$2" sha="$3"
    case "$role" in
      web)
        docker run -d --name sightline --network current_default --network-alias app \
          --env-file "$ENV_FILE" -e DB_PATH=/app/data/reliefweb.db -e CHATS_DB_PATH=/app/data/chats.db \
          -e CHROMA_DIR=/app/reliefweb_chroma -e CONTAINER_MODE=true -e RELEASE_SHA="$sha" \
          -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
          -e PROPOSAL_DONORS_DIR=/app/data/proposal_donors -e PROPOSAL_USAGE_LEDGER_PATH=/app/data/proposal_usage.jsonl \
          -v reliefweb_db:/app/data -v chroma_data:/app/reliefweb_chroma -v output_data:/app/output -v mcp_state:/app/mcpdata \
          -v mcp_cache:/tmp/uv-cache -v npm_cache:/tmp/npm-cache \
          -v "$FIREBASE_ACCOUNT":/app/firebase-service-account.json:ro -v "$FIREBASE_CONFIG":/app/static/firebase-config.js:ro \
          -v "$PROPOSAL_DIR":/app/proposal:ro --restart unless-stopped -p 127.0.0.1:5001:5001 "$image" ;;
      ingest)
        docker run -d --name sightline-daily-ingest --network current_default --env-file "$ENV_FILE" \
          -e DB_PATH=/app/data/reliefweb.db -e CHATS_DB_PATH=/app/data/chats.db -e CHROMA_DIR=/app/reliefweb_chroma \
          -e CONTAINER_MODE=true -e DESKTOP_MODE=false -e SKIP_DIGESTS=1 -e RELEASE_SHA="$sha" \
          --health-cmd 'grep -q daily_scheduler /proc/[0-9]*/cmdline 2>/dev/null || exit 1' --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 12 \
          -v reliefweb_db:/app/data -v chroma_data:/app/reliefweb_chroma -v output_data:/app/output \
          -v mcp_cache:/tmp/uv-cache -v npm_cache:/tmp/npm-cache \
          -v "$FIREBASE_ACCOUNT":/app/firebase-service-account.json:ro --restart unless-stopped "$image" sh /app/scripts/daily_scheduler.sh ;;
      mcp)
        docker run -d --name sightline-mcp --network current_default --env-file "$ENV_FILE" \
          -e MCP_HOST=0.0.0.0 -e MCP_PORT=8000 -e MCP_DEV_MODE=0 -e SITE_URL=https://sightlinehumanitarian.com \
          -e MCP_CONSENT_URL=https://sightlinehumanitarian.com/app/consent -e RELEASE_SHA="$sha" \
          -e DB_PATH=/app/data/reliefweb.db -e INDICATORS_DB_PATH=/app/data/indicators.db \
          -e MCP_CORPUS_DB_PATH=/app/data/reliefweb.db -e MCP_INDICATORS_DB_PATH=/app/data/indicators.db \
          -e MCP_OUTPUT_DIR=/app/output -e MCP_OAUTH_DB_PATH=/app/mcpdata/mcp_oauth.db -e MCP_EVENTS_DB_PATH=/app/mcpdata/mcp_events.db \
          -e MCP_ALLOWED_HOSTS=sightlinehumanitarian.com,www.sightlinehumanitarian.com,sightline-mcp:8000,localhost:8000,127.0.0.1:8000 \
          --health-cmd 'curl -sf http://127.0.0.1:8000/healthz || exit 1' --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 12 \
          -v reliefweb_db:/app/data -v output_data:/app/output:ro -v mcp_state:/app/mcpdata \
          --restart unless-stopped -p 127.0.0.1:8000:8000 "$image" python -m mcp_server ;;
      *) die "unknown role: $role" ;;
    esac
}
stop_roles() {
    docker stop sightline sightline-daily-ingest sightline-mcp >/dev/null 2>&1 || true
    docker rm -f sightline sightline-daily-ingest sightline-mcp >/dev/null 2>&1 || true
}
wait_roles_healthy() {
    local expected_web_sha="${1:-}" attempt role web_body all_healthy
    for attempt in $(seq 1 30); do
        all_healthy=1
        for role in sightline sightline-daily-ingest sightline-mcp; do
            if [ "$(docker inspect --format '{{.State.Status}}|{{.State.Health.Status}}' "$role" 2>/dev/null || true)" != 'running|healthy' ]; then
                all_healthy=0
                break
            fi
        done
        web_body=$(curl -sf http://127.0.0.1:5001/api/health 2>/dev/null || true)
        if [ "$all_healthy" = 1 ] && printf '%s' "$web_body" | grep -q '"ok"' && \
          { [ -z "$expected_web_sha" ] || printf '%s' "$web_body" | grep -q "\"release\": *\"$expected_web_sha\""; } && \
          curl -sf http://127.0.0.1:8000/healthz >/dev/null; then
            echo "All role Docker health checks and web/MCP HTTP probes are healthy (attempt $attempt/30)"
            return 0
        fi
        echo "Waiting for web/ingest/MCP health (attempt $attempt/30; last role=$role)"
        sleep 3
    done
    return 1
}
restore_previous() {
    local rotate="${1:-no}" src current_tmp web ingest mcp ws is ms config
    [ -s "$PREVIOUS" ] || die "per-role rollback baseline is missing"
    src="$PREVIOUS"
    config=$(read_value config_version "$src")
    [ -n "$config" ] && [ "$(runtime_config)" = "$config" ] || die "runtime config differs from saved rollback pair"
    web=$(read_value web_image "$src"); ws=$(read_value web_sha "$src")
    ingest=$(read_value ingest_image "$src"); is=$(read_value ingest_sha "$src")
    mcp=$(read_value mcp_image "$src"); ms=$(read_value mcp_sha "$src")
    for image in "$web" "$ingest" "$mcp"; do [ -n "$image" ] && docker image inspect "$image" >/dev/null 2>&1 || die "saved role image unavailable: $image"; done
    if [ "$rotate" = yes ]; then
        [ -s "$CURRENT" ] || die "current full-release metadata is missing; refusing manual rollback"
        current_tmp="$PREVIOUS.rotate.$$"
        cp "$CURRENT" "$current_tmp"
    fi
    stop_roles
    run_role web "$web" "$ws"
    run_role ingest "$ingest" "$is"
    run_role mcp "$mcp" "$ms"
    docker create --name caddyfile-rb "$web" >/dev/null 2>&1 || true
    docker cp caddyfile-rb:/app/Caddyfile "$ROOT/current/Caddyfile" 2>/dev/null || true
    docker rm -f caddyfile-rb >/dev/null 2>&1 || true
    docker restart sightline-caddy >/dev/null 2>&1 || true
    for role in sightline sightline-daily-ingest sightline-mcp; do
        [ "$(docker inspect --format '{{.Image}}' "$role")" = "$([ "$role" = sightline ] && echo "$web" || { [ "$role" = sightline-daily-ingest ] && echo "$ingest" || echo "$mcp"; })" ] || die "$role image mismatch after restore"
    done
    wait_roles_healthy "$ws" || die "web, ingest, or MCP failed health checks after restore"
    write_current
    if [ "$rotate" = yes ]; then
        mv "$current_tmp" "$PREVIOUS"
        rm -f "$PROMOTION_ID_FILE"
    fi
    echo "✓ Restored web=$web/$ws ingest=$ingest/$is mcp=$mcp/$ms"
}
promote() {
    local release_sha="$1" run_id="$2" name image tmp
    [ -n "$release_sha" ] && [ -n "$run_id" ] || die "promote requires RELEASE_SHA and RUN_ID"
    for name in sightline sightline-daily-ingest sightline-mcp; do
        image=$(role_image "$name") || die "cannot inspect $name during promotion"
        [ "$(role_sha "$name" "$image")" = "$release_sha" ] || die "$name SHA does not match candidate during promotion"
    done
    write_current
    tmp="$PROMOTION_ID_FILE.tmp.$$"
    printf '%s\n' "$run_id" > "$tmp"
    mv "$tmp" "$PROMOTION_ID_FILE"
    echo "✓ Recorded full promotion $run_id for release $release_sha"
}
rollback_if_promoted() {
    local run_id="$1" promoted
    promoted=$(cat "$PROMOTION_ID_FILE" 2>/dev/null || true)
    if [ -z "$run_id" ] || [ "$promoted" != "$run_id" ]; then
        echo "No role promotion in this workflow run; skipping automatic rollback"
        return 0
    fi
    restore_previous yes
}
already_current() {
    local candidate_ref="$1" release_sha="$2" candidate_id config saved_config last_sha
    candidate_id=$(docker image inspect --format '{{.Id}}' "$candidate_ref" 2>/dev/null) || return 1
    last_sha=$(cat "$STATE/last-full-deploy-sha" 2>/dev/null || true)
    saved_config=$(cat "$STATE/runtime-config.sha256" 2>/dev/null || true)
    config=$(runtime_config 2>/dev/null) || return 1
    [ "$last_sha" = "$release_sha" ] && [ -n "$saved_config" ] && [ "$saved_config" = "$config" ] || return 1
    for name in sightline sightline-daily-ingest sightline-mcp; do
        [ "$(docker inspect --format '{{.State.Status}}|{{.State.Health.Status}}' "$name" 2>/dev/null || true)" = 'running|healthy' ] || return 1
        [ "$(role_image "$name" 2>/dev/null || true)" = "$candidate_id" ] || return 1
        [ "$(role_sha "$name" "$candidate_id")" = "$release_sha" ] || return 1
    done
    curl -sf http://127.0.0.1:5001/api/health | grep -q '"ok"' || return 1
    curl -sf http://127.0.0.1:8000/healthz >/dev/null || return 1
    echo "Full release $release_sha ($candidate_id) already serves healthy web + ingest + MCP; skipping duplicate container swap"
    return 0
}

case "${1:-}" in
  clean-images) [ "$#" = 2 ] || die "usage: $0 clean-images IMAGE_REF"; clean_images "$2" ;;
  capture) capture ;;
  already-current) [ "$#" = 3 ] || die "usage: $0 already-current IMAGE_REF RELEASE_SHA"; already_current "$2" "$3" ;;
  promote) [ "$#" = 3 ] || die "usage: $0 promote RELEASE_SHA RUN_ID"; [ -s "$PREVIOUS" ] || die "per-role rollback baseline missing before promotion"; promote "$2" "$3" ;;
  rollback-if-promoted) [ "$#" = 2 ] || die "usage: $0 rollback-if-promoted RUN_ID"; rollback_if_promoted "$2" ;;
  wait-healthy) [ "$#" = 2 ] || die "usage: $0 wait-healthy EXPECTED_WEB_SHA"; wait_roles_healthy "$2" || die "web, ingest, or MCP health timed out" ;;
  restore-previous) restore_previous no ;;
  rollback-previous) restore_previous yes ;;
  *) die "usage: $0 {capture|promote|restore-previous|rollback-previous}" ;;
esac
