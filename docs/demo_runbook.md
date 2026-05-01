# BookBot Phase 1 Demo Runbook

**As of 2026-04-28.** What's actually testable today, how to run a demo, and what each demo proves vs. doesn't prove. Assumes the orchestrator green-run from 2026-04-28 03:30 UTC (execution `8lnj7g8`) holds.

## What works (functionality ready to test)

The orchestrator's "brain" is fully wired. Once a task message lands in `bookbot-tasks`, the bot will:

| Capability | Module | Demonstrable today? |
|---|---|---|
| Read tasks from Service Bus | `bookbot_orchestrator/main.py` | ✅ |
| Build prompts from system template + memory + entity cache | `bookbot_orchestrator/prompt_builder.py` | ✅ |
| Call Claude (Sonnet for normal, Haiku tier with feature flag) | `bookbot_core/claude_client.py` | ✅ |
| Evaluate confidence + route (write / exception / dry-run) | `bookbot_orchestrator/confidence_evaluator.py` | ✅ |
| Pull memory examples from pgvector | `bookbot_core/memory_store.py` | ✅ (empty initially) |
| Publish exceptions to bookbot-exceptions queue | `bookbot_orchestrator/exception_publisher.py` | ✅ |
| Cycle telemetry (cost, count, errors) | `main.CycleStats` | ✅ |
| Kill switches (global, per-integration) | `bookbot_core/kill_switches.py` | ✅ |
| Feature flags (auto-write, model tiering, prompt version) | `bookbot_core/feature_flags.py` | ✅ |

## What doesn't work yet (out of scope for Phase 1 demo)

| Capability | Status | Tracked in |
|---|---|---|
| HTTP / Outlook / CSV / SharePoint ingestion triggers | Coded but not deployed (no Function Apps in bicep) | Task #38 |
| QBO Customer / Vendor / Product / Invoice / Bill writes | qbo-actions queue has no consumer | Task #39 |
| Anthropic Batches API discount path | Coded, not wired into main loop | Task #40 |
| Form Recognizer parse → NormalizedDocument | Wired into orchestrator path, but Phase 1 stubs the `NormalizedDocument` directly | Phase 1.5 |
| Bank reconciliation | Coded; no scheduled runner | Future |

So Phase 1 demo proves the *judgment* layer is sound. Phase 1.5 proves Form Recognizer parsing. Path B (Tasks #38, #39) proves real end-to-end ingestion → write.

## Pre-flight (one-time, ~5 min)

Run from the WSL clone (`~/IT/Application/code/bookbot`) with the `.venv-wsl` venv active.

### 1. Verify auto-write is OFF in App Configuration

The bot routes "approved" tasks to the `bookbot-qbo-actions` queue, which has no consumer. With auto-write off, every task goes to the exception queue instead — visible to humans, no silent black hole.

```bash
RG=rg-bookbot-prod
APPCONF=$(az appconfig list -g $RG --query "[?contains(name,'kyf5qr')].name | [0]" -o tsv)
az appconfig feature show \
  --name "$APPCONF" --feature "bookbot.enable-auto-write" \
  --query "state" -o tsv
```

Expect `off`. If it's `on`, disable it:

```bash
az appconfig feature disable --name "$APPCONF" --feature "bookbot.enable-auto-write" --yes
```

### 2. Verify the orchestrator can still boot (sanity)

```bash
az containerapp job execution list -g $RG \
  --name caj-bookbot-prod-orchestrator --query "[0:3].{name:name,status:properties.status,start:properties.startTime}" \
  -o table
```

Expect at least one recent `Succeeded` (the 8lnj7g8 from earlier tonight).

### 3. Confirm the inject script is in your venv

```bash
python -c "from bookbot_core.models import NormalizedDocument; print('✓ models importable')"
```

If that errors, run `pip install -e .` from the repo root.

## Demo: Run a simple invoice through the brain

### Step 1 — Inject a task

```bash
cd ~/IT/Application/code/bookbot
python scripts/inject_test_task.py \
  --doc-type invoice \
  --customer "Mountain West Print Co" \
  --total 1245.50 \
  --tax 93.41 \
  --date 2026-04-15 \
  --description "Branded mugs and pens, mixed order" \
  --quantity 1 \
  --unit-price 1152.09
```

Expected output: `✓ Published. task_id = <uuid>` plus the App Insights query to copy-paste.

### Step 2 — Trigger the orchestrator

```bash
RUN_ID=$(az containerapp job start -g rg-bookbot-prod \
  -n caj-bookbot-prod-orchestrator --query name -o tsv)
echo "Run ID: $RUN_ID"
```

Wait ~30 seconds (cold start + Claude call latency), then:

```bash
while true; do
  STATUS=$(az containerapp job execution show -g rg-bookbot-prod \
    --name caj-bookbot-prod-orchestrator --job-execution-name "$RUN_ID" \
    --query properties.status -o tsv)
  echo "$(date -u +%H:%M:%S) status=$STATUS"
  [[ "$STATUS" == "Succeeded" || "$STATUS" == "Failed" ]] && break
  sleep 10
done
```

### Step 3 — Read the bot's reasoning

```bash
WORKSPACE=$(az monitor log-analytics workspace list -g rg-bookbot-prod \
  --query "[0].customerId" -o tsv)
TASK_ID="<paste task_id from step 1>"

az monitor log-analytics query -w "$WORKSPACE" --analytics-query "
ContainerAppConsoleLogs_CL
| where ContainerGroupName_s startswith '$RUN_ID'
| where Log_s contains '$TASK_ID' or Log_s contains 'cycle_'
| order by TimeGenerated asc
| project TimeGenerated, Log_s
" -o table
```

Expected log sequence:
- `cycle_started` — orchestrator boot
- `task_received` — pulled the message we injected
- `confidence_evaluated` — includes `confidence`, `route`, `reason`
- `task_routed_to_exception` — auto-write off, so all decisions land here
- `cycle_summary` — per-cycle counters (`pulled=1, exceptioned=1, claude_failures=0`)

### Step 4 — Inspect the exception payload

The bot publishes a Teams-style adaptive card to the `bookbot-exceptions` queue. Pull it:

```bash
SB=$(az servicebus namespace list -g rg-bookbot-prod --query "[?contains(name,'kyf5qr')].name | [0]" -o tsv)
# Peek (non-destructive) the most recent message
az servicebus queue message peek -g rg-bookbot-prod \
  --namespace-name "$SB" --queue-name bookbot-exceptions --max-count 1
```

The `body` field is the action plan Claude proposed plus the routing reason.

## What this demo proves

- **Document Intelligence's downstream contract is honored.** The orchestrator parses our injected `NormalizedDocument` and threads it through the pipeline.
- **Claude prompts assemble correctly.** Chart of accounts, customer/vendor/product entity cache, and memory examples (empty for now) all merge into the system prompt.
- **Confidence routing works.** Different test cases (high/low total, missing line item description, wrong vendor name) exercise different routes.
- **The exception path is observable.** Every Phase 1 task lands in the exceptions queue, viewable.
- **Cost telemetry is captured.** The `cycle_summary` log line surfaces `estimated_cost_usd`.

## What this demo does NOT prove

- ❌ Form Recognizer can actually parse a real PDF (we stub the parsed output)
- ❌ The bot can write to QuickBooks (the qbo-actions queue is a black hole)
- ❌ Real Outlook / CSV / HTTP / SharePoint flows work end-to-end
- ❌ Anthropic Batches API cost savings (we call Claude inline, full price)

## Test scenarios to run (~5 min each)

Copy-paste these inject commands, one at a time, triggering the orchestrator after each:

### Scenario A: Clean simple invoice
```bash
python scripts/inject_test_task.py --doc-type invoice \
  --customer "Acme Coffee Roasters" --total 245.00 --date 2026-04-10 \
  --description "Branded travel mugs, 50 units" --unit-price 4.90
```
**Expect:** route=write (would be approved), confidence > 0.85, no exceptions raised. Lands in exceptions queue only because auto-write is off.

### Scenario B: Realistic vendor mess
```bash
python scripts/inject_test_task.py --doc-type bill \
  --vendor "Wasatch Janitorial Services LLC" --total 387.75 --tax 28.85 \
  --date 2026-04-12 --description "Monthly cleaning - April 2026" \
  --parse-confidence 0.72
```
**Expect:** route=exception, confidence in 0.7-0.8 range, reason includes "low confidence" or vendor-not-found.

### Scenario C: High-value invoice (triggers human approval threshold)
```bash
python scripts/inject_test_task.py --doc-type invoice \
  --customer "Big Corp Q4 Order" --total 12500.00 --tax 937.50 \
  --date 2026-04-08 --description "Q4 trade show booth materials"
```
**Expect:** route=exception, reason includes "high-value threshold" (default $5000). Even with high confidence, large amounts always get human review.

### Scenario D: Missing key data (triggers low-confidence path)
```bash
python scripts/inject_test_task.py --doc-type receipt \
  --total 47.83 --description "Office supplies" --parse-confidence 0.45
```
**Expect:** route=exception, reason includes parse_confidence below threshold (0.85 default).

After running 4 scenarios, the cycle summary should show `pulled=4, exceptioned=4, claude_failures=0` and a non-zero `estimated_cost_usd` (usually < $0.10 total).

## Cleanup

The exception queue accumulates messages. After demo, drain it:

```bash
SB=$(az servicebus namespace list -g rg-bookbot-prod --query "[?contains(name,'kyf5qr')].name | [0]" -o tsv)
# Peek count first
az servicebus queue show -g rg-bookbot-prod --namespace-name "$SB" \
  --name bookbot-exceptions --query "countDetails.activeMessageCount" -o tsv
# To drain: receive in delete mode (lose all messages)
# Use sparingly — these are real test signals during early demo phase
```

## Phase 1.5 — what to add next

When ready to test Form Recognizer + QBO writes, the inject script needs `--from-pdf <path>` plus an inline QBO call. Track via Tasks #38 (ingestion model decision) and #39 (qbo-actions consumer or inline write).
