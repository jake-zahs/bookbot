#!/usr/bin/env python3
"""
apply_fixes.py — applies the CI/CD hardening batch to the git repo.
Run from the repo root: python3 apply_fixes.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).parent
errors = []

def patch(path_str, old, new, label):
    p = ROOT / path_str
    if not p.exists():
        errors.append(f"MISSING: {path_str}")
        return
    content = p.read_text()
    if old not in content:
        if new.split('\n')[-1].strip() in content or '!skipPostgresqlDeploy' in content:
            print(f"  SKIP (already applied): {label}")
            return
        errors.append(f"PATTERN NOT FOUND in {path_str}: {label}")
        return
    p.write_text(content.replace(old, new))
    print(f"  OK: {label}")

def write_file(path_str, content, label):
    p = ROOT / path_str
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    print(f"  OK: {label}")

print("=== Applying CI/CD hardening fixes ===\n")

# ── Fix 1: main.bicep — gate orchestratorPgAdmin on !skipPostgresqlDeploy ────
patch(
    "infra/main.bicep",
    "module orchestratorPgAdmin 'modules/postgresAdmin.bicep' = if (deployApps) {",
    (
        "// Also guarded by !skipPostgresqlDeploy: creating a flexibleServers/administrators\n"
        "// child resource is a Postgres control-plane write that fails in offer-restricted\n"
        "// regions (e.g. eastus) even when the server itself already exists. When\n"
        "// skipPostgresqlDeploy=true the server is pre-existing and its AAD admin record\n"
        "// was set on first deploy — skipping here is safe.\n"
        "module orchestratorPgAdmin 'modules/postgresAdmin.bicep' = if (deployApps && !skipPostgresqlDeploy) {"
    ),
    "orchestratorPgAdmin condition: deployApps && !skipPostgresqlDeploy",
)

# ── Fix 2: deploy_function_apps.sh — error accumulation + PG_HOST ─────────────
patch(
    "scripts/deploy_function_apps.sh",
    "set -euo pipefail\n\nGREEN='\\033[0;32m'; YELLOW='\\033[1;33m'; RED='\\033[0;31m'; NC='\\033[0m'\nok()   { echo -e \"${GREEN}  ✓${NC} $*\"; }\ninfo() { echo -e \"${YELLOW}  →${NC} $*\"; }\nerr()  { echo -e \"${RED}  ✗${NC} $*\" >&2; exit 1; }",
    (
        "# Do NOT use `set -e` here: we accumulate failures across all three Function App\n"
        "# deploys so that a single failure doesn't prevent the others from deploying.\n"
        "# All collected errors are reported together at the end (exit 1 if any failed).\n"
        "set -uo pipefail\n"
        "\n"
        "GREEN='\\033[0;32m'; YELLOW='\\033[1;33m'; RED='\\033[0;31m'; NC='\\033[0m'\n"
        "ok()   { echo -e \"${GREEN}  ✓${NC} $*\"; }\n"
        "info() { echo -e \"${YELLOW}  →${NC} $*\"; }\n"
        "# err() records the failure and continues — does NOT exit immediately.\n"
        "# Call `finish` at the end to exit with a non-zero code if any errors occurred.\n"
        "ERRORS=()\n"
        "err()  { echo -e \"${RED}  ✗${NC} $*\" >&2; ERRORS+=(\"$*\"); }\n"
        "finish() {\n"
        "  if [ ${#ERRORS[@]} -gt 0 ]; then\n"
        "    echo -e \"\\n${RED}════ DEPLOY ERRORS (${#ERRORS[@]}) ════${NC}\" >&2\n"
        "    for e in \"${ERRORS[@]}\"; do echo -e \"  ${RED}✗${NC} $e\" >&2; done\n"
        "    exit 1\n"
        "  fi\n"
        "}"
    ),
    "deploy_function_apps.sh: error accumulation pattern",
)

patch(
    "scripts/deploy_function_apps.sh",
    "PG_HOST=$(az postgres flexible-server list -g \"$RG\" --query '[0].fullyQualifiedDomainName' -o tsv 2>/dev/null || echo \"\")",
    (
        "# Use az resource list (core ARM, no extension) to find the Postgres server by\n"
        "# resource type. Avoids [0]-ordering issues and JMESPath extension failures.\n"
        "PG_SERVER_NAME=$(az resource list -g \"$RG\" \\\n"
        "  --resource-type \"Microsoft.DBforPostgreSQL/flexibleServers\" \\\n"
        "  --query '[0].name' -o tsv 2>/dev/null || echo \"\")\n"
        "PG_HOST=\"${PG_SERVER_NAME:+${PG_SERVER_NAME}.postgres.database.azure.com}\""
    ),
    "deploy_function_apps.sh: PG_HOST via az resource list",
)

patch(
    "scripts/deploy_function_apps.sh",
    "[ -z \"$ACR\" ]     && err \"No ACR found in $RG — run Bicep deploy first\"\n[ -z \"$STORAGE\" ] && err \"No Storage Account found in $RG\"\n[ -z \"$KV_NAME\" ] && err \"No Key Vault found in $RG\"",
    (
        "[ -z \"$ACR\" ]     && err \"No ACR found in $RG — run Bicep deploy first\"\n"
        "[ -z \"$STORAGE\" ] && err \"No Storage Account found in $RG\"\n"
        "[ -z \"$KV_NAME\" ] && err \"No Key Vault found in $RG\"\n"
        "# If any critical infra is missing, bail now — nothing else will work.\n"
        "finish"
    ),
    "deploy_function_apps.sh: fast-fail guard for missing critical infra",
)

patch(
    "scripts/deploy_function_apps.sh",
    '      --settings BOOKBOT_QBO_WRITES_ENABLED=true"\n',
    (
        '      --settings BOOKBOT_QBO_WRITES_ENABLED=true"\n'
        "\n"
        "# Report any accumulated errors and exit non-zero if any occurred.\n"
        "finish\n"
    ),
    "deploy_function_apps.sh: finish() call at end of script",
)

# ── Fix 3: CLAUDE.md — project instructions (auto-read by Cowork) ─────────────
claude_md = '''\
# BookBot — Project Instructions for Claude

> This file is read automatically at the start of every Cowork session.
> It keeps Claude aligned on strategy, conventions, and current status
> so context resets don\'t lose momentum.

---

## Project Overview

**BookBot** is an AI-powered bookkeeping agent that ingests financial documents
(invoices, receipts, bank statements) via Outlook/SharePoint/HTTP, classifies them
with Claude, routes low-confidence items to a human review UI, then writes approved
transactions to QuickBooks Online. It runs on Azure as a Container Apps Job
(event-driven, scale-to-zero) with Azure Functions for ingestion and QBO writes.

**Demo deadline:** 2026-04-29 3 pm
**Repo:** ~/IT/Application/code/bookbot
**Current focus:** Achieving a fully green CI/CD pipeline and first successful deployApps=true prod deploy.

---

## Standing Strategy Instructions

### Parallelism & Batching
- **Always read all affected files in parallel** before making any edits.
- **Make all edits in a single pass** — do not round-trip for one change at a time.
- **Bundle related fixes** into one commit. Never create extra churn with partial commits.
- When CI fails, scan ALL related files proactively for similar issues before proposing the fix.

### Region Policy — eastus is BANNED for new resources
- `eastus` is offer-restricted for PostgreSQL Flexible Server creates AND control-plane writes.
- **All new resources default to `eastus2`** — scripts, Bicep params, bootstrap.sh, etc.
- The existing prod Postgres server lives in `eastus`; the `skipPostgresqlDeploy` pattern
  handles it (detect server → skip postgresql module AND orchestratorPgAdmin entirely).
- When you see `--location eastus` in any script or Bicep param, flag it unless it has
  an explicit comment explaining it\'s intentional (e.g., ARM deployment record location for existing prod).

### Error-Accumulation over Hard Exit
- Scripts should accumulate errors (ERRORS=() array pattern) and report at the end.
- Never use `set -e` + `exit 1` in `err()` for multi-step deploy scripts.
- Each deploy step (e.g., each Function App) must proceed even if a sibling fails.
- Fast-fail only for missing prerequisites (no ACR, no Storage, no Key Vault).

### Reliable Azure Resource Detection
- Use `az resource list --resource-type <type>` (core ARM REST, no extension) instead of
  service-specific CLI commands with JMESPath filter functions — those fail silently on
  GitHub Actions runners.
- Never use `starts_with()` in JMESPath queries on runner environments.

### Commit Message Format
```
fix|feat|chore: short imperative summary

- file/component: what changed and WHY
- file/component: what changed and WHY
```

---

## Key Architecture Decisions

| Component | Decision | Reason |
|---|---|---|
| Postgres location | `skipPostgresqlDeploy` pattern | eastus offer-restricted; can\'t move server |
| Compute | Container Apps Job (KEDA) | Scale-to-zero; fires only on Service Bus messages |
| Auth | UAMI (not system MI) | AcrPull must be granted before job creation |
| Batches API | Two-cycle pipeline | 50% token discount; async submit/collect |
| Redis | REMOVED | In-process rate limiter; ~$50/month savings |
| NAT Gateway | REMOVED | QBO OAuth doesn\'t need fixed IP; ~$32/month savings |
| Idle cost | ~$17/month | Was $80-120/month on cron architecture |

---

## CI/CD Key Files

| File | Purpose |
|---|---|
| `.github/workflows/deploy.yml` | Build & push all 4 images; deploy Bicep; deploy Function Apps |
| `.github/workflows/ci.yml` | Lint + pytest + bicep-validate on every PR |
| `infra/main.bicep` | Subscription-scope deployment entry point |
| `infra/modules/postgresAdmin.bicep` | Postgres AAD admin — skipped when `skipPostgresqlDeploy=true` |
| `scripts/deploy_function_apps.sh` | Idempotent Function App create/update; error-accumulating |
| `scripts/setup_cicd.sh` | One-time OIDC federated credential setup |

---

## Current Blockers & Recent Fixes

See `docs/PROGRESS.md` for full history. Current CI/CD sprint status:

| # | Fix | Status |
|---|---|---|
| 1 | AcrPull bootstrap deadlock (UAMI pattern) | Done |
| 2 | KeyError: claude-sonnet-4-5 (test price table) | Done |
| 3 | LocationIsOfferRestricted — postgresql module | Done |
| 4 | Node.js 20 deprecation warnings | Done |
| 5 | PG detection — starts_with() silently fails | Done |
| 6 | PG detection — az resource list approach | Done |
| 7 | orchestratorPgAdmin skipPostgresqlDeploy guard | Done |
| 8 | deploy_function_apps.sh — PG_HOST + error accumulation | Done |

**Next after green CI:**
1. Smoke test: push a test document through HTTP trigger, verify exception review UI
2. Enable BOOKBOT_QBO_WRITES_ENABLED=true against QBO sandbox
3. Enable BOOKBOT_BATCH_MODE=true

---

## Status Report Format

**Every Claude response that touches code, infra, or CI must end with a status block:**

```
---
## Status

### Current Section: <section name>
| Item | Estimate | Actual | Forecast |
|------|----------|--------|----------|
| <task> | <planned hrs> | <actual hrs> | <remaining> |

### Overall Project
| Phase | Weight | Est % | Actual % | ETC |
|-------|--------|-------|----------|-----|
| Phase 1: Infra & Pipeline | 30% | 95% | 95% | done |
| Phase 1.5: CI/CD | 15% | 85% | 85% | ~1h |
| Phase 2: Human Oversight | 20% | 50% | 50% | ~8h |
| Phase 3: QBO Adapters | 20% | 100% | 100% | done |
| Phase 4: Production Hardening | 15% | 20% | 20% | ~16h |

Overall: XX% complete
Est. dev cost (AI sessions): $XX | Actual: $XX | Forecast to complete: $XX
Est. timeline: <date> | Status: on track / N days behind | ETC: <date>
```

Update the actuals in docs/PROGRESS.md whenever this block changes.

---

## Post-Deploy Checklist (first deployApps=true run)

- [ ] CI green (all 3 jobs: lint-and-test, bicep-validate, deploy)
- [ ] Smoke test: POST to /api/ingest with test invoice PDF
- [ ] Verify task lands in bookbot-tasks Service Bus queue
- [ ] Orchestrator Container App Job fires (check Azure Portal)
- [ ] Exception appears in review UI (/api/exceptions)
- [ ] Resolve exception in UI → action published to bookbot-qbo-actions
- [ ] QBO consumer logs would_write (dry-run mode)
- [ ] Flip BOOKBOT_QBO_WRITES_ENABLED=true → verify real QBO sandbox write
- [ ] Flip BOOKBOT_BATCH_MODE=true → verify batch submit/collect cycle
'''
write_file("CLAUDE.md", claude_md, "CLAUDE.md created")

# ── Fix 4: PROGRESS.md — update CI/CD sprint progress ────────────────────────
patch(
    "docs/PROGRESS.md",
    "Phase 1.5: Operations / CI-CD         [███████████░░░░░] 70%",
    "Phase 1.5: Operations / CI-CD         [█████████████░░░] 85%  <- active sprint",
    "PROGRESS.md: CI/CD phase to 85%",
)
patch(
    "docs/PROGRESS.md",
    "Overall                               [█████████░░░░░░░] 57%",
    "Overall                               [█████████░░░░░░░] 60%",
    "PROGRESS.md: overall to 60%",
)

# ── Summary ───────────────────────────────────────────────────────────────────
print()
if errors:
    print("ERRORS:")
    for e in errors:
        print(f"  ✗ {e}")
    sys.exit(1)
else:
    print("All patches applied successfully.")
    print()
    print("Next: run the git commands printed below.")
