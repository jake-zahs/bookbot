#!/usr/bin/env bash
# scripts/azure_resume.sh
# ─────────────────────────────────────────────────────────────────────────────
# Bring BookBot back online after azure_pause.sh.
#
# Event-driven architecture note
# ──────────────────────────────
# The orchestrator Container Apps Job uses a KEDA Service Bus scaler — it
# wakes automatically the moment a document arrives.  This script only needs
# to:
#   1. Start PostgreSQL (the orchestrator waits for it on its own cold-start
#      path, so this is just a head-start — not strictly required).
#   2. Re-enable and start the Azure Function Apps (ingestion triggers).
#
# You can skip this script entirely and simply upload a document.
# The ingestion Function will enqueue to Service Bus, KEDA will fire the
# Job, and the Job will call the Postgres Management API to start the server
# itself.  The only difference is ~3 min extra cold-start latency.
#
# Usage:
#   ./azure_resume.sh                # dry-run; prints plan
#   ./azure_resume.sh --confirm      # actually executes
#
# Required env vars:
#   BOOKBOT_RG   resource group name (default: rg-forgepromo-prod)
#
# Requires: az CLI logged in.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

RG="${BOOKBOT_RG:-rg-forgepromo-prod}"
DRY_RUN=true

for arg in "$@"; do
  case "$arg" in
    --confirm) DRY_RUN=false ;;
    --rg=*) RG="${arg#*=}" ;;
    -h|--help)
      grep '^#' "$0" | head -40
      exit 0
      ;;
  esac
done

run() {
  if $DRY_RUN; then
    echo "  [dry-run] $*"
  else
    echo "  + $*"
    eval "$@"
  fi
}

echo "══════════════════════════════════════════════════════════"
echo "BookBot Azure resume (event-driven mode)"
echo "  RG:   $RG"
echo "  Mode: $($DRY_RUN && echo 'DRY-RUN (re-run with --confirm)' || echo 'LIVE')"
echo "══════════════════════════════════════════════════════════"

if ! az account show > /dev/null 2>&1; then
  echo "ERROR: not logged into az. Run: az login" >&2
  exit 1
fi

# 1. Function Apps — re-enable (restores ingestion triggers)
echo
echo "[1/2] Function Apps — re-enable"
FUNC_APPS=$(az functionapp list -g "$RG" --query '[].name' -o tsv || true)
if [ -z "$FUNC_APPS" ]; then
  echo "  (no function apps found)"
fi
for app in $FUNC_APPS; do
  echo "  Function App: $app"
  run "az functionapp config appsettings set -g '$RG' -n '$app' \
    --settings BOOKBOT_ENABLED=true > /dev/null"
  run "az functionapp start -g '$RG' -n '$app' > /dev/null"
done

# 2. PostgreSQL — start (head-start; orchestrator will also call this on
#    first job execution via the Management API)
echo
echo "[2/2] PostgreSQL Flexible Servers — start"
PG_SERVERS=$(az postgres flexible-server list -g "$RG" --query '[].name' -o tsv || true)
if [ -z "$PG_SERVERS" ]; then
  echo "  (no flexible servers found)"
fi
for pg in $PG_SERVERS; do
  STATE=$(az postgres flexible-server show -g "$RG" -n "$pg" --query state -o tsv 2>/dev/null || echo "Unknown")
  echo "  Postgres: $pg (state=$STATE)"
  if [ "$STATE" = "Stopped" ]; then
    run "az postgres flexible-server start -g '$RG' -n '$pg' > /dev/null"
  else
    echo "    state=$STATE — skipping start"
  fi
done

echo
echo "Done."
echo
echo "The Container Apps Job will start automatically when a document is uploaded."
echo "Postgres typically takes 2-5 minutes to come online after a cold start."
if $DRY_RUN; then
  echo
  echo "DRY RUN — no changes made. Re-run with --confirm to execute."
fi
