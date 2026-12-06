#!/usr/bin/env bash
# A00 Real Docker Active-Download Continuity Rehearsal (disposable Linux host / CI).
# Proves that `deploy/web_release.sh` promotion and `deploy/rollback.sh --role web`
# leave a live `sightline-daily-ingest` container running (same ID, 0 restarts)
# while a multi-page SQLite download completes all unique records with 0 duplicates.
set -euo pipefail

RELEASE_ROOT="/tmp/a00-docker-drill"
export SIGHTLINE_RELEASE_ROOT="$RELEASE_ROOT"
SHA_A="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SHA_B="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
TOTAL_PAGES=20

cleanup() {
    docker rm -f sightline sightline-daily-ingest sightline-mcp >/dev/null 2>&1 || true
    docker network rm current_default >/dev/null 2>&1 || true
    docker volume rm reliefweb_db chroma_data output_data mcp_state mcp_cache npm_cache >/dev/null 2>&1 || true
    rm -rf "$RELEASE_ROOT" /tmp/a00-drill-ctx
}
if [[ "${1:-}" == --verify-cleanup && "${DRILL_RUNNER_ENV:-}" != github-hosted ]]; then
    echo "Cleanup drill requires a disposable GitHub-hosted runner." >&2
    exit 1
fi
trap cleanup EXIT
cleanup

echo "=== 1. Prepare disposable release root, volumes, and network ==="
mkdir -p "$RELEASE_ROOT/data" "$RELEASE_ROOT/current/static" "$RELEASE_ROOT/current/proposal" "$RELEASE_ROOT/release-state"
printf 'DRILL_MODE=1\n' > "$RELEASE_ROOT/data/.env"
printf '{"type":"service_account"}\n' > "$RELEASE_ROOT/data/firebase-service-account.json"
printf 'window.FIREBASE_CONFIG = {};\n' > "$RELEASE_ROOT/current/static/firebase-config.js"
git -C "$RELEASE_ROOT/current/proposal" init -q
git -C "$RELEASE_ROOT/current/proposal" config user.email "drill@sightline.local"
git -C "$RELEASE_ROOT/current/proposal" config user.name "Sightline Drill"
printf 'proposal stub\n' > "$RELEASE_ROOT/current/proposal/README.md"
git -C "$RELEASE_ROOT/current/proposal" add README.md
git -C "$RELEASE_ROOT/current/proposal" commit -q -m "init proposal stub"

PROPOSAL_SHA=$(git -C "$RELEASE_ROOT/current/proposal" rev-parse HEAD)
{
    sha256sum "$RELEASE_ROOT/data/.env" "$RELEASE_ROOT/data/firebase-service-account.json" "$RELEASE_ROOT/current/static/firebase-config.js"
    printf 'proposal=%s\n' "$PROPOSAL_SHA"
} | sha256sum | cut -d ' ' -f1 > "$RELEASE_ROOT/release-state/runtime-config.sha256"
printf 'full-drill-baseline-1\n' > "$RELEASE_ROOT/release-state/full-deploy-id"

docker network create current_default >/dev/null
for vol in reliefweb_db chroma_data output_data mcp_state mcp_cache npm_cache; do
    docker volume create "$vol" >/dev/null
done

echo "=== 2. Build disposable real Docker images (SHA_A and SHA_B) ==="
mkdir -p /tmp/a00-drill-ctx
cat <<'PY' > /tmp/a00-drill-ctx/web_stub.py
import http.server, json, os

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/health":
            body = json.dumps({"status": "ok", "release": os.environ.get("RELEASE_SHA", "unknown")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def log_message(self, *args):
        pass

http.server.HTTPServer(("0.0.0.0", 5001), Handler).serve_forever()
PY

cat <<'PY' > /tmp/a00-drill-ctx/ingest_stub.py
import os, sqlite3, time
from pathlib import Path

db = Path("/app/data/drill_ingest.db")
total = int(os.environ.get("DRILL_PAGES", "20"))
conn = sqlite3.connect(db)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("CREATE TABLE IF NOT EXISTS pages (page_id INTEGER PRIMARY KEY, written_at REAL)")
conn.commit()
Path("/tmp/ingest-healthy").write_text("ok\n")

for page in range(1, total + 1):
    conn.execute("INSERT OR IGNORE INTO pages (page_id, written_at) VALUES (?, ?)", (page, time.time()))
    conn.commit()
    time.sleep(0.8)

Path("/app/data/ingest_done").write_text(f"{total}\n")
while True:
    time.sleep(5)
PY

mkdir -p /tmp/a00-drill-ctx/scripts
cat <<'PREFLIGHT' > /tmp/a00-drill-ctx/scripts/preflight_deploy.py
import os, sys
for required in ("/app/data", "/app/firebase-service-account.json", "/app/static/firebase-config.js", "/app/proposal"):
    assert os.path.exists(required), f"missing mount: {required}"
print("drill preflight OK")
sys.exit(0)
PREFLIGHT

cat <<'DOCKER' > /tmp/a00-drill-ctx/Dockerfile
FROM python:3.12-slim
WORKDIR /app
ARG DRILL_VERSION=a
COPY web_stub.py ingest_stub.py /app/
COPY scripts/preflight_deploy.py /app/scripts/preflight_deploy.py
RUN printf '%s\n' "$DRILL_VERSION" > /app/drill_version.txt
HEALTHCHECK --interval=2s --timeout=2s --start-period=1s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5001/api/health', timeout=2)" || exit 1
CMD ["python", "/app/web_stub.py"]
DOCKER

docker build -q --build-arg DRILL_VERSION=a --label "org.opencontainers.image.revision=$SHA_A" -t sightline-drill:sha-a /tmp/a00-drill-ctx >/dev/null
docker build -q --build-arg DRILL_VERSION=b --label "org.opencontainers.image.revision=$SHA_B" -t sightline-drill:sha-b /tmp/a00-drill-ctx >/dev/null

echo "=== 3. Start baseline web (SHA_A) and live multi-page ingest container ==="
docker run -d --name sightline \
  --network current_default --network-alias app \
  --env-file "$RELEASE_ROOT/data/.env" \
  -e RELEASE_SHA="$SHA_A" \
  -v reliefweb_db:/app/data \
  -v chroma_data:/app/reliefweb_chroma \
  -v output_data:/app/output \
  -v mcp_state:/app/mcpdata \
  -v mcp_cache:/tmp/uv-cache \
  -v npm_cache:/tmp/npm-cache \
  -v "$RELEASE_ROOT/data/firebase-service-account.json":/app/firebase-service-account.json:ro \
  -v "$RELEASE_ROOT/current/static/firebase-config.js":/app/static/firebase-config.js:ro \
  -v "$RELEASE_ROOT/current/proposal":/app/proposal:ro \
  -p 127.0.0.1:5001:5001 \
  sightline-drill:sha-a >/dev/null

docker run -d --name sightline-daily-ingest \
  --network current_default \
  --env-file "$RELEASE_ROOT/data/.env" \
  -e DRILL_PAGES="$TOTAL_PAGES" \
  -v reliefweb_db:/app/data \
  --health-cmd 'test -f /tmp/ingest-healthy' \
  --health-interval 2s --health-timeout 2s --health-start-period 1s --health-retries 5 \
  sightline-drill:sha-a python /app/ingest_stub.py >/dev/null

for i in $(seq 1 20); do
    w_h=$(docker inspect --format '{{.State.Health.Status}}' sightline 2>/dev/null || echo starting)
    i_h=$(docker inspect --format '{{.State.Health.Status}}' sightline-daily-ingest 2>/dev/null || echo starting)
    [ "$w_h" = "healthy" ] && [ "$i_h" = "healthy" ] && break
    sleep 1
done
[ "$w_h" = "healthy" ] && [ "$i_h" = "healthy" ] || { echo "Baseline failed to become healthy ($w_h / $i_h)"; exit 1; }

INGEST_ID_BEFORE=$(docker inspect --format '{{.Id}}' sightline-daily-ingest)
INGEST_RESTARTS_BEFORE=$(docker inspect --format '{{.RestartCount}}' sightline-daily-ingest)
echo "Baseline healthy. ingest_id=$INGEST_ID_BEFORE restarts=$INGEST_RESTARTS_BEFORE"
curl -sf http://127.0.0.1:5001/api/health; echo ""

echo "=== 4. Promote web SHA_A -> SHA_B while ingest is actively downloading ==="
bash deploy/web_release.sh sightline-drill:sha-b "$SHA_B" "$SHA_A" "drill-run-1"
HEALTH_AFTER_PROMOTE=$(curl -sf http://127.0.0.1:5001/api/health)
echo "After promote: $HEALTH_AFTER_PROMOTE"
printf '%s' "$HEALTH_AFTER_PROMOTE" | grep -q "\"release\": *\"$SHA_B\""
INGEST_ID_MID=$(docker inspect --format '{{.Id}}' sightline-daily-ingest)
INGEST_RESTARTS_MID=$(docker inspect --format '{{.RestartCount}}' sightline-daily-ingest)
[ "$INGEST_ID_MID" = "$INGEST_ID_BEFORE" ] || { echo "FAIL: ingest container ID changed on promote!"; exit 1; }
[ "$INGEST_RESTARTS_MID" = "0" ] || { echo "FAIL: ingest restarted on promote ($INGEST_RESTARTS_MID)!"; exit 1; }

# Wait for promoted web container's Docker healthcheck to turn healthy before rollback
for i in $(seq 1 20); do
    w_h=$(docker inspect --format '{{.State.Health.Status}}' sightline 2>/dev/null || echo starting)
    [ "$w_h" = "healthy" ] && break
    sleep 1
done

echo "=== 5. Roll back web SHA_B -> SHA_A while ingest is still running ==="
bash deploy/rollback.sh --role web
HEALTH_AFTER_ROLLBACK=$(curl -sf http://127.0.0.1:5001/api/health)
echo "After rollback: $HEALTH_AFTER_ROLLBACK"
printf '%s' "$HEALTH_AFTER_ROLLBACK" | grep -q "\"release\": *\"$SHA_A\""
INGEST_ID_AFTER=$(docker inspect --format '{{.Id}}' sightline-daily-ingest)
INGEST_RESTARTS_AFTER=$(docker inspect --format '{{.RestartCount}}' sightline-daily-ingest)
[ "$INGEST_ID_AFTER" = "$INGEST_ID_BEFORE" ] || { echo "FAIL: ingest container ID changed on rollback!"; exit 1; }
[ "$INGEST_RESTARTS_AFTER" = "0" ] || { echo "FAIL: ingest restarted on rollback ($INGEST_RESTARTS_AFTER)!"; exit 1; }

echo "=== 6. Wait for 20-page synthetic download to finish and verify 20/20 unique rows ==="
for i in $(seq 1 40); do
    if docker exec sightline-daily-ingest test -f /app/data/ingest_done 2>/dev/null; then
        break
    fi
    sleep 1
done
docker exec sightline-daily-ingest python -c '
import sqlite3
conn = sqlite3.connect("/app/data/drill_ingest.db")
total, uniq, mn, mx = conn.execute("SELECT COUNT(*), COUNT(DISTINCT page_id), MIN(page_id), MAX(page_id) FROM pages").fetchone()
print(f"DB verification: total={total} unique={uniq} min={mn} max={mx}")
assert total == 20 and uniq == 20 and mn == 1 and mx == 20, (total, uniq, mn, mx)
'
echo "PASS: Real Docker active-download continuity rehearsal succeeded (ingest_id unchanged, restarts=0, 20/20 unique pages)."

if [[ "${1:-}" == --verify-cleanup ]]; then
    echo "=== 7. Retain a mixed rollback set if the next pre-deploy backup aborts ==="
    repo=ghcr.io/serkankzlrmk/sightline
    role_image="$repo:drill-saved-data-roles"
    docker build --quiet -t "$role_image" - <<'DOCKER'
FROM sightline-drill:sha-a
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
RUN printf 'while true; do sleep 5; done\n' > /app/scripts/daily_scheduler.sh
RUN printf 'import http.server\nhttp.server.HTTPServer(("0.0.0.0", 8000), http.server.SimpleHTTPRequestHandler).serve_forever()\n' > /app/mcp_server.py && touch /app/healthz
DOCKER
    for tag in drill-candidate drill-obsolete; do
        printf 'FROM scratch\nLABEL drill=%s\n' "$tag" | docker build --quiet -t "$repo:$tag" -
    done
    docker tag sightline-drill:sha-a "$repo:drill-current"
    docker tag sightline-drill:sha-b "$repo:drill-web-previous"
    docker run -d --name sightline-mcp \
      --network current_default \
      -e RELEASE_SHA="$SHA_A" \
      --health-cmd 'true' --health-interval 1s --health-timeout 2s --health-start-period 0s --health-retries 2 \
      sightline-drill:sha-a sleep infinity >/dev/null
    for i in $(seq 1 15); do
        m_h=$(docker inspect --format '{{.State.Health.Status}}' sightline-mcp 2>/dev/null || echo starting)
        [ "$m_h" = "healthy" ] && break
        sleep 1
    done
    [ "$m_h" = "healthy" ] || { echo "sightline-mcp stub failed to become healthy ($m_h)" >&2; exit 1; }
    helper=deploy/full_role_release.sh
    bash "$helper" capture
    bash "$helper" promote "$SHA_A" drill-current
    role_id=$(docker image inspect --format '{{.Id}}' "$role_image")
    web_id=$(docker image inspect --format '{{.Id}}' sightline-drill:sha-b)
    state="$RELEASE_ROOT/release-state"
    printf 'web_image=%s\nweb_sha=%s\ningest_image=%s\ningest_sha=%s\nmcp_image=%s\nmcp_sha=%s\nconfig_version=%s\n' \
        "$web_id" "$SHA_B" "$role_id" "$SHA_A" "$role_id" "$SHA_A" "$(cat "$state/runtime-config.sha256")" > "$state/full-previous.env"
    before=$(sha256sum "$state/full-previous.env")
    bash "$helper" clean-images "$repo:drill-candidate"
    if docker image inspect "$repo:drill-obsolete" >/dev/null 2>&1; then
        echo "Obsolete tag survived cleanup" >&2
        exit 1
    fi
    for tag in drill-candidate drill-current drill-web-previous drill-saved-data-roles; do
        docker image inspect "$repo:$tag" >/dev/null
    done
    # A rejected backup exits the workflow at this point, before capture or swap.
    [ "$(sha256sum "$state/full-previous.env")" = "$before" ]
    install -m 755 "$helper" "$RELEASE_ROOT/full_role_release.sh"
    bash deploy/rollback.sh
    [ "$(docker inspect --format '{{.Image}}' sightline)" = "$web_id" ]
    for role in sightline-daily-ingest sightline-mcp; do
        [ "$(docker inspect --format '{{.Image}}' "$role")" = "$role_id" ]
    done
    echo "PASS: cleanup preserved the candidate and all rollback images; the operator rollback passed health checks."
fi
