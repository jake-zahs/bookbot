// modules/appconfig.bicep

@description('App Configuration store resource name.')
param configStoreName string

@description('Azure region.')
param location string

@description('Environment name (dev, prod).')
param env string

resource appConfig 'Microsoft.AppConfiguration/configurationStores@2023-03-01' = {
  name: configStoreName
  location: location
  tags: { project: 'bookbot', env: env }
  sku: { name: 'Standard' }
  properties: {
    disableLocalAuth: false
    enablePurgeProtection: env == 'prod' ? true : false
    softDeleteRetentionInDays: env == 'prod' ? 7 : 1
  }
}

// Seed feature flags
resource enableAutoWrite 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: '.appconfig.featureflag~2Fbookbot.enable-auto-write'
  properties: {
    value: '{"id":"bookbot.enable-auto-write","description":"Master kill switch for QBO writes","enabled":false}'
    contentType: 'application/vnd.microsoft.appconfig.ff+json;charset=utf-8'
  }
}

resource enableSelfImprovement 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: '.appconfig.featureflag~2Fbookbot.enable-self-improvement'
  properties: {
    value: '{"id":"bookbot.enable-self-improvement","description":"Toggle memory store updates","enabled":true}'
    contentType: 'application/vnd.microsoft.appconfig.ff+json;charset=utf-8'
  }
}

resource enableModelTiering 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: '.appconfig.featureflag~2Fbookbot.enable-model-tiering'
  properties: {
    value: '{"id":"bookbot.enable-model-tiering","description":"Use Haiku for simple tasks","enabled":true}'
    contentType: 'application/vnd.microsoft.appconfig.ff+json;charset=utf-8'
  }
}

resource enableScheduledRecon 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: '.appconfig.featureflag~2Fbookbot.enable-scheduled-recon'
  properties: {
    value: '{"id":"bookbot.enable-scheduled-recon","description":"Toggle reconciliation schedules","enabled":false}'
    contentType: 'application/vnd.microsoft.appconfig.ff+json;charset=utf-8'
  }
}

// Core config values
resource confidenceThreshold 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:CONFIDENCE_THRESHOLD'
  properties: { value: '0.85' }
}

resource highValueThreshold 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:HIGH_VALUE_THRESHOLD_USD'
  properties: { value: '5000' }
}

resource claudeModel 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:CLAUDE_MODEL'
  properties: { value: 'claude-sonnet-4-20250514' }
}

resource claudeModelSimple 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:CLAUDE_MODEL_SIMPLE'
  properties: { value: 'claude-haiku-4-5-20251001' }
}

resource maxTokens 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:MAX_TOKENS_PER_REQUEST'
  properties: { value: '4096' }
}

resource promptVersion 'Microsoft.AppConfiguration/configurationStores/keyValues@2023-03-01' = {
  parent: appConfig
  name: 'bookbot:PROMPT_VERSION'
  properties: { value: 'v1.0' }
}

output configStoreName string = appConfig.name
output id string = appConfig.id
output endpoint string = appConfig.properties.endpoint
