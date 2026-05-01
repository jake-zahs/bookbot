#!/usr/bin/env bash
# =============================================================================
# BookBot Bootstrap Script
# Forge Promo — Phase 0 Complete Setup
#
# Usage:
#   chmod +x bootstrap.sh
#   ./bootstrap.sh
#
# What this does (fully automated where possible, interactive for secrets):
#   1.  Prerequisite checks
#   2.  Azure login + subscription selection
#   3.  Deploy all Azure infrastructure via Bicep
#   4.  Configure Managed Identity role assignments
#   5.  Load all secrets into Key Vault (interactive prompts)
#   6.  Register Microsoft Graph app
#   7.  Run QBO OAuth flow
#   8.  Set up GitHub repository + secrets
#   9.  Install Python dependencies
#   10. Run database migrations
#   11. Validate everything end-to-end
# =============================================================================

set -euo pipefail

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

# ── Helpers ───────────────────────────────────────────────────────────────────
info()    { echo -e "${BLUE}[INFO]${NC}  $*"; }
success() { echo -e "${GREEN}[✓]${NC}    $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[✗]${NC}    $*"; }
header()  { echo -e "\n${BOLD}${CYAN}━━━ $* ━━━${NC}\n"; }
ask()     { echo -e "${YELLOW}[?]${NC}    $*"; }

# Prompt for a secret value (input hidden)
prompt_secret() {
  local var_name="$1"
  local prompt_text="$2"
  local value=""
  while [[ -z "$value" ]]; do
    echo -en "${YELLOW}[SECRET]${NC} ${prompt_text}: "
    read -rs value
    echo
    if [[ -z "$value" ]]; then
      warn "Value cannot be empty. Try again."
    fi
  done
  eval "$var_name='$value'"
}

# Prompt for a non-secret value
prompt_value() {
  local var_name="$1"
  local prompt_text="$2"
  local default="${3:-}"
  local value=""
  while [[ -z "$value" ]]; do
    if [[ -n "$default" ]]; then
      echo -en "${CYAN}[INPUT]${NC}  ${prompt_text} [${default}]: "
      read -r value
      value="${value:-$default}"
    else
      echo -en "${CYAN}[INPUT]${NC}  ${prompt_text}: "
      read -r value
    fi
    if [[ -z "$value" ]]; then
      warn "Value cannot be empty. Try again."
    fi
  done
  eval "$var_name='$value'"
}

# Run a command and show pass/fail
run() {
  local desc="$1"; shift
  if "$@" > /tmp/bookbot_cmd_out 2>&1; then
    success "$desc"
  else
    error "$desc"
    echo "  Command: $*"
    echo "  Output:"
    cat /tmp/bookbot_cmd_out | sed 's/^/    /'
    exit 1
  fi
}

# Run a command, show output inline, non-fatal
run_info() {
  local desc="$1"; shift
  info "$desc"
  "$@" 2>&1 | sed 's/^/  /' || true
}

# Check if a command exists
need() {
  if ! command -v "$1" &>/dev/null; then
    error "Required tool '$1' not found. Install it and re-run."
    echo "  → $2"
    exit 1
  fi
  success "Found: $1 ($(command -v "$1"))"
}

# ── State file (resume support) ───────────────────────────────────────────────
STATE_FILE=".bookbot_bootstrap_state"
COMPLETED_STEPS=()

save_step() {
  echo "$1" >> "$STATE_FILE"
  COMPLETED_STEPS+=("$1")
}

is_done() {
  [[ -f "$STATE_FILE" ]] && grep -q "^$1$" "$STATE_FILE" 2>/dev/null
}

# ── Banner ────────────────────────────────────────────────────────────────────
clear
echo -e "${BOLD}${BLUE}"
cat << 'BANNER'
  ____              _    ____        _
 | __ )  ___   ___ | | _| __ )  ___ | |_
 |  _ \ / _ \ / _ \| |/ /  _ \ / _ \| __|
 | |_) | (_) | (_) |   <| |_) | (_) | |_
 |____/ \___/ \___/|_|\_\____/ \___/ \__|

  Forge Promo — Phase 0 Bootstrap
  Azure + QuickBooks Online + Claude AI
BANNER
echo -e "${NC}"
echo "This script will set up your complete BookBot dev environment."
echo "It takes approximately 15–20 minutes."
echo ""
if [[ -f "$STATE_FILE" ]]; then
  warn "Resuming from previous run. Steps already completed will be skipped."
  echo "  To start fresh: rm $STATE_FILE && ./bootstrap.sh"
fi
echo ""
ask "Press ENTER to begin, or Ctrl+C to cancel."
read -r

# =============================================================================
# STEP 1 — PREREQUISITES
# =============================================================================
if ! is_done "prereqs"; then
  header "Step 1 — Checking Prerequisites"

  need "az"     "Install Azure CLI: https://learn.microsoft.com/cli/azure/install-azure-cli"
  need "python3" "Install Python 3.11+: https://python.org/downloads"
  need "pip"    "Install pip: python3 -m ensurepip"
  need "git"    "Install git: https://git-scm.com/downloads"
  need "zip"    "Install zip: sudo apt install zip / brew install zip"

  # Check Python version
  PY_VERSION=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
  if python3 -c "import sys; assert sys.version_info >= (3,11)" 2>/dev/null; then
    success "Python version: $PY_VERSION"
  else
    error "Python 3.11+ required. Found: $PY_VERSION"
    exit 1
  fi

  # Check az bicep
  if ! az bicep version &>/dev/null; then
    info "Installing Azure Bicep CLI..."
    run "Bicep install" az bicep install
  else
    success "Azure Bicep CLI installed"
  fi

  # Optional: Docker
  if command -v docker &>/dev/null; then
    success "Docker available (optional — needed for container builds)"
  else
    warn "Docker not found. Container builds will require it later, but not for Phase 0."
  fi

  save_step "prereqs"
fi

# =============================================================================
# STEP 2 — COLLECT CONFIGURATION
# =============================================================================
if ! is_done "config"; then
  header "Step 2 — Configuration"

  echo "We need a few values to configure your deployment."
  echo ""

  prompt_value ENV          "Environment to deploy" "dev"
  prompt_value NAMING_PREFIX "Resource naming prefix" "bookbot"
  prompt_value AZURE_LOCATION "Azure region" "eastus2"  # eastus is offer-restricted for Postgres Flexible Server
  prompt_value ALERT_EMAIL  "Alert email address (Finance team lead)"

  # Save config to file for later steps
  cat > .bookbot_config << CFGEOF
ENV=${ENV}
NAMING_PREFIX=${NAMING_PREFIX}
AZURE_LOCATION=${AZURE_LOCATION}
ALERT_EMAIL=${ALERT_EMAIL}
CFGEOF

  success "Configuration saved to .bookbot_config"
  save_step "config"
else
  source .bookbot_config
  info "Loaded config: env=${ENV}, prefix=${NAMING_PREFIX}, location=${AZURE_LOCATION}"
fi

# Derived names
RG="rg-${NAMING_PREFIX}-${ENV}"
KV="kv-${NAMING_PREFIX}-${ENV}"
SB="sb-${NAMING_PREFIX}-${ENV}"
STORAGE="st$(echo "${NAMING_PREFIX}${ENV}" | tr -d '-')"
PSQL="psql-${NAMING_PREFIX}-${ENV}"
REDIS_NAME="redis-${NAMING_PREFIX}-${ENV}"
APP_CONFIG="appcs-${NAMING_PREFIX}-${ENV}"
CAE="cae-${NAMING_PREFIX}-${ENV}"
ACR="acr$(echo "${NAMING_PREFIX}${ENV}" | tr -d '-')"

# =============================================================================
# STEP 3 — AZURE LOGIN
# =============================================================================
if ! is_done "az_login"; then
  header "Step 3 — Azure Login"

  info "Checking Azure login status..."
  if az account show &>/dev/null; then
    CURRENT_ACCOUNT=$(az account show --query name -o tsv)
    success "Already logged in as: $CURRENT_ACCOUNT"
    ask "Use this account? (y/n)"
    read -r USE_CURRENT
    if [[ "$USE_CURRENT" != "y" && "$USE_CURRENT" != "Y" ]]; then
      run "Azure login" az login
    fi
  else
    info "Opening Azure login..."
    az login
  fi

  # Show subscriptions and let user pick
  echo ""
  info "Available subscriptions:"
  az account list --query "[].{Name:name, ID:id, State:state}" -o table

  echo ""
  prompt_value SUBSCRIPTION_ID "Enter Subscription ID to use"
  run "Set subscription" az account set --subscription "$SUBSCRIPTION_ID"

  TENANT_ID=$(az account show --query tenantId -o tsv)
  success "Using subscription: $(az account show --query name -o tsv)"
  success "Tenant ID: $TENANT_ID"

  # Save to config
  echo "SUBSCRIPTION_ID=${SUBSCRIPTION_ID}" >> .bookbot_config
  echo "TENANT_ID=${TENANT_ID}" >> .bookbot_config

  save_step "az_login"
else
  source .bookbot_config
  info "Using subscription: $SUBSCRIPTION_ID"
fi

# =============================================================================
# STEP 4 — DEPLOY AZURE INFRASTRUCTURE
# =============================================================================
if ! is_done "infra_deploy"; then
  header "Step 4 — Deploying Azure Infrastructure"

  info "Deploying Bicep templates to Azure..."
  info "Resource group: $RG"
  info "Location: $AZURE_LOCATION"
  echo ""
  warn "This takes 5–10 minutes. Do not interrupt."
  echo ""

  DEPLOY_NAME="bookbot-bootstrap-$(date +%Y%m%d%H%M%S)"

  az deployment sub create \
    --location "$AZURE_LOCATION" \
    --template-file infra/main.bicep \
    --parameters \
      env="$ENV" \
      namingPrefix="$NAMING_PREFIX" \
      location="$AZURE_LOCATION" \
    --name "$DEPLOY_NAME" \
    --output table

  success "Infrastructure deployed: $DEPLOY_NAME"

  # Verify key resources exist
  echo ""
  info "Verifying deployed resources..."
  RESOURCE_COUNT=$(az resource list --resource-group "$RG" --query "length(@)" -o tsv 2>/dev/null || echo "0")
  if [[ "$RESOURCE_COUNT" -ge 8 ]]; then
    success "Resource group $RG has $RESOURCE_COUNT resources"
  else
    error "Expected ≥8 resources, found $RESOURCE_COUNT"
    info "Check the deployment: az deployment sub show --name $DEPLOY_NAME"
    exit 1
  fi

  az resource list --resource-group "$RG" --query "[].{Name:name, Type:type}" -o table

  echo "DEPLOY_NAME=${DEPLOY_NAME}" >> .bookbot_config
  save_step "infra_deploy"
fi

# =============================================================================
# STEP 5 — MANAGED IDENTITY ROLE ASSIGNMENTS
# =============================================================================
if ! is_done "managed_identity"; then
  header "Step 5 — Configuring Managed Identity"

  info "Getting Container Apps environment managed identity..."

  # Enable system-assigned identity on Container Apps environment
  # (In practice this is set during creation — verify it's active)
  CAE_PRINCIPAL=$(az containerapp env show \
    --name "$CAE" \
    --resource-group "$RG" \
    --query "identity.principalId" -o tsv 2>/dev/null || echo "")

  if [[ -z "$CAE_PRINCIPAL" ]]; then
    warn "Container Apps environment does not have managed identity yet."
    warn "You will need to enable it manually in Azure Portal:"
    echo ""
    echo "  1. Go to: https://portal.azure.com/#resource/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${RG}/providers/Microsoft.App/managedEnvironments/${CAE}/identity"
    echo "  2. System assigned → Status: On → Save"
    echo "  3. Copy the Object ID"
    echo ""
    prompt_value CAE_PRINCIPAL "Paste the Object (Principal) ID from Azure Portal"
    echo "CAE_PRINCIPAL=${CAE_PRINCIPAL}" >> .bookbot_config
  else
    success "Container Apps managed identity: $CAE_PRINCIPAL"
    echo "CAE_PRINCIPAL=${CAE_PRINCIPAL}" >> .bookbot_config
  fi

  # Key Vault — Secrets User
  info "Assigning Key Vault Secrets User role..."
  KV_ID=$(az keyvault show --name "$KV" --resource-group "$RG" --query id -o tsv)
  az role assignment create \
    --assignee "$CAE_PRINCIPAL" \
    --role "Key Vault Secrets User" \
    --scope "$KV_ID" \
    --output none 2>/dev/null || warn "Role may already be assigned (this is fine)"
  success "Key Vault Secrets User assigned"

  # Service Bus — Data Owner
  info "Assigning Service Bus Data Owner role..."
  SB_ID=$(az servicebus namespace show --name "$SB" --resource-group "$RG" --query id -o tsv)
  az role assignment create \
    --assignee "$CAE_PRINCIPAL" \
    --role "Azure Service Bus Data Owner" \
    --scope "$SB_ID" \
    --output none 2>/dev/null || warn "Role may already be assigned"
  success "Service Bus Data Owner assigned"

  # Storage — Blob Data Contributor
  info "Assigning Storage Blob Data Contributor role..."
  ST_ID=$(az storage account show --name "$STORAGE" --resource-group "$RG" --query id -o tsv)
  az role assignment create \
    --assignee "$CAE_PRINCIPAL" \
    --role "Storage Blob Data Contributor" \
    --scope "$ST_ID" \
    --output none 2>/dev/null || warn "Role may already be assigned"
  success "Storage Blob Data Contributor assigned"

  # App Configuration — Data Reader
  info "Assigning App Configuration Data Reader role..."
  AC_ID=$(az appconfig show --name "$APP_CONFIG" --resource-group "$RG" --query id -o tsv)
  az role assignment create \
    --assignee "$CAE_PRINCIPAL" \
    --role "App Configuration Data Reader" \
    --scope "$AC_ID" \
    --output none 2>/dev/null || warn "Role may already be assigned"
  success "App Configuration Data Reader assigned"

  save_step "managed_identity"
fi

# =============================================================================
# STEP 6 — LOAD SECRETS INTO KEY VAULT
# =============================================================================
if ! is_done "secrets"; then
  header "Step 6 — Loading Secrets into Azure Key Vault"

  echo "You will be prompted for each secret."
  echo "Values are sent directly to Azure Key Vault — they are NOT stored locally."
  echo ""

  KV_URL="https://${KV}.vault.azure.net/"

  # ── Anthropic API Key ─────────────────────────────────────────────────────
  echo -e "${BOLD}Anthropic API Key${NC}"
  echo "  Get this from: https://console.anthropic.com/account/keys"
  prompt_secret ANTHROPIC_KEY "Anthropic API key"
  run "Store anthropic-api-key" az keyvault secret set \
    --vault-name "$KV" --name "anthropic-api-key" --value "$ANTHROPIC_KEY"
  unset ANTHROPIC_KEY

  # ── QBO Credentials ───────────────────────────────────────────────────────
  echo ""
  echo -e "${BOLD}QuickBooks Online API Credentials${NC}"
  echo "  Get these from: https://developer.intuit.com/app/developer/myapps"
  echo "  Create an app → OAuth 2.0 → copy Client ID and Client Secret"
  prompt_secret QBO_CLIENT_ID    "QBO Client ID"
  prompt_secret QBO_CLIENT_SECRET "QBO Client Secret"
  run "Store qbo-client-id"     az keyvault secret set --vault-name "$KV" --name "qbo-client-id"     --value "$QBO_CLIENT_ID"
  run "Store qbo-client-secret" az keyvault secret set --vault-name "$KV" --name "qbo-client-secret" --value "$QBO_CLIENT_SECRET"

  # Save non-secret QBO config for OAuth step
  echo "QBO_CLIENT_ID_PLAIN=${QBO_CLIENT_ID}" >> .bookbot_config
  unset QBO_CLIENT_SECRET

  # ── Microsoft Graph App Secret ────────────────────────────────────────────
  echo ""
  echo -e "${BOLD}Microsoft Graph App Secret${NC}"
  echo "  You need to register an app in Azure AD first:"
  echo "  1. https://portal.azure.com → Azure Active Directory → App registrations"
  echo "  2. New registration → Name: bookbot-graph"
  echo "  3. API Permissions → Add → Microsoft Graph → Application permissions:"
  echo "     Mail.Read, Files.Read.All, ChannelMessage.Send → Grant admin consent"
  echo "  4. Certificates & Secrets → New client secret → copy the Value"
  echo "  5. Overview → copy Application (client) ID and Directory (tenant) ID"
  echo ""
  ask "Press ENTER when your Graph app is created and you have the values ready."
  read -r

  prompt_secret GRAPH_CLIENT_SECRET "Graph app client secret"
  prompt_value  GRAPH_CLIENT_ID     "Graph app client ID (Application ID)"

  run "Store graph-client-secret" az keyvault secret set \
    --vault-name "$KV" --name "graph-client-secret" --value "$GRAPH_CLIENT_SECRET"
  run "Store graph-client-id" az keyvault secret set \
    --vault-name "$KV" --name "graph-client-id" --value "$GRAPH_CLIENT_ID"

  echo "GRAPH_CLIENT_ID=${GRAPH_CLIENT_ID}" >> .bookbot_config
  unset GRAPH_CLIENT_SECRET

  # ── Teams Webhook (optional) ──────────────────────────────────────────────
  echo ""
  echo -e "${BOLD}Teams Webhook URL (optional)${NC}"
  echo "  If you want Teams notifications for exceptions, create an incoming webhook:"
  echo "  Teams → channel → ⋯ → Connectors → Incoming Webhook → copy URL"
  echo "  Press ENTER to skip."
  echo -en "${CYAN}[INPUT]${NC}  Teams webhook URL (or ENTER to skip): "
  read -r TEAMS_URL
  if [[ -n "$TEAMS_URL" ]]; then
    run "Store teams-webhook-url" az keyvault secret set \
      --vault-name "$KV" --name "teams-webhook-url" --value "$TEAMS_URL"
    success "Teams webhook stored"
  else
    warn "Skipped Teams webhook — exception notifications will use email only"
  fi
  unset TEAMS_URL

  # ── Verify all secrets present ────────────────────────────────────────────
  echo ""
  info "Verifying secrets in Key Vault..."
  SECRET_LIST=$(az keyvault secret list --vault-name "$KV" --query "[].name" -o tsv)
  REQUIRED_SECRETS=("anthropic-api-key" "qbo-client-id" "qbo-client-secret" "graph-client-secret" "graph-client-id")
  ALL_PRESENT=true
  for secret in "${REQUIRED_SECRETS[@]}"; do
    if echo "$SECRET_LIST" | grep -q "^${secret}$"; then
      success "Secret present: $secret"
    else
      error "Secret MISSING: $secret"
      ALL_PRESENT=false
    fi
  done

  if [[ "$ALL_PRESENT" != "true" ]]; then
    error "Some secrets are missing. Re-run this step."
    exit 1
  fi

  echo "KV_URL=${KV_URL}" >> .bookbot_config
  save_step "secrets"
fi

# =============================================================================
# STEP 7 — PYTHON ENVIRONMENT + DEPENDENCIES
# =============================================================================
if ! is_done "python_env"; then
  header "Step 7 — Python Environment"

  if [[ ! -d ".venv" ]]; then
    info "Creating Python virtual environment..."
    run "Create venv" python3 -m venv .venv
  else
    info "Virtual environment already exists"
  fi

  # shellcheck disable=SC1091
  source .venv/bin/activate
  run "Upgrade pip" pip install --upgrade pip --quiet
  run "Install bookbot packages" pip install -e ".[dev]" --quiet

  success "Python environment ready"
  info "To activate: source .venv/bin/activate"

  save_step "python_env"
else
  source .venv/bin/activate
  info "Python venv already set up — activating"
fi

# =============================================================================
# STEP 8 — QBO OAUTH SETUP
# =============================================================================
if ! is_done "qbo_oauth"; then
  header "Step 8 — QuickBooks Online OAuth Setup"

  source .bookbot_config

  echo "A browser will open to authorize BookBot with QuickBooks Online."
  echo "Log in with your QBO account and click Authorize."
  echo ""
  warn "You must use the Intuit SANDBOX environment for dev."
  warn "Sandbox credentials: https://developer.intuit.com/app/developer/sandbox"
  echo ""
  ask "Press ENTER to open the browser authorization flow."
  read -r

  export AZURE_KEY_VAULT_URL="https://${KV}.vault.azure.net/"
  export QBO_CLIENT_ID="${QBO_CLIENT_ID_PLAIN}"
  # Client secret is fetched by the script from Key Vault
  QBO_SECRET=$(az keyvault secret show --vault-name "$KV" --name "qbo-client-secret" --query value -o tsv)
  export QBO_CLIENT_SECRET="$QBO_SECRET"

  python3 scripts/oauth_setup.py --env "$ENV" \
    --key-vault-url "https://${KV}.vault.azure.net/"

  # Verify refresh token stored
  REFRESH_TOKEN=$(az keyvault secret show --vault-name "$KV" --name "qbo-refresh-token" --query value -o tsv 2>/dev/null || echo "")
  if [[ -n "$REFRESH_TOKEN" ]]; then
    success "QBO refresh token stored in Key Vault"
    REALM_ID=$(az keyvault secret show --vault-name "$KV" --name "qbo-realm-id" --query value -o tsv 2>/dev/null || echo "")
    success "QBO Realm ID: $REALM_ID"
    echo "QBO_REALM_ID=${REALM_ID}" >> .bookbot_config
  else
    error "QBO refresh token not found in Key Vault after OAuth flow"
    exit 1
  fi
  unset QBO_CLIENT_SECRET

  save_step "qbo_oauth"
fi

# =============================================================================
# STEP 9 — MICROSOFT GRAPH CONNECTION TEST
# =============================================================================
if ! is_done "graph_test"; then
  header "Step 9 — Microsoft Graph Connection Test"

  source .bookbot_config
  GRAPH_SECRET=$(az keyvault secret show --vault-name "$KV" --name "graph-client-secret" --query value -o tsv)

  export AZURE_GRAPH_TENANT_ID="$TENANT_ID"
  export AZURE_GRAPH_CLIENT_ID="$GRAPH_CLIENT_ID"
  export AZURE_GRAPH_CLIENT_SECRET="$GRAPH_SECRET"

  info "Testing Microsoft Graph connection to bookbot-inbox mailbox..."
  if python3 scripts/test_graph_connection.py; then
    success "Microsoft Graph connection verified"
  else
    warn "Graph connection test failed."
    echo "  Check that you:"
    echo "  1. Granted admin consent for Mail.Read on your app registration"
    echo "  2. Created the bookbot-inbox@forgepromo.com mailbox"
    echo "  3. The client ID stored is correct"
    ask "Continue anyway? (y/n)"
    read -r SKIP_GRAPH
    if [[ "$SKIP_GRAPH" != "y" && "$SKIP_GRAPH" != "Y" ]]; then
      exit 1
    fi
  fi
  unset AZURE_GRAPH_CLIENT_SECRET

  save_step "graph_test"
fi

# =============================================================================
# STEP 10 — DATABASE MIGRATIONS
# =============================================================================
if ! is_done "db_migrations"; then
  header "Step 10 — Database Migrations"

  source .bookbot_config

  info "Getting PostgreSQL connection details..."
  PSQL_HOST=$(az postgres flexible-server show \
    --name "$PSQL" \
    --resource-group "$RG" \
    --query "fullyQualifiedDomainName" -o tsv 2>/dev/null || echo "")

  if [[ -z "$PSQL_HOST" ]]; then
    warn "Could not auto-detect PostgreSQL host."
    prompt_value PSQL_HOST "PostgreSQL fully qualified domain name" "${PSQL}.postgres.database.azure.com"
  fi

  info "PostgreSQL host: $PSQL_HOST"
  echo ""
  echo "For the migration, we need a temporary admin connection."
  echo "Azure PostgreSQL uses Azure AD authentication."
  echo "Getting your Azure AD token..."

  PG_TOKEN=$(az account get-access-token \
    --resource-type oss-rdbms \
    --query accessToken -o tsv)

  export DATABASE_URL="postgresql+asyncpg://$(az account show --query user.name -o tsv)@${PSQL_HOST}/bookbot?ssl=require"
  export PGPASSWORD="$PG_TOKEN"

  info "Running Alembic migrations..."
  if alembic upgrade head; then
    success "Database migrations complete"
    # Verify tables
    echo ""
    info "Verifying tables..."
    python3 -c "
import asyncio, asyncpg, os, ssl

async def check():
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    conn = await asyncpg.connect(
        host='${PSQL_HOST}', database='bookbot',
        user='$(az account show --query user.name -o tsv)',
        password='${PG_TOKEN}', ssl=ssl_ctx
    )
    tables = await conn.fetch(\"SELECT tablename FROM pg_tables WHERE schemaname='public'\")
    print('Tables created:')
    for t in tables:
        print(f'  ✓ {t[\"tablename\"]}')
    # Check pgvector
    ext = await conn.fetchrow(\"SELECT extname FROM pg_extension WHERE extname='vector'\")
    if ext:
        print('  ✓ pgvector extension active')
    await conn.close()

asyncio.run(check())
" 2>/dev/null || warn "Could not verify tables (check manually)"
  else
    error "Migration failed. Check DATABASE_URL and PostgreSQL connectivity."
    echo "  Make sure your IP is allowed in PostgreSQL firewall rules:"
    echo "  az postgres flexible-server firewall-rule create \\"
    echo "    --name allow-bootstrap --resource-group $RG \\"
    echo "    --server-name $PSQL \\"
    echo "    --start-ip-address \$(curl -s ifconfig.me) \\"
    echo "    --end-ip-address \$(curl -s ifconfig.me)"
    exit 1
  fi

  echo "PSQL_HOST=${PSQL_HOST}" >> .bookbot_config
  unset PGPASSWORD

  save_step "db_migrations"
fi

# =============================================================================
# STEP 11 — GITHUB REPOSITORY SETUP
# =============================================================================
if ! is_done "github_setup"; then
  header "Step 11 — GitHub Repository Setup"

  echo "We'll initialise a git repository and push to GitHub."
  echo ""

  if ! command -v gh &>/dev/null; then
    warn "GitHub CLI (gh) not found — skipping automated repo creation."
    warn "Manual steps:"
    echo "  1. Create a repo at https://github.com/new"
    echo "  2. git init && git add -A && git commit -m 'feat: initial BookBot scaffold'"
    echo "  3. git remote add origin <your-repo-url>"
    echo "  4. git push -u origin main"
    echo ""
    echo "  Then add these GitHub secrets (Settings → Secrets → Actions):"
    echo "    AZURE_CLIENT_ID       = <service principal client ID>"
    echo "    AZURE_TENANT_ID       = ${TENANT_ID}"
    echo "    AZURE_SUBSCRIPTION_ID = ${SUBSCRIPTION_ID}"
    ask "Press ENTER to continue without GitHub setup."
    read -r
  else
    if [[ ! -d ".git" ]]; then
      run "git init" git init
      run "Initial commit" bash -c 'git add -A && git commit -m "feat: initial BookBot scaffold (Phase 0)"'
    else
      info "Git repo already initialised"
    fi

    echo ""
    prompt_value GITHUB_ORG  "GitHub organisation or username"
    prompt_value GITHUB_REPO "GitHub repository name" "bookbot-forge-promo"

    # Create or use existing repo
    if gh repo view "${GITHUB_ORG}/${GITHUB_REPO}" &>/dev/null; then
      info "Repository ${GITHUB_ORG}/${GITHUB_REPO} already exists"
    else
      info "Creating GitHub repository..."
      gh repo create "${GITHUB_ORG}/${GITHUB_REPO}" \
        --private \
        --description "BookBot — AI-powered bookkeeping agent for Forge Promo" \
        --source=. \
        --push
      success "GitHub repository created: ${GITHUB_ORG}/${GITHUB_REPO}"
    fi

    # Create Azure service principal for GitHub Actions
    info "Creating Azure service principal for GitHub Actions..."
    SP_JSON=$(az ad sp create-for-rbac \
      --name "bookbot-github-actions-${ENV}" \
      --role Contributor \
      --scopes "/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${RG}" \
      --sdk-auth 2>/dev/null)

    GH_CLIENT_ID=$(echo "$SP_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['clientId'])")
    GH_CLIENT_SECRET=$(echo "$SP_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['clientSecret'])")

    # Set GitHub secrets
    info "Setting GitHub Actions secrets..."
    echo "$GH_CLIENT_ID"     | gh secret set AZURE_CLIENT_ID       --repo "${GITHUB_ORG}/${GITHUB_REPO}"
    echo "$TENANT_ID"        | gh secret set AZURE_TENANT_ID       --repo "${GITHUB_ORG}/${GITHUB_REPO}"
    echo "$SUBSCRIPTION_ID"  | gh secret set AZURE_SUBSCRIPTION_ID --repo "${GITHUB_ORG}/${GITHUB_REPO}"
    success "GitHub secrets set"

    # Push
    git remote add origin "https://github.com/${GITHUB_ORG}/${GITHUB_REPO}.git" 2>/dev/null || true
    run "Push to GitHub" git push -u origin main

    echo "GITHUB_REPO_URL=https://github.com/${GITHUB_ORG}/${GITHUB_REPO}" >> .bookbot_config
    success "Repository live: https://github.com/${GITHUB_ORG}/${GITHUB_REPO}"
  fi

  save_step "github_setup"
fi

# =============================================================================
# STEP 12 — RUN TESTS
# =============================================================================
if ! is_done "tests"; then
  header "Step 12 — Running Unit Tests"

  source .venv/bin/activate

  info "Running unit test suite..."
  if pytest tests/unit/ -v --no-cov --tb=short 2>&1 | tee /tmp/pytest_output.txt; then
    PASS=$(grep -c "PASSED" /tmp/pytest_output.txt || echo "0")
    FAIL=$(grep -c "FAILED" /tmp/pytest_output.txt || echo "0")
    success "Tests complete: $PASS passed, $FAIL failed"
    if [[ "$FAIL" -gt "0" ]]; then
      warn "Some tests failed — review output above before proceeding"
    fi
  else
    warn "Test run had failures — check output above"
    ask "Continue anyway? (y/n)"
    read -r SKIP_TESTS
    if [[ "$SKIP_TESTS" != "y" && "$SKIP_TESTS" != "Y" ]]; then
      exit 1
    fi
  fi

  save_step "tests"
fi

# =============================================================================
# STEP 13 — UPLOAD PROMPT TEMPLATE TO BLOB STORAGE
# =============================================================================
if ! is_done "prompt_upload"; then
  header "Step 13 — Uploading Prompt Templates"

  source .bookbot_config

  info "Uploading BookBot system prompt to Blob Storage..."
  run "Upload prompt v1.0" az storage blob upload \
    --account-name "$STORAGE" \
    --container-name "prompts" \
    --name "bookbot_system_prompt_v1.0.txt" \
    --file "bookbot_core/prompts/bookbot_system_prompt_v1.0.txt" \
    --auth-mode login \
    --overwrite

  success "Prompt template uploaded: prompts/bookbot_system_prompt_v1.0.txt"

  save_step "prompt_upload"
fi

# =============================================================================
# FINAL VALIDATION
# =============================================================================
header "Phase 0 — Final Validation"

source .bookbot_config

ALL_PASS=true

check() {
  local desc="$1"
  local cmd="$2"
  if eval "$cmd" &>/dev/null; then
    success "$desc"
  else
    error "$desc"
    ALL_PASS=false
  fi
}

check "Resource group exists"     "az group show --name $RG"
check "Key Vault accessible"      "az keyvault show --name $KV --resource-group $RG"
check "Service Bus exists"        "az servicebus namespace show --name $SB --resource-group $RG"
check "Storage account exists"    "az storage account show --name $STORAGE --resource-group $RG"
check "PostgreSQL server exists"  "az postgres flexible-server show --name $PSQL --resource-group $RG"
check "Redis cache exists"        "az redis show --name $REDIS_NAME --resource-group $RG"
check "App Configuration exists"  "az appconfig show --name $APP_CONFIG --resource-group $RG"
check "Container Apps env exists" "az containerapp env show --name $CAE --resource-group $RG"
check "Secret: anthropic-api-key" "az keyvault secret show --vault-name $KV --name anthropic-api-key"
check "Secret: qbo-refresh-token" "az keyvault secret show --vault-name $KV --name qbo-refresh-token"
check "Secret: graph-client-id"   "az keyvault secret show --vault-name $KV --name graph-client-id"
check "Prompt template in Blob"   "az storage blob show --account-name $STORAGE --container-name prompts --name bookbot_system_prompt_v1.0.txt --auth-mode login"

echo ""

if [[ "$ALL_PASS" == "true" ]]; then
  echo -e "${GREEN}${BOLD}"
  cat << 'SUCCESS_BANNER'
  ╔══════════════════════════════════════════════╗
  ║   Phase 0 Complete — All Checks Passed! ✓    ║
  ╚══════════════════════════════════════════════╝
SUCCESS_BANNER
  echo -e "${NC}"
else
  echo -e "${YELLOW}${BOLD}"
  echo "  Phase 0 complete with warnings — review errors above before proceeding."
  echo -e "${NC}"
fi

# =============================================================================
# SUMMARY + NEXT STEPS
# =============================================================================
source .bookbot_config

cat << SUMMARY

${BOLD}━━━ Deployment Summary ━━━${NC}

  Environment:          ${ENV}
  Resource Group:       ${RG}
  Azure Location:       ${AZURE_LOCATION}
  Key Vault:            https://${KV}.vault.azure.net/
  Service Bus:          ${SB}.servicebus.windows.net
  Storage Account:      ${STORAGE}
  PostgreSQL:           ${PSQL_HOST:-${PSQL}.postgres.database.azure.com}
  App Configuration:    https://${APP_CONFIG}.azconfig.io
  Container Apps Env:   ${CAE}

${BOLD}━━━ Next Steps ━━━${NC}

  Phase 1–3 (Cowork tasks):
  Open Claude Cowork on your desktop and paste prompts from:
  → docs/phases1-7-execution.md

  Phase 1 first Cowork prompt (copy this):
  ─────────────────────────────────────────
  I have a Python monorepo at ~/bookbot (or wherever you cloned it).
  Read bookbot_core/document_intelligence.py and bookbot_core/models.py.
  Build bookbot_ingestion/outlook_trigger.py per the spec in
  docs/phases1-7-execution.md Task 1.2.
  ─────────────────────────────────────────

  Monitor your deployment:
  → Azure Portal: https://portal.azure.com/#resource/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${RG}
  → App Insights:  search 'ai-law-${NAMING_PREFIX}-${ENV}' in portal

  Run tests any time:
  → source .venv/bin/activate && pytest tests/ -v

  Config saved to: .bookbot_config
  Progress saved to: .bookbot_bootstrap_state

  To re-run any step, delete its line from .bookbot_bootstrap_state

SUMMARY
