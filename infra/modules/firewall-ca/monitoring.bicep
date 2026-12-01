targetScope = 'resourceGroup'

param location string
param resourceStem string
param ownershipTags object
param workspaceName string
param operationsActionGroupResourceId string
param environmentResourceId string
param scheduledJobNames array

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var scopeScheduledJobs = 'where JobName in~ (${join(map(scheduledJobNames, name => '"${name}"'), ', ')}) or ${join(map(scheduledJobNames, name => 'JobName startswith "${name}-"'), ' or ')}'
var failureQuery = join([
  'union isfuzzy=true'
  '  (ContainerAppConsoleLogs'
  '    | ${scopeScheduledJobs}'
  '    | where Log startswith "Firewall CA execution failed." or Log startswith "Firewall CA root expires" or Log contains \'"restored"\'),'
  '  (ContainerAppSystemLogs'
  '    | ${scopeScheduledJobs}'
  '    | where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error"))'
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
