// DNS 準備、接続、読取試行、手動の配送試験、送信待機、定期監視を段階的に配備する。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param profile string
@secure()
param settings object
@secure()
param contact object
param serviceGroupName string
param networkGroupName string
param environmentId string
param registryServer string
param registryName string
param storageAccountName string
param targets object
param senderSubnetId string = ''

var phase = contains(['prepare', 'link', 'job', 'probe', 'standby', 'live'], settings.phase)
  ? settings.phase
  : fail('A valid notification phase is required.')
// 同一環境の再配備と DNS 検証後のリンクで、同じ通知専用サービスを参照する。
var serviceSuffix = uniqueString(subscription().id, stem, 'notification')
var jobPhase = contains(['job', 'live'], phase)
var senderPhase = contains(['probe', 'standby', 'live'], phase)
var jobName = 'job-${stem}-notify'
var username = settings.?senderUsername ?? 'DoNotReply'

// 作成と既存参照は別の ARM テンプレートで評価し、同じ ID の二重宣言を避ける。
var emailServiceName = 'email-${stem}-${serviceSuffix}'
module domain 'notification-email.bicep' = if (phase == 'prepare') {
  name: '${stem}-notification-domain'
  params: {
    emailServiceName: emailServiceName
    dataLocation: settings.dataLocation
    domainName: settings.domainName
    tags: tags
  }
}

module link 'notification-email-link.bicep' = if (phase == 'link') {
  name: '${stem}-notification-link'
  params: {
    emailServiceName: emailServiceName
    communicationServiceName: 'acs-${stem}-${serviceSuffix}'
    dataLocation: settings.dataLocation
    domainName: settings.domainName
    senderUsername: username
    tags: tags
  }
}

resource caller 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (jobPhase) {
  name: 'id-${stem}-notify'
  location: location
  tags: tags
}

module delivery 'notification-delivery.bicep' = if (jobPhase || senderPhase) {
  name: '${stem}-notification-delivery'
  params: {
    stem: stem
    tags: tags
    contact: contact
  }
}

// 試験は専用の手動ジョブで固定メッセージだけを登録する。監視 ID とログ権限は不要。
module sender 'notification-sender.bicep' = if (senderPhase) {
  name: '${stem}-notification-sender'
  params: {
    stem: stem
    location: location
    tags: tags
    profile: profile
    serviceGroupName: serviceGroupName
    storageAccountName: storageAccountName
    registryName: registryName
    senderSubnetId: senderSubnetId
    readerRoleId: readerRoleId
    settings: settings
    contact: contact
  }
  dependsOn: [delivery, caller]
}

// データの読み取りはジョブが集計するテーブルだけに限定する。死活判定の実行 ID は分離する。
resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: last(split(targets.workspace, '/'))
}
var readerRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3b03c2da-16b3-4a49-8834-0f8130efdd3b')
var jobTables = concat([
  'AzureActivity', 'AzureMetrics', 'ApiManagementGatewayLogs', 'ContainerAppConsoleLogs', 'StorageBlobLogs'
  'AppRequests', 'AppDependencies', 'AppExceptions', 'AppTraces', 'AppEvents'
  'AppMetrics', 'AppPageViews', 'AppBrowserTimings', 'AppAvailabilityResults'
], empty(targets.?payloadEventHub) ? [] : ['AGWAccessLogs', 'AZMSArchiveLogs'])
var tableConditions = map(jobTables, table => '@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals \'${table}\'')
resource jobLogs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (jobPhase) {
  scope: workspace
  name: guid(workspace.id, caller!.id, readerRoleId)
  properties: {
    principalId: caller!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: readerRoleId
    conditionVersion: '2.0'
    condition: '(!(ActionMatches{\'Microsoft.OperationalInsights/workspaces/tables/data/read\'})) OR (${join(tableConditions, ' OR ')})'
  }
}

resource billing 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (jobPhase) {
  name: guid(resourceGroup().id, 'notification-billing-reader')
  properties: {
    roleName: 'Notification daily cap reader ${resourceGroup().name}'
    description: 'Read the daily ingestion cap and reset hour of the monitored Application Insights component.'
    type: 'CustomRole'
    assignableScopes: [resourceGroup().id]
    permissions: [{ actions: ['Microsoft.Insights/Components/CurrentBillingFeatures/Read'] }]
  }
}
resource component 'Microsoft.Insights/components@2020-02-02' existing = {
  name: last(split(targets.appi, '/'))
}
resource billingGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (jobPhase) {
  scope: component
  name: guid(component.id, caller!.id, billing!.id)
  properties: {
    principalId: caller!.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: billing!.id
  }
}

resource metrics 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (jobPhase) {
  name: guid(resourceGroup().id, 'notification-metric-reader')
  properties: {
    roleName: 'Notification metric reader ${resourceGroup().name}'
    description: 'Read metric samples on explicitly monitored resources.'
    type: 'CustomRole'
    assignableScopes: [
      resourceGroup().id
      subscriptionResourceId('Microsoft.Resources/resourceGroups', serviceGroupName)
      subscriptionResourceId('Microsoft.Resources/resourceGroups', networkGroupName)
    ]
    permissions: [{ actions: ['Microsoft.Insights/Metrics/Read'] }]
  }
}
var metricGrant = {
  principalId: jobPhase ? caller!.properties.principalId : ''
  principalType: 'ServicePrincipal'
  roleDefinitionId: metrics!.id
}
resource workspaceMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (jobPhase) {
  scope: workspace
  name: guid(workspace.id, caller!.id, metrics!.id)
  properties: metricGrant
}
var auditAccounts = concat([targets.auditPlatform, targets.auditDocument], targets.auditFoundry)
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = [for account in auditAccounts: {
  name: '${split(account, '/')[8]}/default'
}]
resource storageMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (account, i) in auditAccounts: if (jobPhase) {
  scope: blobs[i]
  name: guid(blobs[i].id, caller!.id, metrics!.id)
  properties: metricGrant
}]

module network 'notification-network-metrics.bicep' = if (jobPhase) {
  scope: resourceGroup(networkGroupName)
  name: '${stem}-notification-network'
  params: {
    gatewayId: targets.gateway
    firewallId: targets.firewall
    principalId: metricGrant.principalId
    metricRoleId: metrics!.id
  }
}

module worker 'notification-job.bicep' = if (jobPhase) {
  scope: resourceGroup(serviceGroupName)
  name: '${stem}-notification-job'
  params: {
    stem: stem
    jobName: jobName
    location: location
    tags: tags
    profile: profile
    environmentId: environmentId
    registryServer: registryServer
    registryName: registryName
    storageAccountName: storageAccountName
    monitoringGroupName: resourceGroup().name
    identity: {
      id: caller!.id
      clientId: jobPhase ? caller!.properties.clientId : ''
      principalId: metricGrant.principalId
    }
    metricRoleId: metrics!.id
    targets: targets
    imageDigest: settings.?imageDigest ?? ''
    live: phase == 'live'
  }
  dependsOn: [delivery, sender, jobLogs, network, billingGrant, workspaceMetrics, storageMetrics]
}

// 未受信も検知する。スケジュール停止やイメージ取得失敗でもジョブ自身に通知を依存させない。
var healthQuery = join([
  'ContainerAppConsoleLogs'
  '| where TimeGenerated > ago(15m) and _ResourceId =~ "${environmentId}"'
  '| where ContainerName =~ "notification-worker" and (JobName =~ "${jobName}" or JobName startswith "${jobName}-")'
  '| summarize Failed=countif(Log == "notification-worker:failed"), Healthy=countif(Log == "notification-worker:healthy")'
  '| where Failed > 0 or Healthy == 0'
], '\n')

resource health 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = if (jobPhase) {
  name: 'la-${stem}-notification-health'
  location: location
  kind: 'LogAlert'
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    description: '通知ジョブで失敗が発生したか、直近15分間に正常終了の記録がありません。'
    enabled: true
    autoMitigate: true
    severity: 1
    scopes: [workspace.id]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    skipQueryValidation: true
    criteria: {
      allOf: [{
        query: healthQuery
        timeAggregation: 'Count'
        operator: 'GreaterThan'
        threshold: 0
        failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
      }]
    }
    actions: {
      actionGroups: [resourceId('Microsoft.Insights/actionGroups', 'ag-${stem}-notification-health')]
      actionProperties: { 'Email.Subject': '[通知基盤] ${stem} / 通知ジョブの実行状況' }
    }
  }
  dependsOn: [worker]
}

resource healthLogs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (jobPhase) {
  scope: workspace
  name: guid(workspace.id, health!.id, readerRoleId)
  properties: {
    principalId: health!.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: readerRoleId
    conditionVersion: '2.0'
    condition: '(!(ActionMatches{\'Microsoft.OperationalInsights/workspaces/tables/data/read\'})) OR (@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals \'ContainerAppConsoleLogs\')'
  }
}
