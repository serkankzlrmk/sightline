#!/bin/bash
# ============================================================
# cleanup-env-copies.sh — remove stale .env copies from the host
#
# OPERATOR-RUN CLEANUP — NOT part of the deploy path. This script is
# NOT invoked by deploy.yml, NOT installed by setup-crons-docker.sh and
# NOT run by CI. Run it deliberately, by hand, from a repo checkout
# (A03/B14: secret hygiene):
#
#   sudo bash deploy/cleanup-env-copies.sh                  # dry-run (default)
#   sudo bash deploy/cleanup-env-copies.sh --delete --force # actually delete
#
# Why: /opt/reliefagent/data accumulated historical `.env*` copies (some
# world-readable) next to the live `.env`. The live file is the ONLY
# source of truth for the running containers; the copies are a secret
# exposure liability and must not linger or be picked up by scripts that
# glob `.env*`. Rotate any secrets those copies contained as part of the
# incident response (see docs/SRE_RUNBOOK.md) — deletion does not undo a
# leak.
#
# Safety contract:
#   * dry-run by default — nothing is ever deleted without --delete
#   * deletion requires BOTH --delete and --force (two explicit flags)
#   * before deleting, the latest backup manifest
#     (/opt/reliefagent/backups/latest.json) must exist, be readable,
#     parse, have status "ok" or "warn" and be fresher than 24 h.
#     --force overrides ONLY the 24 h freshness window (e.g. the nightly
#     cron did not run); it never overrides a missing, unreadable,
#     malformed or failed manifest.
#   * the live /opt/reliefagent/data/.env is never listed and never deleted
#   * symlinks and non-regular files are reported and skipped, never followed
#   * every action is printed; unsafe conditions exit 1
#
# Manifest parsing uses the host's python3 (`python3 -c`, stdlib json) —
# there is no jq dependency on the production host.
#
# Exit codes:
#   0 = ok (dry-run listing, nothing to do, or successful deletion)
#   1 = unsafe condition / error (missing dir, no usable backup, ...)
#   2 = usage error
# ============================================================

set -euo pipefail

DATA_DIR="/opt/reliefagent/data"
LIVE_ENV="$DATA_DIR/.env"
BACKUP_MANIFEST="/opt/reliefagent/backups/latest.json"
MAX_MANIFEST_AGE_HOURS=24

DELETE=0
FORCE=0

usage() {
    cat << 'USAGE'
Usage: sudo bash deploy/cleanup-env-copies.sh [--delete] [--force]

  (no flags)   Dry-run: list the stale /opt/reliefagent/data/.env* copies
               (the live .env is excluded) and show the backup-manifest state.
               Nothing is deleted.
  --delete     Enable delete mode. Requires --force; otherwise exits 1.
  --force      Confirm permanent deletion. Also overrides ONLY the 24 h
               manifest freshness window — never a missing/failed manifest.
  -h, --help   Show this help.

This is an operator-run cleanup (A03/B14). It is NOT part of deploy.
USAGE
}

# ── Parse arguments ────────────────────────────────────────────
while [ "$#" -gt 0 ]; do
    case "$1" in
        --delete) DELETE=1 ;;
        --force) FORCE=1 ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [ ! -d "$DATA_DIR" ]; then
    echo "ERROR: data directory not found: $DATA_DIR" >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required to validate the backup manifest (not found in PATH)" >&2
    exit 1
fi

# ── Collect candidates: .env* except the live .env ─────────────
CANDIDATES=()
for candidate in "$DATA_DIR"/.env*; do
    # Without matches the glob stays literal; ignore it.
    [ -e "$candidate" ] || [ -L "$candidate" ] || continue
    # Never touch the live env file.
    if [ "$candidate" = "$LIVE_ENV" ]; then
        continue
    fi
    CANDIDATES+=("$candidate")
done

# ── Backup-manifest gate ───────────────────────────────────────
# Sets MANIFEST_RC and (when parseable) MANIFEST_STATUS / MANIFEST_AGE_HOURS /
# MANIFEST_FINISHED_AT. RC: 0 fresh+ok/warn, 3 missing, 4 invalid, 5 failed,
# 6 stale. Parsing is done by python3; no jq on the host.
read_manifest_state() {
    MANIFEST_STATUS=""
    MANIFEST_AGE_HOURS=""
    MANIFEST_FINISHED_AT=""
    MANIFEST_RC=0
    MANIFEST_INFO=""
    set +e
    MANIFEST_INFO=$(python3 -c '
import datetime as dt
import json
import sys

path = sys.argv[1]
max_age_hours = float(sys.argv[2])
try:
    with open(path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except FileNotFoundError:
    sys.exit(3)
except (OSError, ValueError):
    sys.exit(4)

status = str(manifest.get("status", "")).lower()
finished_at = manifest.get("finished_at")
if not isinstance(finished_at, str) or not finished_at:
    sys.exit(4)
try:
    finished = dt.datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
except ValueError:
    sys.exit(4)
if finished.tzinfo is None:
    finished = finished.replace(tzinfo=dt.timezone.utc)
age_hours = (dt.datetime.now(dt.timezone.utc) - finished).total_seconds() / 3600.0

print("%s|%.2f|%s" % (status, age_hours, finished_at))
if status not in ("ok", "warn"):
    sys.exit(5)
if age_hours >= max_age_hours:
    sys.exit(6)
sys.exit(0)
' "$BACKUP_MANIFEST" "$MAX_MANIFEST_AGE_HOURS" 2>/dev/null)
    MANIFEST_RC=$?
    set -e
    if [ "$MANIFEST_RC" -eq 0 ] || [ "$MANIFEST_RC" -eq 5 ] || [ "$MANIFEST_RC" -eq 6 ]; then
        IFS='|' read -r MANIFEST_STATUS MANIFEST_AGE_HOURS MANIFEST_FINISHED_AT <<< "$MANIFEST_INFO"
    fi
    return 0
}

describe_manifest() {
    read_manifest_state
    case "$MANIFEST_RC" in
        0) echo "Backup manifest: OK (status=$MANIFEST_STATUS, finished_at=$MANIFEST_FINISHED_AT, age=${MANIFEST_AGE_HOURS}h)" ;;
        3) echo "Backup manifest: MISSING ($BACKUP_MANIFEST)" ;;
        4) echo "Backup manifest: INVALID or unreadable ($BACKUP_MANIFEST)" ;;
        5) echo "Backup manifest: FAILED/UNSAFE (status=$MANIFEST_STATUS, finished_at=$MANIFEST_FINISHED_AT)" ;;
        6) echo "Backup manifest: STALE (age=${MANIFEST_AGE_HOURS}h >= ${MAX_MANIFEST_AGE_HOURS}h, status=$MANIFEST_STATUS)" ;;
        *) echo "Backup manifest: could not be evaluated (parser exit $MANIFEST_RC)" ;;
    esac
}

# ── Listing ────────────────────────────────────────────────────
list_candidates() {
    if [ "${#CANDIDATES[@]}" -eq 0 ]; then
        echo "No stale .env copies found under $DATA_DIR (the live .env is excluded)."
        return 0
    fi
    echo "Stale .env copies under $DATA_DIR (the live .env is never touched):"
    local file mode size mtime
    for file in "${CANDIDATES[@]}"; do
        if [ -L "$file" ]; then
            echo "  SKIP (symlink, never followed): $file"
            continue
        fi
        if [ ! -f "$file" ]; then
            echo "  SKIP (not a regular file): $file"
            continue
        fi
        mode=$(stat -c '%a' "$file" 2>/dev/null || echo "?")
        size=$(stat -c '%s' "$file" 2>/dev/null || echo "?")
        mtime=$(stat -c '%y' "$file" 2>/dev/null | cut -d. -f1 || echo "?")
        echo "  - $file (mode $mode, $size bytes, mtime $mtime)"
    done
}

# ── Deletion ───────────────────────────────────────────────────
delete_candidates() {
    local file removed=0 skipped=0
    for file in "${CANDIDATES[@]}"; do
        # Belt-and-braces: the live env file must survive regardless of
        # how the candidate list was built.
        if [ "$file" = "$LIVE_ENV" ]; then
            echo "  REFUSE (live env file is never deleted): $file"
            skipped=$((skipped + 1))
            continue
        fi
        if [ -L "$file" ] || [ ! -f "$file" ]; then
            echo "  SKIP (symlink/non-regular, never touched): $file"
            skipped=$((skipped + 1))
            continue
        fi
        rm -f -- "$file"
        echo "  DELETED: $file"
        removed=$((removed + 1))
    done
    echo "Removed $removed stale .env file(s); skipped $skipped."
}

# ── Dry-run (default) ──────────────────────────────────────────
if [ "$DELETE" -eq 0 ]; then
    echo "DRY-RUN (default): no files will be deleted."
    echo "Data dir: $DATA_DIR"
    list_candidates
    echo ""
    describe_manifest
    echo ""
    if [ "${#CANDIDATES[@]}" -gt 0 ]; then
        echo "Nothing was deleted. To remove the files listed above:"
        echo "  sudo bash deploy/cleanup-env-copies.sh --delete --force"
    fi
    exit 0
fi

# ── Destructive mode: --delete requires --force ────────────────
if [ "$FORCE" -eq 0 ]; then
    echo "DRY-RUN: --delete alone never deletes anything (--force is required)."
    list_candidates
    echo ""
    echo "ERROR: refusing to delete without --force (destructive mode needs both flags)." >&2
    echo "       Nothing was deleted. Re-run with: --delete --force" >&2
    exit 1
fi

# ── Destructive mode: require a verified, fresh backup manifest ─
echo "DELETE MODE: stale .env copies will be removed permanently."
describe_manifest

case "$MANIFEST_RC" in
    0)
        ;;
    3|4)
        echo "ERROR: unsafe to delete — a successful backup manifest is required, but none is usable." >&2
        echo "       Run the backup first: sudo /opt/reliefagent/current/deploy/backup.sh" >&2
        echo "       Manifest path: $BACKUP_MANIFEST" >&2
        exit 1
        ;;
    5)
        echo "ERROR: unsafe to delete — the latest backup run did not succeed (status=$MANIFEST_STATUS)." >&2
        echo "       Fix the backup first; --force does NOT override a failed backup." >&2
        exit 1
        ;;
    6)
        echo "WARNING: backup manifest is stale (age ${MANIFEST_AGE_HOURS}h >= ${MAX_MANIFEST_AGE_HOURS}h)." >&2
        echo "         Continuing because --force was given; a fresh backup is strongly recommended." >&2
        ;;
    *)
        echo "ERROR: unsafe to delete — could not evaluate the backup manifest (parser exit $MANIFEST_RC)." >&2
        exit 1
        ;;
esac

if [ "${#CANDIDATES[@]}" -eq 0 ]; then
    echo "No stale .env copies to delete. Nothing to do."
    exit 0
fi

echo ""
list_candidates
echo ""
delete_candidates
echo ""
echo "Done. Live env file untouched: $LIVE_ENV"
