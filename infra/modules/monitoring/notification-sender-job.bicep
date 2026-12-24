// 専用の内部 ACA 環境から、通知専用 Blob に登録された通知だけを配送する。
targetScope = 'resourceGroup'

import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param stem string
param location string
param tags object
param profile string
param storageAccountName string
param registryName string
param senderSubnetId string
param workspaceId string
param senderIdentity object
param producer object
param phase 'probe' | 'standby' | 'live'
param acsHost string
param domainName string
param senderUsername string
@secure()
param recipientsJson string
@minLength(71)
@maxLength(71)
param imageDigest string

var probeOnly = phase == 'probe'

var hex = ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9', 'a', 'b', 'c', 'd', 'e', 'f']
var invalidDigestCharacters = reduce(hex, substring(imageDigest, 7), (rest, digit) => replace(rest, digit, ''))
var digest = startsWith(imageDigest, 'sha256:') && empty(invalidDigestCharacters) ? imageDigest : fail('Pin the reviewed notification image.')

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: storageAccountName
}
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: storage
  name: 'default'
}
resource outbox 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobs
  name: probeOnly ? 'notification-probe' : 'notification-outbox'
  properties: probeOnly ? {
    publicAccess: 'None'
    metadata: { purpose: 'notification-probe' }
  } : { publicAccess: 'None' }
}

// Blob のリースは write 権限を使う。削除、ストレージキーの読取、他のコンテナーは対象外。
resource outboxRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'notification-outbox')
  properties: {
    type: 'CustomRole'
    roleName: 'Notification outbox ${resourceGroup().name}'
    description: 'Read, write and lease the private notification outbox.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      dataActions: [
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read'
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write'
      ]
    }]
  }
}
// standby では通常のキューを準備し、送信専用 ID だけに権限を付与する。
var outboxPrincipals = phase == 'standby' ? [senderIdentity.principalId] : [producer.principalId, senderIdentity.principalId]
resource outboxGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in outboxPrincipals: {
  scope: outbox
  name: guid(outbox.id, principal, outboxRole.id)
  properties: {
    roleDefinitionId: outboxRole.id
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]

resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-mail-pull'
  location: location
  tags: tags
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, pull.id, repositoryReaderRole)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['notification-worker'])
    principalId: pull.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource senderEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-mail'
  location: location
  tags: tags
  properties: {
    publicNetworkAccess: 'Disabled'
    vnetConfiguration: { infrastructureSubnetId: senderSubnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'notification-sender'
  scope: senderEnvironment
  properties: {
    workspaceId: workspaceId
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
    ]
  }
}

var queueUrl = 'https://${storage.name}.blob.${environment().suffixes.storage}/${outbox.name}/queue.json'
var manual = { triggerType: 'Manual', manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 } }
var schedule = {
  triggerType: 'Schedule'
  // 監視ジョブの開始から1分ずらす。
  scheduleTriggerConfig: { cronExpression: '1-59/5 * * * *', parallelism: 1, replicaCompletionCount: 1 }
}

// 手動試験は監視環境から固定の通知を1件だけ登録する。送信設定・監視状態は渡さない。
resource probeJob 'Microsoft.App/jobs@2025-07-01' = if (probeOnly) {
  name: 'job-${stem}-probe'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pull.id}': {}
      '${producer.id}': {}
    }
  }
  properties: {
    environmentId: resourceId('Microsoft.App/managedEnvironments', 'cae-${stem}-certificate')
    workloadProfileName: 'Consumption'
    configuration: union(manual, {
      replicaTimeout: 120
      replicaRetryLimit: 0
      registries: [{ server: registry.properties.loginServer, identity: pull.id }]
      identitySettings: [
        { identity: pull.id, lifecycle: 'None' }
        { identity: producer.id, lifecycle: 'Main' }
      ]
    })
    template: {
      containers: [{
        name: 'notification-probe'
        image: '${registry.properties.loginServer}/notification-worker@${digest}'
        resources: { cpu: json('0.25'), memory: '0.5Gi' }
        env: [
          { name: 'AZURE_CLIENT_ID', value: producer.clientId }
          { name: 'NOTIFICATION_MODE', value: 'probe' }
          { name: 'NOTIFICATION_ENABLED', value: 'true' }
          { name: 'NOTIFICATION_PROFILE', value: profile }
          { name: 'NOTIFICATION_OUTBOX_URL', value: queueUrl }
        ]
      }]
    }
  }
  dependsOn: [pullGrant, outboxGrants]
}

resource senderJob 'Microsoft.App/jobs@2025-07-01' = {
  name: 'job-${stem}-mail'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pull.id}': {}
      '${senderIdentity.id}': {}
    }
  }
  properties: {
    environmentId: senderEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: union(phase == 'live' ? schedule : manual, {
      replicaTimeout: 240
      replicaRetryLimit: 0
      registries: [{ server: registry.properties.loginServer, identity: pull.id }]
      identitySettings: [
        { identity: pull.id, lifecycle: 'None' }
        { identity: senderIdentity.id, lifecycle: 'Main' }
      ]
      secrets: [{ name: 'recipients', value: recipientsJson }]
    })
    template: {
      containers: [{
        name: 'notification-sender'
        image: '${registry.properties.loginServer}/notification-worker@${digest}'
        resources: { cpu: json('0.25'), memory: '0.5Gi' }
        env: [
          { name: 'AZURE_CLIENT_ID', value: senderIdentity.clientId }
          { name: 'NOTIFICATION_MODE', value: 'send' }
          { name: 'NOTIFICATION_ENABLED', value: 'true' }
          { name: 'NOTIFICATION_PROFILE', value: profile }
          { name: 'NOTIFICATION_OUTBOX_URL', value: queueUrl }
          { name: 'NOTIFICATION_PROBE_ONLY', value: probeOnly ? 'true' : 'false' }
          { name: 'NOTIFICATION_ACS_HOST', value: acsHost }
          { name: 'NOTIFICATION_DOMAIN', value: domainName }
          { name: 'NOTIFICATION_SENDER_USERNAME', value: senderUsername }
          { name: 'NOTIFICATION_RECIPIENTS', secretRef: 'recipients' }
        ]
      }]
    }
  }
  dependsOn: [pullGrant, outboxGrants, logs]
}

output environmentId string = senderEnvironment.id
output jobId string = senderJob.id
output jobName string = senderJob.name
