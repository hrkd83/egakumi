// アプリ実行IDには既存Key Vault、実行・初期化IDには既存ACRの組み込み権限を付与します。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../../../infra/modules/container-apps/registry-abac.bicep'
param apimVaultName string
param registryName string
param runtimeIdentity object
param schemaIdentity object
param reconcileIdentity object
@secure()
@description('初回に生成した内部認証鍵。空の場合は既存値を更新しません。')
param brokerKey string = ''
resource apimVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = { name: apimVaultName }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
var secretTagNames = ['azd-product', 'azd-env-name', 'deployment', 'module']
var secretTags = toObject(filter(items(resourceGroup().tags ?? {}), tag => contains(secretTagNames, tag.key)), tag => tag.key, tag => tag.value)
resource key 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (!empty(brokerKey)) {
  parent: apimVault
  name: 'core-credential-broker-key'
  tags: secretTags
  properties: { value: brokerKey, attributes: { enabled: true } }
}
resource brokerSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = { parent: apimVault, name: 'core-credential-broker-key' }
var kvSecretUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
var repositoryReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
resource brokerSecretAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: brokerSecret
  name: guid(brokerSecret.id, runtimeIdentity.principalId, kvSecretUser)
  properties: { roleDefinitionId: kvSecretUser, principalId: runtimeIdentity.principalId, principalType: 'ServicePrincipal' }
  dependsOn: [key]
}
resource registryAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for identity in [runtimeIdentity, schemaIdentity, reconcileIdentity]: {
  scope: registry
  name: guid(registry.id, identity.principalId, repositoryReader)
  properties: {
    roleDefinitionId: repositoryReader
    principalId: identity.principalId
    principalType: 'ServicePrincipal'
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['credential-broker'])
  }
}]
output keySecretUri string = '${apimVault.properties.vaultUri}secrets/core-credential-broker-key'
