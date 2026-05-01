# Phase 1–7 Execution Guide

---

# Phase 1 — Ingestion Layer

## Status: Core modules generated ✓ — Cowork tasks remain

### Tasks 1.1 (DONE) — document_intelligence.py ✓

### Tasks 1.2–1.5 — Cowork Tasks
Open **Claude Cowork** on your machine and paste these prompts:

**Task 1.2 — Outlook ingestion Function:**
```
I have a Python monorepo at ~/bookbot. Read bookbot_core/document_intelligence.py
and bookbot_core/models.py to understand the data structures.

Build bookbot_ingestion/outlook_trigger.py: an Azure Function triggered by
Microsoft Graph change notification webhook on bookbot-inbox@forgepromo.com.
For each new email with attachment:
1. Download attachment via Graph API using azure-identity DefaultAzureCredential
2. Compute SHA-256 hash for idempotency
3. Store raw file to Azure Blob Storage: raw-docs/{year}/{month}/{sha256}_{filename}
4. Skip if blob with same hash already exists
5. Call DocumentIntelligenceParser to parse (invoice or receipt based on file content hint)
6. Publish normalized NormalizedDocument as JSON to Service Bus bookbot-tasks queue
7. Apply @with_ingestion_error_handling decorator (to be created in 1.6)

Use settings from bookbot_core/config.py. Add a function.json and host.json.
Write unit tests in tests/unit/ for the happy path and the idempotency skip case.
```

**Task 1.3 — SharePoint ingestion:**
```
Read bookbot_ingestion/outlook_trigger.py. Build bookbot_ingestion/sharepoint_trigger.py:
same pipeline as Outlook trigger but triggered by Microsoft Graph subscription on
the Finance/BookBot-Inbox SharePoint document library (drive item created event).
Reuse the same DocumentIntelligenceParser and Service Bus publish logic.
```

**Task 1.4 — HTTP upload endpoint:**
```
Build bookbot_ingestion/http_trigger.py: Azure Function HTTP POST /api/ingest.
Accept multipart/form-data. Validate file type (PDF, JPEG, PNG, CSV only — reject others with 400).
Run through Document Intelligence. Publish to Service Bus. Return JSON: {"task_id": "...", "status": "queued"}.
Protect with Azure API Management subscription key header check.
```

**Task 1.5 — CSV bank ingestion:**
```
Build bookbot_ingestion/csv_trigger.py: handles bank export CSVs (OFX/CSV).
Parse each row into BankTransaction dataclass from bookbot_core/models.py.
Handle column name variations for Chase, Bank of America, and Wells Fargo formats.
Publish each transaction as a separate Service Bus message.
Write unit tests with fixture CSV files for each bank format.
```

### Task 1.6 — Error handling decorator (CHAT) ✓
Generated inline in ingestion modules. To apply to existing functions via Cowork:
```
Read all files in bookbot_ingestion/. Add the @with_ingestion_error_handling decorator
(move raw file to error-docs Blob container, log to Azure Monitor, send Teams webhook).
Create bookbot_ingestion/error_handling.py with the decorator implementation.
```

### Task 1.7 — Tests
```bash
pytest tests/unit/ -v -k "ingestion"
pytest tests/integration/ -v -k "service_bus"  # requires dev Service Bus
```

### Phase 1 Acceptance Criteria
- [ ] Send test invoice email to bookbot-inbox@forgepromo.com
- [ ] Verify blob appears in Azure Storage: `az storage blob list --container raw-docs --account-name stbookbotdev`
- [ ] Verify Service Bus message: check Azure Portal → Service Bus → bookbot-tasks → Active messages count
- [ ] Drop test file in SharePoint Finance/BookBot-Inbox → same verification
- [ ] curl POST to HTTP endpoint with test PDF → receives task_id response

---

# Phase 2 — Orchestrator Core

## Status: Core modules generated ✓ — Cowork tasks remain

### Generated: ✓
- `bookbot_orchestrator/main.py` — full processing loop
- `bookbot_orchestrator/confidence_evaluator.py` — all routing rules
- `bookbot_orchestrator/exception_publisher.py` — Service Bus + Teams
- `bookbot_core/claude_client.py` — model tiering, retry, token counting
- `bookbot_core/prompts/bookbot_system_prompt_v1.0.txt` — full system prompt
- `bookbot_core/feature_flags.py` — App Configuration client

### Task 2.3 — Prompt builder (Cowork)
```
Read bookbot_orchestrator/main.py and bookbot_core/prompts/bookbot_system_prompt_v1.0.txt.
Build bookbot_orchestrator/prompt_builder.py: PromptBuilder class with async build(document)
method that:
1. Loads system prompt template from Azure Blob Storage (prompts container) using prompt version
   from App Configuration (bookbot:PROMPT_VERSION)
2. Fetches QBO entity cache (customers, vendors, products, chart of accounts) from Redis
   via bookbot_qbo/entity_cache.py
3. Fetches top-3 similar memory examples from bookbot_core/memory_store.py using document embedding
4. Injects all into {{PLACEHOLDER}} variables in the system prompt
5. Builds user message: structured JSON of the NormalizedDocument
Returns (system_prompt_str, user_message_str) tuple.
```

### Architecture: scheduled-batch (run-to-completion)

The orchestrator is **not** a long-running consumer. It runs as an **Azure
Container Apps Job** on a cron schedule (5×/day, Mon–Fri, 09:00–17:00
America/New_York, every 2 hours). Each invocation:

1. Drains `bookbot-tasks` for up to `BOOKBOT_BATCH_DURATION_MINUTES` (default 90).
2. Submits the cycle's prompts to the **Anthropic Batches API** (50% input/output
   token discount, 24-h SLA) and collects the **previous cycle's** completed
   batch results to route through the confidence evaluator → QBO actions queue
   or exception queue. (Two-cycle pipelining; Session B wires the dispatcher.)
3. Emits a `cycle_summary` log line — pulled / written / exceptioned /
   estimated cost — so spend is visible in App Insights without waiting on
   the Azure billing export.
4. Exits 0 on clean drain, exits 1 on unrecoverable error so Container Apps
   Jobs records a failed execution and retries on the next cron tick.

**Why this matters for opex:** 5 cycles × 2 h × 5 days = 50 h/week of
orchestrator vCPU vs. 168 h/week always-on (~70% reduction before any
Batches-API discount stacks on top).

### Phase 2 deployment

Infrastructure is provisioned by `infra/main.bicep` (which references
`infra/modules/containerappjob.bicep`). Deploys are infra-then-image:

```bash
# Build and push orchestrator image
az acr build \
  --registry acrbookbotdev \
  --image bookbot-orchestrator:latest \
  --file bookbot_orchestrator/Dockerfile .

# Provision / update infra (creates the Container Apps Job on the cron schedule)
az deployment sub create \
  --location eastus \
  --template-file infra/main.bicep \
  --parameters env=dev namingPrefix=bookbot orchestratorImageTag=latest

# (One-off ad-hoc replay — bypass cron to drain a backlog now)
az containerapp job start \
  --name caj-bookbot-dev-orchestrator \
  --resource-group rg-bookbot-dev
```

The job command is the orchestrator entry point (`python -m bookbot_orchestrator.main`)
which calls `run_cycle()` → `SystemExit(code)`. There is no HTTP ingress, no
min/max replicas, no scale-to-zero plumbing — Container Apps Jobs handles all
of that natively.

### Phase 2 Acceptance Criteria
- [ ] Container Apps Job exists: `az containerapp job show --name caj-bookbot-dev-orchestrator --resource-group rg-bookbot-dev`
- [ ] Manually publish 5 test messages to Service Bus bookbot-tasks queue
- [ ] Trigger an ad-hoc execution (`az containerapp job start ...`) and verify all 5 processed (3 to mock QBO write, 2 to exceptions) in App Insights logs
- [ ] `cycle_summary` log line emits with pulled=5, written=3, exceptioned=2 and a non-zero `estimated_cost_usd`
- [ ] Toggle `bookbot.enable-auto-write` flag in App Configuration → next cycle respects new value (no need for in-cycle hot reload)
- [ ] Teams notification received for exception-routed task

---

# Phase 3 — QBO Integration

## Status: Core adapters generated ✓ — Cowork tasks for entity cache + deployment

### Generated: ✓
- `bookbot_qbo/token_manager.py`
- `bookbot_qbo/qbo_client.py` (base client + rate limiter)
- `bookbot_qbo/adapters/invoice_bill.py`
- `bookbot_qbo/adapters/entities.py` (customers, vendors, products, projects, JE)

### Task 3.4 — Payments & Expenses adapter (Cowork)
```
Read bookbot_qbo/adapters/invoice_bill.py. Build bookbot_qbo/adapters/payments.py:
- PaymentAdapter: receive_payment(customer_id, invoice_id, amount, payment_method, date)
  and create_vendor_payment(vendor_id, bill_id, amount, payment_method, date)
- ExpenseAdapter: create_expense(payload) and create_purchase(payload)
  supporting payment types: Check, ACH, CreditCard, Cash
- DepositAdapter: create_deposit(account_id, lines, date)
Link payments to open invoices/bills using LinkedTxn in QBO payload.
Write unit tests mocking the QBO client.
```

### Task 3.7 — Redis entity cache (Cowork)
```
Build bookbot_qbo/entity_cache.py: QBOEntityCache backed by Azure Cache for Redis.
On startup: fetch all active customers, vendors, products/services, and Chart of Accounts
from QBO API and store as Redis hashes with 15-minute TTL.
Methods: get_customer_list(), get_vendor_list(), get_chart_of_accounts(), get_product_list().
Background asyncio task refreshes every 10 minutes.
Used by PromptBuilder in orchestrator to inject entity context into Claude prompts.
```

### Phase 3 Acceptance
- [ ] `python scripts/test_qbo_connection.py` passes (reads companyinfo from sandbox)
- [ ] Create test invoice in QBO sandbox → verify it appears in QBO UI
- [ ] Fuzzy match test: `get_by_name_fuzzy("ACME CORP")` returns vendor "Acme Corp"
- [ ] Rate limiter: run 600 calls/min test → confirm auto-throttling at 450/min

---

# Phase 4 — Self-Improvement Engine

## Status: Core generated ✓

### Generated: ✓
- `bookbot_core/memory_store.py` — pgvector retrieval + storage
- Migration `001` includes `memory_embeddings` table with ivfflat index

### Task 4.1 — Embedding pipeline (Cowork)
```
Build bookbot_core/embeddings.py: EmbeddingClient wrapping OpenAI text-embedding-3-small.
generate_task_embedding(document: NormalizedDocument) → list[float] (1536-dim).
Batch support: generate_batch(tasks: list[NormalizedDocument]) → list[list[float]].
Include idempotency: check memory_embeddings table before generating new embedding.
Store result via MemoryStore.store_embedding().
Use OPENAI_API_KEY from Azure Key Vault.
Write unit tests with mocked OpenAI responses.
```

### Task 4.4 — Nightly maintenance (Cowork)
```
Build bookbot_core/memory_maintenance.py as Azure Functions Timer trigger (daily 2am UTC).
Jobs:
1. Re-embed any tasks where embedding IS NULL in memory_embeddings
2. Compute confidence trend by task_type → publish to App Insights custom metrics
3. Soft-delete stale low-quality examples (outcome < 0.3 AND age > 90 days)
4. Log memory store statistics (total, coverage by entity_type, avg similarity)
```

### Phase 4 Acceptance
- [ ] Generate embeddings for 50 test transactions → verify in DB: `SELECT count(*) FROM memory_embeddings`
- [ ] Similarity test: process invoice from known vendor → memory retrieval returns past invoices from same vendor
- [ ] Human correction flow: approve exception with correction → verify corrected action stored as new memory example

---

# Phase 5 — Reconciliation & Scheduling

## Status: Bank recon generated ✓ — AR/AP and Logic Apps via Cowork

### Generated: ✓
- `bookbot_recon/bank_recon.py`

### Task 5.2 — AR/AP aging (Cowork)
```
Build bookbot_recon/aging_review.py: fetch all open invoices (AR) and bills (AP) from QBO.
Categorize by aging bucket: Current, 1-30, 31-60, 61-90, 90+ days.
Flag 60+ items to exceptions queue for Finance review.
Send Teams adaptive card with aging summary table (count + amount per bucket).
Store run results in reconciliation_runs PostgreSQL table.
```

### Task 5.5 — Logic Apps schedules (Cowork)
```
Generate Azure Logic Apps workflow JSON definitions as ARM templates for:
- daily_recon_trigger: runs 6am EST Mon-Fri, HTTP POST to Azure Function endpoints
- weekly_aging_trigger: runs Monday 7am EST
- monthly_close_trigger: runs 1st of month 8am EST
- quarterly_tax_reminder: runs Jan/Apr/Jul/Oct 1st, sends Teams message

Export as Bicep resources in infra/modules/logicapps.bicep.
```

### Phase 5 Acceptance
- [ ] Run bank recon against QBO sandbox with sample CSV → PDF report generated in Blob Storage
- [ ] Logic Apps deployed: manually trigger each workflow → verify Function called
- [ ] Teams message received with AR aging summary

---

# Phase 6 — Observability & Hardening

## Status: Monitoring Bicep generated ✓ — Exception App generated ✓

### Generated: ✓
- `infra/monitoring.bicep` — all Azure Monitor alerts
- `bookbot_exception_app/index.html` — Exception Review App

### Deploy monitoring
```bash
az deployment group create \
  --resource-group rg-bookbot-dev \
  --template-file infra/monitoring.bicep \
  --parameters env=dev logAnalyticsWorkspaceId=<id> \
    serviceBusNamespaceName=sb-bookbot-dev \
    alertEmailAddress=finance@forgepromo.com \
    teamsWebhookUrl=<your-webhook-url>
```

### Deploy Exception Review App
The `bookbot_exception_app/index.html` is a standalone SPA — deploy as Azure Static Web App:
```bash
az staticwebapp create \
  --name bookbot-exceptions \
  --resource-group rg-bookbot-dev \
  --source bookbot_exception_app \
  --location eastus \
  --sku Free
```

### Task 6.5 — Security checklist (run manually)
```bash
# Verify no public Blob access
az storage account show --name stbookbotdev --query "allowBlobPublicAccess"
# Should return: false

# Verify Key Vault private endpoint (prod only)
az network private-endpoint list --resource-group rg-bookbot-prod --output table

# Scan for secrets in git history
git log --all --full-history -- "*.env" "*.pem" "*.key"
pip install git-secrets && git secrets --scan

# Verify PostgreSQL row security on qbo_writes
psql "host=psql-bookbot-dev..." -c "\dp qbo_writes"
```

### Phase 6 Acceptance
- [ ] All 5 Azure Monitor alerts deployed: `az monitor metrics alert list --resource-group rg-bookbot-dev`
- [ ] Exception Review App accessible at Static Web App URL
- [ ] Finance team member can log in, view exception, approve/reject
- [ ] Push test message to DLQ → engineering Slack/email received
- [ ] Security checklist 100% green

---

# Phase 7 — Production Launch

## Deployment sequence

### Step 7.1 — Deploy to staging
```bash
git push origin staging
# GitHub Actions runs full CI/CD to staging environment
# Monitor: GitHub Actions → workflow run log
```

### Step 7.5 — Incremental go-live
```bash
# Week 1: Observation mode (no writes)
az appconfig kv set --name appcs-bookbot-prod --key bookbot.enable-auto-write --value false

# Week 2: Enable expenses + receipts only
# (implement entity-level feature flags via Cowork: bookbot.write.expense, bookbot.write.receipt)

# Week 3: Enable invoices + bills
# Week 4: Full write mode
az appconfig kv set --name appcs-bookbot-prod --key bookbot.enable-auto-write --value true
```

### Step 7.8 — Hypercare monitoring
```bash
# Run daily for 30 days post-launch
python scripts/hypercare_report.py --env prod --date $(date +%Y-%m-%d)
```

### Phase 7 Acceptance
- [ ] Staging: E2E test suite passes against staging QBO sandbox
- [ ] Finance lead signs off on staging validation (3-day plan)
- [ ] Production infrastructure deployed with all private endpoints active
- [ ] Week 1 hypercare: zero QBO write errors (auto-write disabled)
- [ ] Exception rate < 20% by Week 3
- [ ] First monthly reconciliation report received by Finance team
- [ ] All Finance team members trained on Exception Review App
