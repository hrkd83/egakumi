targetScope = 'resourceGroup'

param location string
param resourceStem string
param ownershipTags object
param workspaceName string
param notificationIdentityId string
param environmentResourceId string
param scheduledJobNames object
param existingAlertRoutes array = []

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var jobNames = map(items(scheduledJobNames), job => job.value)
var scopeScheduledJobs = 'where JobName in~ (${join(map(jobNames, name => '"${name}"'), ', ')}) or ${join(map(jobNames, name => 'JobName startswith "${name}-"'), ' or ')}'
// 更新失敗・期限・切り戻しと、ジョブを起動できない障害の両方を検出する。
var systemFailures = join([
  'ContainerAppSystemLogs'
  '| ${scopeScheduledJobs}'
  '| where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error")'
], '\n')
var executionFailures = join([
  'union isfuzzy=true'
  '  (ContainerAppConsoleLogs'
  '    | ${scopeScheduledJobs}'
  '    | where Log startswith "Firewall CA execution failed." or Log startswith "Firewall CA root expires" or Log contains \'"restored"\'),'
  '  (${systemFailures})'
], '\n')
var failureQuery = join([
  executionFailures
  '| where _ResourceId =~ "${environmentResourceId}"'
  '| project TimeGenerated'
], '\n')

var deployExecutionAlert = !contains(existingAlertRoutes, 'la-${resourceStem}-firewall-ca-execution')
resource executionAlert 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = if (deployExecutionAlert) {
  name: 'la-${resourceStem}-firewall-ca-execution'
  location: location
  kind: 'LogAlert'
  tags: ownershipTags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: 'Firewall CA execution failure'
    enabled: true
    autoMitigate: true
    severity: 2
    scopes: [logAnalytics.id]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    skipQueryValidation: true
    criteria: {
      allOf: [{
        query: failureQuery
        timeAggregation: 'Count'
        operator: 'GreaterThan'
        threshold: 0
        failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
      }]
    }
    actions: { actionGroups: [] }
  }
}

resource alertLogsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployExecutionAlert) {
  name: guid(logAnalytics.id, executionAlert.id, 'Log Analytics Reader')
  scope: logAnalytics
  properties: {
    principalId: executionAlert!.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}

module certificateNotifications '../monitoring/certificate-notifications.bicep' = if (!contains(existingAlertRoutes, 'la-${resourceStem}-firewall-ca-normal')) {
  name: '${resourceStem}-ca-notifications'
  params: {
    location: location
    resourceStem: resourceStem
    tags: ownershipTags
    workspaceName: workspaceName
    notificationIdentityId: notificationIdentityId
    certificateType: 'firewall-ca'
    environmentResourceId: environmentResourceId
    workerContainerName: 'worker'
    jobResults: {
      '${scheduledJobNames.scheduler}': [
        'firewall-ca-not-due'
        'firewall-ca-renewal-requested'
        'firewall-ca-renewal-queued'
        'firewall-ca-renewal-in-progress'
      ]
      '${scheduledJobNames.issuer}': ['firewall-ca-candidate-issued']
      '${scheduledJobNames.applier}': ['firewall-ca-rotation-verified']
    }
  }
}
