# BookBot v1 Gap Analysis

A pre-end-to-end-test honesty pass on what is actually in the repo versus what the README, architecture doc, and user guide claim. The headline finding is a structural mismatch: the docs describe a single scheduled Container Apps Job that has absorbed ingestion, QBO writes, and recon, but the code on disk still treats those as separate Azure Functions / workers. Most individual modules (Claude client, prompt builder, evaluator, batch dispatcher, Document Intelligence, QBO adapters, kill switches, feature flags) are well-built, type-annotated, and unit-tested. What is missing is the wiring between them under the new architecture. The orchestrator's `main.py` consumes `bookbot-tasks`, calls Claude inline (the batch dispatcher exists but is not invoked), publishes to `bookbot-qbo-actions` — and nothing reads that queue. Ingestion triggers are written against `azure.functions` with no Function App provisioned in bicep. Memory store and QBO entity cache are constructed empty. The good news: dry-run mode is honored cleanly, kill switches are real, and the cycle will exit safely on first run.

| Module | Status | Tests | Readiness | Top Risk |
|---|---|---|---|---|
| HTTP trigger | COMPLETE (as Function) | WELL-TESTED | ASPIRATIONAL | No Function App in bicep — code never runs. `bookbot_ingestion.error_handling` import is a graceful no-op stub. |
| CSV trigger | COMPLETE (as Function) | WELL-TESTED | ASPIRATIONAL | Same: orphaned Function code, no infra target. Bank-row idempotency relies on a QBO custom field that is not provisioned. |
| Outlook trigger | COMPLETE (as Function) | WELL-TESTED | ASPIRATIONAL | Same orphan problem. Graph webhook subscription lifecycle (renewal) is not handled anywhere. |
| SharePoint trigger | COMPLETE (as Function) | WELL-TESTED | ASPIRATIONAL | Same. Delta-token state lives in blob `ingest-state/sharepoint/` — container not created in bicep. |
| Document Intelligence | COMPLETE | SOME | NEEDS-CONFIG | `AZURE_FORM_RECOGNIZER_ENDPOINT` env var has no bicep source; key/MI-credential fallback silently swallows auth errors. |
| Claude client + prompt builder | COMPLETE | WELL-TESTED | NEEDS-CONFIG | `claude-sonnet-4-20250514` model id is hardcoded default; verify it resolves on the live workspace. Prompt cache only kicks in when entity cache is non-empty. |
| Confidence evaluator | COMPLETE | WELL-TESTED | READY | Solid; only 80 LOC. Three rules in priority order with override flagging. |
| QBO Customer/Vendor/Product adapters | COMPLETE (rapidfuzz dedup) | WELL-TESTED | NEEDS-CONFIG | `MAXRESULTS 1000` per fuzzy lookup means every create call lists the full entity table — slow and rate-limit-hungry on first cycle. |
| QBO Invoice/Bill adapters | PARTIAL | SOME | NEEDS-FIXES | Only Invoice + Bill exist. No Expense / Purchase / JournalEntry / Payment / Deposit / VendorCredit adapters despite docs claiming them. Action plans for those entity types will fall through to nothing. |
| Bank reconciliation | PARTIAL | NONE | ASPIRATIONAL | `BankReconciliationRunner` exists but has no scheduler, no caller, no Service Bus binding, no test file. `bookbot.enable-scheduled-recon` flag is documented as OFF — flag controls nothing in code. |
| Memory store (pgvector) | COMPLETE | WELL-TESTED | NEEDS-FIXES | Orchestrator never builds an asyncpg pool, so `PromptBuilder.create()` is called with `memory_store=None`. Self-improvement loop does not run. `soft_delete_stale` interval syntax is broken (`INTERVAL '$2 days'` does not bind). |
| Feature flags | COMPLETE | WELL-TESTED | READY | App Configuration store must be seeded with the four `bookbot.*` flags before first cycle, or `is_enabled` returns False (correct fail-safe, but auto-write will appear "stuck off"). |
| Kill switches | COMPLETE | WELL-TESTED | READY | Synchronous env-var reads — flip and next-cycle picks up. Master `BOOKBOT_ENABLED` defaults to true, so a missing env var does not accidentally disable. |
| Exception escalation (Teams + app) | PARTIAL | SOME | NEEDS-FIXES | Queue publish works. Teams webhook URL is config-driven and currently empty in `parameters.prod.json` (silent skip). Exception app is a single-file React-via-CDN `index.html` with no API backend — Approve/Override/Reject have no server to talk to. |
| Batch dispatcher (Anthropic Batches API) | COMPLETE | WELL-TESTED | ASPIRATIONAL | Fully implemented and unit-tested but **not called from `main.py`** — orchestrator still uses inline `claude.process_task`. The "Session B" TODO in the architecture doc is the live state. |

## Cross-cutting prereqs before the first cycle

- Anthropic API key, Intuit OAuth refresh token, Microsoft Graph OAuth tokens loaded into Key Vault (per `support-runbook.md` § Secrets) — `scripts/oauth_setup.py` is the documented path.
- Alembic `001_initial_schema` applied manually against prod Postgres (CI does not run it).
- Four App Configuration feature flags created (`bookbot.enable-auto-write`, `enable-model-tiering`, `enable-scheduled-recon`, `enable-self-improvement`).
- `AZURE_FORM_RECOGNIZER_ENDPOINT` set on the orchestrator job env (not currently in bicep).
- `bookbot-tasks`, `bookbot-exceptions`, `bookbot-qbo-actions` queues created (servicebus.bicep does this — verify).
- Storage containers `raw-docs`, `ingest-budget`, `orchestrator-batches`, `ingest-state` provisioned. Only the first is referenced in bicep today.
- `BOOKBOT_BATCH_DRY_RUN=true` until the wiring gaps below are closed.

## Wiring gaps to close before turning dry-run off

1. **Stand up a queue consumer for `bookbot-qbo-actions`.** Today's orchestrator publishes there; nothing reads it. Approved-but-not-yet-written tasks vanish.
2. **Decide ingestion's deployment model.** Either provision Function Apps for the four triggers (and revert the architecture-doc claim) or rewrite the triggers as orchestrator-internal pollers (Graph delta query, blob list, mailbox poll) inside `run_cycle`.
3. **Wire the asyncpg pool through `run_cycle`** so MemoryStore and a QBO entity loader can be passed into `PromptBuilder.create`. Without this the memory-store self-improvement loop is dormant and prompt-cache benefits are partial.
4. **Add adapters for Expense, Purchase, JournalEntry, Payment, Deposit, VendorCredit** — or make `_publish_to_qbo_adapter` reject those entity types with a clear exception reason rather than silently shipping action plans the writer can never service.
5. **Fix `MemoryStore.soft_delete_stale` parameter binding** (the `$2 days` interval is a string-format bug, not a bind).

For the broader operational picture, see [architecture.md](architecture.md) and [support-runbook.md](support-runbook.md).
