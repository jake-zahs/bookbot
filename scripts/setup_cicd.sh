#!/usr/bin/env bash
# scripts/setup_cicd.sh
# ─────────────────────────────────────────────────────────────────────────────
# One-shot script that:
#   1. Syncs the Cowork workspace folder → git repo
#   2. Commits and pushes to main
#   3. Creates Azure AD app registration + OIDC federated credentials
#   4. Assigns Contributor (sub) + AcrPush (ACR) RBAC roles
#   5. Sets the 4 required GitHub Actions secrets via `gh` CLI
#
# Self-correcting: every step checks for existing resources and skips/updates
# rather than failing. Re-running the script is always safe.
#
# Usage:
#   ./scripts/setup_cicd.sh                 # dry-run — prints plan
#   ./scripts/setup_cicd.sh --confirm       # executes everything
#   ./scripts/setup_cicd.sh --confirm --skip-git    # skip git sync/push
#   ./scripts/setup_cicd.sh --confirm --skip-oidc   # skip OIDC/RBAC/secrets
#
# Prerequisites (all must be in PATH):
#   az   — logged in:   az login
#   git  — with remote origin pointing at GitHub
#   gh   — logged in:   gh auth login
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

# ── Config ─────────────────────────────────────────────────────────────────

# Workspace folder (where Cowork / Claude writes files)
WORKSPACE="/mnt/c/Users/Jake/OneDrive - forgepromo com/IT/Applications/AI Bookkeeper/files/bookbot"

# Git repository (your actual git checkout)
GIT_REPO="$HOME/IT/Application/code/bookbot"

# Azure resource group (the live environment)
RG="${BOOKBOT_RG:-rg-bookbot-prod}"

# Name for the Azure AD app registration used by GitHub Actions
APP_NAME="bookbot-github-actions"

# ── Argument parsing ────────────────────────────────────────────────────────

DRY_RUN=true
SKIP_GIT=false
SKIP_OIDC=false
DEPLOY_INFRA=false
RESUME_OIDC=false   # skip git+infra, run OIDC+secrets only (use after infra already deployed)
ACR_NAME_OVERRIDE=""

for arg in "$@"; do
  case "$arg" in
    --confirm)      DRY_RUN=false ;;
    --skip-git)     SKIP_GIT=true ;;
    --skip-oidc)    SKIP_OIDC=true ;;
    --deploy-infra) DEPLOY_INFRA=true ;;
    --resume-oidc)  RESUME_OIDC=true; SKIP_GIT=true; DEPLOY_INFRA=false ;;
    --rg=*)         RG="${arg#*=}" ;;
    --acr=*)        ACR_NAME_OVERRIDE="${arg#*=}" ;;
    -h|--help)
      grep '^#' "$0" | head -30
      exit 0
      ;;
  esac
done

# ── Helpers ─────────────────────────────────────────────────────────────────

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

ok()   { echo -e "${GREEN}  ✓${NC} $*"; }
info() { echo -e "${YELLOW}  →${NC} $*"; }
err()  { echo -e "${RED}  ✗ ERROR:${NC} $*" >&2; }

run() {
  if $DRY_RUN; then
    echo "    [dry-run] $*"
  else
    eval "$@"
  fi
}

run_capture() {
  # Like run() but returns output even in dry-run (for read-only az queries)
  eval "$@"
}

header() {
  echo
  echo "══════════════════════════════════════════════════════════"
  echo "  $*"
  echo "══════════════════════════════════════════════════════════"
}

# ── Preflight checks ────────────────────────────────────────────────────────

header "BookBot CI/CD setup — preflight"

echo "  Mode:      $($DRY_RUN && echo 'DRY-RUN (re-run with --confirm)' || echo 'LIVE')"
echo "  RG:        $RG"
echo "  Workspace: $WORKSPACE"
echo "  Git repo:  $GIT_REPO"

PREFLIGHT_OK=true

# az
if ! az account show > /dev/null 2>&1; then
  err "Not logged into Azure. Run: az login"
  PREFLIGHT_OK=false
else
  SUBSCRIPTION_ID=$(az account show --query id -o tsv)
  TENANT_ID=$(az account show --query tenantId -o tsv)
  ok "Azure: subscription $SUBSCRIPTION_ID"
fi

# git
if ! git -C "$GIT_REPO" rev-parse --git-dir > /dev/null 2>&1; then
  err "Git repo not found at $GIT_REPO"
  PREFLIGHT_OK=false
else
  GITHUB_REMOTE=$(git -C "$GIT_REPO" remote get-url origin 2>/dev/null || echo "")
  if [ -z "$GITHUB_REMOTE" ]; then
    err "No git remote 'origin' configured in $GIT_REPO"
    PREFLIGHT_OK=false
  else
    # Extract org/repo from https or ssh remote
    GITHUB_REPO=$(echo "$GITHUB_REMOTE" \
      | sed -E 's|.*github\.com[:/]||; s|\.git$||')
    ok "GitHub remote: $GITHUB_REPO"
  fi
fi

# gh CLI
if ! gh auth status > /dev/null 2>&1; then
  err "GitHub CLI not logged in. Run: gh auth login"
  PREFLIGHT_OK=false
else
  ok "GitHub CLI: authenticated"
fi

# ACR (discover from resource group — may not exist yet if infra not deployed)
if [ -n "$ACR_NAME_OVERRIDE" ]; then
  ACR_NAME="$ACR_NAME_OVERRIDE"
  ACR_LOGIN_SERVER=$(az acr show -n "$ACR_NAME" --query loginServer -o tsv 2>/dev/null || echo "")
  ok "ACR: $ACR_NAME ($ACR_LOGIN_SERVER) [override]"
else
  ACR_NAME=$(az acr list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
  if [ -z "$ACR_NAME" ]; then
    info "No ACR found in $RG yet — infra not deployed. Add --deploy-infra to create it."
    ACR_NAME=""
    ACR_LOGIN_SERVER=""
    DEPLOY_INFRA=true   # auto-enable infra deploy when ACR is missing
  else
    ACR_LOGIN_SERVER=$(az acr show -n "$ACR_NAME" --query loginServer -o tsv)
    ok "ACR: $ACR_NAME ($ACR_LOGIN_SERVER)"
  fi
fi

if ! $PREFLIGHT_OK; then
  echo
  err "Preflight failed — fix the errors above and re-run."
  exit 1
fi

# ── Step 1: Git sync ─────────────────────────────────────────────────────────

if ! $SKIP_GIT; then
  header "[1/3] Git sync — workspace → repo → push"

  info "Syncing changed files from Cowork workspace to git repo..."

  # List of directories/files managed by Cowork that need to be synced
  SYNC_TARGETS=(
    "bookbot_core"
    "bookbot_orchestrator"
    "bookbot_ingestion"
    "bookbot_qbo"
    "bookbot_qbo_consumer"
    "bookbot_exception_api"
    "bookbot_exception_app"
    "bookbot_recon"
    "infra"
    "scripts"
    "docs"
    "demo"
    "migrations"
    ".github"
    "pyproject.toml"
    "alembic.ini"
  )

  for target in "${SYNC_TARGETS[@]}"; do
    src="$WORKSPACE/$target"
    dst="$GIT_REPO/$target"
    if [ -e "$src" ]; then
      run "rsync -a --delete '$src' '$GIT_REPO/'"
      info "  synced: $target"
    fi
  done

  cd "$GIT_REPO"

  # Check if there is anything to commit
  if git diff --quiet && git diff --cached --quiet && [ -z "$(git status --short)" ]; then
    ok "Git: working tree clean — nothing to commit"
  else
    info "Staging all changes..."
    run "git add -A"

    COMMIT_MSG="chore: sync workspace — event-driven arch, QBO adapters, CI/CD, notifications"
    run "git commit -m '$COMMIT_MSG'"
    run "git push origin main"
    ok "Git: pushed to origin/main"
  fi
else
  info "Skipping git sync (--skip-git)"
fi

# ── Step 1b: Deploy Azure infrastructure (if ACR missing) ────────────────────

if $DEPLOY_INFRA; then
  header "[1b/3] Bicep infra deploy — creates ACR, Service Bus, Key Vault, etc."

  BICEP_FILE="$GIT_REPO/infra/main.bicep"
  if [ ! -f "$BICEP_FILE" ]; then
    BICEP_FILE="$WORKSPACE/infra/main.bicep"
  fi

  info "Template: $BICEP_FILE"
  info "Scope:    subscription $SUBSCRIPTION_ID"
  info "Note: deployApps=false — this creates infra only (no Docker images needed yet)"

  # Run synchronously (no --no-wait) so we block until Azure finishes.
  # Typical duration: 4-8 minutes.  The terminal will show ARM progress.
  run "az deployment sub create \
    --location eastus2 \
    --template-file '$BICEP_FILE' \
    --parameters env=prod namingPrefix=bookbot deployApps=false batchDryRun=true \
    --name bookbot-infra-\$(date +%Y%m%dT%H%M%S)"

  if ! $DRY_RUN; then
    # Re-discover ACR now that infra exists
    ACR_NAME=$(az acr list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
    if [ -n "$ACR_NAME" ]; then
      ACR_LOGIN_SERVER=$(az acr show -n "$ACR_NAME" --query loginServer -o tsv)
      ok "ACR now available: $ACR_NAME ($ACR_LOGIN_SERVER)"
    else
      err "ACR not found after deploy. Check status then re-run with --resume-oidc:"
      echo "    az deployment sub list --query '[0].{name:name,state:properties.provisioningState}' -o table"
      echo "    ./scripts/setup_cicd.sh --confirm --resume-oidc"
      exit 1
    fi
  else
    ACR_LOGIN_SERVER="<will-be-set-after-infra-deploy>"
  fi
fi

# ── Step 2: Azure OIDC setup ─────────────────────────────────────────────────

if ! $SKIP_OIDC; then
  header "[2/3] Azure OIDC — app registration + federated credentials + RBAC"

  # ── App registration (idempotent) ──────────────────────────────────────────
  info "Checking for existing app registration '$APP_NAME'..."
  EXISTING_APP_ID=$(az ad app list --display-name "$APP_NAME" --query '[0].appId' -o tsv 2>/dev/null || echo "")

  if [ -n "$EXISTING_APP_ID" ]; then
    APP_ID="$EXISTING_APP_ID"
    ok "App registration already exists: $APP_ID"
  else
    info "Creating app registration '$APP_NAME'..."
    run "APP_ID=\$(az ad app create --display-name '$APP_NAME' --query appId -o tsv)"
    if ! $DRY_RUN; then
      ok "App registration created: $APP_ID"
    else
      APP_ID="<DRY-RUN-APP-ID>"
    fi
  fi

  # ── Service principal (idempotent) ─────────────────────────────────────────
  if ! $DRY_RUN; then
    EXISTING_SP=$(az ad sp show --id "$APP_ID" --query id -o tsv 2>/dev/null || echo "")
    if [ -z "$EXISTING_SP" ]; then
      info "Creating service principal..."
      az ad sp create --id "$APP_ID" > /dev/null
      ok "Service principal created"
    else
      ok "Service principal already exists"
    fi
  fi

  # ── Federated credentials ──────────────────────────────────────────────────
  for cred_name in "github-main" "github-prs"; do
    if [ "$cred_name" = "github-main" ]; then
      SUBJECT="repo:${GITHUB_REPO}:ref:refs/heads/main"
    else
      SUBJECT="repo:${GITHUB_REPO}:pull_request"
    fi

    CRED_EXISTS=false
    if ! $DRY_RUN; then
      CRED_EXISTS_CHECK=$(az ad app federated-credential list --id "$APP_ID" \
        --query "[?name=='$cred_name'] | length(@)" -o tsv 2>/dev/null || echo "0")
      [ "$CRED_EXISTS_CHECK" -gt 0 ] && CRED_EXISTS=true
    fi

    if $CRED_EXISTS; then
      ok "Federated credential '$cred_name' already exists — skipping"
    else
      info "Adding federated credential: $cred_name ($SUBJECT)"
      CRED_JSON="{
        \"name\": \"$cred_name\",
        \"issuer\": \"https://token.actions.githubusercontent.com\",
        \"subject\": \"$SUBJECT\",
        \"audiences\": [\"api://AzureADTokenExchange\"]
      }"
      run "az ad app federated-credential create --id '$APP_ID' --parameters '$CRED_JSON' > /dev/null"
      ok "  added: $cred_name"
    fi
  done

  # ── RBAC — Contributor at subscription scope ───────────────────────────────
  info "Checking Contributor role on subscription..."
  if ! $DRY_RUN; then
    CONTRIB_EXISTS=$(az role assignment list \
      --assignee "$APP_ID" --role Contributor \
      --scope "/subscriptions/$SUBSCRIPTION_ID" \
      --query 'length(@)' -o tsv 2>/dev/null || echo "0")
  else
    CONTRIB_EXISTS="0"
  fi

  if [ "$CONTRIB_EXISTS" -gt 0 ] 2>/dev/null; then
    ok "Contributor role already assigned"
  else
    info "Assigning Contributor on /subscriptions/$SUBSCRIPTION_ID..."
    run "az role assignment create \
      --assignee '$APP_ID' \
      --role Contributor \
      --scope '/subscriptions/$SUBSCRIPTION_ID' > /dev/null"
    ok "Contributor assigned"
  fi

  # ── RBAC — AcrPush on ACR ─────────────────────────────────────────────────
  if [ -z "$ACR_NAME" ]; then
    info "ACR not found — skipping AcrPush assignment (re-run after infra deploy)"
    ACR_ID=""
  else
  ACR_ID=$(az acr show -n "$ACR_NAME" --query id -o tsv)
  info "Checking AcrPush role on ACR $ACR_NAME..."
  if ! $DRY_RUN; then
    ACRPUSH_EXISTS=$(az role assignment list \
      --assignee "$APP_ID" --role AcrPush \
      --scope "$ACR_ID" \
      --query 'length(@)' -o tsv 2>/dev/null || echo "0")
  else
    ACRPUSH_EXISTS="0"
  fi

  if [ "$ACRPUSH_EXISTS" -gt 0 ] 2>/dev/null; then
    ok "AcrPush role already assigned"
  else
    info "Assigning AcrPush on $ACR_NAME..."
    run "az role assignment create \
      --assignee '$APP_ID' \
      --role AcrPush \
      --scope '$ACR_ID' > /dev/null"
    ok "AcrPush assigned"
  fi
  fi  # end ACR_NAME check

else
  info "Skipping OIDC setup (--skip-oidc)"
fi

# ── Step 3: GitHub secrets ────────────────────────────────────────────────────

if ! $SKIP_OIDC; then
  header "[3/3] GitHub secrets — setting 4 Actions secrets via gh CLI"

  if $DRY_RUN; then
    echo "    [dry-run] gh secret set AZURE_CLIENT_ID        --body '<APP_ID>'"
    echo "    [dry-run] gh secret set AZURE_TENANT_ID        --body '$TENANT_ID'"
    echo "    [dry-run] gh secret set AZURE_SUBSCRIPTION_ID  --body '$SUBSCRIPTION_ID'"
    echo "    [dry-run] gh secret set ACR_LOGIN_SERVER        --body '$ACR_LOGIN_SERVER'"
  else
    gh secret set AZURE_CLIENT_ID       --repo "$GITHUB_REPO" --body "$APP_ID"
    ok "Secret set: AZURE_CLIENT_ID"
    gh secret set AZURE_TENANT_ID       --repo "$GITHUB_REPO" --body "$TENANT_ID"
    ok "Secret set: AZURE_TENANT_ID"
    gh secret set AZURE_SUBSCRIPTION_ID --repo "$GITHUB_REPO" --body "$SUBSCRIPTION_ID"
    ok "Secret set: AZURE_SUBSCRIPTION_ID"
    gh secret set ACR_LOGIN_SERVER      --repo "$GITHUB_REPO" --body "$ACR_LOGIN_SERVER"
    ok "Secret set: ACR_LOGIN_SERVER"
  fi
fi

# ── Summary ───────────────────────────────────────────────────────────────────

header "Done"

if $DRY_RUN; then
  echo
  echo "  DRY RUN — no changes made."
  echo "  Re-run with --confirm to execute."
  echo
  echo "  Full run:        ./scripts/setup_cicd.sh --confirm"
  echo "  Git only:        ./scripts/setup_cicd.sh --confirm --skip-oidc"
  echo "  OIDC/secrets only: ./scripts/setup_cicd.sh --confirm --skip-git"
else
  echo
  echo "  All steps complete. Next:"
  echo
  echo "  1. Open GitHub → Actions tab"
  echo "  2. Select 'BookBot CI' workflow → Run workflow (manual trigger)"
  echo "  3. Confirm 'azure/login' step passes — OIDC is wired correctly"
  echo "  4. On success, push any commit to main to trigger the deploy workflow"
  echo
  if [ -n "${APP_ID:-}" ]; then
    echo "  App registration client ID (AZURE_CLIENT_ID): $APP_ID"
  fi
fi
