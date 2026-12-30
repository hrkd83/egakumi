// 既存の svc RG 内の接続先だけを使う。検査記録のデータ権限は既存のコンテナーに限る。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../../../infra/modules/container-apps/registry-abac.bicep'

param stem string
param runtimePrincipalId string
param pullPrincipalId string
param grantCreativeModelsAccess bool

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: 'cr${replace(stem, '-', '')}app'
}
resource apimVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = { name: 'kv-${stem}-api' }
resource appVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = { name: 'kv-${stem}-app' }
resource ingressSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: apimVault
  name: 'core-pii-ingress-key'
}
resource receiptSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: appVault
  name: 'core-pii-receipt-key'
}
resource language 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: 'aif-${stem}-language' }
resource creative 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: 'aif-${stem}-creative' }
resource account 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' existing = { name: 'cosno-${stem}-pii' }
resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' existing = {
  parent: account
  name: 'cosmos-${stem}-masking'
}
resource container 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' existing = {
  parent: database
  name: 'receipts'
}
resource receiptRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' existing = {
  parent: account
  name: guid(account.id, 'pii-receipt-reader-writer')
}

var secretReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
var languageReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7628b7b8-a8b2-4cdc-b46f-e9b35248918e')
var openAiUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd')
var cognitiveUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'a97b65f3-24c7-4388-baec-2e87135dc908')
var repositoryReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
var principal = { principalId: runtimePrincipalId, principalType: 'ServicePrincipal' }

resource readImage 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, pullPrincipalId, repositoryReader)
  properties: {
    principalId: pullPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: repositoryReader
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['pii-relay'])
  }
}
resource readIngress 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: ingressSecret
  name: guid(ingressSecret.id, runtimePrincipalId, secretReader)
  properties: union(principal, { roleDefinitionId: secretReader })
}
resource readReceiptKey 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: receiptSecret
  name: guid(receiptSecret.id, runtimePrincipalId, secretReader)
  properties: union(principal, { roleDefinitionId: secretReader })
}
resource processText 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: language
  name: guid(language.id, runtimePrincipalId, languageReader)
  properties: union(principal, { roleDefinitionId: languageReader })
}
resource languageInference 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: language
  name: guid(language.id, runtimePrincipalId, openAiUser)
  properties: union(principal, { roleDefinitionId: openAiUser })
}
resource imageInference 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: creative
  name: guid(creative.id, runtimePrincipalId, openAiUser)
  properties: union(principal, { roleDefinitionId: openAiUser })
}
// FLUX の利用時のみ、既存 APIM と同じく creative アカウントに限って付与する。
resource fluxInference 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (grantCreativeModelsAccess) {
  scope: creative
  name: guid(creative.id, runtimePrincipalId, cognitiveUser)
  properties: union(principal, { roleDefinitionId: cognitiveUser })
}
resource receiptGrant 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: account
  name: guid(container.id, receiptRole.id, runtimePrincipalId)
  properties: {
    principalId: runtimePrincipalId
    roleDefinitionId: receiptRole.id
    scope: '${account.id}/dbs/${database.name}/colls/${container.name}'
  }
}

output registryServer string = registry.properties.loginServer
output ingressSecretUri string = '${apimVault.properties.vaultUri}secrets/${ingressSecret.name}'
output receiptSecretUri string = '${appVault.properties.vaultUri}secrets/${receiptSecret.name}'
output endpoints object = {
  PII_LANGUAGE_ENDPOINT: 'https://${language.name}.cognitiveservices.azure.com'
  PII_COSMOS_ENDPOINT: account.properties.documentEndpoint
  PII_COSMOS_DATABASE: database.name
  PII_COSMOS_CONTAINER: container.name
  PII_LANGUAGE_ORIGIN: 'https://${language.name}.openai.azure.com'
  PII_CREATIVE_ORIGIN: 'https://${creative.name}.openai.azure.com'
  PII_FLUX_ORIGIN: 'https://${creative.name}.services.ai.azure.com'
}
