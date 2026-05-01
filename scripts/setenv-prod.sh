#!/usr/bin/env bash
# scripts/setenv-prod.sh
#
# Source this script (don't execute it) to load BOOKBOT_AZURE_* environment
# variables for local tooling (inject_test_task.py, ad-hoc Python REPL, etc.)
# by discovering the live resource names from Azure CLI.
#
# The orchestrator container gets these vars injected by the CAJ. Local
# tooling needs them set in the shell.
#
# Usage:
#   source scripts/setenv-prod.sh
#   python scripts/inject_test_task.py --doc-type invoice ...

set -euo pipefail

RG="${RG:-rg-forgepromo-prod}"

# Stack-specific filter — the live resources have a `kyf5qr` unique-string
# suffix (see project_orphan_stack.md memory).
SUFFIX="${SUFFIX:-kyf5qr}"

KV_NAME=$(az keyvault list -g "$RG" --query "[?contains(name,'$SUFFIX')].name | [0]" -o tsv)
SB_NAME=$(az servicebus namespace list -g "$RG" --query "[?contains(name,'$SUFFIX')].name | [0]" -o tsv)
ST_NAME=$(az storage account list -g "$RG" --query "[?contains(name,'$SUFFIX')].name | [0]" -o tsv)
APPCONF_NAME=$(az appconfig list -g "$RG" --query "[?contains(name,'$SUFFIX')].name | [0]" -o tsv)
PSQL_NAME=$(az postgres flexible-server list -g "$RG" --query "[?contains(name,'$SUFFIX')].name | [0]" -o tsv)
USER_UPN=$(az ad signed-in-user show --query userPrincipalName -o tsv)

if [[ -z "$KV_NAME" || -z "$SB_NAME" || -z "$ST_NAME" || -z "$APPCONF_NAME" || -z "$PSQL_NAME" ]]; then
  echo "ERROR: one or more resources missing for suffix '$SUFFIX' in RG '$RG':" >&2
  echo "  KV: $KV_NAME  SB: $SB_NAME  Storage: $ST_NAME  AppConf: $APPCONF_NAME  Postgres: $PSQL_NAME" >&2
  return 1 2>/dev/null || exit 1
fi

export BOOKBOT_AZURE_KEY_VAULT_URL="https://${KV_NAME}.vault.azure.net/"
export BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE="${SB_NAME}.servicebus.windows.net"
export BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME="${ST_NAME}"
export BOOKBOT_AZURE_APP_CONFIG_ENDPOINT="https://${APPCONF_NAME}.azconfig.io"
export BOOKBOT_AZURE_POSTGRES_HOST="${PSQL_NAME}.postgres.database.azure.com"
# For local tooling, auth as the signed-in user (already an Entra admin
# on the psql server). The CAJ MI uses caj-forgepromo-prod-orchestrator;
# don't conflate the two.
export BOOKBOT_AZURE_POSTGRES_USER="${USER_UPN}"

echo "✓ Loaded BOOKBOT_AZURE_* env vars for prod (rg=$RG, suffix=$SUFFIX)"
echo "  KV:        $BOOKBOT_AZURE_KEY_VAULT_URL"
echo "  SB:        $BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE"
echo "  Storage:   $BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME"
echo "  App Conf:  $BOOKBOT_AZURE_APP_CONFIG_ENDPOINT"
echo "  Postgres:  $BOOKBOT_AZURE_POSTGRES_HOST"
echo "  User:      $BOOKBOT_AZURE_POSTGRES_USER"
