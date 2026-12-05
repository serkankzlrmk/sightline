#!/bin/bash
# ============================================================
# backup.sh — Daily backup entry point for Sightline (Docker deployment)
#
# The real implementation is scripts/backup_run.py. This wrapper exists so the
# host cron path (/opt/reliefagent/current/deploy/backup.sh) and the historical
# operator commands keep working unchanged.
#
# The backup runs on the HOST as root (it reads the live Docker volumes) and
# writes checksummed artifacts + manifest_<run_id>.json + latest.json under
# /opt/reliefagent/backups. See docs/SRE_RUNBOOK.md and
# audit/A03/REMEDIATION_DESIGN.md for the contract.
#
# Installed by deploy/setup-crons-docker.sh:
#   0 3 * * * root /opt/reliefagent/current/deploy/backup.sh \
#       >> /var/log/reliefagent/backup.log 2>&1
# ============================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${BACKUP_PYTHON:-python3}"

if [ -f "$SCRIPT_DIR/backup_run.py" ]; then
    RUNNER="$SCRIPT_DIR/backup_run.py"
elif [ -f "$SCRIPT_DIR/../scripts/backup_run.py" ]; then
    RUNNER="$SCRIPT_DIR/../scripts/backup_run.py"
else
    echo "backup.sh: cannot locate backup_run.py next to $SCRIPT_DIR" >&2
    exit 2
fi

exec "$PYTHON_BIN" "$RUNNER" "$@"
