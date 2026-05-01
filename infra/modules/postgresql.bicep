// modules/postgresql.bicep
//
// Cost-optimized Postgres flexible server for the BookBot scheduled-batch
// architecture. The orchestrator runs on cron (5×/day Mon–Fri), so the
// database has long idle windows where it earns nothing. The Burstable
// B1ms SKU at 32 GB is sized for our pgvector working set (memory store
// embeddings) and the metadata tables, while the Burstable tier's CPU-
// credit accumulation handles the per-cycle bursts.
//
// Note: Postgres flexible-server doesn't yet expose a true "auto-pause"
// like the Cosmos DB / SQL serverless tiers — the closest cost knob is
// "Stop" via the management API, which we trigger from the orchestrator
// at cycle exit (see scripts/postgres_pause.sh) and "Start" at cycle
// entry. The SKU choice here keeps idle cost low ($12–15/month) so the
// pause-on-idle behavior is a nice-to-have rather than load-bearing.

@description('PostgreSQL Flexible Server resource name.')
param serverName string

@description('Azure region.')
param location string

@description('Environment name (dev, prod).')
param env string

@description('Azure AD tenant ID for AAD authentication.')
param tenantId string

// SKU varies by environment. Production uses B1ms by default to keep the
// scheduled-batch model cheap; bump to D2s_v3 / GeneralPurpose if pgvector
// recall latency becomes a bottleneck.
var skuName = env == 'prod' ? 'Standard_B1ms' : 'Standard_B1ms'
var skuTier = 'Burstable'
var storageSizeGB = 128

resource postgresServer 'Microsoft.DBforPostgreSQL/flexibleServers@2023-06-01-preview' = {
  name: serverName
  location: location
  tags: { project: 'bookbot', env: env }
  sku: {
    name: skuName
    tier: skuTier
  }
  properties: {
    version: '15'
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      // Password auth is left Enabled as a break-glass; the orchestrator MI
      // logs in via AAD token (see modules/postgresAdmin.bicep). Disabling
      // passwordAuth would lock out psql restores from operator workstations
      // that aren't on the AAD admin list.
      passwordAuth: 'Enabled'
      tenantId: tenantId
    }
    storage: { storageSizeGB: storageSizeGB }
    backup: {
      backupRetentionDays: env == 'prod' ? 35 : 7
      geoRedundantBackup: env == 'prod' ? 'Enabled' : 'Disabled'
    }
    highAvailability: {
      mode: 'Disabled'
    }
    maintenanceWindow: {
      customWindow: 'Enabled'
      dayOfWeek: 0   // Sunday
      startHour: 3
      startMinute: 0
    }
  }
}

// Enable pgvector extension
resource pgvectorConfig 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2023-06-01-preview' = {
  parent: postgresServer
  name: 'azure.extensions'
  properties: {
    value: 'VECTOR'
    source: 'user-override'
  }
}

resource bookbotDb 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2023-06-01-preview' = {
  parent: postgresServer
  name: 'bookbot'
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

// Allow all Azure-hosted services (Container Apps, Functions, etc.) to reach
// the server via the AMQP/Postgres port. The special 0.0.0.0→0.0.0.0 range
// is the Azure-documented shorthand for "Allow access from Azure services"
// in Postgres Flexible Server — it only permits intra-Azure traffic, not
// arbitrary public internet IPs.
// Reference: https://learn.microsoft.com/azure/postgresql/flexible-server/concepts-firewall-rules
resource allowAzureServices 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2023-06-01-preview' = {
  parent: postgresServer
  name: 'allow-azure-services'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
}

output serverName string = postgresServer.name
output fqdn string = postgresServer.properties.fullyQualifiedDomainName
output databaseName string = bookbotDb.name
output id string = postgresServer.id
