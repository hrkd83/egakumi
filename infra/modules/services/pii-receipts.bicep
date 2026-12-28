// 検査済み断片の照合値と範囲だけを保管する専用コンテナーです。
targetScope = 'resourceGroup'
param stem string
param location string
param tags object
param runtimePrincipalId string
param languageAccountName string
param existingAccount bool = false

var databaseName = 'cosmos-${stem}-masking'

// 同じ所有・保護設定を検証したアカウントは再作成せず、配下の構成だけを管理する。
resource account 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = if (!existingAccount) {
  name: 'cosno-${stem}-pii'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    capabilities: [{ name: 'EnableServerless' }]
    locations: [{ locationName: location, failoverPriority: 0 }]
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    publicNetworkAccess: 'Disabled'
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    minimalTlsVersion: 'Tls12'
  }
}
resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: account
  name: databaseName
  properties: { resource: { id: databaseName } }
}
resource container 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: 'receipts'
  properties: {
    resource: {
      id: 'receipts'
      partitionKey: { paths: ['/pk'], kind: 'Hash', version: 2 }
    }
  }
}
resource receiptRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' = {
  parent: account
  name: guid(account!.id, 'pii-receipt-reader-writer')
  properties: {
    roleName: 'PII receipt reader and writer'
    type: 'CustomRole'
    assignableScopes: [account!.id]
    permissions: [{
      dataActions: [
        'Microsoft.DocumentDB/databaseAccounts/readMetadata'
        'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/executeQuery'
        'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/readChangeFeed'
        'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/items/read'
        'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/items/upsert'
      ]
    }]
  }
}
resource receiptGrant 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: account
  name: guid(container.id, receiptRole.id, runtimePrincipalId)
  properties: {
    principalId: runtimePrincipalId
    roleDefinitionId: receiptRole.id
    scope: '${account!.id}/dbs/${database.name}/colls/${container.name}'
  }
}
resource language 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: languageAccountName }

output id string = account!.id
output settings object = {
  cosmosEndpoint: account!.properties.documentEndpoint
  database: database.name
  container: container.name
  languageEndpoint: 'https://${language.name}.cognitiveservices.azure.com'
}
