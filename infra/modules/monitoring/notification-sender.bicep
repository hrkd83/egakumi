// 通知用の監視 RG から、検証・接続済みの専用 ACS と送信専用の実行環境を結ぶ。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param profile string
param portalResources object
param serviceGroupName string
param storageAccountName string
param registryName string
param senderSubnetId string
param readerRoleId string
@secure()
param settings object
@secure()
param contact object

var suffix = uniqueString(subscription().id, stem, 'notification')
var domainName = settings.domainName
var expectedSubnet = resourceId(subscription().subscriptionId, 'rg-${stem}-nw', 'Microsoft.Network/virtualNetworks/subnets', 'vnet-${stem}', 'NotificationSenderSubnet')
var expectedDomain = resourceId('Microsoft.Communication/emailServices/domains', 'email-${stem}-${suffix}', domainName)

resource acs 'Microsoft.Communication/communicationServices@2026-03-18' existing = {
  name: 'acs-${stem}-${suffix}'
}

resource monitor 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${stem}-notify'
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: 'law-${stem}'
}

// 手入力の URL は受け付けず、ARM で確認した専用 ACS のホスト名だけを使う。
var observedHost = toLower(acs.properties.hostName ?? '')
var links = acs.properties.linkedDomains ?? []
var approved = [
  settings.phase == 'live'
  acs.properties.disableLocalAuth == true
  acs.properties.dataLocation == settings.dataLocation
  length(links) == 1
  toLower(links[?0] ?? '') == toLower(expectedDomain)
  startsWith(observedHost, '${acs.name}.')
  endsWith(observedHost, '.communication.azure.com')
  startsWith(domainName, 'alerts.')
  toLower(senderSubnetId) == toLower(expectedSubnet)
  serviceGroupName == 'rg-${stem}-svc'
  registryName == 'acr${replace(stem, '-', '')}'
  storageAccountName == 'st${replace(stem, '-', '')}cert'
]
var host = contains(approved, false) ? fail('Verify the dedicated mail service, linked domain, authentication and routing.') : observedHost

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
    portalResources: portalResources
    storageAccountName: storageAccountName
    registryName: registryName
    senderSubnetId: senderSubnetId
    workspaceId: workspace.id
    senderIdentity: {
      id: sender.id
      clientId: sender.properties.clientId
      principalId: sender.properties.principalId
    }
    monitorPrincipalId: monitor.properties.principalId
    holdDelivery: settings.holdDelivery
    acsHost: host
    domainName: domainName
    senderUsername: settings.?senderUsername ?? 'DoNotReply'
    recipientsJson: !empty(contact.operatorEmailAddresses) ? string(contact.operatorEmailAddresses) : fail('Provide approved notification recipients.')
    imageDigest: settings.imageDigest
  }
  dependsOn: [emailGrant]
}

// ACS が停止した場合も送信・死活確認の異常は Azure Monitor 上に残す。
var healthJobs = [
  { key: 'sender', label: '日本語メールの送信' }
  { key: 'watch', label: '通知基盤の死活確認' }
]
resource health 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [for (job, i) in healthJobs: {
  name: 'la-${stem}-${job.key}-health'
  location: location
  kind: 'LogAlert'
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    description: '${job.label}ジョブが失敗したか、15分間正常終了を確認できません。'
    enabled: true
    autoMitigate: true
    severity: 1
    scopes: [workspace.id]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    skipQueryValidation: true
    criteria: {
      allOf: [{
        query: join([
          'ContainerAppConsoleLogs'
          '| where TimeGenerated > ago(15m) and _ResourceId =~ "${delivery.outputs.environmentId}"'
          '| where ContainerName =~ "notification-${job.key}" and (JobName =~ "${delivery.outputs.jobNames[i]}" or JobName startswith "${delivery.outputs.jobNames[i]}-")'
          '| summarize Failed=countif(Log == "notification-${job.key}:failed"), Healthy=countif(Log == "notification-${job.key}:healthy")'
          '| where Failed > 0 or Healthy == 0'
        ], '\n')
        timeAggregation: 'Count'
        operator: 'GreaterThan'
        threshold: 0
        failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
      }]
    }
    actions: { actionGroups: [] }
  }
}]

resource healthLogs 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (job, i) in healthJobs: {
  scope: workspace
  name: guid(workspace.id, health[i].id, readerRoleId)
  properties: {
    principalId: health[i].identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: readerRoleId
    conditionVersion: '2.0'
    condition: '(!(ActionMatches{\'Microsoft.OperationalInsights/workspaces/tables/data/read\'})) OR (@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals \'ContainerAppConsoleLogs\')'
  }
}]

output senderJobId string = delivery.outputs.jobId
output senderEnvironmentId string = delivery.outputs.environmentId
