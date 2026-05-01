# BookBot Support Runbook

Operational procedures for BookBot's sole maintainer (Jake) and any future on-call. Covers pause/resume, redeploy, manual cycle triggers, common failure modes, kill switches, cost-emergency response, and escalation.

## Pause and resume

The pause/resume scripts live at `scripts/azure_pause.sh` and `scripts/azure_resume.sh` and operate against `rg-forgepromo-prod` by default. Both default to dry-run; pass `--confirm` to actually execute. The pause script flips `BOOKBOT_ENABLED=false` on every Function App in the resource group, stops those Function Apps, replaces the orchestrator job's cron with a sentinel that never fires (`0 0 31 2 *`), stops the PostgreSQL Flexible Server, disassociates the NAT Gateway from any subnet currently using it, and lowers Log Analytics retention to thirty days. Each step is idempotent — re-running on a paused stack is a no-op.

Resume reverses the first three steps: turns the kill switch back on, starts Function Apps, and restores the production cron (`0 13,15,17,19,21 * * 1-5`). It does **not** re-attach the NAT Gateway; the script ends with a printed reminder to re-run the bicep deployment to restore that association. To resume the full stack from a clean pause:

```bash
bash scripts/azure_resume.sh --confirm
az deployment sub create \
  --location eastus \
  --template-file infra/main.bicep \
  --parameters @infra/parameters.prod.json
```

Postgres takes one to three minutes to come back online; the first cycle after resume may log connection-refused warnings until it does.

> TODO(jake): The resume script's cron-restore step has a known bug — argument parsing fails on a cron expression containing commas (`0 13,15,17,19,21 * * 1-5`), tracked as Task #23. Until that lands, pass the cron with the commas escaped or call `az containerapp job update --cron-expression` directly after running resume.

A weekly Windows scheduled task on Jake's workstation runs `azure_pause.sh` to defeat PostgreSQL Flexible Server's seven-day auto-resume. If that task ever silently stops firing, expect the standing daily cost to drift upward as Postgres auto-resumes itself.

## Redeploy after a code change

CI on push to `main` runs four jobs: `test`, `deploy-infra`, `build`, and `deploy-job`. The first three are bicep- and image-side; the fourth flips the orchestrator job to the new image via `az containerapp job update --image`. In-flight executions keep their original image — only the next scheduled cycle picks up the new tag. To roll back, re-run the workflow against an older commit SHA.

For a manual deploy (CI is down or you want to skip the full pipeline), the same effect can be reproduced from a workstation:

```bash
az acr build \
  --registry acrkyf5qrforgepromoprod \
  --image bookbot-orchestrator:$(git rev-parse --short HEAD) \
  --file bookbot_orchestrator/Dockerfile .

az containerapp job update \
  --resource-group rg-forgepromo-prod \
  --name caj-forgepromo-prod-orchestrator \
  --image acrkyf5qrforgepromoprod.azurecr.io/bookbot-orchestrator:$(git rev-parse --short HEAD)
```

Database migrations are not auto-applied. Alembic migrations under `migrations/` are a deliberate, human-gated step. After Postgres is up and reachable from your workstation (firewall rules, AD auth), run `alembic upgrade head` against the prod connection string. Never run `alembic upgrade head` from CI.

## Manually trigger an off-schedule cycle

When validating a code change or clearing a backlog, fire a one-off execution of the orchestrator without waiting for the next cron tick:

```bash
az containerapp job start \
  --resource-group rg-forgepromo-prod \
  --name caj-forgepromo-prod-orchestrator
```

This kicks off a single execution with the same env vars and image as the schedule. It runs to completion and exits — there is no "stop" once it starts; it will hit its 90-minute drain budget or empty the queue, whichever comes first. Watch the run with:

```bash
az containerapp job execution list \
  --resource-group rg-forgepromo-prod \
  --name caj-forgepromo-prod-orchestrator \
  --query '[0]'
```

If you need to abort, the only mechanism is the replica timeout (`replicaTimeoutSeconds: 7200` in `containerappjob.bicep`); there is no graceful kill from the CLI. The next-best lever is to flip `BOOKBOT_BATCH_DRY_RUN=true` so the in-flight cycle stops calling Claude and skips writes — see Kill Switches below.

## Common failure modes

**Config validation error on startup.** Symptom: cycle exits non-zero in the first second with a Pydantic `ValidationError` from `bookbot_core/config.py`. Cause: a required `BOOKBOT_AZURE_*` env var was dropped from `containerappjob.bicep` or set to an empty string. Fix: re-deploy infra (`az deployment sub create ... main.bicep`); the env-var block is generated from bicep and the diff will show what was lost.

**Key Vault access denied.** Symptom: `ClientAuthenticationError` or `Forbidden` when fetching a secret early in the cycle. Cause: the orchestrator job's Managed Identity lost its Key Vault role assignment, usually because someone redeployed `keyvault.bicep` in isolation. Fix: re-run the full `infra/main.bicep` deployment; `roleAssignments.bicep` re-grants the job MI the Key Vault Secrets User role on every infra deploy.

**Migration drift.** Symptom: cycle starts, connects to Postgres, then errors with `UndefinedColumn` or `UndefinedTable` on first query. Cause: code that expects a schema change shipped without `alembic upgrade head` being run. Fix: pause the job with `azure_pause.sh --confirm`, run `alembic upgrade head` against prod, then `azure_resume.sh --confirm`.

**Queue empty.** Symptom: cycle starts, logs `cycle_queue_drained` within seconds, exits 0. Not actually a failure — the orchestrator deliberately exits early rather than burn the rest of the 90-minute window when there is no work. Confirm by checking Service Bus queue depth on `bookbot-tasks`. If depth is non-zero but the cycle is draining instantly, the more likely cause is a poison message that gets dead-lettered immediately; check `bookbot-tasks/$DeadLetterQueue`.

**Postgres paused or auto-resumed.** Symptom: cycle errors with `connection refused` or `server is starting up`. If the server state is `Stopped`, the weekly pause cron ran but resume did not — start it with `az postgres flexible-server start -g rg-forgepromo-prod -n psql-kyf5qr-forgepromo-prod`. If the state is `Starting`, just wait two minutes and the next cycle will succeed.

**Image pull failure.** Symptom: Container Apps Job execution shows `ImagePullBackOff` or "failed to pull image". Cause: the orchestrator MI lost ACR pull rights, or the image tag does not exist (typo in `--image`). Fix: confirm the tag is in the registry (`az acr repository show-tags --name acrkyf5qrforgepromoprod --repository bookbot-orchestrator`), then re-run infra deploy to refresh role assignments.

## Kill switches

There are two layers, deliberately separate so a misbehaving cycle can be neutered without redeploying.

The **dry-run env var** (`BOOKBOT_BATCH_DRY_RUN=true`) short-circuits each task inside `_process_message` before the Claude call. The orchestrator still drains the queue and acks messages, but nothing is sent to Anthropic and nothing is written to QBO. To flip on:

```bash
az containerapp job update \
  --resource-group rg-forgepromo-prod \
  --name caj-forgepromo-prod-orchestrator \
  --set-env-vars BOOKBOT_BATCH_DRY_RUN=true
```

This takes effect on the next cycle execution; in-flight executions keep their existing env. Use this when you want the queue to keep draining (so it does not back up indefinitely) but you do not trust today's writes.

The **feature flag** `bookbot.enable-auto-write` in App Configuration controls whether evaluator-approved tasks reach QBO. When off, every task is routed to the exception queue regardless of confidence. Toggle in the portal under `appcs-kyf5qr-forgepromo-prod` → Feature manager, or:

```bash
az appconfig feature set \
  --name appcs-kyf5qr-forgepromo-prod \
  --feature bookbot.enable-auto-write \
  --no-wait
```

Flag changes propagate within sixty seconds (the `FeatureFlagClient` cache TTL in `bookbot_core/feature_flags.py`). Use this when you want Claude to keep running and producing decisions, but no automated QBO writes — useful for backfilling exception-app review without compute pause.

Other flags worth knowing: `bookbot.enable-model-tiering` (currently ON; uses Haiku for simple tasks for cost), `bookbot.enable-scheduled-recon` (currently OFF), `bookbot.enable-self-improvement` (currently ON; controls memory-store updates after high-confidence decisions).

## Cost-emergency procedure: nuke standing cost in under five minutes

If the cost dashboard alarms and you need to drive standing spend to near-zero immediately:

1. `bash scripts/azure_pause.sh --confirm` — stops Postgres, neutralizes cron, disables Function Apps, disassociates NAT.
2. Manually verify Postgres state is `Stopped` (`az postgres flexible-server show -g rg-forgepromo-prod -n psql-kyf5qr-forgepromo-prod --query state`).
3. If still bleeding, set the orchestrator job's cron to the never-fires sentinel directly: `az containerapp job update -g rg-forgepromo-prod -n caj-forgepromo-prod-orchestrator --cron-expression '0 0 31 2 *'`.

Postgres is the only standing-cost resource of consequence — once it is stopped, the daily run rate drops to a few cents until it auto-resumes (max seven days). Resume per the pause/resume section above when the cause is understood.

## Escalation

> TODO(jake): Confirm secondary on-call. As of 2026-04, sole maintainer is Jake (jhebert@forgepromo.com); no secondary defined.

Anthropic API issues route to Anthropic support via the workspace dashboard. QBO API issues route to Intuit Developer support. Azure platform issues route through Forge Promo's Microsoft tenant support contract.

For monitoring queries, alerts, and cost dashboards, see [Monitoring Guide](monitoring-guide.md). For the architectural rationale behind the pause-friendly design, see [Architecture](architecture.md).
