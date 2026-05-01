// ============================================================================
// modules/postgresAdmin.bicep
// Adds an Azure AD administrator (user OR managed identity) to an existing
// Postgres flexible server. Required so the orchestrator's system-assigned
// MI can connect with `aad-token` instead of a password.
//
// Why a separate module
// ---------------------
// The administrator child resource depends on the server existing AND on the
// principal being created — for the orchestrator MI that means it has to be
// wired up AFTER the Container Apps Job module emits its `principalId`. We
// keep this in its own file so main.bicep can fence the call behind the same
// `if (deployApps)` flag that gates the job itself, without the postgresql
// module needing to learn about the orchestrator's lifecycle.
//
// The principal's **name** must match the role we want to log in as on the
// Postgres side — for the orchestrator that's the job name (also wired into
// the BOOKBOT_AZURE_POSTGRES_USER env var so libpq sends the matching user).
// ============================================================================

@description('Name of the existing Postgres flexible server to grant admin on.')
param serverName string

@description('AAD object ID of the principal to grant admin to.')
param principalId string

@description('Display name / login name for the principal. For a managed identity this should be the resource name (e.g. caj-bookbot-prod-orchestrator) — it is what Postgres will accept as the AAD username at logon.')
param principalName string

@description('Principal type. ServicePrincipal covers managed identities; use User for human admins.')
@allowed(['User', 'Group', 'ServicePrincipal'])
param principalType string = 'ServicePrincipal'

@description('Tenant ID the principal lives in.')
param tenantId string

resource postgresServer 'Microsoft.DBforPostgreSQL/flexibleServers@2023-06-01-preview' existing = {
  name: serverName
}

resource aadAdmin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2023-03-01-preview' = {
  parent: postgresServer
  name: principalId
  properties: {
    principalType: principalType
    principalName: principalName
    tenantId: tenantId
  }
}

output adminPrincipalId string = aadAdmin.name
