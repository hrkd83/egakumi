// 監視ジョブ用のイメージ取得 ID と対象リポジトリの閲覧権限を先に用意する。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param stem string
param location string
param tags object
param registryName string

resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-notify-pull'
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

output pullIdentityId string = pull.id
