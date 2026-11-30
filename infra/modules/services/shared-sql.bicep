// PortalとGatewayが共用するSQLサーバーと各アプリのDBを配置します。
// 通信はPrivate Endpoint、認証はEntraを使います。
targetScope = 'resourceGroup'
param stem string
param location string
param tags object
param tenantId string
param administration object
param brokerDatabaseSettings object
param portalDatabaseSettings object
param diagnosticSettingProperties object
resource server 'Microsoft.Sql/servers@2023-08-01' = {
  name: 'sql-${stem}'
  location: location
  tags: tags
  properties: {
    version: '12.0'
    minimalTlsVersion: '1.2'
    publicNetworkAccess: 'Disabled'
    administrators: {
      administratorType: 'ActiveDirectory'
      principalType: 'Group'
      login: administration.entraDbaGroupName
      sid: administration.entraDbaGroupId
      tenantId: tenantId
      azureADOnlyAuthentication: true
    }
  }
}
var databases = [
  { name: 'sqldb-${stem}-credentials', settings: brokerDatabaseSettings }
  { name: 'sqldb-${stem}-portal', settings: portalDatabaseSettings }
]
resource applicationDatabase 'Microsoft.Sql/servers/databases@2023-08-01' = [for database in databases: {
  parent: server
  name: database.name
  location: location
  tags: tags
  sku: union({ name: database.settings.sqlSkuName, tier: database.settings.sqlTier, capacity: database.settings.sqlCapacity }, database.settings.sqlTier == 'Basic' ? {} : { family: 'Gen5' })
  properties: {
    collation: 'Latin1_General_100_BIN2'
    maxSizeBytes: database.settings.sqlMaxSizeGB * 1073741824
    zoneRedundant: database.settings.zoneRedundant
    requestedBackupStorageRedundancy: database.settings.backupRedundancy
    readScale: 'Disabled'
  }
}]
resource applicationRetention 'Microsoft.Sql/servers/databases/backupShortTermRetentionPolicies@2023-08-01' = [for (database, index) in databases: {
  parent: applicationDatabase[index]
  name: 'default'
  properties: { retentionDays: database.settings.backupRetentionDays }
}]
// Proxy接続でSQL通信を1433番に固定し、必要な宛先だけをネットワークで許可します。
resource connectionPolicy 'Microsoft.Sql/servers/connectionPolicies@2023-08-01' = {
  parent: server
  name: 'default'
  properties: { connectionType: 'Proxy' }
}

// サーバー監査の診断は組み込みmasterを介して、PortalとBroker両方のDBに適用します。
resource master 'Microsoft.Sql/servers/databases@2023-08-01' existing = {
  parent: server
  name: 'master'
}
resource sqlDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: master
  name: 'core-audit'
  properties: diagnosticSettingProperties['sql-logs']
  dependsOn: [server]
}
resource auditing 'Microsoft.Sql/servers/auditingSettings@2025-01-01' = {
  parent: server
  name: 'default'
  properties: {
    state: 'Enabled'
    isAzureMonitorTargetEnabled: true
    auditActionsAndGroups: [
      'SUCCESSFUL_DATABASE_AUTHENTICATION_GROUP'
      'FAILED_DATABASE_AUTHENTICATION_GROUP'
      'DATABASE_PRINCIPAL_CHANGE_GROUP'
      'DATABASE_ROLE_MEMBER_CHANGE_GROUP'
      'DATABASE_PERMISSION_CHANGE_GROUP'
    ]
  }
  dependsOn: [sqlDiagnostics]
}
output id string = server.id
output host string = server.properties.fullyQualifiedDomainName
output brokerDatabase object = { id: applicationDatabase[0].id, name: applicationDatabase[0].name }
output portalDatabase object = { id: applicationDatabase[1].id, name: applicationDatabase[1].name }
