# BookBot — Project Instructions for Claude

> This file is read automatically at the start of every Cowork session.
> It keeps Claude aligned on strategy, conventions, and current status
> so context resets don't lose momentum.

---

## Project Overview

**BookBot** is an AI-powered bookkeeping agent that ingests financial documents
(invoices, receipts, bank statements) via Outlook/SharePoint/HTTP, classifies them
with Claude, routes low-confidence items to a human review UI, then writes approved
transactions to QuickBooks Online. It runs on Azure as a Container Apps Job
(event-driven, scale-to-zero) with Azure Functions for ingestion and QBO writes.

**Demo deadline:** 2026-04-30 3 pm  
**Repo:** `C:\Users\Jake\OneDrive - forgepromo com\IT\Applications\AI Bookkeeper\files\bookbot`  
**Current focus:** Achieving a fully green CI/CD pipeline and first successful `deployApps=true` prod deploy.

---

## Mandatory Response Requirements

**These apply to EVERY response that touches code, infra, CI, or Azure config:**

1. **Parallel processing first** — read all affected files simultaneously before editing.
   Never do sequential read-edit-read-edit cycles. One read pass, one edit pass.
2. **Status block at end** — every such response must close with the `## 📊 Status` table
   (format defined below). Update `docs/PROGRESS.md` whenever actuals change.
3. **Estimated costs always visible** — include `Est. dev cost (AI sessions)` in every
   status block, even if unchanged, so cost is never hidden across context resets. Include a status for cloud cost as well so user has a total cost of ownership view as well.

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
  an explicit comment explaining it's intentional (e.g., ARM deployment record location for existing prod).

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
| Postgres location | `skipPostgresqlDeploy` pattern | eastus offer-restricted; can't move server |
| Compute | Container Apps Job (KEDA) | Scale-to-zero; fires only on Service Bus messages |
| Auth | UAMI (not system MI) | AcrPull must be granted before job creation |
| Batches API | Two-cycle pipeline | 50% token discount; async submit/collect |
| Redis | REMOVED | In-process rate limiter; ~$50/month savings |
| NAT Gateway | REMOVED | QBO OAuth doesn't need fixed IP; ~$32/month savings |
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
| 1 | AcrPull bootstrap deadlock (UAMI pattern) | ✅ Committed |
| 2 | KeyError: claude-sonnet-4-5 (test price table) | ✅ Committed |
| 3 | LocationIsOfferRestricted — postgresql module | ✅ Committed |
| 4 | Node.js 20 deprecation warnings | ✅ Committed |
| 5 | PG detection — starts_with() silently fails | ✅ Committed |
| 6 | PG detection — az resource list approach | ✅ Committed |
| 7 | orchestratorPgAdmin !skipPostgresqlDeploy guard | ✅ Committed |
| 8 | deploy_function_apps.sh — PG_HOST + error accumulation | ✅ Committed |
| 9 | **main.py — asyncpg AAD token auth (no password bug)** | ⏳ Needs commit+push |
| 10 | **main.py — DefaultAzureCredential uses UAMI everywhere** | ⏳ Needs commit+push |

**Committed but not yet verified green:**
- Firewall `allow-azure-services` rule (postgresql.bicep)
- `pg-` prefix fix (main.bicep var postgresqlName)
- AZURE_CLIENT_ID set on job via `az containerapp job update`
- Postgres AAD admin set via REST API

**Next after green CI:**
1. Inject message: `python scripts/inject_test_task.py`
2. `az containerapp job start -n caj-bookbot-prod-orchestrator -g rg-bookbot-prod`
3. Watch logs: `az containerapp job execution logs show ...` — expect `pg_connection_ready` → `task_received` → `task_routed_to_exception`
4. Enable `BOOKBOT_QBO_WRITES_ENABLED=true` against QBO sandbox
5. Enable `BOOKBOT_BATCH_MODE=true`

---

## Status Report Format

**Every Claude response that touches code, infra, or CI must end with a status block in this format:**

```
---
## 📊 Status

### Current Section: <section name>
| Item | Estimate | Actual | Forecast |
|------|----------|--------|----------|
| <task> | <planned hrs/cost> | <actual hrs/cost> | <remaining> |

### Overall Project
| Phase | Weight | Est % | Actual % | ETC |
|-------|--------|-------|----------|-----|
| Phase 1: Infra & Pipeline | 30% | 95% | 95% | — |
| Phase 1.5: CI/CD | 15% | 70% | 75% | ~2h |
| Phase 2: Human Oversight | 20% | 50% | 50% | ~8h |
| Phase 3: QBO Adapters | 20% | 100% | 100% | — |
| Phase 4: Production Hardening | 15% | 20% | 20% | ~16h |

**Overall: XX% complete**
Est. dev cost (AI sessions): $XX | Actual: $XX | Forecast to complete: $XX
Est. timeline: <date> | Actual: on track / N days behind | ETC: <date>
```

Update the actuals in `docs/PROGRESS.md` whenever this block changes.

---

## Post-Deploy Checklist (first `deployApps=true` run)

- [ ] CI green (all 3 jobs: lint-and-test, bicep-validate, deploy)
- [ ] Smoke test: POST to `/api/ingest` with test invoice PDF
- [ ] Verify task lands in `bookbot-tasks` Service Bus queue
- [ ] Orchestrator Container App Job fires (check Azure Portal → Jobs → Executions)
- [ ] Exception appears in review UI (`/api/exceptions`)
- [ ] Resolve exception in UI → action published to `bookbot-qbo-actions`
- [ ] QBO consumer logs `would_write` (dry-run mode)
- [ ] Flip `BOOKBOT_QBO_WRITES_ENABLED=true` → verify real QBO sandbox write
- [ ] Flip `BOOKBOT_BATCH_MODE=true` → verify batch submit/collect cycle
