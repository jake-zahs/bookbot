// infra/modules/appserviceplan.bicep
// Elastic Premium EP1 App Service Plan — shared by all BookBot Function Apps.
// EP1 supports Linux containers + near-zero idle cost (one pre-warmed instance).
// All three Function Apps (ingestion, qbo-consumer, exception-api) share this plan.

@description('Plan resource name')
param planName string

@description('Azure region')
param location string

resource plan 'Microsoft.Web/serverfarms@2023-01-01' = {
  name: planName
  location: location
  kind: 'linux'
  sku: {
    name: 'EP1'
    tier: 'ElasticPremium'
  }
  properties: {
    reserved: true          // required for Linux
    maximumElasticWorkerCount: 5
  }
}

output planId string = plan.id
output planName string = plan.name
