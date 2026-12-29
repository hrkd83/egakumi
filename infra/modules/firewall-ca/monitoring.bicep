targetScope = 'resourceGroup'

param location string
param resourceStem string
param ownershipTags object
param workspaceName string
param environmentResourceId string
param environmentCreatedAt string
param scheduledJobNames object

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var operationsGroupId = resourceId('Microsoft.Insights/actionGroups', 'ag-${resourceStem}-ops')
var label = '[${ownershipTags['azd-product']}][${ownershipTags['azd-env-name']}]'
var jobNames = map(items(scheduledJobNames), job => job.value)
var scopeScheduledJobs = 'where JobName in~ (${join(map(jobNames, name => '"${name}"'), ', ')}) or ${join(map(jobNames, name => 'JobName startswith "${name}-"'), ' or ')}'
// 初回配備では各テーブルが未作成の場合がある。実行名にはジョブ名の後ろに接尾辞が付く。
var workerLogs = join([
  'union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, ContainerName:string, JobName:string, Log:string)[])'
  '| where _ResourceId =~ "${environmentResourceId}" and ContainerName =~ "worker"'
  '| ${scopeScheduledJobs}'
], '\n')
var failureQuery = join([
  'let Failures = ${workerLogs}'
  '| where Log startswith "Firewall CA execution failed." or tostring(parse_json(Log).status) == "restored"'
  '| project TimeGenerated;'
  'union isfuzzy=true ContainerAppSystemLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, JobName:string, Type:string, Reason:string, Log:string)[])'
  '| where _ResourceId =~ "${environmentResourceId}"'
  '| ${scopeScheduledJobs}'
  '| where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error")'
  '| project TimeGenerated'
  '| union Failures'
], '\n')
// 自動更新の開始条件とは別に、更新しても解消しない期限接近・確認不能を通知する。
var expiryQuery = join([
  workerLogs
  '| where JobName =~ "${scheduledJobNames.scheduler}" or JobName startswith "${scheduledJobNames.scheduler}-"'
  '| extend Record = parse_json(Log)'
  '| extend Kind = tostring(Record.firewallCa), Expires = unixtime_seconds_todatetime(tolong(Record.expiresUnix))'
  '| where Kind in ("root", "intermediate")'
  '| summarize arg_max(TimeGenerated, Expires) by Kind'
  '| where isnull(Expires) or Expires <= now() + iff(Kind == "root", 850d, 60d)'
], '\n')
var staleQuery = join([
  'let EnvironmentCreated = todatetime("${environmentCreatedAt}");'
  workerLogs
  '| extend Record = parse_json(Log)'
  loadTextContent('./renewal-stale.kql')
], '\n')
var rules = [
  {
    key: 'firewall-ca-execution'
    message: 'Firewall CA のジョブの起動失敗・実行エラー・切り戻しを確認してください。'
    query: failureQuery
    range: 'PT15M'
  }
  {
    key: 'firewall-ca-expiry'
    message: 'ルート CA と中間 CA の有効期限、更新設定、直近の更新結果を確認してください。'
    query: expiryQuery
    range: 'P2D'
  }
  {
    key: 'firewall-ca-stale'
    message: 'Firewall CA の日次確認、発行要求、候補の適用に遅れがないか確認してください。'
    query: staleQuery
    range: 'P2D'
  }
]

resource alerts 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [for rule in rules: {
  name: 'la-${resourceStem}-${rule.key}'
  location: location
  kind: 'LogAlert'
  tags: ownershipTags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: rule.key
    description: '${label} ${rule.message}'
    enabled: true
    autoMitigate: true
    severity: 2
    scopes: [logAnalytics.id]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT5M'
    overrideQueryTimeRange: rule.range
    skipQueryValidation: true
    criteria: {
      allOf: [{
        query: rule.query
        timeAggregation: 'Count'
        operator: 'GreaterThan'
        threshold: 0
        failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
      }]
    }
    actions: { actionGroups: [operationsGroupId] }
  }
}]

resource alertLogsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (rule, i) in rules: {
  name: guid(logAnalytics.id, alerts[i].id, 'Log Analytics Reader')
  scope: logAnalytics
  properties: {
    principalId: alerts[i].identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}]
