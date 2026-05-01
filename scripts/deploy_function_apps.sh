#!/usr/bin/env bash
# scripts/deploy_function_apps.sh
# ─────────────────────────────────────────────────────────────────────────────
# Idempotently creates or updates the three BookBot Azure Function Apps:
#   - func-bookbot-qbo-consumer   (Service Bus trigger → QBO writes)
#   - func-bookbot-exception-api  (HTTP trigger → exception review endpoints)
#   - func-bookbot-ingestion      (Timer + HTTP triggers → document ingest)
#
# Requires: az login, OIDC-authenticated CI environment, or Managed Identity.
# Called from GitHub Actions deploy.yml after Bicep infra deploy.
#
# Usage:
#   IMAGE_TAG=abc123 RG=rg-bookbot-prod ./scripts/deploy_function_apps.sh
# ─────────────────────────────────────────────────────────────────────────────
# Do NOT use `set -e` here: we accumulate failures across all three Function App
# deploys so that a single failure doesn't prevent the others from deploying.
# All collected errors are reported together at the end (exit 1 if any failed).
set -uo pipefail

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓${NC} $*"; }
info() { echo -e "${YELLOW}  →${NC} $*"; }
# err() records the failure and continues — does NOT exit immediately.
# Call `finish` at the end to exit with a non-zero code if any errors occurred.
ERRORS=()
err()  { echo -e "${RED}  ✗${NC} $*" >&2; ERRORS+=("$*"); }
warn() { echo -e "${YELLOW}  ⚠${NC}  $*"; }
finish() {
  if [ ${#ERRORS[@]} -gt 0 ]; then
    echo -e "\n${RED}════ DEPLOY ERRORS (${#ERRORS[@]}) ════${NC}" >&2
    for e in "${ERRORS[@]}"; do echo -e "  ${RED}✗${NC} $e" >&2; done
    exit 1
  fi
}

IMAGE_TAG="${IMAGE_TAG:-latest}"
RG="${RG:-rg-bookbot-prod}"
LOCATION="${LOCATION:-eastus2}"  # eastus is offer-restricted for Postgres Flexible Server; use eastus2 for new resources
# Set USE_CAE=false to fall back to Elastic Premium EP1 plan (legacy).
# Default true: deploys into the existing Container Apps Environment for
# scale-to-zero compute (~$2-5/mo vs ~$150/mo for EP1).
USE_CAE="${USE_CAE:-true}"

echo "════════════════════════════════════════════════════"
echo "  BookBot — Function App Deploy"
echo "  RG:        $RG"
echo "  IMAGE_TAG: $IMAGE_TAG"
echo "════════════════════════════════════════════════════"

# ── Discover infra names from existing resources ─────────────────────────────
info "Discovering resource names from resource group $RG..."

ACR=$(az acr list -g "$RG" --query '[0].loginServer' -o tsv 2>/dev/null || echo "")
STORAGE=$(az storage account list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
KV_NAME=$(az keyvault list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
SB_NS=$(az servicebus namespace list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
APP_CONFIG=$(az appconfig list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
# Use az resource list (core ARM, no extension) to find the Postgres server by
# resource type. Derive FQDN from server name (az resource list does not return
# properties.fullyQualifiedDomainName in list output — derive deterministically).
PG_SERVER_NAME=$(az resource list -g "$RG" \
  --resource-type "Microsoft.DBforPostgreSQL/flexibleServers" \
  --query '[0].name' -o tsv 2>/dev/null || echo "")
PG_HOST="${PG_SERVER_NAME:+${PG_SERVER_NAME}.postgres.database.azure.com}"
# Discover the Container Apps Environment (Bicep names it cae-bookbot-<env>)
CAE_NAME=$(az containerapp env list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")

# Discover the orchestrator UAMI (used by Function Apps for Postgres + SB auth).
# The UAMI is named after the orchestrator job (caj-bookbot-<env>-orchestrator).
# Function Apps attach this UAMI so they share the same Postgres role and SB grants.
ORCHESTRATOR_JOB=$(az containerapp job list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
UAMI_NAME="${ORCHESTRATOR_JOB:-caj-bookbot-prod-orchestrator}"
UAMI_ID=$(az identity show -n "$UAMI_NAME" -g "$RG" --query id -o tsv 2>/dev/null || echo "")
UAMI_CLIENT_ID=$(az identity show -n "$UAMI_NAME" -g "$RG" --query clientId -o tsv 2>/dev/null || echo "")
# The Postgres role name equals the UAMI display name (set when the UAMI was provisioned).
PG_USER="${UAMI_NAME}"

[ -z "$ACR" ]     && err "No ACR found in $RG — run Bicep deploy first"
[ -z "$STORAGE" ] && err "No Storage Account found in $RG"
[ -z "$KV_NAME" ] && err "No Key Vault found in $RG"
# If any critical infra is missing, bail now — nothing else will work.
finish

KV_URL="https://${KV_NAME}.vault.azure.net/"
SB_FQDN="${SB_NS}.servicebus.windows.net"
ACR_NAME="${ACR%%.*}"    # strip .azurecr.io

ok "ACR:         $ACR"
ok "Storage:     $STORAGE"
ok "Key Vault:   $KV_NAME"
ok "Service Bus: $SB_FQDN"
ok "CAE:         ${CAE_NAME:-<none>}"
ok "UAMI:        ${UAMI_NAME} (client: ${UAMI_CLIENT_ID:-<not found>})"
ok "PG host:     ${PG_HOST:-<not found>}"
ok "PG user:     ${PG_USER}"

# ── ACR admin credentials (required for CAE-hosted Function Apps) ─────────────
# CAE Function Apps use Docker registry credentials, not managed identity pull.
# Admin must be enabled; we enable idempotently then read the password.
info "Enabling ACR admin and retrieving credentials..."
az acr update -n "$ACR_NAME" --admin-enabled true --output none 2>/dev/null || true
ACR_USERNAME=$(az acr credential show -n "$ACR_NAME" --query username -o tsv 2>/dev/null || echo "")
ACR_PASSWORD=$(az acr credential show -n "$ACR_NAME" --query "passwords[0].value" -o tsv 2>/dev/null || echo "")
if [ -z "$ACR_PASSWORD" ]; then
  err "Could not retrieve ACR admin password — images will fail to pull"
  finish
fi
ok "ACR credentials retrieved (user: $ACR_USERNAME)"

# ── Compute target: Container Apps Environment (preferred) or EP1 (legacy) ───
if [ "$USE_CAE" = "true" ] && [ -n "$CAE_NAME" ]; then
  info "Using Container Apps Environment '$CAE_NAME' (scale-to-zero, ~\$2-5/mo)"
  COMPUTE_MODE="cae"
else
  info "Falling back to Elastic Premium EP1 plan (~\$150/mo)"
  COMPUTE_MODE="ep1"
  PLAN_NAME="asp-bookbot-prod"
  if ! az appservice plan show -n "$PLAN_NAME" -g "$RG" > /dev/null 2>&1; then
    info "Creating Elastic Premium EP1 plan..."
    az appservice plan create \
      --name "$PLAN_NAME" \
      --resource-group "$RG" \
      --location "$LOCATION" \
      --sku EP1 \
      --is-linux \
      --output none
    ok "Plan $PLAN_NAME created"
  else
    ok "Plan $PLAN_NAME already exists"
  fi
fi

# ── Base environment variables shared by all Function Apps ────────────────────
BASE_SETTINGS=(
  "BOOKBOT_AZURE_KEY_VAULT_URL=$KV_URL"
  "BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE=$SB_FQDN"
  "BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME=$STORAGE"
  "BOOKBOT_AZURE_APP_CONFIG_ENDPOINT=https://${APP_CONFIG}.azconfig.io"
  "BOOKBOT_AZURE_POSTGRES_HOST=$PG_HOST"
  "BOOKBOT_AZURE_POSTGRES_USER=$PG_USER"
  "BOOKBOT_ENVIRONMENT=prod"
  "BOOKBOT_QBO_WRITES_ENABLED=false"
  # Required for Python container-based Function Apps
  "FUNCTIONS_WORKER_RUNTIME=python"
  # Must be false for container-based Function Apps (no AzureWebJobs storage mount)
  "WEBSITES_ENABLE_APP_SERVICE_STORAGE=false"
  # UAMI client ID: lets ManagedIdentityCredential(client_id=...) target the shared
  # UAMI (caj-bookbot-prod-orchestrator) which already holds all needed RBAC grants
  # (AcrPull, KV Secrets User, Storage Blob Data Contributor, SB Data Owner, PG role).
  "AZURE_CLIENT_ID=${UAMI_CLIENT_ID:-}"
  # Service Bus managed-identity connection for trigger bindings.
  # Azure Functions resolves "BOOKBOT_SERVICE_BUS_CONNECTION" as a connection string
  # OR, when the __fullyQualifiedNamespace suffix is present, as managed-identity auth.
  # The latter is the correct pattern for MI-based SB triggers (no connection string needed).
  "BOOKBOT_SERVICE_BUS_CONNECTION__fullyQualifiedNamespace=$SB_FQDN"
)

# ── Helper: create or update a Function App ───────────────────────────────────
deploy_func_app() {
  local func_name="$1"
  local image="$2"
  shift 2
  local extra_settings=("$@")
  local func_errors=0

  info "Deploying $func_name → $image ($COMPUTE_MODE)"

  if az functionapp show -n "$func_name" -g "$RG" > /dev/null 2>&1; then
    # Update container image — works for both EP1 and CAE-hosted function apps.
    # CAE rejects https:// prefix in registry URL; use bare hostname only.
    # Note: the correct parameter is --docker-registry-server-user (not --username).
    if ! az functionapp config container set \
      --name "$func_name" \
      --resource-group "$RG" \
      --image "$image" \
      --registry-server "$ACR" \
      --registry-username "$ACR_USERNAME" \
      --registry-password "$ACR_PASSWORD" \
      --output none; then
      err "$func_name: image update failed"; func_errors=$((func_errors+1))
    else
      ok "  Image updated"
    fi
  else
    # Create Function App — two modes
    if [ "$COMPUTE_MODE" = "cae" ]; then
      # Container Apps Environment: scale-to-zero, Consumption workload profile.
      # Notes:
      #   - --registry-server must be bare hostname (no https:// prefix)
      #   - --registry-use-identity is NOT valid for CAE Function Apps;
      #     use admin credentials instead
      if ! az functionapp create \
        --name "$func_name" \
        --resource-group "$RG" \
        --environment "$CAE_NAME" \
        --storage-account "$STORAGE" \
        --image "$image" \
        --registry-server "$ACR" \
        --registry-username "$ACR_USERNAME" \
        --registry-password "$ACR_PASSWORD" \
        --functions-version 4 \
        --workload-profile-name Consumption \
        --cpu 0.5 \
        --memory 1.0Gi \
        --assign-identity '[system]' \
        --output none; then
        err "$func_name: create (CAE) failed"; func_errors=$((func_errors+1))
      else
        ok "  Function App created (CAE)"
      fi
    else
      # Elastic Premium EP1 (legacy path).
      # CAE rejects https:// prefix; EP1 accepts it but we keep both consistent.
      if ! az functionapp create \
        --name "$func_name" \
        --resource-group "$RG" \
        --plan "$PLAN_NAME" \
        --storage-account "$STORAGE" \
        --deployment-container-image-name "$image" \
        --docker-registry-server-url "$ACR" \
        --docker-registry-server-username "$ACR_USERNAME" \
        --docker-registry-server-password "$ACR_PASSWORD" \
        --functions-version 4 \
        --os-type linux \
        --assign-identity '[system]' \
        --output none; then
        err "$func_name: create (EP1) failed"; func_errors=$((func_errors+1))
      else
        ok "  Function App created (EP1)"
      fi
    fi
  fi

  # Set/update app settings (continue even if create failed — settings may still apply on retry)
  local all_settings=("${BASE_SETTINGS[@]}" "${extra_settings[@]}")
  if ! az functionapp config appsettings set \
    --name "$func_name" \
    --resource-group "$RG" \
    --settings "${all_settings[@]}" \
    --output none 2>/dev/null; then
    err "$func_name: appsettings update failed"
  else
    ok "  Settings applied"
  fi

  # Attach the orchestrator UAMI so the Function App can use it for Postgres + SB auth.
  # The UAMI already holds AcrPull, KV Secrets User, Storage Blob Data Contributor,
  # SB Data Owner, and the Postgres role — no extra RBAC grants needed.
  if [ -n "$UAMI_ID" ]; then
    if ! az functionapp identity assign \
      --name "$func_name" \
      --resource-group "$RG" \
      --identities "$UAMI_ID" \
      --output none 2>/dev/null; then
      err "$func_name: UAMI attach failed (non-fatal — system MI still active)"
    else
      ok "  UAMI $UAMI_NAME attached"
    fi
  else
    warn "$func_name: UAMI not found — system-assigned MI only (Postgres auth may fail)"
  fi

  # Grant AcrPull so the app can pull its own container image (system MI)
  local func_mi
  func_mi=$(az functionapp identity show -n "$func_name" -g "$RG" --query principalId -o tsv 2>/dev/null || echo "")
  if [ -n "$func_mi" ] && [ "$func_mi" != "null" ]; then
    local acr_id
    acr_id=$(az acr show -n "$ACR_NAME" -g "$RG" --query id -o tsv 2>/dev/null || echo "")
    if [ -n "$acr_id" ]; then
      local existing
      existing=$(az role assignment list --assignee "$func_mi" --role AcrPull --scope "$acr_id" --query 'length(@)' -o tsv 2>/dev/null || echo "0")
      if [ "${existing:-0}" -eq 0 ]; then
        az role assignment create --assignee "$func_mi" --role AcrPull --scope "$acr_id" --output none 2>/dev/null \
          && ok "  AcrPull granted" || err "$func_name: AcrPull grant failed"
      else
        ok "  AcrPull already assigned"
      fi
    fi

    # Key Vault Secrets User (to read secrets at runtime)
    local kv_id
    kv_id=$(az keyvault show -n "$KV_NAME" -g "$RG" --query id -o tsv 2>/dev/null || echo "")
    if [ -n "$kv_id" ]; then
      local kv_existing
      kv_existing=$(az role assignment list --assignee "$func_mi" --role "Key Vault Secrets User" --scope "$kv_id" --query 'length(@)' -o tsv 2>/dev/null || echo "0")
      if [ "${kv_existing:-0}" -eq 0 ]; then
        az role assignment create --assignee "$func_mi" --role "Key Vault Secrets User" --scope "$kv_id" --output none 2>/dev/null \
          && ok "  Key Vault Secrets User granted" || err "$func_name: Key Vault Secrets User grant failed"
      else
        ok "  Key Vault Secrets User already assigned"
      fi
    fi

    # Storage Blob Data Contributor (for AzureWebJobsStorage MI auth)
    local storage_id
    storage_id=$(az storage account show -n "$STORAGE" -g "$RG" --query id -o tsv 2>/dev/null || echo "")
    if [ -n "$storage_id" ]; then
      local st_existing
      st_existing=$(az role assignment list --assignee "$func_mi" --role "Storage Blob Data Contributor" --scope "$storage_id" --query 'length(@)' -o tsv 2>/dev/null || echo "0")
      if [ "${st_existing:-0}" -eq 0 ]; then
        az role assignment create --assignee "$func_mi" --role "Storage Blob Data Contributor" --scope "$storage_id" --output none 2>/dev/null \
          && ok "  Storage Blob Data Contributor granted" || err "$func_name: Storage Blob Data Contributor grant failed"
      else
        ok "  Storage Blob Data Contributor already assigned"
      fi
    fi
  fi

  if [ "$func_errors" -eq 0 ]; then
    ok "$func_name deployed ✓"
  else
    echo -e "${RED}  ✗${NC} $func_name had $func_errors error(s) — see summary above" >&2
  fi
  echo
}

# ── QBO Actions Consumer ──────────────────────────────────────────────────────
# AzureWebJobsScriptRoot: Functions runtime discovers host.json + functions from
# the package subdirectory (Dockerfile copies package as subdirectory under wwwroot).
# BOOKBOT_QBO_ACTIONS_QUEUE_NAME: referenced as %BOOKBOT_QBO_ACTIONS_QUEUE_NAME%
# in bookbot_qbo_consumer/process_qbo_action/function.json.
deploy_func_app \
  "func-bookbot-qbo-consumer" \
  "$ACR/bookbot-qbo-consumer:$IMAGE_TAG" \
  "AzureWebJobsScriptRoot=/home/site/wwwroot/bookbot_qbo_consumer" \
  "BOOKBOT_QBO_ACTIONS_QUEUE_NAME=bookbot-qbo-actions" \
  "BOOKBOT_QBO_REALM_ID=${BOOKBOT_QBO_REALM_ID:-}" \
  "BOOKBOT_QBO_CLIENT_ID=${BOOKBOT_QBO_CLIENT_ID:-}" \
  "BOOKBOT_QBO_CLIENT_SECRET=${BOOKBOT_QBO_CLIENT_SECRET:-}"

# ── Exception Review API ──────────────────────────────────────────────────────
# BOOKBOT_EXCEPTIONS_QUEUE_NAME: referenced as %BOOKBOT_EXCEPTIONS_QUEUE_NAME%
# in bookbot_exception_api/receive_exception/function.json.
deploy_func_app \
  "func-bookbot-exception-api" \
  "$ACR/bookbot-exception-api:$IMAGE_TAG" \
  "AzureWebJobsScriptRoot=/home/site/wwwroot/bookbot_exception_api" \
  "BOOKBOT_EXCEPTIONS_QUEUE_NAME=bookbot-exceptions"

# ── Ingestion (Outlook + SharePoint + HTTP + CSV) ─────────────────────────────
deploy_func_app \
  "func-bookbot-ingestion" \
  "$ACR/bookbot-ingestion:$IMAGE_TAG" \
  "AzureWebJobsScriptRoot=/home/site/wwwroot/bookbot_ingestion"

# ── Summary ───────────────────────────────────────────────────────────────────
# Look up the actual hostname — CAE functions live at *.azurecontainerapps.io,
# not *.azurewebsites.net; the FQDN includes the CAE environment unique suffix.
EXCEPTION_API_HOST=$(az functionapp show \
  -n func-bookbot-exception-api -g "$RG" \
  --query defaultHostName -o tsv 2>/dev/null \
  || echo "func-bookbot-exception-api.<cae-env>.eastus.azurecontainerapps.io")

echo "════════════════════════════════════════════════════"
if [ ${#ERRORS[@]} -eq 0 ]; then
  ok "All Function Apps deployed"
else
  echo -e "${RED}  ✗ Deploy completed with ${#ERRORS[@]} error(s) — see above${NC}" >&2
fi
echo
echo "  Exception API: https://$EXCEPTION_API_HOST"
echo "  QBO Consumer:  triggered by Service Bus (bookbot-qbo-actions queue)"
echo "  Ingestion:     http trigger → /api/ingest/http"
echo
echo "  ⚠  QBO writes are OFF (BOOKBOT_QBO_WRITES_ENABLED=false)"
echo "  After smoke test, flip on:"
echo "    az functionapp config appsettings set \\"
echo "      -n func-bookbot-qbo-consumer -g $RG \\"
echo "      --settings BOOKBOT_QBO_WRITES_ENABLED=true"

# Report any accumulated errors and exit non-zero if any occurred.
finish
