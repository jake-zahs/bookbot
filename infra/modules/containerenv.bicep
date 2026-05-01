// modules/containerenv.bicep
param envName string
param location string
param logAnalyticsWorkspaceId string
@secure()
param logAnalyticsKey string

resource containerEnv 'Microsoft.App/managedEnvironments@2023-05-01' = {
  name: envName
  location: location
  tags: { project: 'bookbot' }
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalyticsWorkspaceId
        sharedKey: logAnalyticsKey
      }
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

output envName string = containerEnv.name
output envId string = containerEnv.id
