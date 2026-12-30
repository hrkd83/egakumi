// 維持管理資料を管理 VM から本人の Entra 権限で扱う。データの権限はコンテナー単位で別途付与する。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param diagnosticSettingProperties object

resource account 'Microsoft.Storage/storageAccounts@2025-01-01' = {
  name: 'st${replace(stem, '-', '')}ops'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    publicNetworkAccess: 'Disabled'
    networkAcls: { bypass: 'None', defaultAction: 'Deny', ipRules: [], virtualNetworkRules: [] }
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
  }
}

resource service 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' = {
  parent: account
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: { enabled: true, days: 30 }
    containerDeleteRetentionPolicy: { enabled: true, days: 30 }
  }
}

resource records 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: service
  name: 'maintenance'
  properties: { publicAccess: 'None' }
}

resource operations 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: service
  properties: diagnosticSettingProperties
}

output storage object = { id: account.id, name: account.name, containerId: records.id }
