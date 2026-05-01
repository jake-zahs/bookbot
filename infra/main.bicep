// ============================================================================
// BookBot — Azure Infrastructure
// main.bicep — Subscription-level deployment entry point
// Usage (new deployments — use eastus2; eastus is offer-restricted for Postgres Flexible Server):
//   az deployment sub create --location eastus2 \
//     --template-file infra/main.bicep \
//     --parameters env=dev namingPrefix=bookbot
//
// Note: existing prod deployment uses --location eastus (resources already live there).
// Deploy.yml detects existing resources and skips the postgresql module automatically.
// ============================================================================

targetScope = 'subscription'

@description('Environment name: dev | staging | prod')
@allowed(['dev', 'staging', 'prod'])
param env string

@description('Naming prefix for all resources')
param namingPrefix string = 'bookbot'

@description('Azure region for all resources. Defaults to the deployment location passed via `az deployment sub create --location <region>` so the metadata and resources always co-locate. Override only if you need to split deployment metadata from where resources actually live.')
param location string = deployment().location

@description('Azure AD tenant ID (used for PostgreSQL AD auth)')
param tenantId string = tenant().tenantId

@description('Location for the PostgreSQL Flexible Server. Only used when skipPostgresqlDeploy=false (first deploy, no server yet). Defaults to `location`; override to eastus2 when creating a new server in a subscription where eastus is offer-restricted.')
param postgresqlLocation string = location

@description('Set true when the Postgres Flexible Server already exists in a region now restricted for new Flexible Server allocations (e.g. eastus). Bicep skips the postgresql module entirely; all server references use the deterministic postgresqlName variable. Deploy.yml sets this automatically when the server is already present in the resource group.')
param skipPostgresqlDeploy bool = false

// ── Orchestrator batch-job knobs ──────────────────────────────────────────────
@description('Container image tag for the orchestrator batch job. CI sets this on each deploy. Job ignores parameter when deploying infra-only.')
param orchestratorImageTag string = 'latest'

@description('Soft cycle drain budget (minutes). Read by the orchestrator at runtime via BOOKBOT_BATCH_DURATION_MINUTES.')
param batchDurationMinutes int = 90

@description('Hard cap on tasks pulled per cycle. Read at runtime via BOOKBOT_BATCH_MAX_TASKS.')
param batchMaxTasks int = 500

@description('Set false to deploy infrastructure only (before Docker images exist). Set true after first az acr build.')
param deployApps bool = false

@description('Set true during go-live week so the orchestrator drains the queue and logs decisions but skips Claude calls and downstream writes.')
param batchDryRun bool = true

// ── Event-trigger (KEDA) knobs ────────────────────────────────────────────────
@description('KEDA pollingInterval in seconds — how often the scaler checks queue depth. Default 30 s balances latency vs. ARM API calls.')
param kedaPollingInterval int = 30

@description('Queue depth that triggers a new Job execution. "1" = fire as soon as any message lands.')
param kedaMessageCount string = '1'

@description('CIDR ranges allowed direct network access to the Key Vault (operator workstations only — Container Apps reach KV via the AzureServices bypass). Only honored in prod. Empty list = no operator IPs allowlisted; az CLI calls from outside Azure will 403 until you add one.')
param keyVaultAllowedIpRules array = []

// ── Derived naming ────────────────────────────────────────────────────────────
// `globalSuffix` is a deterministic 6-char hash of the subscription ID. We fold
// it into every resource that lives in a global namespace (storage, ACR, Key
// Vault, Service Bus, App Config, Redis, Postgres) so two different
// subscriptions can never collide on the same names. The hash is stable for a
// given subscription, so re-deploys produce the same names — `.env` and Key
// Vault references stay valid across CI runs.
//
// Two important constraints encoded below:
//   * Storage accounts and Key Vaults are capped at 24 chars and must be
//     globally unique. We use `take(..., 24)` and strip dashes from storage.
//   * ACR names are alphanumeric only (no dashes), capped at 50 chars.
var prefix = '${namingPrefix}-${env}'
var rgName = 'rg-${prefix}'
var globalSuffix = take(uniqueString(subscription().id), 6)
// Globally-unique resources put `globalSuffix` BEFORE `prefix` so that any
// truncation imposed by Azure name-length rules eats the descriptive prefix
// rather than the entropy that guarantees uniqueness.
var keyVaultName = take('kv-${globalSuffix}-${prefix}', 24)
var storageAccountName = take(replace('st${globalSuffix}${prefix}', '-', ''), 24)
var acrName = take(replace('acr${globalSuffix}${prefix}', '-', ''), 50)
var serviceBusNamespaceName = 'sb-${globalSuffix}-${prefix}'
var appConfigName = 'appcs-${globalSuffix}-${prefix}'
// NOTE: existing prod server was deployed with 'pg-' prefix (not 'psql-').
// This name must match the live resource — changing it would create a NEW server.
var postgresqlName = 'pg-${globalSuffix}-${prefix}'
// Resource-group-scoped names don't need the suffix (they only need to be
// unique within the RG), so we keep the human-readable prefix-only form.
// Postgres resource ID derived from first principles — used in role assignments
// and env vars regardless of whether the postgresql module ran. Computing it
// here means every consumer gets a stable reference without going through
// postgresql.outputs.id (which would require BCP318 suppression when the
// module is conditionally skipped via skipPostgresqlDeploy=true).
var postgresqlResourceId = '/subscriptions/${subscription().subscriptionId}/resourceGroups/${rgName}/providers/Microsoft.DBforPostgreSQL/flexibleServers/${postgresqlName}'
// Resource-group-scoped names don't need the suffix (they only need to be
// unique within the RG), so we keep the human-readable prefix-only form.
var logAnalyticsName = 'law-${prefix}'
var containerEnvName = 'cae-${prefix}'
var orchestratorJobName = 'caj-${prefix}-orchestrator'

// ── Resource Group ────────────────────────────────────────────────────────────
resource rg 'Microsoft.Resources/resourceGroups@2023-07-01' = {
  name: rgName
  location: location
  tags: {
    project: 'bookbot'
    env: env
    managedBy: 'bicep'
  }
}

// ── Core Services ─────────────────────────────────────────────────────────────
module keyVault 'modules/keyvault.bicep' = {
  name: 'keyVault'
  scope: rg
  params: {
    name: keyVaultName
    location: location
    env: env
    allowedIpRules: keyVaultAllowedIpRules
  }
}

module serviceBus 'modules/servicebus.bicep' = {
  name: 'serviceBus'
  scope: rg
  params: {
    namespaceName: serviceBusNamespaceName
    location: location
  }
}

module storage 'modules/storage.bicep' = {
  name: 'storage'
  scope: rg
  params: {
    accountName: storageAccountName
    location: location
    env: env
  }
}

module containerRegistry 'modules/acr.bicep' = {
  name: 'containerRegistry'
  scope: rg
  params: {
    registryName: acrName
    location: location
  }
}

module logAnalytics 'modules/loganalytics.bicep' = {
  name: 'logAnalytics'
  scope: rg
  params: {
    workspaceName: logAnalyticsName
    location: location
    env: env
  }
}

// ── Compute & Data ────────────────────────────────────────────────────────────
module containerEnv 'modules/containerenv.bicep' = {
  name: 'containerEnv'
  scope: rg
  params: {
    envName: containerEnvName
    location: location
    logAnalyticsWorkspaceId: logAnalytics.outputs.workspaceId
    logAnalyticsKey: logAnalytics.outputs.primaryKey
  }
}

// Skip when the server already exists in a location now restricted for new
// Flexible Server allocations (eastus for this subscription). Deploy.yml
// detects server presence and sets skipPostgresqlDeploy=true automatically.
// All downstream consumers reference postgresqlName / postgresqlResourceId
// directly so they are never blocked on this module's outputs.
module postgresql 'modules/postgresql.bicep' = if (!skipPostgresqlDeploy) {
  name: 'postgresql'
  scope: rg
  params: {
    serverName: postgresqlName
    location: postgresqlLocation
    env: env
    tenantId: tenantId
  }
}

// Redis decommissioned: the only consumers were the daily-budget gate
// (now an Azure Storage append blob — see bookbot_ingestion/budget_counter.py)
// and the QBO client rate limiter (now an in-process sliding window — see
// bookbot_qbo/qbo_client.py). The orchestrator runs single-replica on cron,
// so cross-process consensus on the rate limiter isn't required.

module appConfig 'modules/appconfig.bicep' = {
  name: 'appConfig'
  scope: rg
  params: {
    configStoreName: appConfigName
    location: location
    env: env
  }
}

// NAT Gateway removed April 2026 — QBO API authentication is OAuth 2.0 token-based;
// no outbound IP allowlisting is required. Saves ~$32/month.
// To remove the existing Azure resource: az network nat gateway delete -g <rg> -n nat-<prefix>
// and: az network public-ip delete -g <rg> -n pip-nat-<prefix>

// ── Orchestrator user-assigned managed identity (pre-created for AcrPull) ─────
// MUST be deployed and have AcrPull granted BEFORE the Container App Job
// attempts to pull its image.  Ordering enforced by:
//   orchestratorIdentityModule → orchestratorRoles → orchestratorJob (dependsOn)
// Using the same name as the job so the Postgres role name is unchanged.
module orchestratorIdentityModule 'modules/orchestratorIdentity.bicep' = if (deployApps) {
  name: 'orchestratorIdentity'
  scope: rg
  params: {
    name: orchestratorJobName
    location: location
  }
}

// ── Batch compute (Container Apps Job — event-driven, scale-to-zero) ─────────
// The job uses a KEDA Service Bus scaler: it executes ONLY when ≥ 1 message
// exists in bookbot-tasks. Zero messages = zero compute = zero cost.
//
// Cold-start path (Postgres was stopped to save money):
//   1. Document arrives → ingestion Function enqueues to bookbot-tasks.
//   2. KEDA polls within pollingInterval seconds, sees ≥ 1 message, fires Job.
//   3. Orchestrator startup calls the Postgres Management API (start) and
//      waits up to 10 minutes for the connection — well within the 1-hour SLA.
//   4. Postgres is up in 2-5 min; orchestrator drains the queue and exits.
//
// To save money between uses: `az postgres flexible-server stop -g <rg> -n <pg>`
// Azure auto-resumes after 7 days if not re-stopped.  See scripts/azure_pause.sh.
module orchestratorJob 'modules/containerappjob.bicep' = if (deployApps) {
  name: 'orchestratorJob'
  scope: rg
  // dependsOn orchestratorRoles so AcrPull is granted to the UAMI before
  // ARM attempts to pull the container image during job create/update.
  // This is the critical ordering that breaks the system-MI bootstrap deadlock.
  dependsOn: [orchestratorRoles]
  params: {
    name: orchestratorJobName
    location: location
    containerAppsEnvironmentId: containerEnv.outputs.envId
    image: '${containerRegistry.outputs.loginServer}/bookbot-orchestrator:${orchestratorImageTag}'
    registryServer: containerRegistry.outputs.loginServer
    // User-assigned MI: created above, AcrPull granted by orchestratorRoles
    // before this module runs (enforced by dependsOn).
    #disable-next-line BCP318
    userAssignedIdentityId: orchestratorIdentityModule.outputs.id
    // Event trigger: KEDA Service Bus scaler — fires only on queue messages.
    triggerType: 'Event'
    serviceBusNamespace: '${serviceBus.outputs.namespaceName}.servicebus.windows.net'
    tasksQueueName: serviceBus.outputs.tasksQueueName
    minExecutions: 0
    maxExecutions: 1
    pollingInterval: kedaPollingInterval
    messageCount: kedaMessageCount
    replicaTimeoutSeconds: 7200
    replicaRetryLimit: 0
    parallelism: 1
    replicaCompletionCount: 1
    cpu: '1.0'
    memory: '2Gi'
    // Secrets sourced from Key Vault via the user-assigned managed identity.
    secrets: [
      {
        name: 'anthropic-api-key'
        keyVaultUrl: '${keyVault.outputs.uri}secrets/anthropic-api-key'
        // Must use full UAMI resource ID (not 'system') since we switched to UAMI.
        #disable-next-line BCP318
        identity: orchestratorIdentityModule.outputs.id
      }
    ]
    envVars: [
      {
        name: 'BOOKBOT_AZURE_KEY_VAULT_URL'
        value: 'https://${keyVault.outputs.name}${environment().suffixes.keyvaultDns}/'
      }
      {
        name: 'BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE'
        value: '${serviceBus.outputs.namespaceName}.servicebus.windows.net'
      }
      {
        name: 'BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME'
        value: storage.outputs.accountName
      }
      {
        name: 'BOOKBOT_AZURE_APP_CONFIG_ENDPOINT'
        value: 'https://${appConfig.outputs.configStoreName}.azconfig.io'
      }
      {
        name: 'BOOKBOT_AZURE_POSTGRES_HOST'
        // postgresqlName is the deterministic var — no module output needed.
        value: '${postgresqlName}.postgres.database.azure.com'
      }
      {
        // Postgres role the orchestrator authenticates as via AAD token.
        // MUST match the principalName passed to postgresAdmin.bicep below.
        name: 'BOOKBOT_AZURE_POSTGRES_USER'
        value: orchestratorJobName
      }
      {
        // Used by the orchestrator to call the Postgres Management API
        // (start server on cold wake) via DefaultAzureCredential.
        name: 'BOOKBOT_AZURE_SUBSCRIPTION_ID'
        value: subscription().subscriptionId
      }
      {
        name: 'BOOKBOT_AZURE_RESOURCE_GROUP'
        value: rg.name
      }
      {
        // Sourced from KV via the secrets array above.
        name: 'ANTHROPIC_API_KEY'
        secretRef: 'anthropic-api-key'
      }
      {
        name: 'BOOKBOT_CLAUDE_MODEL'
        value: 'claude-sonnet-4-6'
      }
      {
        name: 'BOOKBOT_ENVIRONMENT'
        value: env
      }
      {
        name: 'BOOKBOT_BATCH_DURATION_MINUTES'
        value: string(batchDurationMinutes)
      }
      {
        name: 'BOOKBOT_BATCH_MAX_TASKS'
        value: string(batchMaxTasks)
      }
      {
        name: 'BOOKBOT_BATCH_DRY_RUN'
        value: string(batchDryRun)
      }
      {
        // AZURE_CLIENT_ID tells ManagedIdentityCredential which UAMI to use.
        // Without this, DefaultAzureCredential falls through to a system-assigned
        // identity probe (which doesn't exist on this job) and fails with
        // "Unable to load the proper Managed Identity".
        // BCP318 suppressed: orchestratorJob is conditional on deployApps (same
        // guard as orchestratorIdentityModule) so the output is non-null here.
        name: 'AZURE_CLIENT_ID'
        #disable-next-line BCP318
        value: orchestratorIdentityModule.outputs.clientId
      }
    ]
  }
}

// ── Orchestrator MI role assignments ──────────────────────────────────────────
// The orchestrator's system-assigned managed identity needs least-privilege
// access against every platform service it talks to. These were granted ad-hoc
// during the kyf5qr stand-up; declaring them here keeps the next
// `az deployment sub create` from drifting them away again.
// BCP318 suppressed: orchestratorRoles and orchestratorPgAdmin are themselves
// conditional on deployApps, so orchestratorJob is guaranteed non-null here.
// Bicep's flow analysis doesn't track that both conditions share the same guard.
module orchestratorRoles 'modules/roleAssignments.bicep' = if (deployApps) {
  name: 'orchestratorRoles'
  scope: rg
  // Uses the UAMI principalId directly — no dependency on orchestratorJob.
  // This lets AcrPull be granted BEFORE the job is deployed (see orchestratorJob
  // dependsOn above).
  params: {
    #disable-next-line BCP318
    principalId: orchestratorIdentityModule.outputs.principalId
    acrId: containerRegistry.outputs.id
    keyVaultId: keyVault.outputs.id
    storageId: storage.outputs.id
    serviceBusId: serviceBus.outputs.id
    appConfigId: appConfig.outputs.id
    // PostgreSQL Flexible Server Contributor — lets the orchestrator MI call
    // start/stop on the Postgres server at cold-wake time (event-driven arch).
    // postgresqlResourceId is computed from first principles so this module
    // works whether or not postgresql module ran (skipPostgresqlDeploy).
    postgresId: postgresqlResourceId
  }
}

// ── Postgres AAD admin grant ──────────────────────────────────────────────────
// Registers the orchestrator MI as an AAD admin on the Postgres flexible
// server so it can log in via `aad-token`. principalName MUST equal the
// BOOKBOT_AZURE_POSTGRES_USER env var on the job (both are orchestratorJobName).
// Also guarded by !skipPostgresqlDeploy: creating a flexibleServers/administrators
// child resource is a Postgres control-plane write that fails in offer-restricted
// regions (e.g. eastus) even when the server itself already exists. When
// skipPostgresqlDeploy=true the server is pre-existing and its AAD admin record
// was set on first deploy — skipping here is safe.
module orchestratorPgAdmin 'modules/postgresAdmin.bicep' = if (deployApps && !skipPostgresqlDeploy) {
  name: 'orchestratorPgAdmin'
  scope: rg
  params: {
    serverName: postgresqlName
    // UAMI principalId — same identity as used for role assignments.
    // principalName = orchestratorJobName = 'caj-bookbot-prod-orchestrator',
    // matching BOOKBOT_AZURE_POSTGRES_USER env var on the job.
    #disable-next-line BCP318
    principalId: orchestratorIdentityModule.outputs.principalId
    principalName: orchestratorJobName
    tenantId: tenantId
  }
}

// ── Outputs ───────────────────────────────────────────────────────────────────
// `generatedSuffix` is the deterministic 6-char hash baked into every globally
// unique resource name — emit it so Jake can copy the live `.env` strings
// from `az deployment sub show` without having to grep individual outputs.
output generatedSuffix string = globalSuffix
output resourceGroupName string = rg.name
output keyVaultName string = keyVault.outputs.name
output keyVaultUri string = 'https://${keyVault.outputs.name}${environment().suffixes.keyvaultDns}/'
output serviceBusNamespace string = serviceBus.outputs.namespaceName
output serviceBusFqdn string = '${serviceBus.outputs.namespaceName}.servicebus.windows.net'
output storageAccountName string = storage.outputs.accountName
output containerRegistryName string = containerRegistry.outputs.registryName
output containerEnvName string = containerEnv.outputs.envName
output postgresqlServerName string = postgresqlName
output postgresqlFqdn string = '${postgresqlName}.postgres.database.azure.com'
output appConfigName string = appConfig.outputs.configStoreName
output appConfigEndpoint string = 'https://${appConfig.outputs.configStoreName}.azconfig.io'
output logAnalyticsWorkspaceId string = logAnalytics.outputs.workspaceId
#disable-next-line BCP318
output orchestratorJobName string = deployApps ? orchestratorJob.outputs.jobName : 'not-deployed'
// principalId now comes from the UAMI (not the job's system-assigned MI).
#disable-next-line BCP318
output orchestratorJobPrincipalId string = deployApps ? orchestratorIdentityModule.outputs.principalId : 'not-deployed'
