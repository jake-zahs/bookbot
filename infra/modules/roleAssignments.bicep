// ============================================================================
// modules/roleAssignments.bicep
// Grants the orchestrator (or any caller-supplied principal) the minimum-
// privilege roles it needs against each platform resource it talks to.
//
// Why a dedicated module
// ----------------------
// Role assignments live as child resources under whatever they target, so a
// single Bicep file that touches ACR + KV + Storage + Service Bus + App Config
// would otherwise require five different `existing` references scattered
// through `main.bicep`. Folding it into one module keeps the wiring local and
// keeps the dependency cone explicit (this module runs AFTER the principal it
// targets exists, guarded by the same `deployApps` flag in main.bicep).
//
// Scoping note
// ------------
// Each `roleAssignments` resource below is parented to its existing target
// resource via the `scope: <symbolic>` pattern. The module is invoked at
// resource-group scope, so we re-declare the targets with `existing` (no
// network call — Bicep resolves these statically) and pass them as `scope:`.
// This is preferred over a stringly-typed `scope: resourceId(...)` because
// it lets Bicep validate the parent type at compile time.
// ============================================================================

@description('AAD object ID of the principal receiving the role assignments. For a system-assigned MI this is the job/app identity.principalId.')
param principalId string

@description('Resource ID of the Container Registry the principal needs to pull from.')
param acrId string

@description('Resource ID of the Key Vault the principal needs to read secrets from.')
param keyVaultId string

@description('Resource ID of the Storage Account the principal reads/writes blobs against.')
param storageId string

@description('Resource ID of the Service Bus namespace the principal owns (send + receive + manage).')
param serviceBusId string

@description('Resource ID of the App Configuration store the principal reads config + flags from.')
param appConfigId string

@description('Resource ID of the PostgreSQL Flexible Server the principal may start/stop via Management API.')
param postgresId string

@description('Principal type for the assignment. Defaults to ServicePrincipal (covers managed identities). Set to User for human grants.')
param principalType string = 'ServicePrincipal'

// ── Built-in role definition IDs ──────────────────────────────────────────────
// These are well-known Azure RBAC GUIDs; they're stable across tenants/regions
// and documented at https://learn.microsoft.com/azure/role-based-access-control/built-in-roles
var acrPullRoleId            = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var keyVaultSecretsUserId    = '4633458b-17de-408a-b874-0445c86b69e6'
var storageBlobDataContribId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var serviceBusDataOwnerId    = '090c5cfd-751d-490a-894a-3ce6f1109419'
var appConfigDataReaderId    = '516239f1-63e1-4d78-a4de-a74fb236a071'
// Allows calling the Postgres Flexible Server start/stop Management API actions.
// The orchestrator uses this to wake Postgres from stopped state before processing
// (event-driven scale-to-zero architecture — see bookbot_orchestrator/main.py).
var postgresFlexContributorId = 'b0a458ee-ea6d-4af0-b510-c0be8db7e37b'

// ── Existing-resource references (used as `scope:` for the role assignments) ──
// Each resource lives in the same RG as this module invocation. Bicep parses
// the resource ID for us when we pass `name: last(split(id, '/'))`, but we use
// the explicit name extraction here to keep the parent type checked.
resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: last(split(acrId, '/'))
}

resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: last(split(keyVaultId, '/'))
}

resource storage 'Microsoft.Storage/storageAccounts@2023-01-01' existing = {
  name: last(split(storageId, '/'))
}

resource serviceBus 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' existing = {
  name: last(split(serviceBusId, '/'))
}

resource appConfig 'Microsoft.AppConfiguration/configurationStores@2023-03-01' existing = {
  name: last(split(appConfigId, '/'))
}

resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2022-12-01' existing = {
  name: last(split(postgresId, '/'))
}

// ── Role assignments ──────────────────────────────────────────────────────────
// Names use guid(scopeId, principalId, roleId) so re-deploys are idempotent.
resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acrId, principalId, acrPullRoleId)
  scope: acr
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
  }
}

resource kvSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(keyVaultId, principalId, keyVaultSecretsUserId)
  scope: keyVault
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserId)
  }
}

resource storageBlobContrib 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storageId, principalId, storageBlobDataContribId)
  scope: storage
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataContribId)
  }
}

resource sbDataOwner 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(serviceBusId, principalId, serviceBusDataOwnerId)
  scope: serviceBus
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', serviceBusDataOwnerId)
  }
}

resource appConfigReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appConfigId, principalId, appConfigDataReaderId)
  scope: appConfig
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', appConfigDataReaderId)
  }
}

resource postgresFlexContrib 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(postgresId, principalId, postgresFlexContributorId)
  scope: postgres
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', postgresFlexContributorId)
  }
}

output assignmentNames array = [
  acrPull.name
  kvSecretsUser.name
  storageBlobContrib.name
  sbDataOwner.name
  appConfigReader.name
  postgresFlexContrib.name
]
