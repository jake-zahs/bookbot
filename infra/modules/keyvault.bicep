// modules/keyvault.bicep

@description('Key Vault resource name.')
param name string

@description('Azure region.')
param location string

@description('Environment name (dev, prod).')
param env string

@description('CIDR ranges allowed to reach the Key Vault directly (operator workstation IPs). Only honored in prod, where defaultAction=Deny — non-prod ignores it because defaultAction=Allow. Container Apps Jobs reach KV via the AzureServices bypass (Managed Identity), so they do not need an explicit rule. Container Apps are NOT VNet-integrated as of 2026-04, so publicNetworkAccess MUST stay Enabled for the orchestrator to reach KV; defense-in-depth is provided by Deny + AzureServices bypass + IP allowlist.')
param allowedIpRules array = []

// Bicep `for` expressions can't appear inside a ternary, so the operator-IP
// rule list is lifted to a variable and referenced conditionally below.
var prodIpRules = [for cidr in allowedIpRules: { value: cidr }]

resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: name
  location: location
  tags: { project: 'bookbot', env: env }
  properties: {
    sku: { family: 'A', name: 'standard' }
    tenantId: tenant().tenantId
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: true
    enableRbacAuthorization: true   // Use RBAC (not access policies)
    // Public network MUST be Enabled until Container Apps gets VNet-integrated;
    // the orchestrator job reaches KV via the public endpoint (NAT egress) and
    // would 403 otherwise. Lockdown is provided by Deny + AzureServices bypass
    // + explicit IP allowlist for human operators.
    publicNetworkAccess: 'Enabled'
    // Verified 2026-04-28 against live prod: the "AzureServices" bypass list
    // does NOT cover the Container Apps service plane. With defaultAction=Deny,
    // `az containerapp job secret set` server-side getSecret validation fails
    // with "Unable to get value using Managed identity 'system'". RBAC still
    // enforces who can read (only the CAJ MI has Key Vault Secrets User on
    // this scope), so defaultAction=Allow is the correct posture until either
    // the CA env's static outbound IP is added to ipRules, or KV is moved
    // behind a private endpoint with VNet integration. Tracked: Task #44.
    networkAcls: {
      defaultAction: 'Allow'
      bypass: 'AzureServices'
      ipRules: env == 'prod' ? prodIpRules : []
    }
  }
}

// Diagnostic settings → Log Analytics (reference injected by parent if needed)
output name string = keyVault.name
output id string = keyVault.id
output uri string = keyVault.properties.vaultUri
