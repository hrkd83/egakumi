targetScope = 'resourceGroup'

param location string
param resourceStem string
param ownershipTags object
param workspaceName string
param operationsActionGroupResourceId string
param notificationLive bool = false
param notificationIdentityId string
param environmentResourceId string
param scheduledJobNames object

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var jobNames = map(items(scheduledJobNames), job => job.value)
var scopeScheduledJobs = 'where JobName in~ (${join(map(jobNames, name => '"${name}"'), ', ')}) or ${join(map(jobNames, name => 'JobName startswith "${name}-"'), ' or ')}'
// コンソールの更新失敗・期限・切り戻しは日本語通知で扱う。ジョブを起動できない場合は標準を残す。
var systemFailures = join([
  'ContainerAppSystemLogs'
  '| ${scopeScheduledJobs}'
  '| where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error")'
], '\n')
var executionFailures = notificationLive ? systemFailures : join([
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

resource executionAlert 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = {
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
    actions: { actionGroups: [operationsActionGroupResourceId] }
  }
}

resource alertLogsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(logAnalytics.id, executionAlert.id, 'Log Analytics Reader')
  scope: logAnalytics
  properties: {
    principalId: executionAlert.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}

resource certificateActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' existing = {
  name: 'ag-${resourceStem}-cert'
}

module certificateNotifications '../monitoring/certificate-notifications.bicep' = {
  name: '${resourceStem}-ca-notifications'
  params: {
    location: location
    resourceStem: resourceStem
    tags: ownershipTags
    workspaceName: workspaceName
    actionGroupId: certificateActionGroup.id
    notificationLive: notificationLive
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
