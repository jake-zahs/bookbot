// modules/acr.bicep

@description('Azure Container Registry name.')
param registryName string

@description('Azure region.')
param location string

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: registryName
  location: location
  tags: { project: 'bookbot' }
  sku: { name: 'Basic' }
  properties: {
    adminUserEnabled: false   // Use Managed Identity, not admin credentials
    publicNetworkAccess: 'Enabled'
  }
}

output registryName string = acr.name
output loginServer string = acr.properties.loginServer
output id string = acr.id
