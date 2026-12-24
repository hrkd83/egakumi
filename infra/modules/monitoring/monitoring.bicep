// 検索・通知用の Log Analytics と、監査証跡の保存用 Storage を先に作成します。
// 診断ログの保存先を基盤、Document Intelligence、Foundry の各用途に分け、送信元と同じリージョンに配置します。
// WORM の Locked は保存期間中の削除を制限する運用設定です。検証用の自動撤去装置ではありません。

targetScope = 'resourceGroup'

@description('正式CLIが既存設定を照合して生成する診断設定の書き込みプロパティ。内部入力です。')
param diagnosticSettingProperties object

@minLength(1)
@description('全リソース名の製品名部分。例は egakumi です。')
param productName string
@minLength(1)
@description('同じ製品内の環境を区別する名前。test / dev / prod など。名前自体で設定は切り替えません。')
param environmentName string
@description('環境名と製品名をこの順で連結した共通名。作成と更新で同じ値を使います。')
param resourceStem string = '${environmentName}-${productName}'
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('Document Intelligence 専用の監査 Storage の配置リージョン。')
param documentIntelligenceLocation string
@minLength(3)
@maxLength(24)
@description('Document Intelligence 専用の監査 Storage の名前。正式CLIから渡す内部入力です。')
param documentIntelligenceAuditStorageName string
@description('Foundry の用途と配置リージョンごとに分離した監査 Storage。正式CLIから渡す内部入力です。')
param foundryAuditCollectors array = []
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}
@secure()
param certificateNotificationContact object
param certificateNotificationPrincipalIds string[]
param japaneseNotificationsEnabled bool = false
@minValue(90)
@maxValue(730)
@description('Log Analytics 内の検索用ログ保持日数。監査 Storage の保管期間とは別です。')
param retentionInDays int = 90
@description('Log Analytics の１日取り込み上限（GB）。-1 は日次上限を設定しない指定です。')
param workspaceDailyQuotaGb int = -1
@allowed(['Standard_LRS', 'Standard_GRS', 'Standard_RAGRS', 'Standard_ZRS', 'Standard_GZRS', 'Standard_RAGZRS'])
@description('監査 Storage の冗長化方式。GRS / LRS 等を運用上の復旧要件で選びます。')
param auditStorageSku string = 'Standard_GRS'
@allowed(['Disabled', 'Unlocked', 'Locked'])
@description('監査 Blob の保存保護。Disabled / Unlocked / Locked の違いを理解して選択します。')
param auditImmutabilityMode string = 'Locked'
@minValue(1)
@maxValue(146000)
@description('監査 Blob の削除を制限する日数。Locked にすると保持期間中は短縮・削除できません。')
param auditRetentionDays int = 2557
@description('監査本文のCold移行・Archive移行・再Archiveまでの日数。')
param auditPayloadTiers object = {}
@description('監査コンテナーの保存保護ポリシーをこの呼出しで管理するか。既存の Locked 保護を解除する指定ではありません。')
param manageAuditImmutabilityPolicies bool = true
@description('実状態を確認した既存 Locked ポリシーの ID。保持を変更せず、新規・未ロックの対象だけを配備します。内部入力です。')
param retainedAuditImmutabilityPolicyIds array = []
@description('この段階で監査ログの転送も設定するか。保存先と保護が準備できてから有効にします。')
param enableAuditCollection bool = false
@description('既存Workspaceの取り込み変換DCR参照。再配備で有効な関連付けを消さない内部入力です。')
param existingWorkspaceDataCollectionRuleResourceId string = ''
@description('設定済みのエージェント本文テーブルのエクスポートを再配備で保持します。標準構築でエージェントは作りません。')
param preserveAgentContentExport bool = false
@description('正式CLIが対象Application Insightsから読み戻したローカル認証の無効化状態。受入後の無効化を再配備で保持する内部入力です。')
param appInsightsLocalAuthDisabled bool = false
param payloadAuditEnabled bool = false

// 長期保存へ転送するテーブルを明示。Windows 管理VMの監査は Event、アプリ監視は App* の各テーブルです。
var privacy = loadJsonContent('log-privacy.json')
var archive = loadJsonContent('audit-archive.json')
// 移行日数のない旧構成では、従来の長期保護向けの移行条件を保つ。
var payloadTierDays = empty(auditPayloadTiers) && auditRetentionDays > 1095 ? {
  coldAfterCreationDays: 1
  archiveAfterModificationDays: 1095
  archiveAfterTierChangeDays: 30
} : auditPayloadTiers
var transformations = items(privacy.transforms)
var exportTables = concat(archive.exportTables, map(transformations, entry => entry.key))
var analyticsTables = concat(exportTables, [
  'AppMetrics', 'AppPageViews', 'AppBrowserTimings', 'AppAvailabilityResults'
  'Perf', 'Heartbeat', 'AzureActivity', 'AzureMetrics', 'StorageBlobLogs', 'ContainerAppConsoleLogs'
])
// Storage は小文字と数字だけを許可するためハイフンだけを取り除きます。
// 名前を途中で切らず、24 文字を超える組合せは配備前の設定検査で拒否します。
var compactName = replace(resourceStem, '-', '')
// 収集先と保全用の役割を分け、必要なリージョンに配置します。保存の冗長化・削除保護は本番運用の要件で指定します。
var auditAccounts = concat([
  { key: 'collectPlatform', name: 'st${compactName}${archive.collectors.collectPlatform.storageSuffix}', location: location }
  { key: 'collectDocumentIntelligence', name: documentIntelligenceAuditStorageName, location: documentIntelligenceLocation }
], foundryAuditCollectors)
var platformContainers = concat(archive.directContainers.collectPlatform,
  map(concat(exportTables, [archive.agentContentTable]), tableName => 'am-${toLower(tableName)}'),
  payloadAuditEnabled ? ['gateway-audit-payload'] : [])
var containerDefinitions = concat(
  map(platformContainers, containerName => { accountIndex: 0, name: containerName }),
  map(archive.directContainers.collectDocumentIntelligence, containerName => { accountIndex: 1, name: containerName }),
  flatten(map(range(2, length(foundryAuditCollectors)), accountIndex =>
    map(archive.directContainers.collectFoundry, containerName => { accountIndex: accountIndex, name: containerName })))
)

// 調査時にログを検索する Workspace。監査 Storage の長期保護とは別の保持設定です。
resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'law-${resourceStem}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: retentionInDays
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
    features: { enableLogAccessUsingOnlyResourcePermissions: true }
    workspaceCapping: { dailyQuotaGb: workspaceDailyQuotaGb }
    ...(!empty(existingWorkspaceDataCollectionRuleResourceId) ? { defaultDataCollectionRuleResourceId: existingWorkspaceDataCollectionRuleResourceId } : {})
  }
}

// Simple Log Alert の作成時に検証されるため、監視準備中に専用 ID へ直接割り当てます。
var certificateNotificationReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3b03c2da-16b3-4a49-8834-0f8130efdd3b')
resource certificateNotificationReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in certificateNotificationPrincipalIds: {
  name: guid(workspace.id, principalId, certificateNotificationReaderRoleId)
  scope: workspace
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: certificateNotificationReaderRoleId
    conditionVersion: '2.0'
    condition: '(!(ActionMatches{\'Microsoft.OperationalInsights/workspaces/tables/data/read\'})) OR (@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals \'ContainerAppConsoleLogs\')'
  }
}]

resource certificateActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-${resourceStem}-cert'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'cert-${take(resourceStem, 7)}'
    enabled: !japaneseNotificationsEnabled
    emailReceivers: [for (address, i) in certificateNotificationContact.operatorEmailAddresses: {
      name: 'certificate-${i}'
      emailAddress: address
      useCommonAlertSchema: true
    }]
  }
}

output certificateNotificationActionGroupId string = certificateActionGroup.id

// 監査ログのURL、WAF一致値、本文、クエリ本文をLAWへ保存する前に除去します。
// 監視の配備後に関連付けだけをPATCHし、基盤配備へ実IDを引き継ぎます。
resource workspacePrivacy 'Microsoft.Insights/dataCollectionRules@2023-03-11' = {
  name: 'dcr-${resourceStem}-workspace'
  location: location
  kind: 'WorkspaceTransforms'
  tags: tags
  properties: {
    dataSources: {}
    destinations: { logAnalytics: [{ name: 'law-core', workspaceResourceId: workspace.id }] }
    dataFlows: map(transformations, entry => {
      streams: ['Microsoft-Table-${entry.key}']
      destinations: ['law-core']
      transformKql: entry.value
    })
  }
  dependsOn: [tables]
}

// App Insights 対応の送信元は着信検証後に接続します。Workspace に接続して横断検索します。
resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-${resourceStem}'
  location: location
  kind: 'web'
  tags: tags
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: workspace.id
    IngestionMode: 'LogAnalytics'
    SamplingPercentage: 100
    DisableIpMasking: false
    DisableLocalAuth: appInsightsLocalAuthDisabled
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
  }
}

// Built-in table schemas are supplied by Azure. Explicit retention avoids stale
// table-specific overrides after an update of the workspace default.
// 使用するテーブルと保持日数を明示します。
resource tables 'Microsoft.OperationalInsights/workspaces/tables@2023-09-01' = [for tableName in analyticsTables: {
  parent: workspace
  name: tableName
  properties: {
    plan: 'Analytics'
    schema: { name: tableName }
    retentionInDays: retentionInDays
    totalRetentionInDays: retentionInDays
  }
}]

// Windows管理VMでは、対話接続の監査と更新の成否に必要なイベントだけを収集します。
resource windowsCollection 'Microsoft.Insights/dataCollectionRules@2023-03-11' = {
  name: 'dcr-${resourceStem}-windows'
  location: location
  kind: 'Windows'
  tags: tags
  properties: {
    dataSources: {
      windowsEventLogs: [{
        name: 'windows-management-events'
        streams: ['Microsoft-Event']
        xPathQueries: [
          'Security!*[System[(EventID=4624 or EventID=4625 or EventID=4634 or EventID=4647)]]'
          'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational!*[System[(EventID=21 or EventID=23 or EventID=24 or EventID=25)]]'
          'System!*[System[Provider[@Name=\'Microsoft-Windows-WindowsUpdateClient\'] and (EventID=19 or EventID=20)]]'
        ]
      }]
      performanceCounters: [{
        name: 'windows-performance'
        samplingFrequencyInSeconds: 60
        streams: ['Microsoft-Perf']
        counterSpecifiers: [
          '\\Processor(_Total)\\% Processor Time'
          '\\Memory\\Available MBytes'
          '\\LogicalDisk(_Total)\\% Free Space'
        ]
      }]
    }
    destinations: { logAnalytics: [{ name: 'law-core', workspaceResourceId: workspace.id }] }
    dataFlows: [{ streams: ['Microsoft-Event', 'Microsoft-Perf'], destinations: ['law-core'] }]
  }
  dependsOn: [tables]
}

// 同一リージョンへの診断転送に対応する監査 Storage を用意します。
resource accounts 'Microsoft.Storage/storageAccounts@2023-05-01' = [for account in auditAccounts: {
  name: account.name
  location: account.location
  kind: 'StorageV2'
  tags: tags
  sku: { name: auditStorageSku }
  properties: {
    accessTier: 'Hot'
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    // Azure Monitor's standard service integration uses account-key support;
    // human readers use Entra/RBAC. No keys are emitted by the module.
    allowSharedKeyAccess: true
    defaultToOAuthAuthentication: true
    isHnsEnabled: false
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      // 初期閲覧はBlob PEを使います。企業側の公開IP許可は構築後の手動設定です。
      ipRules: []
      virtualNetworkRules: []
    }
    encryption: {
      keySource: 'Microsoft.Storage'
      services: {
        blob: { enabled: true, keyType: 'Account' }
        file: { enabled: true, keyType: 'Account' }
      }
    }
  }
}]

// 各監査 Storage の Blob サービスに保管・削除保護の基礎設定を行います。
resource blobServices 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = [for (account, i) in auditAccounts: {
  parent: accounts[i]
  name: 'default'
  properties: {
    isVersioningEnabled: false
    deleteRetentionPolicy: { enabled: false }
    containerDeleteRetentionPolicy: { enabled: false }
  }
}]

// ログ種類ごとの保存コンテナー。アクセス権をコンテナー単位に分離できます。
resource containers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [for definition in containerDefinitions: {
  parent: blobServices[definition.accountIndex]
  name: definition.name
  properties: { publicAccess: 'None' }
}]

resource payloadSupportContainers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [for containerName in (payloadAuditEnabled ? ['gateway-audit-index', 'gateway-audit-state'] : []): {
  parent: blobServices[0]
  name: containerName
  properties: { publicAccess: 'None' }
}]

resource payloadLifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = if (payloadAuditEnabled) {
  parent: accounts[0]
  name: 'default'
  properties: {
    policy: {
      rules: concat([
        {
          name: 'GatewayPayloadIndexRetention'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: { blobTypes: ['blockBlob'], prefixMatch: ['gateway-audit-index/'] }
            actions: { baseBlob: { delete: { daysAfterCreationGreaterThan: auditRetentionDays } } }
          }
        }
      ], !empty(payloadTierDays) ? [
        {
          name: 'GatewayPayloadTiers'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: { blobTypes: ['blockBlob'], prefixMatch: ['gateway-audit-payload/'] }
            actions: {
              baseBlob: {
                tierToCold: { daysAfterCreationGreaterThan: payloadTierDays.coldAfterCreationDays }
                tierToArchive: {
                  daysAfterModificationGreaterThan: payloadTierDays.archiveAfterModificationDays
                  daysAfterLastTierChangeGreaterThan: payloadTierDays.archiveAfterTierChangeDays
                }
              }
            }
          }
        }
      ] : [])
    }
  }
  dependsOn: [payloadSupportContainers]
}

// Lock is an explicit storage action, not a writable ARM property. It is performed
// after compatibility checks by the common deployment workflow for production.
// 本文の保存先は Capture の初期化後、送信権限を付与する前に保護します。
resource immutabilityPolicies 'Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023-05-01' = [for (definition, i) in containerDefinitions: if (definition.name != 'gateway-audit-payload' && auditImmutabilityMode != 'Disabled' && manageAuditImmutabilityPolicies && !contains(map(retainedAuditImmutabilityPolicyIds, policyId => toLower(policyId)), toLower('${containers[i].id}/immutabilityPolicies/default'))) {
  parent: containers[i]
  name: 'default'
  properties: {
    immutabilityPeriodSinceCreationInDays: auditRetentionDays
    allowProtectedAppendWrites: true
  }
}]

// 監査保存先そのものへのアクセスも記録します。
resource storageLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = [for (account, i) in auditAccounts: {
  name: 'diag-${resourceStem}-${account.key}-blob'
  scope: blobServices[i]
  properties: diagnosticSettingProperties['blob-${account.key}']
  dependsOn: [workspace]
}]

// 検索監査はワークスペースに取り込み、KQLを除去した後だけ長期保存します。
resource workspaceAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (enableAuditCollection) {
  name: 'diag-${resourceStem}-law'
  scope: workspace
  properties: diagnosticSettingProperties['law']
  dependsOn: [accounts, immutabilityPolicies]
}

// 検索用テーブルの記録を監査 Storage へ継続転送。先に保存先が用意できてから有効にします。
resource auditExport 'Microsoft.OperationalInsights/workspaces/dataExports@2023-09-01' = if (enableAuditCollection) {
  parent: workspace
  name: 'export-${resourceStem}-audit'
  properties: {
    destination: { resourceId: accounts[0].id }
    tableNames: preserveAgentContentExport ? concat(exportTables, [archive.agentContentTable]) : exportTables
    enable: true
  }
  dependsOn: [containers, immutabilityPolicies, tables]
}

output monitoring object = {
  workspaceId: workspace.id
  workspaceName: workspace.name
  workspaceCustomerId: workspace.properties.customerId
  appInsightsId: appInsights.id
  appInsightsName: appInsights.name
  windowsDataCollectionRuleId: windowsCollection.id
  workspacePrivacyDataCollectionRuleId: workspacePrivacy.id
  auditExportName: 'export-${resourceStem}-audit'
  auditCollectionEnabled: enableAuditCollection
  appInsightsDailyCapConfiguration: 'Set-AzApplicationInsightsDailyCap and read back before operational acceptance'
}

var containerIds = [for (definition, i) in containerDefinitions: containers[i].id]
var policyIds = [for (definition, i) in containerDefinitions: '${containers[i].id}/immutabilityPolicies/default']

output additionalStorage array = [for (account, i) in foundryAuditCollectors: {
  key: account.key
  value: {
    id: accounts[i + 2].id
    name: accounts[i + 2].name
    blobServiceId: blobServices[i + 2].id
    blobEndpoint: accounts[i + 2].properties.primaryEndpoints.blob
    location: account.location
  }
}]

output storage object = {
  collectPlatform: {
    id: accounts[0].id
    name: accounts[0].name
    blobServiceId: blobServices[0].id
    blobEndpoint: accounts[0].properties.primaryEndpoints.blob
    location: auditAccounts[0].location
  }
  collectDocumentIntelligence: {
    id: accounts[1].id
    name: accounts[1].name
    blobServiceId: blobServices[1].id
    blobEndpoint: accounts[1].properties.primaryEndpoints.blob
    location: auditAccounts[1].location
  }
  collectorKeys: map(auditAccounts, account => account.key)
  immutabilityMode: auditImmutabilityMode
  retentionInDays: auditRetentionDays
  containerIds: payloadAuditEnabled ? concat(containerIds, [payloadSupportContainers[0].id]) : containerIds
  immutabilityPolicyIds: policyIds
  captureImmutabilityPolicyId: payloadAuditEnabled ? '${accounts[0].id}/blobServices/default/containers/gateway-audit-payload/immutabilityPolicies/default' : ''
}
