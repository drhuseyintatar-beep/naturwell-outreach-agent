#!/usr/bin/env bash
set -euo pipefail

# Naturwell Outreach Agent — Production Go-Live Smoke Test
# Required environment variables:
#   BASE_URL       (e.g. https://outreach.naturwellhealthcare.com or http://127.0.0.1:8000)
#   API_KEY_ADMIN  (admin bearer API key)
#   API_KEY_VIEWER (viewer bearer API key)

if [[ -z "${BASE_URL:-}" || -z "${API_KEY_ADMIN:-}" || -z "${API_KEY_VIEWER:-}" ]]; then
  echo "ERROR: BASE_URL, API_KEY_ADMIN, and API_KEY_VIEWER environment variables are required." >&2
  exit 1
fi

BASE_URL="${BASE_URL%/}"
PASS_COUNT=0
FAIL_COUNT=0

pass() {
  echo "PASS: $1"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo "FAIL: $1" >&2
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

check_json_py() {
  local payload="$1"
  local expr="$2"
  python3 -c '
import json, sys
data = json.loads(sys.argv[1])
assert eval(sys.argv[2], {"__builtins__": {}}, {"data": data})
' "$payload" "$expr"
}

req_tmp="$(mktemp)"
trap 'rm -f "$req_tmp"' EXIT

# 1. GET /health -> 200 and test_mode == false
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" "${BASE_URL}/health")"
if [[ "$code" == "200" ]] && check_json_py "$(cat "$req_tmp")" "data.get('test_mode') is False"; then
  pass "GET /health -> 200 and test_mode == false"
else
  fail "GET /health -> expected 200 with test_mode=false, got HTTP ${code}"
fi

# 2. GET /health/readiness -> 200 and integrity == "ok" and table_count == 22
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" "${BASE_URL}/health/readiness")"
if [[ "$code" == "200" ]] && check_json_py "$(cat "$req_tmp")" "data.get('integrity') == 'ok' and data.get('table_count') == 22"; then
  pass "GET /health/readiness -> 200, integrity == ok, table_count == 22"
else
  fail "GET /health/readiness -> expected 200 with integrity=ok & table_count=22, got HTTP ${code}"
fi

# 3. GET /health/config (viewer key) -> 200 and require_human_approval == true
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" -H "Authorization: Bearer ${API_KEY_VIEWER}" "${BASE_URL}/health/config")"
if [[ "$code" == "200" ]] && check_json_py "$(cat "$req_tmp")" "data.get('configuration', {}).get('require_human_approval') is True"; then
  pass "GET /health/config -> 200 and require_human_approval == true"
else
  fail "GET /health/config -> expected 200 with require_human_approval=true, got HTTP ${code}"
fi

# 4. GET /ops/db-check (no auth headers) -> 401
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" "${BASE_URL}/ops/db-check")"
if [[ "$code" == "401" ]]; then
  pass "GET /ops/db-check (unauthenticated) -> 401"
else
  fail "GET /ops/db-check (unauthenticated) -> expected 401, got HTTP ${code}"
fi

# 5. GET /ops/db-check (fake unsigned Bearer token) -> 401
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" -H "Authorization: Bearer fake-admin-token" "${BASE_URL}/ops/db-check")"
if [[ "$code" == "401" ]]; then
  pass "GET /ops/db-check (fake-admin-token) -> 401"
else
  fail "GET /ops/db-check (fake-admin-token) -> expected 401, got HTTP ${code}"
fi

# 6. POST /ops/backup (viewer key) -> 403
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" -X POST -H "Authorization: Bearer ${API_KEY_VIEWER}" "${BASE_URL}/ops/backup")"
if [[ "$code" == "403" ]]; then
  pass "POST /ops/backup (viewer token) -> 403"
else
  fail "POST /ops/backup (viewer token) -> expected 403, got HTTP ${code}"
fi

# 7. POST /outreach/orchestrate/dry-run ({} body, admin key) -> 400 (CAMPAIGN_ID_REQUIRED)
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" -X POST -H "Content-Type: application/json" -H "Authorization: Bearer ${API_KEY_ADMIN}" -d '{}' "${BASE_URL}/outreach/orchestrate/dry-run")"
if [[ "$code" == "400" ]] && grep -q "CAMPAIGN_ID_REQUIRED" "$req_tmp"; then
  pass "POST /outreach/orchestrate/dry-run ({}) -> 400 CAMPAIGN_ID_REQUIRED"
else
  fail "POST /outreach/orchestrate/dry-run ({}) -> expected 400 CAMPAIGN_ID_REQUIRED, got HTTP ${code}"
fi

# 8. GET /outreach/review-queue (admin key) -> 200
code="$(curl -sS -o "$req_tmp" -w "%{http_code}" -H "Authorization: Bearer ${API_KEY_ADMIN}" "${BASE_URL}/outreach/review-queue")"
if [[ "$code" == "200" ]]; then
  pass "GET /outreach/review-queue (admin token) -> 200"
else
  fail "GET /outreach/review-queue (admin token) -> expected 200, got HTTP ${code}"
fi

echo "---"
echo "Summary: ${PASS_COUNT} passed, ${FAIL_COUNT} failed"
if [[ "$FAIL_COUNT" -ne 0 ]]; then
  exit 1
fi
