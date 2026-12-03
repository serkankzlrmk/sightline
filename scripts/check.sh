#!/bin/bash
# ============================================================
# check.sh — local quality gate (same gates as CI, fast loop)
#
#   ./scripts/check.sh          # full: ruff + pytest + eslint + bundle build
#   ./scripts/check.sh --fast   # skip the frontend build (no JS/CSS changes)
#
# Run this before every commit. Pushing to `main` DEPLOYS to production
# (see docs/DEV_WORKFLOW.md) — a green check here is the precondition.
# ============================================================
set -euo pipefail

cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
FAST=0
[ "${1:-}" = "--fast" ] && FAST=1

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "ruff check"
$PY -m ruff check .

step "ruff format --check"
$PY -m ruff format --check .

step "pytest"
$PY -m pytest tests/ -q -p no:cacheprovider

if [ "$FAST" = "0" ]; then
    step "eslint (frontend)"
    npm run lint --silent

    step "frontend bundle"
    node scripts/build-frontend.js >/dev/null
    echo "bundle rebuilt (static/dist)"
else
    echo "--fast: skipping frontend lint/build"
fi

printf '\n\033[1;32m✓ all gates green\033[0m\n'
# Maintenance: run on the dev box or the runner, never inside the app container.
