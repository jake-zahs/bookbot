// infra/modules/functionapp.bicep
// Reusable module for an Azure Function App running a custom Linux container.
// Uses Elastic Premium plan (passed in via appServicePlanId) so the Function App
// can run Docker containers AND scale to near-zero between invocations.
// System-assigned Managed Identity is enabled so the app can read Key Vault
// secrets without storing credentials.

@description('Function App resource name')
param name string

@description('Azure region')
param location string

@description('Resource ID of the Elastic Premium App Service Plan')
param appServicePlanId string

@description('Storage account name (required by Functions runtime)')
param storageAccountName string

@description('ACR login server (e.g. acrXXXbookbotprod.azurecr.io)')
param acrLoginServer string

@description('Full image reference including tag (e.g. acrXXX.azurecr.io/bookbot-qbo-consumer:abc123)')
param image string

@description('Additional app settings to merge with the base set')
param appSettings array = []

// ── Function App ─────────────────────────────────────────────────────────────
resource functionApp 'Microsoft.Web/sites@2023-01-01' = {
  name: name
  location: location
  kind: 'functionapp,linux,container'
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    serverFarmId: appServicePlanId
    httpsOnly: true
    siteConfig: {
      linuxFxVersion: 'DOCKER|${image}'
      alwaysOn: false          // EP1 keeps a pre-warmed instance; alwaysOn is redundant
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      appSettings: union([
        // Functions runtime
        { name: 'FUNCTIONS_EXTENSION_VERSION',          value: '~4' }
        { name: 'FUNCTIONS_WORKER_RUNTIME',             value: 'python' }
        // ACR pull (uses system MI via AcrPull role — no password needed)
        { name: 'DOCKER_REGISTRY_SERVER_URL',           value: 'https://${acrLoginServer}' }
        { name: 'DOCKER_ENABLE_CI',                     value: 'false' }
        // Disable built-in storage for container deployments
        { name: 'WEBSITES_ENABLE_APP_SERVICE_STORAGE',  value: 'false' }
        // Storage account reference (MI auth — no connection string)
        { name: 'AzureWebJobsStorage__accountName',     value: storageAccountName }
        { name: 'AzureWebJobsStorage__credential',      value: 'managedidentity' }
      ], appSettings)
    }
  }
}

// ── Outputs ───────────────────────────────────────────────────────────────────
output principalId string = functionApp.identity.principalId
output defaultHostname string = functionApp.properties.defaultHostName
output id string = functionApp.id
output name string = functionApp.name
