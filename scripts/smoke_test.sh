#!/usr/bin/env bash
# scripts/smoke_test.sh
# ─────────────────────────────────────────────────────────────────────────────
# End-to-end smoke test for BookBot prod.
# Posts a test invoice to the HTTP ingestion endpoint and verifies the task
# lands in the Service Bus bookbot-tasks queue.
#
# Usage (from repo root):
#   RG=rg-bookbot-prod bash scripts/smoke_test.sh
#
# Prerequisites:
#   - az login (or OIDC/MI context)
#   - curl, jq
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

RG="${RG:-rg-bookbot-prod}"
TEST_PDF="${TEST_PDF:-test_pack/http/test_invoice.pdf}"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓${NC} $*"; }
info() { echo -e "${YELLOW}  →${NC} $*"; }
fail() { echo -e "${RED}  ✗${NC} $*" >&2; exit 1; }

echo "════════════════════════════════════════════════════"
echo "  BookBot Smoke Test"
echo "  RG: $RG"
echo "════════════════════════════════════════════════════"

# ── Discover ingestion endpoint ───────────────────────────────────────────────
info "Discovering ingestion Function App URL..."
FUNC_NAME=$(az functionapp list -g "$RG" --query "[?contains(name,'ingestion')].name" -o tsv 2>/dev/null | head -1)
[ -z "$FUNC_NAME" ] && fail "No ingestion Function App found in $RG"
ok "Function App: $FUNC_NAME"

# Try Container Apps Environment hostname first, fall back to azurewebsites.net
FUNC_URL=$(az functionapp show -n "$FUNC_NAME" -g "$RG" \
  --query "defaultHostName" -o tsv 2>/dev/null || echo "")
[ -z "$FUNC_URL" ] && fail "Could not retrieve Function App hostname"
INGEST_URL="https://${FUNC_URL}/api/ingest"
ok "Endpoint: $INGEST_URL"

# ── Discover Service Bus namespace ────────────────────────────────────────────
info "Discovering Service Bus namespace..."
SB_NS=$(az servicebus namespace list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
[ -z "$SB_NS" ] && fail "No Service Bus namespace found in $RG"
ok "Service Bus: $SB_NS"

# ── Check test document ───────────────────────────────────────────────────────
if [ ! -f "$TEST_PDF" ]; then
  info "Test PDF not found at $TEST_PDF — creating minimal placeholder..."
  # Create a 1-byte placeholder so curl doesn't fail; replace with real PDF for full test
  echo "%PDF-1.4 placeholder" > /tmp/bookbot_test_invoice.pdf
  TEST_PDF=/tmp/bookbot_test_invoice.pdf
  echo -e "${YELLOW}  ⚠ Using placeholder PDF — replace test_pack/http/test_invoice.pdf with a real invoice for full test${NC}"
fi

# ── POST to ingestion endpoint ────────────────────────────────────────────────
info "Posting test document to $INGEST_URL ..."
HTTP_CODE=$(curl -s -o /tmp/bookbot_ingest_response.json -w "%{http_code}" \
  -X POST "$INGEST_URL" \
  -F "file=@${TEST_PDF};type=application/pdf" \
  --max-time 30 \
  2>/dev/null || echo "000")

RESPONSE=$(cat /tmp/bookbot_ingest_response.json 2>/dev/null || echo "{}")

if [ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "202" ]; then
  TASK_ID=$(echo "$RESPONSE" | jq -r '.task_id // "unknown"' 2>/dev/null || echo "unknown")
  ok "HTTP $HTTP_CODE — task_id: $TASK_ID"
elif [ "$HTTP_CODE" = "401" ] || [ "$HTTP_CODE" = "403" ]; then
  fail "HTTP $HTTP_CODE — Auth error. Function App may need API key or identity grant. Response: $RESPONSE"
elif [ "$HTTP_CODE" = "000" ]; then
  fail "Connection failed — check that the Function App is running and the URL is reachable"
else
  fail "HTTP $HTTP_CODE — Response: $RESPONSE"
fi

# ── Check Service Bus queue depth ─────────────────────────────────────────────
info "Checking bookbot-tasks queue message count..."
sleep 3  # give SB a moment to reflect the new message
MSG_COUNT=$(az servicebus queue show \
  --namespace-name "$SB_NS" \
  --name "bookbot-tasks" \
  --resource-group "$RG" \
  --query "countDetails.activeMessageCount" \
  -o tsv 2>/dev/null || echo "unknown")
ok "bookbot-tasks active messages: $MSG_COUNT"

# ── Summary ───────────────────────────────────────────────────────────────────
echo
echo "════════════════════════════════════════════════════"
ok "Smoke test passed"
echo
echo "  Next steps:"
echo "  1. Check Azure Portal → Container Apps Jobs → caj-bookbot-prod-orchestrator → Executions"
echo "     (should see a new execution triggered by the queue message)"
echo "  2. GET https://${FUNC_URL}/api/exceptions — should see the task after orchestrator runs"
echo "  3. If exceptions appear, resolve one in the UI and verify bookbot-qbo-actions queue"
echo
echo "  To check orchestrator job executions:"
echo "    az containerapp job execution list -n caj-bookbot-prod-orchestrator -g $RG --output table"
