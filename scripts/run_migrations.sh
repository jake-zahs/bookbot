#!/usr/bin/env bash
# run_migrations.sh — run Alembic schema migrations against prod Postgres
#
# Usage:
#   ./scripts/run_migrations.sh [--dry-run]
#
# What it does:
#   1. Resolves Postgres host + user from Azure CLI (or env overrides)
#   2. Acquires an AAD access token for the Postgres resource
#   3. Builds a psycopg2-compatible DATABASE_URL with the token as password
#   4. Activates the local venv (if present)
#   5. Runs: alembic upgrade head
#
# Environment overrides (all optional):
#   PG_HOST    — override auto-detected host (e.g. pg-bookbot-kyf5qr.postgres.database.azure.com)
#   PG_USER    — override AAD username (e.g. caj-bookbot-prod-orchestrator@<tenant>)
#   PG_DB      — database name (default: bookbot)
#
# Prerequisites:
#   - az CLI logged in with an account that has AAD role on the Postgres server
#   - Python + alembic installed (or venv activated)
#   - The repo root is the working directory (alembic.ini lives there)

set -uo pipefail

DRY_RUN=false
for arg in "$@"; do
  case $arg in
    --dry-run) DRY_RUN=true ;;
  esac
done

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log()  { echo -e "${GREEN}[migrate]${NC} $*"; }
warn() { echo -e "${YELLOW}[warn]${NC} $*"; }
err()  { echo -e "${RED}[fail]${NC} $*"; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$REPO_ROOT" || err "Cannot cd to repo root: $REPO_ROOT"

# ── Step 1: Resolve Postgres host ─────────────────────────────────────────────
if [ -n "${PG_HOST:-}" ]; then
  log "Using PG_HOST override: $PG_HOST"
else
  log "Step 1: Detecting Postgres host from Azure..."
  RG="${BOOKBOT_RG:-rg-bookbot-prod}"
  # az resource list returns name but NOT properties.fullyQualifiedDomainName for
  # Flexible Servers (nested property not included in list output). Derive FQDN
  # from the server name using Azure's deterministic naming convention, exactly as
  # scripts/deploy_function_apps.sh does.
  PG_SERVER_NAME=$(az resource list \
    --resource-group "$RG" \
    --resource-type "Microsoft.DBforPostgreSQL/flexibleServers" \
    --query '[0].name' -o tsv 2>/dev/null | head -1)

  if [ -z "$PG_SERVER_NAME" ]; then
    # Fall back: search across all resource groups
    PG_SERVER_NAME=$(az resource list \
      --resource-type "Microsoft.DBforPostgreSQL/flexibleServers" \
      --query "[?contains(name,'bookbot')].name" -o tsv 2>/dev/null | head -1)
  fi

  if [ -z "$PG_SERVER_NAME" ]; then
    err "No PostgreSQL Flexible Server found. Set PG_HOST env var to override (e.g. PG_HOST=pg-kyf5qr-bookbot-prod.postgres.database.azure.com)"
    exit 1
  fi

  PG_HOST="${PG_SERVER_NAME}.postgres.database.azure.com"
  log "  Detected server: $PG_SERVER_NAME"
  log "  Derived host: $PG_HOST"
fi

# ── Step 2: Resolve Postgres AAD user ─────────────────────────────────────────
if [ -n "${PG_USER:-}" ]; then
  log "Using PG_USER override: $PG_USER"
else
  # The AAD user for Postgres is the managed identity name (= the Container App Job name).
  # For local runs, it's the signed-in Azure CLI user's UPN.
  PG_USER=$(az account show --query "user.name" -o tsv 2>/dev/null || echo "")
  if [ -z "$PG_USER" ]; then
    err "Cannot determine PG_USER. Log in with 'az login' or set PG_USER env var."
  fi
  log "  Using AAD user: $PG_USER"
fi

PG_DB="${PG_DB:-bookbot}"

# ── Step 3: Acquire AAD access token for Postgres ─────────────────────────────
log "Step 3: Acquiring AAD token for Postgres resource..."
TOKEN=$(az account get-access-token \
  --resource "https://ossrdbms-aad.database.windows.net" \
  --query "accessToken" \
  -o tsv 2>/dev/null)

if [ -z "$TOKEN" ]; then
  err "Failed to acquire AAD token. Ensure 'az login' is complete and the account has Postgres AAD access."
fi
log "  Token acquired (${#TOKEN} chars) ✓"

# ── Step 4: Build DATABASE_URL ────────────────────────────────────────────────
# psycopg2 format: postgresql+psycopg2://USER:PASSWORD@HOST/DB?sslmode=require
# The token is URL-encoded via Python to handle any special characters.
DATABASE_URL=$(python3 -c "
import urllib.parse, sys
user = sys.argv[1]
token = sys.argv[2]
host = sys.argv[3]
db = sys.argv[4]
encoded = urllib.parse.quote(token, safe='')
print(f'postgresql+psycopg2://{user}:{encoded}@{host}/{db}?sslmode=require')
" "$PG_USER" "$TOKEN" "$PG_HOST" "$PG_DB")

log "  DATABASE_URL built (token redacted): postgresql+psycopg2://${PG_USER}:***@${PG_HOST}/${PG_DB}?sslmode=require"

# ── Step 5: Activate venv ─────────────────────────────────────────────────────
if [ -f "$REPO_ROOT/.venv-wsl/bin/activate" ]; then
  source "$REPO_ROOT/.venv-wsl/bin/activate"
  log "Activated .venv-wsl"
elif [ -f "$REPO_ROOT/.venv/bin/activate" ]; then
  source "$REPO_ROOT/.venv/bin/activate"
  log "Activated .venv"
else
  warn "No venv found — using system Python. Install alembic + psycopg2 if missing."
fi

# ── Step 6: Run Alembic ───────────────────────────────────────────────────────
if [ "$DRY_RUN" = true ]; then
  warn "DRY RUN — would run: DATABASE_URL=... alembic upgrade head"
  log "Current revision:"
  DATABASE_URL="$DATABASE_URL" alembic current 2>/dev/null || warn "alembic current failed (schema may not exist yet)"
  exit 0
fi

log "Step 6: Running alembic upgrade head..."
DATABASE_URL="$DATABASE_URL" alembic upgrade head

log ""
log "=== Migration complete ==="
log "Current revision:"
DATABASE_URL="$DATABASE_URL" alembic current
