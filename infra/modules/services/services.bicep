// Key Vault、用途別の Foundry とプロジェクト、Document Intelligence、内部 APIM を作成します。
// サービス本体の作成と、通信・権限・API 公開は分離しています。公開準備中の API は拒否します。
// Key Vault と各 AI アカウントの通常データ通信は後続の Private Endpoint と Azure RBAC を使います。
// APIM の管理処理に必要な Key Vault の trusted services 例外だけを条件付きで許可します。

targetScope = 'resourceGroup'

@description('正式CLIが実状態を照合して生成した、同名の基盤診断設定の書込properties。')
param diagnosticSettingProperties object

@description('親モジュールで確定したサービス名の組。別モジュールでも同じ資源を参照するために使います。')
param names object
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('Foundry と Document Intelligence の配置リージョン。モデル提供状況と利用枠を事前確認します。')
param foundryLocation string = 'eastus2'
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object
@description('Azureリソースが属するテナントのID。Key Vaultのテナント設定に使用します。')
param tenantId string = subscription().tenantId
@description('内部 APIM 専用サブネットの ID。APIM はこの中にプライベート入口を持ちます。')
param apimSubnetId string
@description('ネットワーク用リソースグループで作成したAPIM管理用の固定公開IPのID。')
param apimManagementPublicIpId string
@description('APIM の API 提供者として表示する組織名。')
param publisherName string
@description('APIM の提供者連絡先メールアドレス。')
param publisherEmail string
@allowed(['Premium', 'Developer'])
@description('APIM の SKU。Premium は本番構成、Developer は SLA のない検証向け構成です。')
param apimSkuName string = 'Premium'
@minValue(1)
@maxValue(12)
@description('APIM の処理ユニット数。SKU と負荷に合わせて指定します。')
param apimCapacity int = 1
@description('azd が所有確認した実 APIM 名ごとの公開ドメイン設定。秘密証明書・観測した証明書情報や状態は含めず、利用者の公開 config では指定しません。')
param existingApimHostnameConfigurations object = {}
param existingApimCustomProperties object = {}
@allowed(['standard', 'premium'])
@description('Key Vault の SKU。秘密情報・証明書の格納先の機能と料金に影響します。')
param vaultSkuName string = 'standard'
@minValue(7)
@maxValue(90)
@description('削除済み Key Vault の保持日数。Azure の設定範囲は 7〜90 日です。')
param vaultRetentionDays int = 90
@description('Key Vault の完全削除保護を有効にするか。一度有効にすると保持期間中は無効化できません。')
param vaultPurgeProtection bool = true
@description('language 用 Foundry プロジェクトのテレメトリー送信先。')
param applicationInsightsResourceId string = ''
@secure()
@description('先に作成した Application Insights の実際の接続文字列。認証用 credential ではなく、Foundry 接続の必須 metadata に渡します。公開パラメーターへ転記しません。')
param applicationInsightsConnectionString string = ''
@description('新規配備するモデル名・版・SKU・容量。正式な初回構築では配備前に確認した最小値を使います。')
param modelDeployments array = []
@description('用途別 Foundry プロジェクトの表示名の共通部分。')
param projectDisplayName string = 'egakumi'
@description('用途別 Foundry プロジェクトの共通の説明。')
param projectDescription string = 'Shared project for model, agent, and tool capabilities.'

var vaultProperties = union({
  tenantId: tenantId
  sku: { family: 'A', name: vaultSkuName }
  enableRbacAuthorization: true
  enableSoftDelete: true
  softDeleteRetentionInDays: vaultRetentionDays
  enabledForDeployment: false
  enabledForDiskEncryption: false
  enabledForTemplateDeployment: false
  publicNetworkAccess: 'Disabled'
  accessPolicies: []
}, vaultPurgeProtection ? { enablePurgeProtection: true } : {})

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: names.keyVault
  location: location
  tags: tags
  properties: union(vaultProperties, { networkAcls: { defaultAction: 'Deny', bypass: 'None', ipRules: [], virtualNetworkRules: [] } })
}

// Named Value の管理プレーン取得だけに信頼済みサービスの例外を残します。
// https://learn.microsoft.com/azure/api-management/breaking-changes/trusted-service-connectivity-retirement-march-2026
resource apimVault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: names.apimVault
  location: location
  tags: tags
  properties: union(vaultProperties, { networkAcls: { defaultAction: 'Deny', bypass: 'AzureServices', ipRules: [], virtualNetworkRules: [] } })
}

// すべての AI アカウントで Entra 認証と Private Endpoint を使います。
var privateAiAccountProperties = {
  disableLocalAuth: true
  publicNetworkAccess: 'Disabled'
  networkAcls: { defaultAction: 'Deny', ipRules: [], virtualNetworkRules: [] }
  encryption: { keySource: 'Microsoft.CognitiveServices' }
}
var foundryAccountProperties = union(privateAiAccountProperties, {
  networkAcls: union(privateAiAccountProperties.networkAcls, { bypass: 'None' })
  allowProjectManagement: true
  restrictOutboundNetworkAccess: false
})

// 対話モデルとテキスト PII API を配置する Foundry アカウント。
resource foundryLanguage 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: names.foundryLanguage
  location: foundryLocation
  tags: tags
  kind: 'AIServices'
  identity: { type: 'SystemAssigned' }
  sku: { name: 'S0' }
  properties: union(foundryAccountProperties, { customSubDomainName: names.foundryLanguage })
}

// Azure Entra 認証で定義済みの文書解析 API を使うための単一サービスアカウント。
resource documentIntelligence 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: names.documentIntelligence
  location: foundryLocation
  tags: tags
  kind: 'FormRecognizer'
  sku: { name: 'S0' }
  properties: union(privateAiAccountProperties, { customSubDomainName: names.documentIntelligence })
}

// 対話用の初期プロジェクト。Agent 本体や個別業務のコードはここでは作成しません。
resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: foundryLanguage
  name: names.projects.language
  location: foundryLocation
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: { displayName: '${projectDisplayName} (language)', description: projectDescription }
}

// 新規モデルを順番に配備。正式手順の再実行では、事前検査で照合した既存配備を入力から除きます。
// 版は明示して、設定外の自動版上げを防ぎます。
@batchSize(1)
resource models 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for model in filter(modelDeployments, item => (item.?foundry ?? 'foundryLanguage') == 'foundryLanguage'): {
  parent: foundryLanguage
  name: model.name
  sku: { name: model.skuName, capacity: model.capacity }
  properties: {
    model: { format: model.modelFormat, name: model.modelName, version: model.modelVersion }
    versionUpgradeOption: model.versionUpgradeOption
  }
  dependsOn: [project]
}]

// 音声・クリエイティブ・検索と判定のモデルを、それぞれのアカウント内で順番に配備します。
var additionalFoundries = [
  { key: 'foundryAudio', suffix: 'audio' }
  { key: 'foundryCreative', suffix: 'creative' }
  { key: 'foundryWorkflow', suffix: 'workflow' }
]
module modelFoundries './model-foundry.bicep' = [for account in additionalFoundries: {
  name: 'foundry-${account.suffix}'
  params: {
    accountName: names[account.key]
    projectName: names.projects[account.suffix]
    projectDisplayName: '${projectDisplayName} (${account.suffix})'
    projectDescription: projectDescription
    location: foundryLocation
    tags: tags
    accountProperties: foundryAccountProperties
    modelDeployments: filter(modelDeployments, model => (model.?foundry ?? 'foundryLanguage') == account.key)
    auditProperties: diagnosticSettingProperties['foundry-${account.suffix}-logs']
    usageProperties: diagnosticSettingProperties['foundry-${account.suffix}-usage']
    projectAuditProperties: diagnosticSettingProperties['foundry-${account.suffix}-project-logs']
  }
}]

// Foundry プロジェクトに監視送信先を接続。AAD という汎用名ではなく、
// AppInsights category が要求する ProjectManagedIdentity を明示します。
// 送信先の ARM ID と接続文字列を metadata に登録します。接続文字列は認証用の
// credential ではなく送信先情報としても必須です。認証には Project MI を使います。
// 接続名はプロジェクトの ARM ID に基づき、別プロジェクトの接続名との重複を防ぎます。
// https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/foundry-autopilot-agent/infra/modules/project.bicep
resource appInsightsConnection 'Microsoft.CognitiveServices/accounts/projects/connections@2025-06-01' = if (!empty(applicationInsightsResourceId)) {
  parent: project
  name: 'appi-${uniqueString(project.id)}'
  properties: {
    category: 'AppInsights'
    // Azure の実 API と現行管理 SDK が受け付ける値。2025-06-01 の Bicep 型定義は未追随です。
    #disable-next-line BCP036
    authType: 'ProjectManagedIdentity'
    target: applicationInsightsResourceId
    useWorkspaceManagedIdentity: true
    metadata: {
      ApiType: 'Azure'
      ResourceId: applicationInsightsResourceId
      ApplicationInsightsConnectionString: applicationInsightsConnectionString
    }
    isSharedToAll: false
  }
  dependsOn: [models]
}

// 内部 VNet モードの APIM。公開 API は AppGW 側から受け、バックエンドには APIM 自身の MI で認証します。
resource apim 'Microsoft.ApiManagement/service@2024-05-01' = {
  name: names.apim
  location: location
  tags: tags
  // APIM の証明書・Named Value・モデルアクセスは APIM 自身の ID を使います。
  // KV firewall 有効時の UAMI 非対応を避けます。AppGW の証明書用 UAMI は別に維持します。
  // https://learn.microsoft.com/azure/api-management/api-management-howto-use-managed-service-identity
  identity: { type: 'SystemAssigned' }
  sku: { name: apimSkuName, capacity: apimCapacity }
  properties: {
    publisherName: publisherName
    publisherEmail: publisherEmail
    virtualNetworkType: 'Internal'
    virtualNetworkConfiguration: { subnetResourceId: apimSubnetId }
    publicIpAddressId: apimManagementPublicIpId
    publicNetworkAccess: 'Enabled'
    developerPortalStatus: 'Disabled'
    // 他用途の既存domainはowned GETから保持し、旧gRPC専用domainは後処理で照合して撤去します。
    // https://learn.microsoft.com/azure/azure-resource-manager/templates/deployment-modes#incremental-mode
    hostnameConfigurations: existingApimHostnameConfigurations[?names.apim] ?? []
    customProperties: union({
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Protocols.Ssl30': 'false'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Protocols.Tls10': 'false'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Protocols.Tls11': 'false'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Ssl30': 'false'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Tls10': 'false'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Tls11': 'false'
    }, existingApimCustomProperties[?names.apim] ?? {}, {
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2': 'false'
    })
  }
}

// Key Vault の監査ログを検索先と同一リージョンの監査保存先に出力します。
resource vaultLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: vault
  properties: diagnosticSettingProperties['vault-logs']
}
// Key Vault の性能値を Workspace に出力。監査操作ログとは別の診断設定です。
resource vaultMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-metrics'
  scope: vault
  properties: diagnosticSettingProperties['vault-metrics']
}
resource apimVaultLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: apimVault
  properties: diagnosticSettingProperties['apim-vault-logs']
}
resource apimVaultMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-metrics'
  scope: apimVault
  properties: diagnosticSettingProperties['apim-vault-metrics']
}
// Foundryの管理・推論メタデータをLAWとFoundry側リージョンの監査Storageへ送ります。
resource foundryAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: foundryLanguage
  properties: diagnosticSettingProperties['foundry-language-logs']
}
// モデルの利用量をLAWとFoundry側リージョンの監査Storageへ送ります。
resource foundryUsage 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-usage'
  scope: foundryLanguage
  properties: diagnosticSettingProperties['foundry-language-usage']
}
resource foundryProjectAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: project
  properties: diagnosticSettingProperties['foundry-language-project-logs']
}
resource documentAudit 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-audit'
  scope: documentIntelligence
  properties: diagnosticSettingProperties['document-audit']
}
resource documentMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-metrics'
  scope: documentIntelligence
  properties: diagnosticSettingProperties['document-metrics']
}
// WebSocket接続は直接保管します。HTTP／LLMの診断はLAWで変換してから保管します。
resource apimWebSocketLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (contains(diagnosticSettingProperties, 'apim-websocket')) {
  name: 'core-audit'
  scope: apim
  properties: diagnosticSettingProperties['apim-websocket']
}
resource apimLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-gateway-logs'
  scope: apim
  properties: diagnosticSettingProperties['apim-logs']
}
// APIM の性能・可用性の数値を監視先へ送ります。
resource apimMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'core-metrics'
  scope: apim
  properties: diagnosticSettingProperties['apim-metrics']
}

output serviceResourceIds object = {
  keyVault: vault.id
  apimVault: apimVault.id
  foundryLanguage: foundryLanguage.id
  foundryAudio: modelFoundries[0].outputs.id
  foundryCreative: modelFoundries[1].outputs.id
  foundryWorkflow: modelFoundries[2].outputs.id
  documentIntelligence: documentIntelligence.id
  project: project.id
  apim: apim.id
}
output principalIds object = { foundryLanguage: foundryLanguage.identity.principalId, project: project.identity.principalId, apim: apim.identity.principalId }
output foundryLanguageEndpoint string = 'https://${foundryLanguage.name}.services.ai.azure.com'
output foundryAudioEndpoint string = modelFoundries[0].outputs.endpoint
output foundryCreativeEndpoint string = modelFoundries[1].outputs.endpoint
output foundryWorkflowEndpoint string = modelFoundries[2].outputs.endpoint
output documentIntelligenceEndpoint string = 'https://${documentIntelligence.name}.cognitiveservices.azure.com'
output foundryLanguageOpenAiEndpoint string = 'https://${foundryLanguage.name}.openai.azure.com'
output projectEndpoint string = 'https://${foundryLanguage.name}.services.ai.azure.com/api/projects/${project.name}'
output foundryProjects object = {
  language: {
    id: project.id
    name: project.name
    endpoint: 'https://${foundryLanguage.name}.services.ai.azure.com/api/projects/${project.name}'
  }
  audio: modelFoundries[0].outputs.project
  creative: modelFoundries[1].outputs.project
  workflow: modelFoundries[2].outputs.project
}
output apimGatewayHost string = '${apim.name}.azure-api.net'
output apimPrivateIpAddresses array = apim.properties.privateIPAddresses
