# BookBot Architecture

A maintainer's reference to BookBot's runtime shape, data flow, security boundaries, and the rationale behind each major design choice. Diagrams are tracked separately; this document is prose.

## High-level overview

BookBot is a single-tenant AI bookkeeping agent for Forge Promo, hosted entirely in Azure (eastus) and integrated with QuickBooks Online. The runtime is intentionally small: one scheduled Container Apps Job that wakes up five times a day on weekdays, drains a Service Bus queue of pending bookkeeping tasks, calls the Anthropic Claude API to reason about each task, applies a confidence- and rule-based router, and either writes the resulting transaction to QBO or hands it to a human via an exception-review queue.

Around that core sit the dependencies the job needs at runtime: a PostgreSQL Flexible Server (with the `pgvector` extension) for the memory store and entity cache, an Azure Storage account for the daily-budget append blob and prompt-template container, an Azure Key Vault for OAuth tokens and the Anthropic API key, an Azure App Configuration store for feature flags and runtime tuning knobs, and a Container Registry for the orchestrator image. Observability flows into a Log Analytics workspace and an App Insights component. A NAT Gateway gives the orchestrator a stable egress IP for QBO API allow-listing.

The system has no inbound surface. The orchestrator polls Service Bus, Postgres, Storage, and App Configuration; nothing reaches in to it. The exception app is a React SPA that talks to a separate API surface (`> TODO(jake): document the exception app's hosting target — is it static-web-apps or a separate Container App?`); it is not part of the orchestrator's reachability.

There is one always-on cost (Postgres) and a thin spike of compute on weekday afternoons. Standing daily cost is in the $0.30–$0.40 range when the system is operating normally, dropping to a few cents per day when paused via `scripts/azure_pause.sh`.

## Data flow

Documents enter BookBot through three ingestion channels, all owned by `bookbot_ingestion`. The Outlook trigger watches a shared mailbox via Microsoft Graph; the SharePoint trigger watches a folder via the same Graph credentials; the CSV trigger picks up files dropped into a Blob container. Each channel's job is the same: parse the raw document into a `NormalizedDocument` Pydantic model (vendor, amount, dates, line items, source metadata), persist the raw bytes to Blob storage with a content-addressable key, and enqueue a `BookBotTask` payload onto the `bookbot-tasks` Service Bus queue. Cost guards (`bookbot_ingestion/cost_guards.py`) and the daily-budget append blob (`bookbot_ingestion/budget_counter.py`) gate the enqueue step so a runaway ingest cannot blow through the day's Anthropic budget.

The orchestrator job picks up tasks from `bookbot-tasks` in batches of up to ten messages at a time, with a 90-minute soft cycle deadline and a 500-task hard cap (`BOOKBOT_BATCH_DURATION_MINUTES` and `BOOKBOT_BATCH_MAX_TASKS`, both wired into `containerappjob.bicep`). For each message, the loop in `bookbot_orchestrator/main.py::_process_message` rebuilds the typed task object, calls `PromptBuilder` to assemble a system prompt and user message (memory store context plus the QBO entity cache), invokes `BookBotClaudeClient.process_task`, runs the resulting `QBOActionPlan` through `ConfidenceEvaluator`, and routes the task to one of two destinations.

The router is deliberately conservative. `ConfidenceEvaluator.evaluate` applies three rules in priority order: journal entries always go to exception (regardless of confidence), amounts above the high-value threshold (default $5,000) go to exception with `override_applied=True`, and any confidence score below the configured threshold (default 0.85) goes to exception with the model's reasoning attached. Tasks that survive all three rules and find `bookbot.enable-auto-write` ON in App Configuration are published to the `bookbot-qbo-actions` queue; those that fail any rule, or that pass the rules but find auto-write OFF, are published to the exception queue via `ExceptionPublisher` for the React review UI.

The cycle ends in one of three ways: empty queue (`cycle_queue_drained`), time budget exhausted (`cycle_time_budget_reached`), or an unrecoverable error (`cycle_unrecoverable_error`, exit 1). Either way, a final `cycle_summary` log line carries the per-cycle counters (pulled, written, exceptioned, claude_failures, dead_lettered, skipped_dry_run, estimated cost in USD, error sample) into Log Analytics for the monitoring queries documented in [Monitoring Guide](monitoring-guide.md).

## Security boundaries

BookBot uses Managed Identity end-to-end. The orchestrator job's system-assigned MI holds the only persistent identity; every Azure SDK call (`azure.identity.aio.DefaultAzureCredential`) acquires a token from that MI rather than from a static credential or service principal secret. The bicep `roleAssignments` module grants this MI the minimum role on each resource: Key Vault Secrets User, Storage Blob Data Contributor, Service Bus Data Receiver/Sender on the relevant queues, App Configuration Data Reader, and AcrPull on the registry. Postgres uses Azure AD authentication — the MI logs into the database as the AAD user `bookbot-app` configured by `postgresAdmin.bicep`; there is no Postgres password anywhere.

Secrets — Anthropic API key, Intuit OAuth refresh token, Microsoft Graph OAuth tokens — live in Key Vault and are fetched at runtime through the MI. They never appear in env vars, in App Configuration, or in the orchestrator image. Key Vault network access is restricted: the AzureServices bypass is on (so Container Apps in the same region can reach it), and a `keyVaultAllowedIpRules` allowlist limits direct CLI access to specific operator workstations. With an empty allowlist, `az keyvault secret set` from outside Azure will 403 — by design.

Egress flows through a NAT Gateway (`nat-forgepromo-prod`) so the orchestrator's outbound IP is stable; QBO will block API calls from unrecognized IPs, so this is non-negotiable. There is no inbound network path to the orchestrator job — it is run-to-completion compute, not a service. The Container Apps Environment (`cae-forgepromo-prod`) does host other things in principle, but BookBot's only consumer is the job itself.

The exception-review React app is the one place where a human-facing surface exists. > TODO(jake): document the auth model on the exception app (Entra ID? Static Web Apps auth? Custom?) and where it is hosted.

## Why Container Apps Jobs, not Container Apps

The orchestrator was originally an always-on Container App with a KEDA Service Bus scaler. It was rebuilt as a scheduled Container Apps Job in April 2026 for two reasons. First, Container Apps Jobs bill only while running; a five-cycle weekday schedule (5 × ~90 min × 5 days = roughly 37 vCPU-hours per week) is cheaper than the always-on baseline by a wide margin, even before any Anthropic Batches discount lands. Second, run-to-completion semantics bound the blast radius of a failure: a stuck task or a bad prompt cannot pin a worker forever, because the job exits at its time budget regardless. The `cycle_summary` line at end-of-cycle is also a clean place to attach telemetry that an always-on consumer would have to fake with periodic flushes.

The trade-off is latency: a document arriving at 9:01 a.m. will not be processed until the 11 a.m. cycle. For Forge Promo's volume that is acceptable. If volume grows enough that two-hour latency becomes a customer-facing problem, the path forward is a hybrid (KEDA-scaled consumer for high-priority documents, scheduled job for everything else), not a return to always-on.

## Why PostgreSQL with pgvector, not Cosmos DB

BookBot needs three things from its primary store: relational integrity for the memory store and QBO entity cache (vendor → account mappings, with foreign-key constraints), vector similarity search for the document-to-historical-document retrieval used by `PromptBuilder`, and conventional SQL for ad-hoc operator queries. Postgres with `pgvector` covers all three with a single managed service. Cosmos DB would force splitting the store (Cosmos for documents, Azure AI Search or a separate vector store for embeddings) and introduce a sync problem that does not exist today.

The Flexible Server SKU is the smallest available burstable tier; it is the only resource that does not scale to zero, which is why pause/resume and the weekly auto-pause exist. Cosmos's serverless tier has no equivalent "stop" — you would pay for storage indefinitely.

## Why Service Bus, not Storage Queues

The killer feature is dead-letter queue semantics. `bookbot_orchestrator/main.py` explicitly dead-letters any message whose delivery count crosses five (`if msg.delivery_count >= 5`), and the rest are abandoned for retry. Storage Queues do not have a server-side DLQ; you would build one in code on top of a poison-message convention, which is exactly the bug surface you do not want in a financial-write pipeline. Service Bus also gives transactional message handling (`receiver.complete_message` / `abandon_message`), which matters when a single task touches Claude, Postgres, and another queue in the same logical step.

Cost is comparable at BookBot's volume — both services are pennies per million messages.

## Why no Redis (decommission rationale, April 2026)

Redis was originally provisioned for three things: the daily-budget gate (a counter with a TTL), the QBO API rate limiter (a sliding window shared across multiple workers), and the QBO OAuth token cache. When the orchestrator was rebuilt as a single-replica scheduled job, none of those needed cross-process coordination anymore.

The daily-budget counter moved to an Azure Storage append blob (`bookbot_ingestion/budget_counter.py`) — append-blob writes are atomic enough for this use case, the read pattern is "sum entries for today's UTC date", and there is no TTL pressure because the file is keyed by date. The QBO rate limiter became an in-process sliding window in `bookbot_qbo/qbo_client.py`; with `parallelism: 1` and `replicaCompletionCount: 1` on the job, there is exactly one rate limiter in flight at a time and per-replica accounting is sufficient. The OAuth token cache went to in-process memory; tokens are valid for an hour and a cycle is at most ninety minutes, so we re-fetch on the next cycle anyway.

The savings are real: the smallest Azure Cache for Redis SKU was a meaningful chunk of standing cost at our scale. The bicep module `infra/modules/redis.bicep` is retained but unreferenced — there is no `module redis 'modules/redis.bicep'` block in `main.bicep`. If the architecture ever needs cross-process coordination again (e.g., scaling the orchestrator to multiple replicas), the module is one `module` block away.

## Trade-offs and known limits

Two-hour processing latency is the largest functional limit, discussed above under the Container Apps Jobs rationale. A late-Friday document waits until Monday morning; a 9:01 document waits until 11:00. Documented and accepted.

Single-replica throughput caps the system at whatever one job can drain in 90 minutes. With Claude calls dominating wall-clock time, that is on the order of a few hundred tasks per cycle at full utilization. The orchestrator's `BOOKBOT_BATCH_MAX_TASKS=500` cap is a safety belt against runaway ingestion, not the steady-state target.

Migrations are human-gated. CI does not run `alembic upgrade head`; the operator does, by hand, after pausing the job. This is intentional — silent schema migrations against a financial database are exactly the kind of thing that produces "I don't know what changed" outages — but it does mean a code change requiring a migration is a multi-step deploy, not a push-to-main.

The exception app's reaction loop ("override-and-resubmit puts the task back in the QBO queue") has no undo. Once an item is approved, it goes out on the next cycle. Recovery from a wrong approval is to void the resulting transaction in QBO directly. Building a true undo would require state we deliberately do not keep.

The cron schedule is in UTC and we keep an EST baseline year-round (`0 13,15,17,19,21 * * 1-5`). During EDT, the cycles fire one hour earlier in local time than the descriptive intent ("9, 11, 1, 3, 5"). For BookBot's purposes that is invisible; if local time becomes load-bearing, the cron needs a seasonal flip.

> TODO(jake): The Anthropic Batches API integration described as "Session B" in the orchestrator docstring is not yet wired up — the current code path calls Claude inline. The 50% batches discount is on the table once that lands.

## Bicep modules to live resources

The deployment is a single subscription-level entry point (`infra/main.bicep`) that creates the resource group `rg-forgepromo-prod` and instantiates one module per resource. Names that need global uniqueness fold in a six-character `globalSuffix` derived from the subscription ID; in production that suffix is `kyf5qr`.

| Bicep module | Live resource (prod) | Purpose |
|---|---|---|
| `modules/keyvault.bicep` | `kv-kyf5qr-forgepromo-pro` (truncated to 24 chars) | Secrets — Anthropic key, OAuth tokens |
| `modules/servicebus.bicep` | `sb-kyf5qr-forgepromo-prod` | `bookbot-tasks`, `bookbot-qbo-actions`, `bookbot-exceptions` queues |
| `modules/storage.bicep` | `stkyf5qrforgepromoprod` | Raw document blobs, daily-budget append blob, prompt templates |
| `modules/acr.bicep` | `acrkyf5qrforgepromoprod` | Orchestrator image registry |
| `modules/loganalytics.bicep` | `law-forgepromo-prod` and `ai-law-forgepromo-prod` | Container console logs and App Insights |
| `modules/containerenv.bicep` | `cae-forgepromo-prod` | Container Apps environment hosting the job |
| `modules/postgresql.bicep` | `psql-kyf5qr-forgepromo-prod` | Memory store, entity cache, pgvector embeddings |
| `modules/postgresAdmin.bicep` | (configures AAD admin on above) | Grants the orchestrator MI Postgres access |
| `modules/appconfig.bicep` | `appcs-kyf5qr-forgepromo-prod` | Feature flags and runtime tuning |
| `modules/natgateway.bicep` | `nat-forgepromo-prod` | Stable egress IP for QBO allow-list |
| `modules/containerappjob.bicep` | `caj-forgepromo-prod-orchestrator` | Scheduled run-to-completion orchestrator |
| `modules/roleAssignments.bicep` | (per-resource RBAC grants) | MI permissions on KV, Storage, SB, App Config, ACR |
| `modules/redis.bicep` | (none — module unreferenced) | Decommissioned April 2026 |

> TODO(jake): There is a known parallel set of "bare" `*-forgepromo-prod` resources in the same subscription (orphans from a pre-uniqueString bicep deploy). Live stack is the `kyf5qr`-suffixed one above; the orphans are scheduled for cleanup separately.

For day-to-day operations on top of this architecture, see [Support Runbook](support-runbook.md). For the Finance team's view of the same system, see [User Guide](user-guide.md). For monitoring and cost dashboards, see [Monitoring Guide](monitoring-guide.md).
