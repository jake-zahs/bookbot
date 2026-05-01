#!/usr/bin/env bash
# scripts/azure_pause.sh
# ─────────────────────────────────────────────────────────────────────────────
# Pause BookBot's cost-bearing resources while the system is idle.
#
# Event-driven architecture note
# ──────────────────────────────
# The orchestrator Container Apps Job now uses a KEDA Service Bus scaler
# (triggerType: Event) instead of a cron schedule.  This means:
#   • The Job ALREADY sits at 0 replicas when the queue is empty — no action
#     needed to "stop" it.  KEDA will spin it up the moment a message arrives.
#   • There is NO cron to neutralize.  The old pause script's step of
#     replacing the cron with a sentinel (Feb 31) is gone.
#
# What this script still does
# ───────────────────────────
#   1. Stops the PostgreSQL Flexible Server (the dominant idle cost).
#      Azure auto-resumes after 7 days — rerun this script weekly if
#      keeping the project dormant for longer stretches.
#   2. Disables every Azure Function App (kills ingestion triggers so no
#      new tasks are enqueued while paused).
#   3. Lowers Log Analytics retention to 30 days (saves log storage cost).
#
# What you DON'T need to do
# ──────────────────────────
#   • Stop the Container Apps Job — it's already at 0.
#   • Disassociate the NAT Gateway — the event-driven job runs so rarely
#     that NAT egress charges are negligible; the gateway is kept for its
#     fixed public IP (QBO outbound allowlisting).  If you want to remove
#     it entirely, see infra/modules/natgateway.bicep and update main.bicep.
#
# Reversal: ./azure_resume.sh
#
# Usage:
#   ./azure_pause.sh                # dry-run; prints plan
#   ./azure_pause.sh --confirm      # actually executes
#
# Required env vars:
#   BOOKBOT_RG   resource group name (default: rg-forgepromo-prod)
#
# Requires: az CLI logged in to the right subscription.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

RG="${BOOKBOT_RG:-rg-forgepromo-prod}"
DRY_RUN=true

for arg in "$@"; do
  case "$arg" in
    --confirm) DRY_RUN=false ;;
    --rg=*) RG="${arg#*=}" ;;
    -h|--help)
      grep '^#' "$0" | head -45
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
echo "BookBot Azure pause (event-driven mode)"
echo "  RG:   $RG"
echo "  Mode: $($DRY_RUN && echo 'DRY-RUN (re-run with --confirm)' || echo 'LIVE')"
echo "══════════════════════════════════════════════════════════"

if ! az account show > /dev/null 2>&1; then
  echo "ERROR: not logged into az. Run: az login" >&2
  exit 1
fi

if ! az group show -n "$RG" > /dev/null 2>&1; then
  echo "ERROR: resource group $RG not found in current subscription." >&2
  exit 1
fi

# 1. Function Apps — disable (stops ingestion triggers / new task enqueue)
echo
echo "[1/3] Function Apps — disable"
FUNC_APPS=$(az functionapp list -g "$RG" --query '[].name' -o tsv || true)
if [ -z "$FUNC_APPS" ]; then
  echo "  (no function apps found)"
fi
for app in $FUNC_APPS; do
  echo "  Function App: $app"
  run "az functionapp config appsettings set -g '$RG' -n '$app' \
    --settings BOOKBOT_ENABLED=false > /dev/null"
  run "az functionapp stop -g '$RG' -n '$app' > /dev/null"
done

# 2. PostgreSQL Flexible Server — stop (dominant idle cost driver)
echo
echo "[2/3] PostgreSQL Flexible Server — stop"
PG_SERVERS=$(az postgres flexible-server list -g "$RG" --query '[].name' -o tsv || true)
if [ -z "$PG_SERVERS" ]; then
  echo "  (no flexible servers found)"
fi
for pg in $PG_SERVERS; do
  STATE=$(az postgres flexible-server show -g "$RG" -n "$pg" --query state -o tsv 2>/dev/null || echo "Unknown")
  echo "  Postgres: $pg (state=$STATE)"
  if [ "$STATE" != "Stopped" ]; then
    run "az postgres flexible-server stop -g '$RG' -n '$pg' > /dev/null"
  else
    echo "    already stopped — skipping"
  fi
done

# 3. Log Analytics — reduce retention to save log storage cost
echo
echo "[3/3] Log Analytics — retention to 30 days"
LAWS=$(az monitor log-analytics workspace list -g "$RG" --query '[].name' -o tsv || true)
for law in $LAWS; do
  echo "  Workspace: $law"
  run "az monitor log-analytics workspace update -g '$RG' -n '$law' \
    --retention-time 30 > /dev/null"
done

echo
echo "Done."
echo
echo "Note: The Container Apps Job is already at 0 replicas (KEDA event trigger)."
echo "      It will auto-start the next time a document is submitted."
echo
echo "Note: Azure auto-resumes a stopped Postgres server after 7 days."
echo "      Re-run this script weekly to keep it stopped if the project"
echo "      stays dormant longer than that."
if $DRY_RUN; then
  echo
  echo "DRY RUN — no changes made. Re-run with --confirm to execute."
fi
