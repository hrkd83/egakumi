// 送信待ち Blob とイメージ取得の権限は共用資源があるサービス RG に限定する。
targetScope = 'resourceGroup'

import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param storageAccountName string
param registryName string
param monitorPrincipalId string
param senderPrincipalId string
param pullIdentity object
param holdDelivery bool

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: storageAccountName
}
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: storage
  name: 'default'
}
resource outbox 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobs
  name: 'notification-outbox'
  properties: {
    publicAccess: 'None'
    // 既存の通知経路の切替を確認するまで、送信と死活確認の両方で配送を保留する。
    metadata: { delivery: holdDelivery ? 'paused' : 'live' }
  }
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
      actions: ['Microsoft.Storage/storageAccounts/blobServices/containers/read']
      dataActions: [
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read'
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write'
      ]
    }]
  }
}
var outboxPrincipals = [monitorPrincipalId, senderPrincipalId]
resource outboxGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in outboxPrincipals: {
  scope: outbox
  name: guid(outbox.id, principal, outboxRole.id)
  properties: {
    roleDefinitionId: outboxRole.id
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, pullIdentity.id, repositoryReaderRole)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['notification-worker'])
    principalId: pullIdentity.principalId
    principalType: 'ServicePrincipal'
  }
}

output queueUrl string = 'https://${storage.name}.blob.${environment().suffixes.storage}/${outbox.name}/queue.json'
output registryServer string = registry.properties.loginServer
