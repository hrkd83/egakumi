// Portal実行IDへセッション署名鍵だけの参照権限を渡します。
targetScope = 'resourceGroup'
param vaultName string
param runtimeIdentity object
param tags object
@secure()
param signingSecret string = ''

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = { name: vaultName }
resource signingKey 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (!empty(signingSecret)) {
  parent: vault
  name: 'core-portal-auth-secret'
  tags: tags
  properties: { value: signingSecret, attributes: { enabled: true } }
}
resource signingKeyReference 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: 'core-portal-auth-secret'
}
var keyVaultSecretUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
resource signingKeyAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(signingKeyReference.id, runtimeIdentity.principalId, keyVaultSecretUser)
  scope: signingKeyReference
  properties: { roleDefinitionId: keyVaultSecretUser, principalId: runtimeIdentity.principalId, principalType: 'ServicePrincipal' }
  dependsOn: [signingKey]
}
output signingSecretUri string = '${vault.properties.vaultUri}secrets/core-portal-auth-secret'
