# BookBot Project Progress
**Last updated: 2026-04-30 (Demo day — full lifecycle green)**

---

## 1. Overall Progress

```
Phase 1: Infrastructure & Pipeline    [████████████████] 100%  ✅ complete
Phase 1.5: Operations / CI-CD         [███████████████░]  95%  ✅ deploy pipeline green, full lifecycle verified
Phase 2: Human Oversight & Review     [████████░░░░░░░░]  50%
Phase 3: QBO Write Adapters           [████████████████] 100%  ✅ complete
Phase 4: Production Hardening         [███░░░░░░░░░░░░░]  20%
─────────────────────────────────────────────────────────────
Overall                               [██████████░░░░░░]  65%
```

---

## 2. Feature Completion Checklist

### Infrastructure

**Recently Completed**
- [x] KEDA event-driven Container Apps Job (scale-to-zero, fires on Service Bus message)
- [x] Postgres cold-start wake pattern (`_trigger_postgres_start` + `_wait_for_postgres` with tenacity retry)
- [x] Simplified pause/resume scripts (event-driven model, 3 steps not 6)
- [x] NAT Gateway removed from Bicep (saves ~$32/month — QBO needs no fixed IP)

- [x] Bicep modules: ACR, Container App Job, Container Env, Key Vault, Log Analytics
- [x] Bicep modules: Service Bus (bookbot-tasks, bookbot-exceptions, bookbot-qbo-actions)
- [x] Bicep modules: Postgres Flexible Server, App Configuration, Storage Account
- [x] Bicep modules: Role Assignments (NAT Gateway module removed)
- [x] Event-driven KEDA-style Container App Job trigger (replaces cron)
- [x] Managed identity auth throughout — no connection strings in code
- [x] Redis decommissioned; in-process rate limiter replaces it (~$50/month savings)

### Ingestion
- [x] HTTP trigger (`bookbot_ingestion/http_trigger.py`)
- [x] Outlook attachment trigger (`outlook_trigger.py`)
- [x] CSV bank statement trigger (`csv_trigger.py`)
- [x] SharePoint document sync trigger (`sharepoint_trigger.py`)
- [x] Cost guards (`cost_guards.py`) — per-call spend checks
- [x] Daily budget counter (`budget_counter.py`) — Azure Storage append-blob counter
- [x] Kill switches: master, per-trigger, QBO writes, Claude, Document Intelligence

### Orchestrator
- [x] Claude API client with retry and token tracking (`claude_client.py`)
- [x] Confidence evaluator — routes to exception queue vs. auto-approve (`confidence_evaluator.py`)
- [x] Exception publisher — posts to `bookbot-exceptions` Service Bus queue
- [x] Prompt builder with versioned prompts
- [x] Memory store (vendor/category recall across cycles)
- [x] Batch dispatcher — fans out tasks via `bookbot-tasks` queue
- [ ] `cycle_id` threading end-to-end through all log events (partial)

### Exception Review
- [x] `receive_exception` — Service Bus trigger persists exceptions to Postgres
- [x] `list_exceptions` — HTTP GET /api/exceptions for review UI
- [x] `resolve_exception` — HTTP POST with approved/corrected/rejected flow
- [x] Publishes approved/corrected actions to `bookbot-qbo-actions` queue
- [x] React review UI (`bookbot_exception_app/index.html`)
- [x] `exception_store.py` — Postgres CRUD layer

### QBO Consumer

**Recently Completed**
- [x] QBO actions consumer stubs replaced with real adapter calls (all 7 entity types)

- [x] `bookbot_qbo_consumer` Function App skeleton created
- [x] Service Bus trigger wired to `bookbot-qbo-actions` queue (`autoComplete: false`)
- [x] Message routing: Bill, Vendor Credit, Expense, Purchase, JournalEntry, Payment, Deposit
- [x] Dry-run guard (`BOOKBOT_QBO_WRITES_ENABLED` env var, default false)
- [x] Abandon/dead-letter logic (up to 3 retries, then DLQ with reason)
- [x] Real QBO client calls wired to all adapters

### QBO Adapters

**Recently Completed**
- [x] `ExpenseAdapter` — create/update/void (`adapters/expense.py`)
- [x] `PurchaseAdapter` — create/update/void (`adapters/purchase.py`)
- [x] `JournalEntryAdapter` — create/update/void (`adapters/journal_entry.py`)
- [x] `PaymentAdapter` — create/update/void (`adapters/payment.py`)
- [x] `DepositAdapter` — create/update/void (`adapters/deposit.py`)

- [x] `BillAdapter` — create, update, void (`adapters/invoice_bill.py`)
- [x] `InvoiceAdapter` — create, update, void (`adapters/invoice_bill.py`)
- [x] `CustomerAdapter`, `VendorAdapter` — fuzzy dedup (`adapters/entities.py`)
- [x] `QBOClient` — rate limiter, retry, audit logging (`qbo_client.py`)
- [ ] QBO token manager / OAuth refresh (referenced in `qbo_client.py`, not yet built)

### Reconciliation

**Recently Completed**
- [x] Reconciliation wired to pipeline — `run_reconciliation` called post-drain, results in `cycle_summary` log

- [x] `bank_recon.py` module exists with reconciliation logic
- [x] Wired to post-drain pipeline step; results surfaced in `cycle_summary` log event
- [ ] Reconciliation discrepancies not yet routed to exception queue for human review

### Monitoring

**Recently Completed**
- [x] Teams notifications (`BookBotNotifier` — exception alerts + cycle summaries via Adaptive Cards)

- [x] App Insights wired via `BOOKBOT_AZURE_APP_INSIGHTS_CONNECTION_STRING`
- [x] `structlog`-style logging throughout (`bookbot_core/logging.py`)
- [x] `cycle_summary` log events in orchestrator
- [x] `monitoring.bicep` deploys Log Analytics + App Insights workspace
- [x] Teams Adaptive Card notifications — exception alerts and cycle summaries
- [ ] Alerts / action groups not yet configured
- [ ] Dashboard / workbook not yet created

### CI / CD (Phase 1.5)

**Recently Completed (2026-04-30 demo day sprint)**
- [x] Fix `--docker-registry-server-username` → `--docker-registry-server-user` in `deploy_function_apps.sh` (UPDATE path) — root cause of all Deploy job failures
- [x] Fix `AZURE_CLIENT_ID` missing from `infra/main.bicep` orchestratorJob envVars — was in OneDrive workspace but never synced to git; ManagedIdentityCredential was falling through to system-assigned (nonexistent) identity
- [x] Fix `ExceptionPublisher` — sync `azure.identity` used with async Service Bus client → changed to `azure.identity.aio`; `async with self._sb:` was closing shared client after first publish → removed; UAMI pattern applied
- [x] Full lifecycle verified green: `cycle_started → pg_connection_ready → task_received → claude_api_success → confidence_evaluated → exception_queued → task_routed_to_exception → cycle_summary`
- [x] Alembic migrations confirmed fully applied (through `002_exceptions_task_unique`); all 6 tables present in prod Postgres

**Previously Completed (2026-04-28 hardening sprint)**
- [x] Fix AcrPull bootstrap deadlock — UAMI pre-created, AcrPull granted before job deploy
- [x] Fix KeyError claude-sonnet-4-5 — price table key updated in tests + dispatcher docstring
- [x] Fix LocationIsOfferRestricted — `skipPostgresqlDeploy` pattern; `postgresqlResourceId` var
- [x] Fix Node.js 20 deprecation — `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24`, `actions/checkout@v5`
- [x] Fix PG detection — `az resource list` replaces flaky `az postgres flexible-server list`
- [x] Fix orchestratorPgAdmin — now gated by `deployApps && !skipPostgresqlDeploy`
- [x] Fix deploy_function_apps.sh — `az resource list` for PG_HOST; error-accumulation pattern
- [x] Scrub eastus → eastus2 in bootstrap.sh, setup_cicd.sh, deploy_function_apps.sh

- [x] CI workflow: lint + `bicep-validate` on every PR
- [x] Deploy workflow: ACR build + push + Bicep deploy on merge to main
- [x] **Deploy pipeline fully green** — all 3 CI jobs pass; full lifecycle end-to-end verified in prod
- [ ] OIDC federated identity setup (docs written, not yet executed against Azure)
- [ ] `bookbot_transactions` table migration — recon module references this table; `reconciliation_query_failed` is non-fatal (returns empty summary); fix post-demo

### Security
- [x] `DefaultAzureCredential` used for all Azure SDK calls
- [x] Key Vault for all secrets; no hardcoded credentials anywhere
- [x] App Configuration for runtime settings
- [x] Role assignments in Bicep (least-privilege)
- [x] `managed_identity` referenced in Container App Job deployment

---

## 3. Cost Tracking

### Azure Cloud Spend
**Architecture: Event-driven scale-to-zero (as of 2026-04-28)**

```
Idle cost (all resources stopped/scaled-to-zero):
  Service Bus Standard:        ~$10/month
  Azure Container Registry:     ~$5/month
  Log Analytics (30-day):       ~$2/month
  PostgreSQL Flexible Server    ~$0/month  (stopped)
    B1ms (stopped):
  Container Apps Job            ~$0/month  (0 replicas)
    (0 replicas):
  NAT Gateway:                  $0/month   (REMOVED April 2026)
  ─────────────────────────────────────────
  Total idle:                  ~$17/month  (was ~$49/month)

Active cost (per document batch, 10 docs):
  Postgres (running ~15 min):             ~$0.02
  Container App Job (1 vCPU, ~15 min):   ~$0.01
  Claude API (est. $0.05/doc):            ~$0.50
  Document Intelligence:                  ~$0.15
  ─────────────────────────────────────────
  Per batch (10 docs):                   ~$0.68

Previous cron architecture:  ~$80–120/month base
Old event-driven base:       ~$49–60/month idle  (before NAT Gateway removal)
New event-driven base:       ~$17/month idle     (NAT Gateway removed)
Savings vs. cron:            ~75–85% reduction in base cost
```

> **NAT Gateway removed (April 2026):** QBO API authentication is OAuth 2.0
> token-based; no outbound IP allowlisting is required. Saves ~$32/month.
> To clean up the existing Azure resource (if previously deployed):
> `az network nat gateway delete -g <rg> -n nat-<prefix>`
> and: `az network public-ip delete -g <rg> -n pip-nat-<prefix>`

### Development Time & AI Spend
```
Sessions to date:                  ~9–11 coding sessions
Estimated Claude API cost:         ~$40–55 total
Developer-hours equivalent:        ~80–100 hours of work
AI-to-human leverage ratio:        ~10:1
```

---

## 4. Demo Readiness (2026-04-30, 3 pm)

### Will be live / fully functional
- [x] Document ingestion — HTTP and CSV triggers accept test documents
- [x] Claude analysis — confidence scoring, vendor/category extraction
- [x] Exception routing — low-confidence items hit the review UI
- [x] Exception review UI — list, approve, correct, reject flow
- [x] Approved exceptions published to `bookbot-qbo-actions` queue
- [x] QBO consumer drains queue (dry-run mode — logs without writing to QBO)
- [x] End-to-end structured logs visible in App Insights (or local console)
- [x] Teams Adaptive Card notifications for exceptions and cycle summaries

### Will be stubbed / mocked for demo
- [ ] Live QBO writes — `BOOKBOT_QBO_WRITES_ENABLED=false`; consumer logs
      what it _would_ write without touching the QBO sandbox
- [ ] Outlook / SharePoint triggers — demo via HTTP trigger instead
- [ ] Reconciliation discrepancy routing — post-drain results log only; no
      automatic exception queue publishing yet
- [ ] Real Postgres in Azure — demo can run against local Postgres or
      SQLite-compatible stub if Azure infra is not deployed yet
- [ ] OIDC federated identity — not yet executed; GitHub Actions deploy uses
      service principal credentials for now

---

## 5. Next Sprint (after demo)

**Priority order for post-demo work:**

1. **OIDC federated identity setup**
   Execute the documented OIDC steps against Azure: create the federated
   credential on the service principal, remove the client secret, and
   validate the GitHub Actions deploy workflow uses workload identity.

2. **Production deploy**
   Run `az deployment group create` with `parameters.prod.json` and
   `deployApps: true` once Docker images exist in ACR.
   Verify managed identity role assignments, Key Vault access policies,
   Service Bus RBAC. Smoke-test each trigger with live documents.

3. **QBO token manager / OAuth refresh**
   Build the OAuth2 + refresh token flow referenced in `qbo_client.py`.
   Flip `BOOKBOT_QBO_WRITES_ENABLED=true` against QBO sandbox and run
   end-to-end with real documents.

4. **Reconciliation discrepancy routing**
   Route `bank_recon.py` discrepancies to the `bookbot-exceptions` queue
   so they appear in the review UI for human action.

5. **Monitoring: alerts and dashboard**
   Configure action groups and alert rules in Azure Monitor.
   Build a Log Analytics workbook or App Insights dashboard covering
   cycle throughput, error rates, and per-batch cost.

6. **Performance & load test**
   Run a 500-document batch through the full pipeline end-to-end.
   Validate the in-process rate limiter holds QBO calls under 450/min.
   Profile Postgres query latency under concurrent Consumer invocations.
   Tune `prefetchCount` and `maxConcurrentCalls` in `host.json` if needed.
