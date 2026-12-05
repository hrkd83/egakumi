// イメージを保管するACRと、そのACRを読むための権限をサービスRGへ配置します。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from './registry-abac.bicep'
param stem string
param location string
param tags object = resourceGroup().tags ?? {}
param pullIdentityId string
param pullIdentityPrincipalId string
param diagnosticSettingProperties object

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' = {
  #disable-next-line BCP334
  name: 'acr${replace(stem, '-', '')}'
  location: location
  tags: tags
  sku: { name: 'Premium' }
  properties: {
    adminUserEnabled: false
    publicNetworkAccess: 'Disabled'
    networkRuleBypassOptions: 'None'
    networkRuleBypassAllowedForTasks: false
    dataEndpointEnabled: true
    anonymousPullEnabled: false
    roleAssignmentMode: 'AbacRepositoryPermissions'
    // Container Apps uses an ARM-audience managed identity token to pull.
    policies: { azureADAuthenticationAsArmPolicy: { status: 'enabled' } }
  }
}
resource registryAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: registry
  properties: diagnosticSettingProperties['acr-logs']
}
// Portalの実行IDに、Portalリポジトリからイメージを取得する権限を付与します。
resource pullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, pullIdentityId, repositoryReaderRole)
  scope: registry
  properties: {
    principalId: pullIdentityPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['portal'])
  }
}

output id string = registry.id
output name string = registry.name
output server string = registry.properties.loginServer
