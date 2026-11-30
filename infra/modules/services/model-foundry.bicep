// モデル API に使う Foundry アカウントと、その配備・監査設定を作成します。
targetScope = 'resourceGroup'

param accountName string
param location string
param tags object
param accountProperties object
param modelDeployments array
param auditProperties object
param usageProperties object

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  tags: tags
  kind: 'AIServices'
  identity: { type: 'SystemAssigned' }
  sku: { name: 'S0' }
  properties: union(accountProperties, { customSubDomainName: accountName })
}

@batchSize(1)
resource models 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for model in modelDeployments: {
  parent: account
  name: model.name
  sku: { name: model.skuName, capacity: model.capacity }
  properties: {
    model: { format: model.modelFormat, name: model.modelName, version: model.modelVersion }
    versionUpgradeOption: model.versionUpgradeOption
  }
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

output id string = account.id
output endpoint string = 'https://${account.name}.services.ai.azure.com'
