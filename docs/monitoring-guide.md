# BookBot Monitoring Guide

Where to look when you want to know whether BookBot is healthy, what it spent yesterday, and which alerts should be wired up.

## Where logs live

BookBot emits two log streams. Application logs from the orchestrator job — every `cycle_started`, `task_received`, `confidence_evaluated`, `cycle_summary` line written through `bookbot_core/logging` — land in the Log Analytics workspace `law-forgepromo-prod`, in the `ContainerAppConsoleLogs_CL` table. Anything that goes through the OpenTelemetry instrumentation (HTTP calls to Anthropic and to the QBO REST API, Service Bus client traces, Postgres queries) lands in the Application Insights component `ai-law-forgepromo-prod`, which is workspace-based and points at the same Log Analytics workspace under the hood.

Practically that means two query surfaces. For "did the cycle run, what did it do, did it error", use Log Analytics directly against `ContainerAppConsoleLogs_CL`. For "how long did the Claude call take, what was the QBO response code", use App Insights' Logs blade and query `requests`, `dependencies`, or `traces`.

Container Apps Job execution status (success/failure of each cron run, exit code, replica timing) is not a log — it is a control-plane property. Pull it with `az containerapp job execution list` against `caj-forgepromo-prod-orchestrator`.

## Sample KQL queries

**Status of the most recent cycle.** Each cycle ends with a structured `cycle_summary` log line that contains pulled, written, exceptioned, claude_failures, dead_lettered, skipped_dry_run, and estimated_cost_usd. Pull the last one with:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "caj-forgepromo-prod-orchestrator"
| where Log_s contains "cycle_summary"
| order by TimeGenerated desc
| take 1
| project TimeGenerated, Log_s
```

**All cycles in the last twenty-four hours.** Useful for the morning health check:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "caj-forgepromo-prod-orchestrator"
| where Log_s contains "cycle_summary"
| where TimeGenerated > ago(24h)
| order by TimeGenerated desc
| project TimeGenerated, Log_s
```

**Error trace search.** Anything the orchestrator logs at level `error` will carry an `error` field and an exception traceback. To list the last hour's errors:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "caj-forgepromo-prod-orchestrator"
| where TimeGenerated > ago(1h)
| where Log_s contains "\"level\":\"error\""
| project TimeGenerated, Log_s
| order by TimeGenerated desc
```

**Throughput by hour.** Counts of `task_received` logs grouped into hourly buckets gives you the live ingestion rate:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "caj-forgepromo-prod-orchestrator"
| where Log_s contains "task_received"
| where TimeGenerated > ago(7d)
| summarize tasks = count() by bin(TimeGenerated, 1h)
| render timechart
```

**Claude API latency and failures (App Insights).** From the App Insights workspace, the Anthropic SDK shows up under `dependencies` with `target` containing `anthropic.com`:

```kusto
dependencies
| where target contains "anthropic.com"
| where timestamp > ago(24h)
| summarize p50 = percentile(duration, 50), p95 = percentile(duration, 95), failures = countif(success == false), total = count() by bin(timestamp, 1h)
| order by timestamp desc
```

> TODO(jake): Confirm the App Insights `dependencies.target` value once a non-dry-run cycle has called Anthropic in production. Until first real call, this query returns no rows.

## Cost dashboard pointers

Every BookBot resource carries the tag `project=bookbot` (set on the resource group by `main.bicep` and inherited by modules). The standard Azure Cost Management view to bookmark is **Subscription → Cost Management → Cost analysis**, group by Resource group, filtered to `Tag: project = bookbot`. Switch the view to "Daily" granularity for the spend cadence; the chart will show one bar per day with the Postgres standing cost as the base layer and the orchestrator vCPU-hours as a thin spike on weekday afternoons.

For a per-resource breakdown when investigating an anomaly, change the group-by to "Service name" or "Resource". The orchestrator job shows up as "Container Apps", Postgres as "Azure Database for PostgreSQL flexible servers", Service Bus and App Configuration as their respective service names, and storage/ACR/KV/LAW each as their own line.

The Anthropic spend is **not** visible in Azure Cost Management — that is billed directly to the Anthropic account. Track it via the Anthropic console's usage tab, or scrape `cycle_summary.estimated_cost_usd` from logs (it is a best-effort number computed by the Claude client and summed across the cycle; off by a small percentage versus the actual Anthropic bill).

## Daily spend monitoring

The standing daily-cost target is **$0.30 to $0.40**. Most of that is the PostgreSQL Flexible Server, which is the only resource that does not scale to zero on idle — Container Apps Jobs bill only while running, Service Bus and Storage are pay-per-operation, ACR is dollars-per-month for the basic tier, App Configuration is free under one thousand requests per day, and Log Analytics is free under five GB ingest per month.

The action threshold is **$1.00 or more in daily Azure spend**. Anything that high means either Postgres failed to stop on its weekly pause, the orchestrator is running far longer than 90 minutes per cycle (likely a stuck Claude call or a runaway exception loop), Log Analytics ingestion has spiked (often a debug-logging change that was not reverted), or NAT Gateway egress climbed because the Anthropic Batches API is downloading large result files. The investigation order is: check Postgres state, check yesterday's `cycle_summary` durations, check LAW ingest volume, check NAT egress.

## Alerts to set up

> TODO(jake): None of these are configured yet. Stand them up before go-live.

The minimum viable alert set is three rules, all configured against the Log Analytics workspace via Azure Monitor → Alerts → New alert rule:

1. **Two consecutive cycle failures.** Trigger when the count of `cycle_summary` log lines whose `errors` field is non-empty in the last three hours is greater than or equal to two. Action: email Jake. Rationale: a single failed cycle can be a transient Claude or Postgres blip; two in a row means the next scheduled cycle is unlikely to recover on its own.
2. **Daily Anthropic spend above target.** Trigger when the daily sum of `cycle_summary.estimated_cost_usd` exceeds a configurable budget. Action: email Jake.
   > TODO(jake): Set the dollar threshold once go-live week establishes a steady-state daily spend baseline. Estimate is in the single-digit dollars per day, but pin it after the first week of real cycles.
3. **Queue depth above N.** Trigger when the Service Bus metric `ActiveMessages` on `bookbot-tasks` exceeds a threshold that represents "more than one cycle's worth of backlog". With a 90-minute drain budget at roughly two-to-three messages per second, that is on the order of 1,000 messages.
   > TODO(jake): Confirm sustained drain rate once dry-run is off; the threshold should be one-and-a-half times that rate × 90 minutes.

A nice-to-have second tier of alerts would be: Postgres state changed to `Stopped` outside the weekly pause window, Container Apps Job execution count over 24 hours dropped below 5 (the cron should fire 5×/day Mon–Fri), and Log Analytics daily ingest volume crossed 80 percent of the free quota.

## Weekly health checklist

A five-minute Monday morning pass that catches most regressions before they compound. Run through these in order:

1. Open Cost Management filtered to `project=bookbot`. Confirm the seven-day stacked bar shows the expected pattern: a steady Postgres base, weekday spikes, weekend flat. Anything that breaks the pattern is the question worth investigating.
2. Run the "all cycles in the last 24h" KQL query above; expect five lines with non-empty `pulled` counts (or all `skipped_dry_run` while dry-run mode is still on). If a cycle is missing, check `az containerapp job execution list`.
3. Open the Service Bus namespace `sb-kyf5qr-forgepromo-prod` → `bookbot-tasks` and check the active message count. It should be near zero by Monday morning (Friday afternoon's last cycle should have drained it). If it is non-zero, look at `bookbot-tasks/$DeadLetterQueue`; chronic non-zero usually means a class of message is poisoning.
4. Open the App Configuration store `appcs-kyf5qr-forgepromo-prod` → Feature manager and verify the four `bookbot.*` flags are in the expected states (`enable-auto-write` OFF until go-live, `enable-model-tiering` ON, `enable-scheduled-recon` OFF, `enable-self-improvement` ON). Drift here is rare but high-impact.
5. Confirm the weekly Windows scheduled task on Jake's workstation that runs `azure_pause.sh` last fired successfully. If it did not, Postgres will eventually auto-resume and the cost target will drift upward.
6. If the QBO refresh-token scheduled task (`BookBot-QBORefreshMonthly`, Sundays 22:00, every four weeks) was due in the last seven days, check that it ran. Token expiry is silent; you find out on the next cycle's first QBO call.

For the underlying architecture and why each of these resources exists, see [Architecture](architecture.md). For procedures when something is actively broken, see [Support Runbook](support-runbook.md).
