# CI/CD Setup — GitHub Actions + Azure OIDC

Federated credentials let GitHub Actions authenticate to Azure without storing long-lived secrets. Follow the steps below once per environment.

---

## 1. Create the Azure AD App Registration

```bash
az ad app create --display-name "bookbot-github-actions"
# Note the "appId" from the output — used in every step below.

az ad sp create --id <appId>
# Note the service principal "id" (objectId) from the output.
```

---

## 2. Add Federated Credentials

### Main branch

```bash
az ad app federated-credential create \
  --id <appId> \
  --parameters '{
    "name": "github-main",
    "issuer": "https://token.actions.githubusercontent.com",
    "subject": "repo:YOUR_ORG/bookbot:ref:refs/heads/main",
    "audiences": ["api://AzureADTokenExchange"]
  }'
```

### Pull requests

```bash
az ad app federated-credential create \
  --id <appId> \
  --parameters '{
    "name": "github-prs",
    "issuer": "https://token.actions.githubusercontent.com",
    "subject": "repo:YOUR_ORG/bookbot:pull_request",
    "audiences": ["api://AzureADTokenExchange"]
  }'
```

Replace `YOUR_ORG/bookbot` with your actual GitHub org and repo name.

---

## 3. Grant RBAC

### Contributor at subscription scope (required for Bicep sub-level deploy)

```bash
az role assignment create \
  --assignee <appId> \
  --role Contributor \
  --scope /subscriptions/<AZURE_SUBSCRIPTION_ID>
```

### AcrPush on the Container Registry

```bash
ACR_ID=$(az acr show -n <acrName> --query id -o tsv)

az role assignment create \
  --assignee <appId> \
  --role AcrPush \
  --scope "$ACR_ID"
```

---

## 4. Add GitHub Secrets

Go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret name              | How to get the value |
|--------------------------|----------------------|
| `AZURE_CLIENT_ID`        | `appId` from step 1 |
| `AZURE_TENANT_ID`        | `az account show --query tenantId -o tsv` |
| `AZURE_SUBSCRIPTION_ID`  | `az account show --query id -o tsv` |
| `ACR_LOGIN_SERVER`       | `az acr show -n <acrName> --query loginServer -o tsv` (e.g. `bookbotprodacr.azurecr.io`) |

---

## 5. Verify

1. Open the **Actions** tab in GitHub.
2. Select the `ci.yml` workflow.
3. Click **Run workflow** → **Run workflow** to trigger it manually.
4. Confirm the `azure/login` step completes without an authentication error.
