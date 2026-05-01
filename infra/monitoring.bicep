// infra/monitoring.bicep
// Azure Monitor Alerts, Action Groups, and Application Insights alerts
// for all BookBot services.
// Deploy: az deployment group create --resource-group rg-bookbot-prod \
//           --template-file infra/monitoring.bicep

param env string
param logAnalyticsWorkspaceId string
param serviceBusNamespaceName string
param teamsWebhookUrl string = ''
param pagerDutyWebhookUrl string = ''
param alertEmailAddress string

// ── Action Groups ─────────────────────────────────────────────────────────────
resource financeTeamActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-bookbot-finance-${env}'
  location: 'global'
  properties: {
    groupShortName: 'BBFinance'
    enabled: true
    emailReceivers: [
      { name: 'Finance Lead', emailAddress: alertEmailAddress, useCommonAlertSchema: true }
    ]
    webhookReceivers: teamsWebhookUrl != '' ? [
      { name: 'Teams', serviceUri: teamsWebhookUrl, useCommonAlertSchema: true }
    ] : []
  }
}

resource engineeringActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-bookbot-engineering-${env}'
  location: 'global'
  properties: {
    groupShortName: 'BBEngr'
    enabled: true
    webhookReceivers: pagerDutyWebhookUrl != '' ? [
      { name: 'PagerDuty', serviceUri: pagerDutyWebhookUrl, useCommonAlertSchema: true }
    ] : []
    emailReceivers: [
      { name: 'Engineering Lead', emailAddress: alertEmailAddress, useCommonAlertSchema: true }
    ]
  }
}

// ── Service Bus Alerts ────────────────────────────────────────────────────────
resource exceptionQueueDepthAlert 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'alert-bookbot-exception-queue-depth-${env}'
  location: 'global'
  properties: {
    description: 'Exception queue depth exceeds 20 — Finance team action required'
    severity: 2
    enabled: true
    scopes: [resourceId('Microsoft.ServiceBus/namespaces', serviceBusNamespaceName)]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT5M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          name: 'ExceptionQueueDepth'
          metricName: 'ActiveMessages'
          metricNamespace: 'Microsoft.ServiceBus/namespaces'
          operator: 'GreaterThan'
          threshold: 20
          timeAggregation: 'Maximum'
          dimensions: [{ name: 'EntityName', operator: 'Include', values: ['bookbot-exceptions'] }]
        }
      ]
    }
    actions: [{ actionGroupId: financeTeamActionGroup.id }]
  }
}

resource dlqGrowthAlert 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'alert-bookbot-dlq-growth-${env}'
  location: 'global'
  properties: {
    description: 'Dead-letter queue has messages — engineering investigation required'
    severity: 1
    enabled: true
    scopes: [resourceId('Microsoft.ServiceBus/namespaces', serviceBusNamespaceName)]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT5M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          name: 'DLQMessages'
          metricName: 'DeadLetteredMessages'
          metricNamespace: 'Microsoft.ServiceBus/namespaces'
          operator: 'GreaterThan'
          threshold: 0
          timeAggregation: 'Total'
        }
      ]
    }
    actions: [{ actionGroupId: engineeringActionGroup.id }]
  }
}

// ── Log Analytics Query Alerts ────────────────────────────────────────────────
resource qboWriteFailureAlert 'Microsoft.Insights/scheduledQueryRules@2022-08-01-preview' = {
  name: 'alert-bookbot-qbo-write-failures-${env}'
  location: resourceGroup().location
  properties: {
    description: 'QBO write failure rate exceeded 5% in 15-minute window'
    severity: 1
    enabled: true
    evaluationFrequency: 'PT15M'
    windowSize: 'PT15M'
    scopes: [logAnalyticsWorkspaceId]
    criteria: {
      allOf: [
        {
          query: '''
            BookBotLogs
            | where TimeGenerated > ago(15m)
            | where EventType == "QBOWriteExecuted"
            | summarize
                total = count(),
                failures = countif(status_code >= 400)
            | extend failure_rate = toreal(failures) / toreal(total) * 100
            | where failure_rate > 5 and total > 10
          '''
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [engineeringActionGroup.id] }
  }
}

resource confidenceDegradationAlert 'Microsoft.Insights/scheduledQueryRules@2022-08-01-preview' = {
  name: 'alert-bookbot-confidence-degradation-${env}'
  location: resourceGroup().location
  properties: {
    description: '7-day average confidence score dropped more than 5 percentage points'
    severity: 2
    enabled: true
    evaluationFrequency: 'P1D'
    windowSize: 'P7D'
    scopes: [logAnalyticsWorkspaceId]
    criteria: {
      allOf: [
        {
          query: '''
            let current_week = BookBotLogs
            | where TimeGenerated > ago(7d)
            | where EventType == "ConfidenceEvaluated"
            | summarize avg_confidence = avg(todouble(confidence_score));
            let prior_week = BookBotLogs
            | where TimeGenerated between (ago(14d) .. ago(7d))
            | where EventType == "ConfidenceEvaluated"
            | summarize avg_confidence = avg(todouble(confidence_score));
            current_week | extend prior = toscalar(prior_week | project avg_confidence)
            | extend drop = (prior - avg_confidence) * 100
            | where drop > 5
          '''
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [engineeringActionGroup.id, financeTeamActionGroup.id] }
  }
}

resource reconciliationVarianceAlert 'Microsoft.Insights/scheduledQueryRules@2022-08-01-preview' = {
  name: 'alert-bookbot-recon-variance-${env}'
  location: resourceGroup().location
  properties: {
    description: 'Reconciliation run detected variance above tolerance threshold'
    severity: 1
    enabled: true
    evaluationFrequency: 'PT30M'
    windowSize: 'PT30M'
    scopes: [logAnalyticsWorkspaceId]
    criteria: {
      allOf: [
        {
          query: '''
            BookBotLogs
            | where TimeGenerated > ago(30m)
            | where EventType == "ReconciliationRun"
            | where status == "variance_detected"
            | project run_id, account_id, variance_pct
          '''
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [financeTeamActionGroup.id] }
  }
}
