# BookBot kill switches & cost controls

Two layers, designed so you can flip BookBot off in seconds (cheap) and shut
down billable Azure resources in minutes (cheaper still).

## Layer 1 — env-var kill switches (instant, no deploy)

Implemented in `bookbot_core/kill_switches.py`. Each switch is read on every
invocation, so flipping the env var on the running Function App takes effect
on the next request without redeploying.

| Variable                       | Effect when `false`                                                |
| ------------------------------ | ------------------------------------------------------------------ |
| `BOOKBOT_ENABLED`              | Master kill — every other switch reports disabled                  |
| `BOOKBOT_OUTLOOK_ENABLED`      | Outlook attachment ingestion short-circuits (Graph handshake still works) |
| `BOOKBOT_SHAREPOINT_ENABLED`   | SharePoint sync short-circuits (Graph handshake still works)       |
| `BOOKBOT_CSV_ENABLED`          | CSV bank-statement uploads return `202 disabled`                   |
| `BOOKBOT_HTTP_ENABLED`         | Manual HTTP uploads return `202 disabled`                          |
| `BOOKBOT_QBO_WRITES_ENABLED`   | All POSTs to QuickBooks raise `QBOWritesDisabled`; reads still work|

Defaults are all **enabled** when unset. Falsy values: `false`, `0`, `no`,
`off`, `n`, `f` (case-insensitive). The Graph subscription validation
handshake is always honoured even when an integration is disabled, so Graph
won't drop the subscription on its next renewal.

### Flipping the master switch via Azure CLI

```bash
RG=rg-bookbot-dev
for app in $(az functionapp list -g "$RG" --query '[].name' -o tsv); do
  az functionapp config appsettings set -g "$RG" -n "$app" \
    --settings BOOKBOT_ENABLED=false
done
```

## Layer 2 — Azure resource pause (zero spend)

For longer pauses (days–weeks), `scripts/azure_pause.sh` stops every
cost-bearing resource:

| Resource                       | What pause does                          | Approx idle cost saved |
| ------------------------------ | ---------------------------------------- | ---------------------- |
| Function Apps                  | `BOOKBOT_ENABLED=false` + `stop`         | Consumption — minimal  |
| Container Apps Job (cron)      | Cron set to never fire (`Feb 31`)        | Variable               |
| PostgreSQL Flexible Server     | `stop` (auto-resumes after 7 days)       | ~$50–200/mo depending on tier |
| NAT Gateway                    | Detach from subnet (public IP retained)  | ~$32/mo                |
| Log Analytics workspace        | Retention lowered to 30 days             | Variable on ingest     |

**Untouched** (low/no idle cost): Key Vault, Storage, App Configuration,
Service Bus (Basic), Container Registry (Basic).

### Usage

```bash
# Always dry-run first — prints what it would do without changing anything.
./scripts/azure_pause.sh
./scripts/azure_pause.sh --confirm                      # actually pause
./scripts/azure_pause.sh --confirm --rg=rg-bookbot-dev  # explicit RG
```

### Resuming

```bash
./scripts/azure_resume.sh --confirm
```

The resume script does **not** re-attach the NAT gateway (subnet
association is environment-specific). To restore networking exactly as
provisioned, re-run the bicep deployment:

```bash
az deployment sub create --location eastus \
  --template-file infra/main.bicep \
  --parameters env=dev
```

## Recipes

**Pause everything for the weekend, then test Outlook only on Monday:**

```bash
./scripts/azure_pause.sh --confirm
# Monday morning:
./scripts/azure_resume.sh --confirm
# Keep QBO writes off until ready:
az functionapp config appsettings set -g rg-bookbot-dev \
  -n <outlook-func-app> --settings BOOKBOT_QBO_WRITES_ENABLED=false
```

**Test only the CSV path; keep everything else off:**

```bash
az functionapp config appsettings set -g rg-bookbot-dev -n <csv-func-app> \
  --settings BOOKBOT_ENABLED=true \
             BOOKBOT_CSV_ENABLED=true \
             BOOKBOT_OUTLOOK_ENABLED=false \
             BOOKBOT_SHAREPOINT_ENABLED=false \
             BOOKBOT_HTTP_ENABLED=false \
             BOOKBOT_QBO_WRITES_ENABLED=false
```

**Local dev — block QBO writes entirely:**

In `.env`:
```
BOOKBOT_QBO_WRITES_ENABLED=false
```
Reads/queries continue to work; any POST raises `QBOWritesDisabled` so unit
tests and staging exercises can't accidentally hit a real QBO sandbox.

## Layer 3 — Monthly QBO refresh-token rotation (defeats 100-day expiry)

Intuit's OAuth refresh tokens expire **100 days from last use**. While
BookBot is paused — or even during a long quiet stretch where the queue is
empty — the orchestrator never calls Intuit, the token never rotates, and
on the 101st day the next attempted refresh fails with `invalid_grant`.

`scripts/refresh_qbo_token.py` forces a rotation on a schedule, independent
of whether the orchestrator runs.

### Manual run

```bash
# From a machine where `az login` is current and bookbot is installed:
export BOOKBOT_AZURE_KEY_VAULT_URL="https://kv-kyf5qr-forgepromo-pro.vault.azure.net/"
export QBO_CLIENT_ID="$(az keyvault secret show --vault-name kv-kyf5qr-forgepromo-pro --name qbo-client-id --query value -o tsv)"
export QBO_CLIENT_SECRET="$(az keyvault secret show --vault-name kv-kyf5qr-forgepromo-pro --name qbo-client-secret --query value -o tsv)"
python scripts/refresh_qbo_token.py
```

A successful run prints `OK: QBO refresh token rotated and cached.` and
writes the new refresh token back to Key Vault.

### Schedule it on Windows (PowerShell, run as the user who has `az login`)

```powershell
# Adjust these paths to your local checkout.
$repo = "C:\Users\Jake\OneDrive - forgepromo com\IT\Applications\AI Bookkeeper\files\bookbot"
$wslPath = "/mnt/c/Users/Jake/OneDrive - forgepromo com/IT/Applications/AI Bookkeeper/files/bookbot"

$action = New-ScheduledTaskAction `
  -Execute "wsl.exe" `
  -Argument @"
bash -lc "cd '$wslPath' && \
  export BOOKBOT_AZURE_KEY_VAULT_URL='https://kv-kyf5qr-forgepromo-pro.vault.azure.net/' && \
  export QBO_CLIENT_ID=`$(az keyvault secret show --vault-name kv-kyf5qr-forgepromo-pro --name qbo-client-id --query value -o tsv) && \
  export QBO_CLIENT_SECRET=`$(az keyvault secret show --vault-name kv-kyf5qr-forgepromo-pro --name qbo-client-secret --query value -o tsv) && \
  python scripts/refresh_qbo_token.py >> /tmp/bookbot-monthly-refresh.log 2>&1"
"@

# 1st of every month at 22:00 local time. Avoids overlap with the weekly
# pause (Sunday 23:00) and gives the day-zero token plenty of run-time
# overlap before any 100-day clock starts ticking.
$trigger = New-ScheduledTaskTrigger -Weekly -WeeksInterval 4 `
  -DaysOfWeek Sunday -At 22:00

$principal = New-ScheduledTaskPrincipal `
  -UserId "$env:USERDOMAIN\$env:USERNAME" -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask `
  -TaskName "BookBot-Monthly-QBO-Refresh" `
  -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
  -Description "Forces a QBO refresh-token rotation to defeat Intuit's 100-day expiry."
```

After registration, verify with:

```powershell
Get-ScheduledTask -TaskName "BookBot-Monthly-QBO-Refresh" | `
  Get-ScheduledTaskInfo
```

### Why monthly (and not e.g. quarterly)

100 days ÷ 4 = 25 days. A monthly cadence (~30 days) is comfortably under
the limit and survives one missed run (e.g. workstation off for a week)
without losing the token. Anything sparser than ~6 weeks is risky.

### What if it fails

If the scheduled task last-result is non-zero (`schtasks /Query /V` or the
PowerShell snippet above), run the script manually and inspect
`/tmp/bookbot-monthly-refresh.log`. If Intuit returned `invalid_grant`,
the refresh token is dead and you'll need to re-issue it interactively:

```bash
python scripts/oauth_setup.py --env prod
```

This is also the one case where Jake's hands are required — the
authorization-code flow needs a browser session.
