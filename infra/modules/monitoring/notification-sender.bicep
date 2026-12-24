// 通知用の監視 RG から、検証・接続済みの専用 ACS と送信専用の実行環境を結ぶ。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param profile string
param serviceGroupName string
param storageAccountName string
param registryName string
param senderSubnetId string
param readerRoleId string
@secure()
param settings object
@secure()
param contact object

var probeOnly = settings.phase == 'probe'
var live = settings.phase == 'live'
var suffix = uniqueString(subscription().id, stem, 'notification')
var domainName = settings.domainName
var expectedSubnet = resourceId(subscription().subscriptionId, 'rg-${stem}-nw', 'Microsoft.Network/virtualNetworks/subnets', 'vnet-${stem}', 'NotificationSenderSubnet')
var expectedDomain = resourceId('Microsoft.Communication/emailServices/domains', 'email-${stem}-${suffix}', domainName)

resource acs 'Microsoft.Communication/communicationServices@2026-03-18' existing = {
  name: 'acs-${stem}-${suffix}'
}

resource monitor 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = if (live) {
  name: 'id-${stem}-notify'
}

resource probe 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (probeOnly) {
  name: 'id-${stem}-notify-probe'
  location: location
  tags: tags
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: 'law-${stem}'
}

resource emergency 'Microsoft.Insights/actionGroups@2023-01-01' existing = {
  name: 'ag-${stem}-notification-health'
}

// 手入力の URL は受け付けず、ARM で確認した専用 ACS のホスト名だけを使う。
var observedHost = toLower(acs.properties.hostName ?? '')
var links = acs.properties.linkedDomains ?? []
var approved = [
  contains(['probe', 'standby', 'live'], settings.phase)
  acs.properties.disableLocalAuth == true
  acs.properties.dataLocation == settings.dataLocation
  length(links) == 1
  toLower(links[?0] ?? '') == toLower(expectedDomain)
  startsWith(observedHost, '${acs.name}.')
  endsWith(observedHost, '.communication.azure.com')
  startsWith(domainName, 'alerts.')
  emergency.properties.enabled == true
  toLower(senderSubnetId) == toLower(expectedSubnet)
  serviceGroupName == 'rg-${stem}-svc'
  registryName == 'acr${replace(stem, '-', '')}'
  storageAccountName == 'st${replace(stem, '-', '')}cert'
]
var host = contains(approved, false) ? fail('Verify the dedicated mail service, linked domain, authentication, routing and fallback alerts.') : observedHost

resource sender 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-notify-send'
  location: location
  tags: tags
}

// write はサービス自体の設定変更も許す。検証済みの通知専用 ACS 1 件だけに割り当てる。
resource emailRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(acs.id, 'notification-email-delivery')
  properties: {
    type: 'CustomRole'
    roleName: 'Notification email delivery ${resourceGroup().name}'
    description: 'Read and update the dedicated communication service for notification delivery.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      actions: [
        'Microsoft.Communication/CommunicationServices/read'
        'Microsoft.Communication/CommunicationServices/write'
      ]
    }]
  }
}
resource emailGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: acs
  name: guid(acs.id, sender.id, emailRole.id)
  properties: {
    principalId: contains(approved, false) ? fail('Verify the dedicated mail service before granting access.') : sender.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: emailRole.id
  }
}

module delivery 'notification-sender-job.bicep' = {
  name: '${stem}-notification-sender-job'
  scope: resourceGroup(serviceGroupName)
  params: {
    stem: stem
    location: location
    tags: union(tags, { module: 'svc' })
    profile: profile
    storageAccountName: storageAccountName
    registryName: registryName
    senderSubnetId: senderSubnetId
    workspaceId: workspace.id
    senderIdentity: {
      id: sender.id
      clientId: sender.properties.clientId
      principalId: sender.properties.principalId
    }
    phase: settings.phase
    producer: probeOnly ? {
      id: probe!.id
      clientId: probe!.properties.clientId
      principalId: probe!.properties.principalId
    } : live ? {
      principalId: monitor!.properties.principalId
    } : {}
    acsHost: host
    domainName: domainName
    senderUsername: settings.?senderUsername ?? 'DoNotReply'
    recipientsJson: !empty(contact.operatorEmailAddresses) ? string(contact.operatorEmailAddresses) : fail('Provide approved notification recipients.')
    imageDigest: settings.imageDigest
  }
  dependsOn: [emailGrant]
}

// 送信先 ACS に障害がある場合も、Azure Monitor の標準メールで通知する。
var healthQuery = join([
  'ContainerAppConsoleLogs'
  '| where TimeGenerated > ago(15m) and _ResourceId =~ "${delivery.outputs.environmentId}"'
  '| where ContainerName =~ "notification-sender" and (JobName =~ "${delivery.outputs.jobName}" or JobName startswith "${delivery.outputs.jobName}-")'
  '| summarize Failed=countif(Log == "notification-sender:failed"), Healthy=countif(Log == "notification-sender:healthy")'
  '| where Failed > 0 or Healthy == 0'
], '\n')

resource health 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = if (live) {
  name: 'la-${stem}-sender-health'
  location: location
  kind: 'LogAlert'
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    description: '日本語メールの送信ジョブが失敗したか、15分間正常終了を確認できません。'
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
      actionGroups: [emergency.id]
      actionProperties: { 'Email.Subject': '[通知基盤] ${stem} / 日本語メール送信ジョブの実行状況' }
    }
  }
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

output senderJobId string = delivery.outputs.jobId
output senderEnvironmentId string = delivery.outputs.environmentId
