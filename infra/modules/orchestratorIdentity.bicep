// modules/orchestratorIdentity.bicep
// User-assigned managed identity for the BookBot orchestrator Container App Job.
//
// Why user-assigned (UAMI) instead of system-assigned?
// ----------------------------------------------------
// System-assigned MI creates a chicken-and-egg bootstrap problem:
//
//   1. ARM tries to deploy the Container App Job (create/update).
//   2. ARM pulls the container image from ACR using the system MI.
//   3. The system MI does not have AcrPull yet — the roleAssignments module
//      that would grant it runs AFTER the job, because it depends on the
//      job's output.principalId.
//   4. Image pull fails → job deployment fails → roleAssignments never runs.
//
// With a UAMI, the identity is a standalone resource:
//
//   1. UAMI is created first (no job dependency).
//   2. roleAssignments grants AcrPull to the UAMI (UAMI principalId known
//      from step 1, no job needed).
//   3. Container App Job is created with the UAMI attached.  AcrPull is
//      already in place → image pull succeeds.
//
// Ordering is enforced in main.bicep via `dependsOn: [orchestratorRoles]`
// on the orchestratorJob module.

@description('Managed identity display name. Should match orchestratorJobName so the Postgres role name is unchanged.')
param name string

@description('Azure region.')
param location string

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: name
  location: location
  tags: { project: 'bookbot', managedBy: 'bicep' }
}

@description('AAD object/principal ID of the managed identity.')
output principalId string = identity.properties.principalId

@description('AAD client ID of the managed identity — use as CLIENT_ID in token-exchange flows.')
output clientId string = identity.properties.clientId

@description('Full resource ID — use as the identity reference in Container App registries/secrets blocks.')
output id string = identity.id

@description('Display name of the identity (= Postgres role name).')
output name string = identity.name
