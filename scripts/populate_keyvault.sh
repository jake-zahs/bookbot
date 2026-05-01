#!/usr/bin/env bash
# scripts/populate_keyvault.sh
# ─────────────────────────────────────────────────────────────────────────────
# Populates Azure Key Vault with all secrets BookBot needs at runtime.
# Auto-discovers everything it can from Azure; only blocks on the two values
# that cannot be retrieved programmatically (QBO refresh token, Anthropic key).
#
# Usage:
#   ./scripts/populate_keyvault.sh              # audit — show status of every secret
#   ./scripts/populate_keyvault.sh --confirm    # write missing secrets
#   ./scripts/populate_keyvault.sh --confirm --force  # overwrite all secrets
#
# Prerequisites:
#   az login  (needs Key Vault Secrets Officer on the KV)
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; CYAN='\033[0;36m'; NC='\033[0m'
ok()    { echo -e "${GREEN}  ✓${NC} $*"; }
info()  { echo -e "${YELLOW}  →${NC} $*"; }
found() { echo -e "${CYAN}  ↑${NC} $*"; }
err()   { echo -e "${RED}  ✗${NC} $*" >&2; }

CONFIRM=false
FORCE=false
for arg in "$@"; do
  case "$arg" in
    --confirm) CONFIRM=true ;;
    --force)   FORCE=true ;;
  esac
done

# ── Discover Key Vault + resource group ────────────────────────────────────────
RG="${BOOKBOT_RG:-rg-bookbot-prod}"
info "Scanning resource group: $RG"

KV_NAME=$(az keyvault list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
[ -z "$KV_NAME" ] && { echo -e "${RED}  ✗ No Key Vault found in $RG — deploy infra first.${NC}" >&2; exit 1; }

SB_NS=$(az servicebus namespace list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")
PG_SERVER=$(az postgres flexible-server list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || echo "")

echo
echo "════════════════════════════════════════════════════"
echo "  BookBot Key Vault — secret population"
echo "  KV:  $KV_NAME"
echo "  RG:  $RG"
echo "  Mode: $($CONFIRM && echo 'LIVE' || echo 'AUDIT')"
$FORCE && echo "  ⚠  --force: existing secrets will be overwritten"
echo "════════════════════════════════════════════════════"
echo

MISSING=()   # secrets we can't auto-discover and aren't in KV

# ─────────────────────────────────────────────────────────────────────────────
# Helper: check if a secret already exists in KV (non-empty value)
# ─────────────────────────────────────────────────────────────────────────────
kv_exists() {
  local secret_name="$1"
  local val
  val=$(az keyvault secret show --vault-name "$KV_NAME" --name "$secret_name" --query value -o tsv 2>/dev/null || echo "")
  [ -n "$val" ]
}

# ─────────────────────────────────────────────────────────────────────────────
# Helper: set a secret (respects CONFIRM / FORCE)
# ─────────────────────────────────────────────────────────────────────────────
set_secret() {
  local name="$1"
  local value="$2"

  if [ -z "$value" ]; then
    err "$name — no value resolved; must be set manually"
    MISSING+=("$name")
    return
  fi

  if ! $FORCE && kv_exists "$name"; then
    ok "$name — already set in KV (use --force to overwrite)"
    return
  fi

  if $CONFIRM; then
    az keyvault secret set --vault-name "$KV_NAME" --name "$name" --value "$value" --output none
    ok "$name — written"
  else
    echo -e "  ${YELLOW}AUDIT${NC}  $name — would write (run with --confirm)"
  fi
}

# ─────────────────────────────────────────────────────────────────────────────
# 1. QBO OAuth refresh token
#    Cannot be auto-discovered — must come from $QBO_REFRESH_TOKEN env var.
#    Get it once via: https://developer.intuit.com/app/developer/playground
# ─────────────────────────────────────────────────────────────────────────────
echo "── QBO OAuth ──"
if [ -n "${QBO_REFRESH_TOKEN:-}" ]; then
  found "qbo-refresh-token sourced from \$QBO_REFRESH_TOKEN"
  set_secret "qbo-refresh-token" "$QBO_REFRESH_TOKEN"
else
  set_secret "qbo-refresh-token" ""   # will mark as missing if not in KV
fi
echo

# ─────────────────────────────────────────────────────────────────────────────
# 2. Anthropic API key
#    Cannot be auto-discovered — must come from $ANTHROPIC_API_KEY env var.
#    Get it from: https://console.anthropic.com → API Keys
# ─────────────────────────────────────────────────────────────────────────────
echo "── Anthropic API ──"
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  found "anthropic-api-key sourced from \$ANTHROPIC_API_KEY"
  set_secret "anthropic-api-key" "$ANTHROPIC_API_KEY"
else
  set_secret "anthropic-api-key" ""   # will mark as missing if not in KV
fi
echo

# ─────────────────────────────────────────────────────────────────────────────
# 3. PostgreSQL admin password
#    If not supplied via env var, retrieve from the Bicep deployment output
#    or from KV (if previously set). The orchestrator uses AAD token auth, so
#    this is only needed for human operator break-glass access (psql, DBeaver).
# ─────────────────────────────────────────────────────────────────────────────
echo "── PostgreSQL ──"
if [ -n "${PG_PASSWORD:-}" ]; then
  found "pg-password sourced from \$PG_PASSWORD"
  set_secret "pg-password" "$PG_PASSWORD"
elif [ -n "$PG_SERVER" ]; then
  # Try to pull the admin password from the most recent Bicep deployment output.
  # Bicep doesn't store PG passwords by default — if blank, mark as optional.
  BICEP_PG_PASS=$(az deployment sub show \
    --name "bookbot-prod-$(az deployment sub list --query 'sort_by(@, &properties.timestamp)[-1].name' -o tsv 2>/dev/null)" \
    --query 'properties.outputs.postgresAdminPassword.value' -o tsv 2>/dev/null || echo "")
  if [ -n "$BICEP_PG_PASS" ]; then
    found "pg-password resolved from Bicep deployment output"
    set_secret "pg-password" "$BICEP_PG_PASS"
  else
    # Not in deployment outputs — check if it's already in KV
    if kv_exists "pg-password"; then
      ok "pg-password — already set in KV"
    else
      info "pg-password — skipped (orchestrator uses AAD token auth; set \$PG_PASSWORD only if you need psql break-glass access)"
    fi
  fi
else
  info "pg-password — no Postgres server found in $RG; skipping"
fi
echo

# ─────────────────────────────────────────────────────────────────────────────
# 4. Service Bus connection string (auto-fetched from the SB namespace)
#    Only needed for local dev / non-MI connections. Production uses MI.
# ─────────────────────────────────────────────────────────────────────────────
echo "── Service Bus ──"
if [ -n "$SB_NS" ]; then
  SB_CONN=$(az servicebus namespace authorization-rule keys list \
    -g "$RG" --namespace-name "$SB_NS" --name RootManageSharedAccessKey \
    --query primaryConnectionString -o tsv 2>/dev/null || echo "")
  if [ -n "$SB_CONN" ]; then
    found "sb-connection-string auto-fetched from namespace $SB_NS"
    set_secret "sb-connection-string" "$SB_CONN"
  else
    info "sb-connection-string — couldn't fetch (need Service Bus Data Owner role); skipping"
  fi
else
  info "sb-connection-string — no Service Bus found in $RG; skipping"
fi
echo

# ─────────────────────────────────────────────────────────────────────────────
# 5. Teams webhook (optional)
# ─────────────────────────────────────────────────────────────────────────────
echo "── Teams webhook (optional) ──"
if [ -n "${TEAMS_WEBHOOK_URL:-}" ]; then
  found "teams-webhook-url sourced from \$TEAMS_WEBHOOK_URL"
  set_secret "teams-webhook-url" "$TEAMS_WEBHOOK_URL"
elif kv_exists "teams-webhook-url"; then
  ok "teams-webhook-url — already set in KV"
else
  info "teams-webhook-url — not set (optional; skipping)"
fi
echo

# ─────────────────────────────────────────────────────────────────────────────
# Summary
# ─────────────────────────────────────────────────────────────────────────────
echo "════════════════════════════════════════════════════"
if [ ${#MISSING[@]} -gt 0 ]; then
  echo -e "${RED}  ✗ Secrets that must be provided manually:${NC}"
  for s in "${MISSING[@]}"; do
    case "$s" in
      qbo-refresh-token)
        echo "    QBO_REFRESH_TOKEN — get from https://developer.intuit.com/app/developer/playground"
        echo "      → Select your app, authorize realm 9341456944061074, copy the refresh_token"
        ;;
      anthropic-api-key)
        echo "    ANTHROPIC_API_KEY — get from https://console.anthropic.com → API Keys"
        ;;
      *)
        echo "    $s"
        ;;
    esac
  done
  echo
  echo "  Once you have them, run:"
  for s in "${MISSING[@]}"; do
    case "$s" in
      qbo-refresh-token) echo "    export QBO_REFRESH_TOKEN='ABxxxx...'" ;;
      anthropic-api-key) echo "    export ANTHROPIC_API_KEY='sk-ant-...'" ;;
    esac
  done
  echo "  ./scripts/populate_keyvault.sh --confirm"
else
  if $CONFIRM; then
    ok "All secrets populated in $KV_NAME"
    echo
    echo "  Next: trigger a deploy to pick up the new secrets"
    echo "    git commit --allow-empty -m 'chore: trigger deploy after KV secrets set'"
    echo "    git push origin main"
  else
    ok "All secrets are present in KV. Run with --confirm to write any that are missing."
  fi
fi
