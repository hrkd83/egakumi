// モデル API に使う Foundry アカウント、プロジェクト、配備・監査設定を作成します。
targetScope = 'resourceGroup'

param accountName string
param projectName string
param projectDisplayName string
param projectDescription string
param location string
param tags object
param accountProperties object
param modelDeployments array
param auditProperties object
param usageProperties object
param projectAuditProperties object

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  tags: tags
  kind: 'AIServices'
  identity: { type: 'SystemAssigned' }
  sku: { name: 'S0' }
  properties: union(accountProperties, { customSubDomainName: accountName })
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: account
  name: projectName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: { displayName: projectDisplayName, description: projectDescription }
}

// 同じアカウントのモデル配備は、プロジェクトの作成が完了してから始めます。
@batchSize(1)
resource models 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for model in modelDeployments: {
  parent: account
  name: model.name
  sku: { name: model.skuName, capacity: model.capacity }
  properties: {
    model: { format: model.modelFormat, name: model.modelName, version: model.modelVersion }
    versionUpgradeOption: model.versionUpgradeOption
  }
  dependsOn: [project]
}]

resource audit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: account
  properties: auditProperties
}

resource usage 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-usage'
  scope: account
  properties: usageProperties
}

resource projectAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: project
  properties: projectAuditProperties
}

output id string = account.id
output endpoint string = 'https://${account.name}.services.ai.azure.com'
output project object = {
  id: project.id
  name: project.name
  endpoint: 'https://${account.name}.services.ai.azure.com/api/projects/${project.name}'
}
