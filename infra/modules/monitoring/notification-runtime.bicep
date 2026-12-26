// 第08章で個別配備する監視・送信ジョブ。DNSの準備とリンクは各専用資材で行う。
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
param senderSubnetId string

var live = settings.phase == 'live' ? true : fail('A live notification phase is required.')
var jobName = 'caj-${stem}-notify'

// 実行と取得で ID を分け、権限の付与先は各サービスのリソースに限定する。
var identityGroup = 'rg-${stem}-id'
var identityNames = {
  monitor: 'id-${stem}-notify'
  sender: 'id-${stem}-notify-send'
  monitorPull: 'id-${stem}-notify-pull'
  senderPull: 'id-${stem}-mail-pull'
}
var monitorId = resourceId(identityGroup, 'Microsoft.ManagedIdentity/userAssignedIdentities', identityNames.monitor)
module identities 'notification-identities.bicep' = if (live) {
  scope: resourceGroup(identityGroup)
  name: '${stem}-notification-identities'
  params: {
    names: identityNames
    location: location
    tags: union(tags, { module: 'id' })
  }
}

// 送信環境の構築中に、監視ジョブ用の取得権限が ACR に反映される時間を確保する。
module pull 'notification-pull.bicep' = if (live) {
  scope: resourceGroup(serviceGroupName)
  name: '${stem}-notification-pull'
  params: {
    pullIdentity: identities!.outputs.monitorPull
    registryName: registryName
  }
}

module sender 'notification-sender.bicep' = if (live) {
  name: '${stem}-notification-sender'
  params: {
    stem: stem
    location: location
    tags: tags
    profile: profile
    monitorPrincipalId: identities!.outputs.monitor.principalId
    senderIdentity: identities!.outputs.sender
    pullIdentity: identities!.outputs.senderPull
    // メールの Azure ポータルリンクに使う資源だけを渡し、公開ホスト名や監視対象の一覧全体は渡さない。
    portalResources: {
      gateway: targets.gateway
      firewall: targets.firewall
      apim: targets.apim
      appi: targets.appi
      workspace: targets.workspace
      auditPlatform: targets.auditPlatform
      auditDocument: targets.auditDocument
      auditFoundry: targets.auditFoundry
      certificateEnvironment: targets.certificateEnvironment
      certificateJobName: targets.certificateJobName
      monitorJob: resourceId('Microsoft.App/jobs', jobName)
      senderJob: resourceId('Microsoft.App/jobs', 'caj-${stem}-mail')
      watchJob: resourceId('Microsoft.App/jobs', 'caj-${stem}-watch')
      firewallEnvironment: targets.?firewallEnvironment ?? ''
      firewallJobs: targets.?firewallJobs ?? []
      payloadEventHub: targets.?payloadEventHub ?? ''
      payloadAppName: targets.?payloadAppName ?? ''
      payloadIndexJobName: targets.?payloadIndexJobName ?? ''
    }
    serviceGroupName: serviceGroupName
    storageAccountName: storageAccountName
    registryName: registryName
    senderSubnetId: senderSubnetId
    readerRoleId: readerRoleId
    settings: settings
    contact: contact
  }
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
], empty(targets.?payloadEventHub) ? [] : ['AGWAccessLogs', 'AZMSArchiveLogs'],
  empty(targets.?firewallEnvironment) ? [] : ['ContainerAppSystemLogs'])
var tableConditions = map(jobTables, table => '@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals \'${table}\'')
resource jobLogs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (live) {
  scope: workspace
  name: guid(workspace.id, monitorId, readerRoleId)
  properties: {
    principalId: identities!.outputs.monitor.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: readerRoleId
    conditionVersion: '2.0'
    condition: '(!(ActionMatches{\'Microsoft.OperationalInsights/workspaces/tables/data/read\'})) OR (${join(tableConditions, ' OR ')})'
  }
}

// 24時間の取り込み量は、本文を含むテーブルを読まずにワークスペースのアラート結果から判定する。
resource alertsRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (live) {
  name: guid(resourceGroup().id, 'notification-alert-reader')
  properties: {
    roleName: 'Notification alert reader ${resourceGroup().name}'
    description: 'Read Azure Monitor alert instances scoped to the monitored workspace.'
    type: 'CustomRole'
    assignableScopes: [resourceGroup().id]
    permissions: [{ actions: ['Microsoft.AlertsManagement/alerts/read'] }]
  }
}

resource alertsGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (live) {
  scope: workspace
  name: guid(workspace.id, monitorId, alertsRole!.id)
  properties: {
    principalId: identities!.outputs.monitor.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: alertsRole!.id
  }
}

resource billing 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (live) {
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
resource billingGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (live) {
  scope: component
  name: guid(component.id, monitorId, billing!.id)
  properties: {
    principalId: identities!.outputs.monitor.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: billing!.id
  }
}

resource metrics 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (live) {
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
  principalId: live ? identities!.outputs.monitor.principalId : ''
  principalType: 'ServicePrincipal'
  roleDefinitionId: metrics!.id
}
resource workspaceMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (live) {
  scope: workspace
  name: guid(workspace.id, monitorId, metrics!.id)
  properties: metricGrant
}
var auditAccounts = concat([targets.auditPlatform, targets.auditDocument], targets.auditFoundry)
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = [for account in auditAccounts: {
  name: '${split(account, '/')[8]}/default'
}]
resource storageMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (account, i) in auditAccounts: if (live) {
  scope: blobs[i]
  name: guid(blobs[i].id, monitorId, metrics!.id)
  properties: metricGrant
}]

module network 'notification-network-metrics.bicep' = if (live) {
  scope: resourceGroup(networkGroupName)
  name: '${stem}-notification-network'
  params: {
    gatewayId: targets.gateway
    firewallId: targets.firewall
    principalId: metricGrant.principalId
    metricRoleId: metrics!.id
  }
}

module state 'notification-state.bicep' = if (live) {
  scope: resourceGroup(serviceGroupName)
  name: '${stem}-notification-state'
  params: {
    storageAccountName: storageAccountName
    principalId: metricGrant.principalId
    metricRoleId: metrics!.id
    apimName: last(split(targets.apim, '/'))
    apimPremium: targets.apimPremium
  }
  // 送信待ちコンテナーのモジュールで作成する専用ロールを共有する。
  dependsOn: [sender]
}

module worker 'notification-job.bicep' = if (live) {
  name: '${stem}-notification-job'
  params: {
    stem: stem
    jobName: jobName
    location: location
    tags: tags
    profile: profile
    environmentId: environmentId
    registryServer: registryServer
    pullIdentityId: pull!.outputs.pullIdentityId
    stateUrl: state!.outputs.stateUrl
    outboxUrl: state!.outputs.outboxUrl
    monitoringGroupName: resourceGroup().name
    identity: identities!.outputs.monitor
    targets: targets
    imageDigest: settings.imageDigest
  }
  dependsOn: [jobLogs, network, alertsGrant, billingGrant, workspaceMetrics, storageMetrics]
}

// 死活判定を Azure Monitor にも記録する。通知ジョブが停止した場合のメールは別の監視ジョブが送信する。
var healthQuery = join([
  'ContainerAppConsoleLogs'
  '| where TimeGenerated > ago(15m) and _ResourceId =~ "${environmentId}"'
  '| where ContainerName =~ "notification-worker" and (JobName =~ "${jobName}" or JobName startswith "${jobName}-")'
  '| summarize Failed=countif(Log == "notification-worker:failed"), Healthy=countif(Log == "notification-worker:healthy")'
  '| where Failed > 0 or Healthy == 0'
], '\n')

resource health 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = if (live) {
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
    actions: { actionGroups: [] }
  }
  dependsOn: [worker]
}

resource healthLogs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (live) {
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
