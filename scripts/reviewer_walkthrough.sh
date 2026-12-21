#!/bin/sh
# Reviewer walkthrough for directory programmes.
#
#   REVIEWER_KEY=sk_sl_... sh scripts/reviewer_walkthrough.sh
#
# Runs five read-only calls against production, prints PASS/FAIL per step and
# exits non-zero if any expected shape is missing. No dependencies beyond curl+python3.
set -eu

BASE_URL="${BASE_URL:-https://sightlinehumanitarian.com}"
KEY="${REVIEWER_KEY:?set REVIEWER_KEY (sk_sl_...)}"
fail=0

call() {
  # call <tool> <json-args> <outfile>
  curl -sS --max-time 60 "${BASE_URL}/mcp" \
    -H "Authorization: Bearer ${KEY}" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" \
    -o "$3"
}

check() {
  # check <label> <script> <arg...>
  label=$1
  shift
  if python3 "$@"; then
    echo "PASS  ${label}"
  else
    echo "FAIL  ${label}"
    fail=1
  fi
}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

echo "Sightline reviewer walkthrough → ${BASE_URL}/mcp"

# 1. tools/list
curl -sS --max-time 30 "${BASE_URL}/mcp" \
  -H "Authorization: Bearer ${KEY}" \
  -H 'Content-Type: application/json' -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' -o "$tmp/tools.json"
cat > "$tmp/c1.py" <<'PY'
import json, sys
tools = json.load(open(sys.argv[1]))["result"]["tools"]
names = {t["name"] for t in tools}
need = {"search_evidence", "get_country_brief", "build_sitrep_bundle", "check_sitrep_citations"}
print(f"      {len(tools)} tools; required present: {need <= names}")
sys.exit(0 if need <= names else 1)
PY
check "17-tool catalogue exposes the required tools" "$tmp/c1.py" "$tmp/tools.json"

# 2. evidence search with citations
call search_evidence '{"query":"cholera Sudan","limit":3}' "$tmp/search.json"
cat > "$tmp/c2.py" <<'PY'
import json, sys
p = json.loads(json.load(open(sys.argv[1]))["result"]["content"][0]["text"])
items = p.get("data") or []
urls = [i.get("url", "") for i in items]
ok = bool(items) and all(u.startswith("https://") for u in urls)
print(f"      {len(items)} passages, first url: {urls[0] if urls else 'none'}")
sys.exit(0 if ok else 1)
PY
check "evidence search returns cited passages" "$tmp/c2.py" "$tmp/search.json"

# 3. country brief with indicators
call get_country_brief '{"country":"SDN"}' "$tmp/brief.json"
cat > "$tmp/c3.py" <<'PY'
import json, sys
p = json.loads(json.load(open(sys.argv[1]))["result"]["content"][0]["text"])
b = (p.get("data") or [{}])[0]
ok = bool(b.get("country")) and (b.get("report_count") or 0) > 0
print(f"      {b.get('country')}: {b.get('report_count')} reports, {len(b.get('indicators') or [])} indicator rows")
sys.exit(0 if ok else 1)
PY
check "country brief carries reports and indicators" "$tmp/c3.py" "$tmp/brief.json"

# 4. funding/displacement with tiers
call get_funding_and_displacement '{"country_iso3":"UKR"}' "$tmp/ind.json"
cat > "$tmp/c4.py" <<'PY'
import json, sys
p = json.loads(json.load(open(sys.argv[1]))["result"]["content"][0]["text"])
rows = p.get("data") or []
tiers = {(r.get("source_tier") or r.get("tier")) for r in rows}
ok = bool(rows) and all(tiers)
print(f"      {len(rows)} rows, tiers: {sorted(t for t in tiers if t)}")
sys.exit(0 if ok else 1)
PY
check "displacement/funding rows are tier-labelled" "$tmp/c4.py" "$tmp/ind.json"

# 5. SITREP bundle pipeline
call build_sitrep_bundle '{"country_iso3":"SDN"}' "$tmp/bundle.json"
cat > "$tmp/c5.py" <<'PY'
import json, sys
p = json.loads(json.load(open(sys.argv[1]))["result"]["content"][0]["text"])
b = (p.get("data") or [{}])[0]
steps = [s.get("step") for s in b.get("pipeline") or []]
evidence = sum(len(v) for v in (b.get("evidence") or {}).values())
ok = (
    bool(steps)
    and evidence > 0
    and p.get("citation_required") is True
    and "coverage_gaps" in b
    and "external_context" in b
)
print(f"      steps: {steps}; evidence passages: {evidence}")
sys.exit(0 if ok else 1)
PY
check "SITREP bundle shows pipeline steps and cited evidence" "$tmp/c5.py" "$tmp/bundle.json"

echo
if [ "$fail" -eq 0 ]; then
  echo "All checks passed."
else
  echo "Some checks failed." >&2
fi
exit "$fail"
