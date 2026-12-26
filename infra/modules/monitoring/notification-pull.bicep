// 監視ジョブの取得 ID に、対象リポジトリの閲覧権限を付与する。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param pullIdentity object
param registryName string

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

output pullIdentityId string = pullIdentity.id
