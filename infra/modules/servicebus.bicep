// modules/servicebus.bicep

@description('Service Bus namespace resource name.')
param namespaceName string

@description('Azure region.')
param location string

resource sbNamespace 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' = {
  name: namespaceName
  location: location
  tags: { project: 'bookbot' }
  sku: { name: 'Standard', tier: 'Standard' }
  properties: { minimumTlsVersion: '1.2' }
}

resource tasksQueue 'Microsoft.ServiceBus/namespaces/queues@2022-10-01-preview' = {
  parent: sbNamespace
  name: 'bookbot-tasks'
  properties: {
    // requiresSession was originally true (intent: FIFO sessions per
    // document_type), but the orchestrator's receive loop in
    // bookbot_orchestrator/main.py never used a session-aware receiver,
    // so the live queue rejected the receiver with `amqp:not-allowed`.
    // Flipped to false on 2026-04-28 to match actual code behavior.
    // If FIFO-per-type ordering is later required, refactor the
    // orchestrator to iterate ServiceBusSessionReceiver per session
    // and flip this back.
    requiresSession: false
    lockDuration: 'PT5M'
    maxDeliveryCount: 5
    deadLetteringOnMessageExpiration: true
    defaultMessageTimeToLive: 'P14D'
  }
}

resource exceptionsQueue 'Microsoft.ServiceBus/namespaces/queues@2022-10-01-preview' = {
  parent: sbNamespace
  name: 'bookbot-exceptions'
  properties: {
    requiresSession: false
    lockDuration: 'PT5M'
    maxDeliveryCount: 3
    deadLetteringOnMessageExpiration: true
  }
}

// Downstream write queue: receives approved/corrected exception resolutions from
// the exception API, and auto-write actions from the orchestrator. The QBO
// adapter function (Task #6) drains this queue and performs the actual QBO API
// calls.
resource qboActionsQueue 'Microsoft.ServiceBus/namespaces/queues@2022-10-01-preview' = {
  parent: sbNamespace
  name: 'bookbot-qbo-actions'
  properties: {
    requiresSession: false
    lockDuration: 'PT5M'
    maxDeliveryCount: 5
    deadLetteringOnMessageExpiration: true
    defaultMessageTimeToLive: 'P14D'
  }
}

output namespaceName string = sbNamespace.name
output id string = sbNamespace.id
output tasksQueueName string = tasksQueue.name
output exceptionsQueueName string = exceptionsQueue.name
output qboActionsQueueName string = qboActionsQueue.name
output serviceBusEndpoint string = sbNamespace.properties.serviceBusEndpoint
