# BookBot — AI-Powered Bookkeeping Agent for Forge Promo

BookBot is an Azure-hosted AI bookkeeping agent that integrates with QuickBooks Online (QBO). It pulls financial documents (Outlook, SharePoint, CSV ingestion), reasons over them with Claude, and either writes structured QBO transactions or routes low-confidence items to the Finance team's exception app for human review.

## Current architecture (April 2026)

The system runs as a **single scheduled Container Apps Job** — `caj-forgepromo-prod-orchestrator` — that wakes 5x/day on weekdays (13/15/17/19/21 UTC), drains a Service Bus queue for up to 90 minutes per cycle, then exits. There are no always-on workers and no Function Apps; everything that used to be split across `bookbot_ingestion`, `bookbot_qbo`, and `bookbot_recon` is now executed inside the orchestrator's batch loop.

Azure Cache for Redis was decommissioned in this same refactor — the daily-budget gate moved to an Azure Storage append blob, the QBO rate limiter moved to an in-process sliding window, and the QBO token cache moved to in-process memory. None of these need cross-replica coordination because the job runs single-replica by design.

## Repository structure

```
bookbot/
├── infra/                      # Azure Bicep IaC
│   ├── main.bicep              # Sub-level entry point
│   ├── parameters.prod.json    # Prod deploy parameters
│   ├── modules/                # Per-resource bicep modules
│   └── monitoring.bicep        # App Insights / Log Analytics
├── bookbot_core/               # Shared models, config, logging
├── bookbot_ingestion/          # Document triggers + budget counter
├── bookbot_orchestrator/       # Container Apps Job — Claude + decision loop
│   ├── main.py                 # Job entry point (cycle drain + exit)
│   └── Dockerfile
├── bookbot_qbo/                # QBO REST client, token manager, rate limiter
├── bookbot_recon/              # Reconciliation runners
├── bookbot_exception_app/      # React SPA — Finance exception review UI
├── tests/                      # Unit + integration test suites
├── migrations/                 # Alembic migrations
├── scripts/                    # Operator scripts (pause/resume, OAuth setup)
├── docs/                       # User / support / architecture guides
└── .github/workflows/          # CI/CD (test → bicep → image build → job update)
```

## Prerequisites

Before deploying, ensure you have:
- Azure CLI 2.62+ (`az --version`)
- Bicep CLI (`az bicep version`)
- Python 3.11+ (`python --version`)
- Node.js 18+ (`node --version`) — only for the exception app
- Docker Desktop (only required for local development)
- Azure subscription with Contributor access

## Quick start

### 1. Clone and install dependencies

```bash
git clone <your-repo-url>
cd bookbot
pip install -e ".[dev]"
cd bookbot_exception_app && npm install
```

### 2. Deploy infrastructure

Production deploys flow through CI on `main`. To deploy a fresh stack manually:

```bash
az login
az deployment sub create \
  --location eastus \
  --template-file infra/main.bicep \
  --parameters @infra/parameters.prod.json
```

For a non-prod stack, copy `parameters.prod.json` to `parameters.dev.json`, change `env` and `namingPrefix`, and pass that file instead.

### 3. Load secrets into Key Vault

OAuth credentials (Intuit, Microsoft Graph) and the Anthropic API key need to be loaded once. See `docs/support-runbook.md` (Secrets section) for the exact `az keyvault secret set` commands and the OAuth flow run via `python scripts/oauth_setup.py`.

### 4. Run tests

```bash
pytest tests/ -v \
  --cov=bookbot_core --cov=bookbot_ingestion \
  --cov=bookbot_orchestrator --cov=bookbot_qbo --cov=bookbot_recon \
  --cov-fail-under=80 -W error
```

Warnings are escalated to errors; the suite is held to ≥80% coverage in CI.

## Deployment

CI (`.github/workflows/deploy.yml`) on push to `main`:

1. **test** — runs ruff + mypy + pytest against an ephemeral Postgres service.
2. **deploy-infra** — `az deployment sub create` against `infra/main.bicep`. Bicep is idempotent; outputs (RG name, ACR name, job name) are exported for downstream jobs.
3. **build** — `az acr build` for `bookbot_orchestrator/Dockerfile`, tagged with the commit SHA + `latest`.
4. **deploy-job** — `az containerapp job update --image …` flips the orchestrator job to the new image. Subsequent scheduled executions pick it up; in-flight executions keep their original image. Roll back by re-running with an older SHA.

**Database migrations are not applied automatically** — they're a deliberate, human-gated step. See `docs/support-runbook.md` for the runbook.

## Operations

| Task | Where | Tool |
|---|---|---|
| Pause the entire stack (cost saving) | `scripts/azure_pause.sh --confirm` | bash |
| Resume from paused state | `scripts/azure_resume.sh --confirm` | bash |
| Toggle individual integrations on/off | App Configuration feature flags | Azure Portal / `az appconfig feature` |
| Global kill-switch (`BOOKBOT_ENABLED`) | Container Apps Job env var | `az containerapp job update --set-env-vars` |
| Re-issue QBO refresh token | `python scripts/oauth_setup.py` | local Python |

A weekly Windows scheduled task on Jake's workstation runs `azure_pause.sh` to defeat PostgreSQL Flexible Server's 7-day auto-resume; see `scripts/README_kill_switches.md` for setup details.

## Documentation

| Doc | Audience | Status |
|---|---|---|
| [docs/user-guide.md](docs/user-guide.md) | Finance team users of the exception app | Drafting |
| [docs/support-runbook.md](docs/support-runbook.md) | On-call / IT support | Drafting |
| [docs/monitoring-guide.md](docs/monitoring-guide.md) | Observability owners | Drafting |
| [docs/architecture.md](docs/architecture.md) | Engineers + new joiners | Drafting |
| [docs/phase0-setup.md](docs/phase0-setup.md) | Historical Phase 0 setup notes | Reference only |
| [docs/phases1-7-execution.md](docs/phases1-7-execution.md) | Historical phased build log | Reference only |

The phase docs reflect the original eight-phase build plan; they are kept for archival reference but no longer describe how the system is operated. The four `Drafting` guides above are the live documentation set going forward.

## Architecture summary

**Cloud:** Microsoft Azure (eastus) | **AI:** Claude (Anthropic) | **Accounting:** QuickBooks Online | **Identity:** Azure Managed Identity (no static credentials) | **State:** PostgreSQL Flexible Server (pgvector) + Azure Storage (append blob for budget counter, blob container for prompt templates)

See `docs/architecture.md` for the full diagram set.
