// ============================================================================
// modules/containerappjob.bicep
// Azure Container Apps Job — run-to-completion compute for the BookBot
// orchestrator (and other batch workers).
//
// Trigger modes
// -------------
// Schedule  Historical cron mode (5×/day Mon–Fri). Kept for reference but
//           no longer the default — it bills idle time even when the queue
//           is empty.
//
// Event     KEDA Service Bus scaler. The job executes ONLY when ≥ 1 message
//           exists in `tasksQueueName`. Zero executions = zero compute cost.
//           This is the production default (triggerType = 'Event').
//           Auth uses the job's system-assigned managed identity — no
//           connection strings stored in secrets.
//
// Manual    On-demand replay / debugging. Triggered via
//           `az containerapp job start`.
//
// Scale-to-zero behaviour (Event mode)
// -------------------------------------
// minExecutions = 0  → no idle replicas, no billing when queue is empty.
// maxExecutions = 1  → single-replica to keep Service Bus competing-consumer
//                      simple; raise if embarrassingly parallel.
// pollingInterval   → how often KEDA checks queue depth (seconds). 30 s is
//                      a good balance between latency and ARM API calls.
// messageCount      → trigger threshold. '1' fires as soon as a single
//                      message lands; raise if you want batching headroom.
// ============================================================================

@description('Job name (will live inside the Container Apps environment).')
param name string

@description('Azure region.')
param location string

@description('Container Apps environment resource ID.')
param containerAppsEnvironmentId string

@description('Container image (e.g. acrbookbotprod.azurecr.io/bookbot-orchestrator:1.2.3).')
param image string

@description('Azure Container Registry login server (for managed-identity pull).')
param registryServer string

@description('Trigger type. Event = KEDA Service Bus (scale-to-zero, default). Schedule = cron. Manual = on-demand.')
@allowed(['Event', 'Schedule', 'Manual'])
param triggerType string = 'Event'

// ── Event trigger params (KEDA Service Bus scaler) ───────────────────────────
@description('Service Bus namespace FQDN — used by the KEDA scaler. Required when triggerType=Event.')
param serviceBusNamespace string = ''

@description('Service Bus queue the KEDA scaler monitors. Required when triggerType=Event.')
param tasksQueueName string = 'bookbot-tasks'

@description('Minimum concurrent Job executions. 0 = true scale-to-zero.')
param minExecutions int = 0

@description('Maximum concurrent Job executions. Keep at 1 for single-consumer queue drain.')
param maxExecutions int = 1

@description('How often KEDA polls the queue depth, in seconds.')
param pollingInterval int = 30

@description('Queue depth threshold that triggers a new Job execution.')
param messageCount string = '1'

// ── Schedule trigger param ────────────────────────────────────────────────────
@description('Cron schedule (only used when triggerType=Schedule).')
param cronExpression string = '0 13,15,17,19,21 * * 1-5'

// ── Common execution params ───────────────────────────────────────────────────
@description('Hard wall-clock cap per execution, in seconds.')
param replicaTimeoutSeconds int = 7200

@description('Retry budget per execution. 0 = no retry (next KEDA trigger handles it).')
param replicaRetryLimit int = 0

@description('Parallel replicas per execution.')
param parallelism int = 1

@description('Required successful replicas per execution.')
param replicaCompletionCount int = 1

@description('CPU cores per replica.')
param cpu string = '1.0'

@description('Memory per replica.')
param memory string = '2Gi'

@description('Environment variables to inject into the container.')
param envVars array = []

@description('Secret references (name→keyVaultUrl) sourced from Key Vault via managed identity.')
param secrets array = []

@description('Full resource ID of the user-assigned managed identity to attach to the job. When provided, the job uses UserAssigned identity instead of SystemAssigned, which solves the AcrPull bootstrap problem (the UAMI can hold AcrPull before the job exists).')
param userAssignedIdentityId string = ''

@description('Tags applied to the job resource.')
param tags object = {
  project: 'bookbot'
  managedBy: 'bicep'
}

// Resolve identity mode at declaration time (Bicep requires a constant expression
// in some positions, so we build the identity object as a variable).
var useUami = !empty(userAssignedIdentityId)
var jobIdentity = useUami ? {
  type: 'UserAssigned'
  userAssignedIdentities: { '${userAssignedIdentityId}': {} }
} : {
  type: 'SystemAssigned'
}
// Registry / KEDA identity handle: 'system' for system-assigned, full resource
// ID for user-assigned.  Container Apps ARM accepts both forms.
var identityHandle = useUami ? userAssignedIdentityId : 'system'

resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: name
  location: location
  identity: jobIdentity
  tags: tags
  properties: {
    environmentId: containerAppsEnvironmentId
    configuration: {
      triggerType: triggerType
      replicaTimeout: replicaTimeoutSeconds
      replicaRetryLimit: replicaRetryLimit

      // ── Schedule trigger ─────────────────────────────────────────────────
      scheduleTriggerConfig: triggerType == 'Schedule' ? {
        cronExpression: cronExpression
        parallelism: parallelism
        replicaCompletionCount: replicaCompletionCount
      } : null

      // ── Manual trigger ───────────────────────────────────────────────────
      manualTriggerConfig: triggerType == 'Manual' ? {
        parallelism: parallelism
        replicaCompletionCount: replicaCompletionCount
      } : null

      // ── Event trigger (KEDA Service Bus scaler) ──────────────────────────
      // The KEDA scaler uses the job's system-assigned managed identity to
      // call the Service Bus management API — no connection string stored.
      // The MI must hold Azure Service Bus Data Owner (or Data Receiver)
      // on the namespace; see modules/roleAssignments.bicep.
      eventTriggerConfig: triggerType == 'Event' ? {
        replicaCompletionCount: replicaCompletionCount
        parallelism: parallelism
        scale: {
          minExecutions: minExecutions
          maxExecutions: maxExecutions
          pollingInterval: pollingInterval
          rules: [
            {
              name: 'sb-tasks-scaler'
              type: 'azure-servicebus'
              metadata: {
                queueName: tasksQueueName
                namespace: serviceBusNamespace
                messageCount: messageCount
              }
              // identityHandle = 'system' (system-assigned MI) or full UAMI resource
              // ID (user-assigned MI).  BCP037 suppressed: Bicep type defs lag behind
              // ARM — 'identity' on JobScaleRule is valid at api-version 2024-03-01+.
              #disable-next-line BCP037
              identity: identityHandle
            }
          ]
        }
      } : null

      registries: [
        {
          server: registryServer
          identity: identityHandle
        }
      ]
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: name
          image: image
          resources: {
            cpu: json(cpu)
            memory: memory
          }
          env: envVars
        }
      ]
    }
  }
}

output jobName string = job.name
output jobId string = job.id
// principalId: valid only for system-assigned MI. For UAMI, read
// principalId from the orchestratorIdentity module in main.bicep instead.
output principalId string = useUami ? '' : job.identity.principalId
