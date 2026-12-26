// 共用のサービス RG で監視状態の保存と対象 APIM の参照権限を設定する。
targetScope = 'resourceGroup'

param storageAccountName string
param principalId string
param metricRoleId string
param apimName string
param apimPremium bool

resource state 'Microsoft.Storage/storageAccounts@2025-01-01' existing = { name: storageAccountName }
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: state
  name: 'default'
}
resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobs
  name: 'notifications'
  properties: { publicAccess: 'None' }
}

// 通知状態の読み書きと排他に、送信モジュールが定義した専用ロールを使う。
var stateRoleId = resourceId('Microsoft.Authorization/roleDefinitions', guid(resourceGroup().id, 'notification-outbox'))
resource stateGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: container
  name: guid(container.id, principalId, stateRoleId)
  properties: {
    roleDefinitionId: stateRoleId
    principalId: principalId
    principalType: 'ServicePrincipal'
  }
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: apimName
}
resource apimMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (apimPremium) {
  scope: apim
  name: guid(apim.id, principalId, metricRoleId)
  properties: {
    roleDefinitionId: metricRoleId
    principalId: principalId
    principalType: 'ServicePrincipal'
  }
}

output stateUrl string = 'https://${state.name}.blob.${environment().suffixes.storage}/${container.name}/state.json'
output outboxUrl string = 'https://${state.name}.blob.${environment().suffixes.storage}/notification-outbox/queue.json'
