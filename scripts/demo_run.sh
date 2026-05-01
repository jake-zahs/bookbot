#!/usr/bin/env bash
# demo_run.sh — BookBot end-to-end demo runner
#
# Usage:
#   ./scripts/demo_run.sh [--skip-ci-wait] [--skip-inject]
#
# What it does:
#   1. Ensures AZURE_CLIENT_ID is set on the Container App Job
#   2. Waits for the latest CI build on main to go green (requires `gh` CLI)
#      Use --skip-ci-wait if gh CLI isn't installed (waits 8 min instead)
#   3. Injects a test task into Service Bus (skip with --skip-inject if tasks already queued)
#   4. Starts a new orchestrator execution
#   5. Tails logs until cycle_summary appears or 15 min timeout

set -uo pipefail

RG="rg-bookbot-prod"
JOB="caj-bookbot-prod-orchestrator"
UAMI_CLIENT_ID="bdc6b75b-9858-4cd3-9ff7-a2b7076bd7d5"
SKIP_CI_WAIT=false
SKIP_INJECT=false

for arg in "$@"; do
  case $arg in
    --skip-ci-wait) SKIP_CI_WAIT=true ;;
    --skip-inject)  SKIP_INJECT=true  ;;
  esac
done

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log()  { echo -e "${GREEN}[demo]${NC} $*"; }
warn() { echo -e "${YELLOW}[warn]${NC} $*"; }
err()  { echo -e "${RED}[fail]${NC} $*"; }

# ── Step 1: Ensure AZURE_CLIENT_ID is set ─────────────────────────────────────
log "Step 1: Ensuring AZURE_CLIENT_ID is set on the job..."
CURRENT_ID=$(az containerapp job show \
  -n "$JOB" -g "$RG" \
  --query "properties.template.containers[0].env[?name=='AZURE_CLIENT_ID'].value" \
  -o tsv 2>/dev/null || echo "")

if [ "$CURRENT_ID" = "$UAMI_CLIENT_ID" ]; then
  log "  AZURE_CLIENT_ID already set correctly ✓"
else
  warn "  AZURE_CLIENT_ID missing or wrong (got: '$CURRENT_ID') — setting now..."
  az containerapp job update \
    -n "$JOB" -g "$RG" \
    --set-env-vars "AZURE_CLIENT_ID=$UAMI_CLIENT_ID" \
    --output none
  log "  Set to $UAMI_CLIENT_ID ✓"
fi

# ── Step 2: Wait for CI ────────────────────────────────────────────────────────
if [ "$SKIP_CI_WAIT" = true ]; then
  warn "Step 2: --skip-ci-wait set — sleeping 8 min for CI to build image..."
  sleep 480
else
  log "Step 2: Waiting for latest CI run on main to complete..."
  if ! command -v gh &>/dev/null; then
    warn "  'gh' CLI not found — sleeping 8 min instead. Install with: winget install GitHub.cli"
    sleep 480
  else
    for i in $(seq 1 24); do
      STATUS=$(gh run list --branch main --workflow deploy.yml --limit 1 --json status -q '.[0].status' 2>/dev/null || echo "unknown")
      CONCLUSION=$(gh run list --branch main --workflow deploy.yml --limit 1 --json conclusion -q '.[0].conclusion' 2>/dev/null || echo "")
      log "  CI status: $STATUS / $CONCLUSION (check $i/24)"
      if [ "$STATUS" = "completed" ]; then
        if [ "$CONCLUSION" = "success" ]; then
          log "  CI is green ✓"
          break
        else
          err "  CI ended with: $CONCLUSION — check https://github.com/jhebert-forgepromo/bookbot/actions"
          exit 1
        fi
      fi
      sleep 30
    done
  fi
fi

# ── Step 3: Inject test task (optional) ───────────────────────────────────────
if [ "$SKIP_INJECT" = false ]; then
  log "Step 3: Injecting test task..."
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  REPO_ROOT="$(dirname "$SCRIPT_DIR")"

  # Activate venv if present
  if [ -f "$REPO_ROOT/.venv-wsl/bin/activate" ]; then
    source "$REPO_ROOT/.venv-wsl/bin/activate"
  elif [ -f "$REPO_ROOT/.venv/bin/activate" ]; then
    source "$REPO_ROOT/.venv/bin/activate"
  fi

  python "$SCRIPT_DIR/inject_test_task.py" \
    --doc-type invoice \
    --vendor "Acme Supplies" \
    --total 250.00 \
    --date "$(date +%Y-%m-%d)"
else
  warn "Step 3: --skip-inject set — using tasks already in queue"
fi

# ── Step 4: Start orchestrator ────────────────────────────────────────────────
log "Step 4: Starting orchestrator execution..."
EXEC_JSON=$(az containerapp job start -n "$JOB" -g "$RG")
EXEC_NAME=$(echo "$EXEC_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['name'])")
log "  Execution: $EXEC_NAME"

# ── Step 5: Tail logs ─────────────────────────────────────────────────────────
log "Step 5: Waiting 15s for replica to start, then tailing logs..."
sleep 15

log "=== LIVE LOGS (watching for: pg_connection_ready → task_received → task_routed_to_exception) ==="
echo ""

az containerapp job logs show \
  -n "$JOB" \
  -g "$RG" \
  --execution "$EXEC_NAME" \
  --container "$JOB" \
  --follow 2>&1 | while IFS= read -r line; do
    echo "$line"
    # Highlight key events
    if echo "$line" | grep -q "pg_connection_ready"; then
      echo -e "${GREEN}>>> POSTGRES CONNECTED ✓${NC}"
    elif echo "$line" | grep -q "task_received"; then
      echo -e "${GREEN}>>> TASK RECEIVED ✓${NC}"
    elif echo "$line" | grep -q "task_routed_to_exception"; then
      echo -e "${GREEN}>>> ROUTED TO EXCEPTION QUEUE ✓ — demo complete!${NC}"
    elif echo "$line" | grep -q "cycle_summary"; then
      echo -e "${YELLOW}>>> CYCLE COMPLETE — check pulled/exceptioned counts above${NC}"
    elif echo "$line" | grep -q "pg_connection_failed\|Unable to load the proper Managed Identity\|Handler failed"; then
      echo -e "${RED}>>> AUTH FAILURE — check AZURE_CLIENT_ID and UAMI assignment${NC}"
    fi
  done
