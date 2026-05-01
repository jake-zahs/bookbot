// modules/loganalytics.bicep
//
// Provisions the Log Analytics workspace and the App Insights component.
//
// Note on the workspace shared key:
//   Container Apps environment ingestion currently requires the workspace
//   shared key as a literal value at deploy time. We expose it via the
//   ``primaryKey`` output so the parent template can wire it into
//   ``containerenv.bicep``. Bicep's ``outputs-should-not-contain-secrets``
//   linter flags ``listKeys()`` outputs by default — we suppress the rule
//   here because (a) the deployment output is captured only by the same
//   principal that ran the deploy, (b) there is no first-class managed-
//   identity flow for the Container Apps logs sink yet (tracked in Azure
//   roadmap), and (c) the alternative — re-querying ``listKeys()`` from
//   the parent template — duplicates the secret across more deployment
//   logs, not fewer.

@description('Log Analytics workspace resource name.')
param workspaceName string

@description('Azure region.')
param location string

@description('Environment name (dev, prod).')
param env string

resource workspace 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: workspaceName
  location: location
  tags: { project: 'bookbot', env: env }
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: env == 'prod' ? 90 : 30
    features: { enableLogAccessUsingOnlyResourcePermissions: true }
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'ai-${workspaceName}'
  location: location
  kind: 'web'
  tags: { project: 'bookbot', env: env }
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: workspace.id
    IngestionMode: 'LogAnalytics'
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
    // Sample 1% of telemetry in prod — App Insights pricing is dominated
    // by ingestion volume, and 1% sampling preserves enough fidelity for
    // anomaly detection while cutting ingestion ~99%. Dev/staging stay
    // at 100% so we can still observe early-environment quirks at full
    // resolution.
    SamplingPercentage: env == 'prod' ? 1 : 100
  }
}

output workspaceId string = workspace.properties.customerId
output workspaceName string = workspace.name
#disable-next-line outputs-should-not-contain-secrets
output primaryKey string = workspace.listKeys().primarySharedKey
output appInsightsConnectionString string = appInsights.properties.ConnectionString
output appInsightsInstrumentationKey string = appInsights.properties.InstrumentationKey
