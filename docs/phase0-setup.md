# Phase 0 — Foundation: Execution Guide

## Status: Code Generated ✓ — Requires Your Execution

All Bicep templates and scripts are generated. Run these steps in order.

---

## Step 0.1 + 0.2 — Bicep already generated ✓
All modules in `infra/` are ready.

## Step 0.3 — Deploy dev infrastructure
```bash
az login
az upgrade   # ensure CLI is current

# Create the deployment
az deployment sub create \
  --location eastus \
  --template-file infra/main.bicep \
  --parameters env=dev namingPrefix=bookbot \
  --name "bookbot-deploy-dev-$(date +%Y%m%d)"

# Verify
az resource list --resource-group rg-bookbot-dev --output table
```

**Expected output:** 12+ resources including Key Vault, Service Bus, Storage Account, Container Registry, PostgreSQL, Redis, App Configuration, Container Apps environment, Log Analytics.

---

## Step 0.4 — Configure Managed Identity (PORTAL)
> These require Azure Portal — 5-minute task

1. Go to **Azure Portal → Resource Group: rg-bookbot-dev**
2. For `cae-bookbot-dev` (Container Apps Environment):
   - Identity → System assigned → **On** → Save
   - Copy the Object ID
3. Go to `kv-bookbot-dev` (Key Vault) → Access Control (IAM) → Add role assignment
   - Role: **Key Vault Secrets User**
   - Assign to: the Container Apps managed identity Object ID
4. Repeat for Service Bus: role = **Azure Service Bus Data Owner**
5. Repeat for Storage: role = **Storage Blob Data Contributor**
6. Repeat for App Configuration: role = **App Configuration Data Reader**

---

## Step 0.5 — GitHub Actions CI/CD ✓
`.github/workflows/deploy.yml` is generated. Add these GitHub secrets:
```
AZURE_CLIENT_ID       = <your service principal client ID>
AZURE_TENANT_ID       = <your Azure tenant ID>
AZURE_SUBSCRIPTION_ID = <your subscription ID>
```
Create the service principal:
```bash
az ad sp create-for-rbac --name bookbot-github-actions \
  --role Contributor \
  --scopes /subscriptions/<your-sub-id> \
  --sdk-auth
```

---

## Step 0.6 — Load secrets into Key Vault
```bash
# Set these variables first
export KV="kv-bookbot-dev"
export QBO_CLIENT_ID="<from Intuit Developer Portal>"
export QBO_CLIENT_SECRET="<from Intuit Developer Portal>"

# Load static secrets (QBO OAuth token loaded in Step 0.8)
az keyvault secret set --vault-name $KV --name "qbo-client-id" --value "$QBO_CLIENT_ID"
az keyvault secret set --vault-name $KV --name "qbo-client-secret" --value "$QBO_CLIENT_SECRET"
az keyvault secret set --vault-name $KV --name "anthropic-api-key" --value "<your-key>"
az keyvault secret set --vault-name $KV --name "graph-client-secret" --value "<from Azure AD app reg>"

# Verify
az keyvault secret list --vault-name $KV --output table
```

---

## Step 0.7 — Python project scaffold ✓
Generated. Install locally:
```bash
cd bookbot
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest tests/ -v --no-cov   # quick sanity check
```

---

## Step 0.8 — QBO OAuth setup
```bash
export AZURE_KEY_VAULT_URL="https://kv-bookbot-dev.vault.azure.net/"
export QBO_CLIENT_ID="<your-intuit-client-id>"
export QBO_CLIENT_SECRET="<your-intuit-client-secret>"

python scripts/oauth_setup.py --env dev
# Browser will open for Intuit consent screen
# Refresh token auto-stored in Key Vault on completion
```

---

## Step 0.9 — Microsoft Graph app registration (PORTAL)
1. Azure Portal → Azure Active Directory → App registrations → **New registration**
   - Name: `bookbot-graph`
   - Redirect URI: Web → `http://localhost:8765/callback`
2. API Permissions → Add → Microsoft Graph → Application permissions:
   - `Mail.Read` — read bookbot-inbox mailbox
   - `Files.Read.All` — read SharePoint drop folder
   - `ChannelMessage.Send` — send Teams notifications
3. Grant admin consent
4. Certificates & Secrets → New client secret → copy value
5. Store in Key Vault: `az keyvault secret set --vault-name kv-bookbot-dev --name graph-client-secret --value "<secret>"`

Test connection:
```bash
export AZURE_GRAPH_TENANT_ID="<your-tenant-id>"
export AZURE_GRAPH_CLIENT_ID="<app-reg-client-id>"
export AZURE_GRAPH_CLIENT_SECRET="<from Key Vault>"

python scripts/test_graph_connection.py
```

---

## Step 0.10 — Database migrations ✓
```bash
export DATABASE_URL="postgresql+asyncpg://<user>@psql-bookbot-dev.postgres.database.azure.com/bookbot"
alembic upgrade head
# Verify tables created:
# tasks, qbo_writes, exceptions, reconciliation_runs, memory_embeddings (with vector column)
```

---

## ✅ Phase 0 Complete Checklist
- [ ] `az resource list --resource-group rg-bookbot-dev` shows all 12 resources
- [ ] Managed Identity role assignments visible in each resource's IAM tab
- [ ] `az keyvault secret list --vault-name kv-bookbot-dev` shows 5 secrets
- [ ] `pytest tests/ --no-cov` passes
- [ ] QBO OAuth: `az keyvault secret show --name qbo-refresh-token --vault-name kv-bookbot-dev` returns a value
- [ ] Graph test script returns mailbox metadata
- [ ] `alembic upgrade head` completes without error
