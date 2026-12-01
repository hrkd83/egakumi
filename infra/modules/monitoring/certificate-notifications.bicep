targetScope = 'resourceGroup'

param location string
param resourceStem string
param tags object
param workspaceName string
param actionGroupId string
param certificateType string
param environmentResourceId string
param workerContainerName string
param jobResults object

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var eventPrefix = 'certificate-maintenance:'
// Match the job itself or the execution's Kubernetes job name within this ACA environment.
var conditions = map(items(jobResults), entry => '(JobName =~ "${entry.key}" or JobName startswith "${entry.key}-") and Log in (${join(map(entry.value, result => '"${eventPrefix}${result}"'), ', ')})')
var query = join([
  'ContainerAppConsoleLogs'
  '| where _ResourceId =~ "${environmentResourceId}" and ContainerName =~ "${workerContainerName}"'
  '| where (${join(conditions, ') or (')})'
  '| project TimeGenerated, JobName, Result=substring(Log, strlen("${eventPrefix}"))'
], '\n')

// A Simple Log Alert evaluates individual records, preserving separate check and
// renewal events even when they reach the workspace in the same minute.
resource notification 'Microsoft.Insights/scheduledQueryRules@2026-03-01' = {
  name: 'la-${resourceStem}-${certificateType}-normal'
  location: location
  kind: 'SimpleLogAlert'
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: '${certificateType} maintenance result'
    description: 'Informational result of scheduled certificate maintenance'
    enabled: true
    autoMitigate: false
    severity: 4
    scopes: [workspace.id]
    criteria: { allOf: [{ query: query }] }
    actions: {
      actionGroups: [actionGroupId]
      actionProperties: { 'Email.Subject': '[証明書の正常通知] ${resourceStem} / ${certificateType}' }
    }
  }
}

resource logsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(workspace.id, notification.id, 'Log Analytics Reader')
  scope: workspace
  properties: {
    principalId: notification.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}
