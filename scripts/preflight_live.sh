#!/usr/bin/env bash
# scripts/preflight_live.sh
# -----------------------------------------------------------------------------
# Purpose
#   Pre-flight live-environment audit for the BookBot orchestrator boot path.
#   Verifies that every Azure resource the runtime expects to find ALREADY
#   EXISTS on the kyf5qr live stack (rg-forgepromo-prod). It checks but does
#   NOT mutate -- a separate debug thread is actively triggering the
#   orchestrator and we don't want to race container creation or db restore.
#
# Failure-mode hypothesis being tested
#   Settings + feature-flag bootstrap have already passed. The next layer of
#   failures will hit when the orchestrator (or its sibling Functions hosts)
#   first dereferences:
#     - the `bookbot` Postgres database on psql-kyf5qr-forgepromo-prod
#     - blob containers on stkyf5qrforgepromoprod (raw-docs, parsed-docs,
#       error-docs, reports, prompts, orchestrator-batches, ingest-state,
#       ingest-budget). Only `prompts` was migrated from the orphan stack.
#     - the alembic schema head -- migrations/versions/ has only one revision
#       (001_initial_schema) and the chain has likely never been applied to
#       the live psql server.
#
# How to run
#   From the repo root, with `az login` already complete and the active
#   subscription pointed at the prod tenant:
#       bash scripts/preflight_live.sh
#
# IMPORTANT: this script does NOT use `set -e`. We want every check to run
# even when earlier ones fail so the operator gets a complete picture in one
# pass. A FIX PLAN section is printed at the bottom with ready-to-run `az`
# commands for each MISSING item.
# -----------------------------------------------------------------------------

# Live-stack identifiers (kyf5qr suffix is the live stack per memory note;
# bare *-forgepromo-prod resources are pre-uniqueString orphans).
RG="rg-forgepromo-prod"
STORAGE="stkyf5qrforgepromoprod"
PSQL="psql-kyf5qr-forgepromo-prod"
DB_NAME="bookbot"

# Containers the runtime expects. Sourced from:
#   bookbot_ingestion/{csv,http,outlook,sharepoint}_trigger.py  -> raw-docs
#   bookbot_ingestion/sharepoint_trigger.py                     -> ingest-state
#   bookbot_ingestion/budget_counter.py                         -> ingest-budget
#   bookbot_orchestrator/batch_dispatcher.py                    -> orchestrator-batches
#   bookbot_orchestrator/prompt_builder.py + bootstrap.sh       -> prompts
#   infra/modules/storage.bicep                                 -> parsed-docs, error-docs, reports
EXPECTED_CONTAINERS=(
  "raw-docs"
  "parsed-docs"
  "error-docs"
  "reports"
  "prompts"
  "orchestrator-batches"
  "ingest-state"
  "ingest-budget"
)

# Alembic head expected by the codebase. Parsed below from migrations/versions/.
EXPECTED_ALEMBIC_HEAD=""

# Results accumulators
PASS_COUNT=0
FAIL_COUNT=0
MISSING_ITEMS=()
FIX_PLAN=()

note_pass() {
  PASS_COUNT=$((PASS_COUNT + 1))
  echo "PASS: $1"
}

note_missing() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  MISSING_ITEMS+=("$1")
  echo "MISSING: $1"
}

# -----------------------------------------------------------------------------
# 1. Blob container existence on stkyf5qrforgepromoprod
# -----------------------------------------------------------------------------
echo "=========================================================="
echo "Checking blob containers on $STORAGE ..."
echo "=========================================================="
for container in "${EXPECTED_CONTAINERS[@]}"; do
  exists_json=$(az storage container exists \
    --account-name "$STORAGE" \
    --name "$container" \
    --auth-mode login \
    -o json 2>/dev/null)
  # `az storage container exists` prints {"exists": true|false}. Parse
  # without jq to keep the script dependency-free.
  if echo "$exists_json" | grep -q '"exists": true'; then
    note_pass "blob container '$container' exists"
  else
    note_missing "blob container '$container'"
    FIX_PLAN+=("az storage container create --account-name $STORAGE --name $container --auth-mode login")
  fi
done

# -----------------------------------------------------------------------------
# 2. Postgres database list on psql-kyf5qr-forgepromo-prod
# -----------------------------------------------------------------------------
echo
echo "=========================================================="
echo "Checking Postgres databases on $PSQL ..."
echo "=========================================================="
db_list_json=$(az postgres flexible-server db list \
  -g "$RG" -s "$PSQL" \
  -o json 2>/dev/null)

if [ -z "$db_list_json" ]; then
  note_missing "could not list databases on $PSQL (auth or server-state issue)"
  FIX_PLAN+=("az postgres flexible-server show -g $RG -n $PSQL  # verify server is running")
else
  # Look for "name": "bookbot" in the JSON. Avoids jq dependency.
  if echo "$db_list_json" | grep -q "\"name\": \"$DB_NAME\""; then
    note_pass "postgres database '$DB_NAME' exists on $PSQL"
  else
    note_missing "postgres database '$DB_NAME' on $PSQL"
    FIX_PLAN+=("az postgres flexible-server db create -g $RG -s $PSQL -d $DB_NAME")
  fi
fi

# -----------------------------------------------------------------------------
# 3. Alembic head expected by the codebase
# -----------------------------------------------------------------------------
echo
echo "=========================================================="
echo "Resolving alembic head expected by migrations/ ..."
echo "=========================================================="

# Find the alembic versions directory relative to this script.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VERSIONS_DIR="$REPO_ROOT/migrations/versions"

if [ ! -d "$VERSIONS_DIR" ]; then
  note_missing "migrations/versions/ directory at $VERSIONS_DIR"
  FIX_PLAN+=("# migrations/versions/ not found -- check repo layout")
else
  # Count revision files (excluding __init__.py).
  REV_COUNT=$(find "$VERSIONS_DIR" -maxdepth 1 -type f -name '*.py' \
    ! -name '__init__.py' | wc -l | tr -d ' ')
  echo "  alembic version files found: $REV_COUNT"

  # Try to read `revision = "..."` from each file. If absent, fall back to
  # the filename stem (alembic accepts the file's slug as the rev id when
  # the constant is omitted only in very old alembic; modern alembic
  # REQUIRES the constant, so absence is itself a finding worth flagging).
  HEADS=()
  for f in "$VERSIONS_DIR"/*.py; do
    [ "$(basename "$f")" = "__init__.py" ] && continue
    # Look for: revision = "xxx"  (or single quotes)
    rev=$(grep -E "^revision\s*[:=]" "$f" \
      | head -n1 \
      | sed -E "s/.*[=:][^\"']*[\"']([^\"']+)[\"'].*/\1/")
    if [ -z "$rev" ]; then
      # Fallback: strip extension; alembic *file slug* is informational only,
      # but it lets the operator at least see what migration is on disk.
      rev="(no 'revision =' constant; filename stem: $(basename "$f" .py))"
    fi
    HEADS+=("$rev")
  done

  # In a single-revision chain the only file IS the head. With multiple
  # revisions we'd need to walk down_revision pointers; emit all candidates
  # so the operator can spot a missing chain link.
  if [ "$REV_COUNT" -eq 1 ]; then
    EXPECTED_ALEMBIC_HEAD="${HEADS[0]}"
    note_pass "alembic head expected by code: $EXPECTED_ALEMBIC_HEAD"
  else
    echo "  Multiple revisions present; candidate heads (resolve manually):"
    for h in "${HEADS[@]}"; do
      echo "    - $h"
    done
    EXPECTED_ALEMBIC_HEAD="(multiple — see list above)"
    note_pass "alembic revisions enumerated ($REV_COUNT files)"
  fi

  echo
  echo "  NOTE: this script does NOT compare the expected head against the"
  echo "        live alembic_version table (per task scope). To verify the"
  echo "        live server, run from a host that can reach $PSQL:"
  echo "          DATABASE_URL=postgresql+asyncpg://<aad-user>@$PSQL.postgres.database.azure.com/$DB_NAME"
  echo "          alembic current"
fi

# -----------------------------------------------------------------------------
# Summary
# -----------------------------------------------------------------------------
TOTAL=$((PASS_COUNT + FAIL_COUNT))
echo
echo "=========================================================="
echo "SUMMARY"
echo "=========================================================="
echo "PASS: $PASS_COUNT/$TOTAL checks"
if [ "$FAIL_COUNT" -gt 0 ]; then
  echo -n "MISSING: "
  ( IFS=', '; echo "${MISSING_ITEMS[*]}" )
else
  echo "MISSING: (none)"
fi
echo "Expected alembic head (per repo): $EXPECTED_ALEMBIC_HEAD"

# -----------------------------------------------------------------------------
# Fix plan
# -----------------------------------------------------------------------------
echo
echo "=========================================================="
echo "FIX PLAN"
echo "=========================================================="
if [ "${#FIX_PLAN[@]}" -eq 0 ]; then
  echo "(nothing to fix — all checks passed)"
else
  echo "# Run these from a shell that's already 'az login'-ed and pointed at"
  echo "# the prod subscription. Review each command before executing — do"
  echo "# NOT pipe this section into bash blindly while the orchestrator is"
  echo "# being live-debugged in another thread."
  echo
  for cmd in "${FIX_PLAN[@]}"; do
    echo "$cmd"
  done
  echo
  echo "# After fixes, re-run: bash scripts/preflight_live.sh"
  echo "# If the alembic_version table is empty / behind on $PSQL, also run:"
  echo "#   DATABASE_URL=postgresql+asyncpg://<aad-user>@$PSQL.postgres.database.azure.com/$DB_NAME alembic upgrade head"
fi

# Exit non-zero if anything was missing, so CI / wrapper scripts can detect.
if [ "$FAIL_COUNT" -gt 0 ]; then
  exit 2
fi
exit 0
