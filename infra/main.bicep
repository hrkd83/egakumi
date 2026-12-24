// 基盤全体の組み立て順序を定義する入口です。azd のフックが検証済み設定を渡します。
// 最初に監視用の保存先を準備し、次にネットワーク・サービス・証明書・公開入口をつなぎます。
// Entra のアプリ登録や企業ハブ側の変更はこのファイルでは実行しません。
// 同じ製品名と環境名から同じリソース名を作り、azd down が所有する５個の RG を追跡できるようにします。

targetScope = 'subscription'

@description('params と config を結合・検証した公開設定。秘密情報は別の secure パラメーターから渡します。')
param configuration object
@description('証明書の定期確認と更新が正常に終わったときの通知先。')
@secure()
param certificateNotificationContact object
@description('日本語通知の専用設定。配信前の準備では標準メールを停止しません。')
@secure()
param notificationSettings object = {}
@allowed(['monitoring', 'core'])
@description('監視保存先の準備と共用基盤の配備を分ける内部パラメーター。どちらも azd up の中で実行します。')
param phase string = 'core'
@description('Windows管理VMの初期ローカル復旧用パスワード。通常の保守には本人のEntra認証を使います。')
@secure()
param managementAdminPassword string = ''
@description('Firewallの中間CAの参照とAppGW用公開ルート証明書。中間CAの秘密鍵は渡しません。')
@secure()
param firewallTlsInspection object = {}
@description('AppGW の HTTP 書き換え経路を APIM が見分ける共有値。利用者の認証トークンとは別です。')
@secure()
param l7IngressSecret string = ''
@description('Realtime セッションの所有者を示す署名付きチケットの鍵。利用者へ鍵自体は返しません。')
@secure()
param realtimeTicketKey string = ''
@description('Verified internal metadata for absent ingress keys. Existing generations are never written again.')
@secure()
param ingressSecretRegistration object = {}
@description('監査コンテナーの保存保護ポリシーをこの呼出しで管理するか。既存の Locked 保護を解除する指定ではありません。')
param manageAuditImmutabilityPolicies bool = true
@description('実状態を照合した既存 Locked 監査ポリシーの ID。追加コンテナーの配備時も既存の保持を変更しません。内部入力です。')
param retainedAuditImmutabilityPolicyIds array = []
@description('監視保存先だけを更新するときも、既に稼働中の監査出力を維持するか。')
param preserveAuditCollection bool = false
@description('稼働中の同じ監査Storage向け本文トレース転送を維持するか。正式CLIが確認する内部入力です。')
param preserveAgentContentExport bool = false
@description('正式CLIが同じ Application Insights の既存設定から確認したローカル認証の無効化状態。')
param appInsightsLocalAuthDisabled bool = false
@description('azd が実在と所有を確認した NSG 名。初回は空で、再 up 時の親 NSG の再 PUT を避けます。利用者向けの設定項目ではありません。')
param existingNetworkSecurityGroupNames array = []
@description('azd が同じ環境の実ルート表から確認した既存経路。再 up 時も後続段階の経路を保ち、公開 config では指定しません。')
param existingRouteTableRoutes object = {}
@description('azd が同じ環境の APIM から確認した、実 APIM 名ごとの公開ドメイン・証明書参照。再 up で postprovision の設定を消さないための内部入力です。')
param existingApimHostnameConfigurations object = {}
param existingApimCustomProperties object = {}
@description('azd が対象 CA の配置先を照合して確認した実在状態。初回だけ初期イメージで作成し、既存アプリの更新はアプリ配備工程が担当します。内部入力です。')
param existingPortalApp bool = false
@description('監視先から読み取った取り込み変換DCRの実ID。再配備時の関連付けを保持する内部入力です。')
param existingWorkspaceDataCollectionRuleResourceId string = ''
@description('正式CLIが所有・既存宛先・分類・転送範囲を照合して生成する基盤の診断設定プロパティ。内部入力です。')
param diagnosticSettingProperties object

// 名前は「種類-環境名-製品名」を基本に１か所で組み立てます。
// 値の切り捨てやランダムな接尾辞は付けません。世界で一意な名前が競合するときは、
// 環境名・製品名を見直し、Entra の登録予定 URI も構築前に同じ入力から計算します。
var product = configuration.productName
var environmentName = configuration.environmentName
var stem = '${environmentName}-${product}'
var location = configuration.location
var foundryLocations = configuration.foundryLocations
var documentIntelligenceLocation = configuration.documentIntelligenceLocation
var foundryAuditCollectors = configuration.?foundryAuditCollectors ?? []
var auditCollectorKeys = concat(['collectPlatform', 'collectDocumentIntelligence'], map(foundryAuditCollectors, collector => collector.key))
var commonTags = union(configuration.tags, { 'azd-product': product, 'azd-env-name': environmentName, deployment: 'bicep' })
var moduleTags = {
  id: union(commonTags, { module: 'id' })
  nw: union(commonTags, { module: 'nw' })
  monitor: union(commonTags, { module: 'monitor' })
  svc: union(commonTags, { module: 'svc' })
  maint: union(commonTags, { module: 'maint' })
}
var groupKinds = ['id', 'nw', 'monitor', 'svc', 'maint']
var deployCore = phase == 'core'
var capacityProfile = configuration.?capacityProfile ?? 'dev'
var payloadAuditEnabled = contains(configuration.network.subnetPrefixes, 'relay')
var eventHubCapacity = loadJsonContent('config/capacity/event-hubs.json').profiles[capacityProfile].auditEventHubs
var auditRelayCapacity = loadJsonContent('config/capacity/audit-relay.json').profiles[capacityProfile].auditRelay
var servicesConfig = configuration.services
var managementConfig = configuration.management
var monitoringConfig = configuration.monitoring
var notificationDigest = notificationSettings.?imageDigest ?? ''
var digestHex = ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9', 'a', 'b', 'c', 'd', 'e', 'f']
var notificationJobReady = startsWith(notificationDigest, 'sha256:') && length(notificationDigest) == 71 && empty(reduce(digestHex, skip(notificationDigest, 7), (rest, digit) => replace(rest, digit, '')))
var notificationPhase = empty(notificationSettings)
  ? ''
  : !contains(['prepare', 'link', 'job', 'probe', 'standby', 'live'], notificationSettings.?phase ?? '')
    ? fail('Choose a valid notification phase.')
    : contains(['job', 'probe', 'standby', 'live'], notificationSettings.phase) && !notificationJobReady
      ? fail('Supply a pinned image for the notification job.')
      : contains(['job', 'live'], notificationSettings.phase) && !(monitoringConfig.?enableLogAlerts ?? false)
        ? fail('Enable log monitoring for the notification job.')
        : notificationSettings.phase
var notificationSending = contains(['probe', 'standby', 'live'], notificationPhase)
var portalConfig = configuration.portal
var gatewayConfig = configuration.gateway
// 公開API配列は変更せず、基盤に必要な経路・本文形式だけを参照します。
var infrastructureApis = configuration.?infrastructureApiDefinitions ?? configuration.apiDefinitions
var realtimeEnabled = (gatewayConfig.?realtimeControlEnabled ?? false) || length(filter(configuration.apiDefinitions, api => length(filter(items(api.authorization.operationConstraints), entry => contains(['realtimeCreate', 'realtimeHangup'], entry.value.kind))) > 0)) > 0
// 文書ジョブとRealtimeは同じサーバー署名鍵を用途別の署名文脈で使用します。
var ownerTicketEnabled = realtimeEnabled || length(filter(infrastructureApis, api => length(filter(items(api.authorization.operationConstraints), entry => contains(['documentAnalysis', 'documentAnalysisStatus'], entry.value.kind))) > 0)) > 0
var certConfig = configuration.certificate
var certificateChallengeAliases = {
  '${gatewayConfig.publicHostName}': certConfig.azureDnsChallengeAliases.gateway
  '${portalConfig.publicHostName}': certConfig.azureDnsChallengeAliases.portal
}
var acmeDirectoryUrl = certConfig.directory == 'staging' ? 'https://acme-staging-v02.api.letsencrypt.org/directory' : 'https://acme-v02.api.letsencrypt.org/directory'
var certificateJobName = 'caj-${stem}-tls'
// Pythonの文書受付と同じ正本POST/binary契約だけに、容量と独立した専用WAFを維持します。
var documentUploadPaths = flatten(map(filter(infrastructureApis, api => (api.?name ?? '') == 'document-analysis-v1' && api.path == 'tools/documents/v1'), api => map(filter(api.operations, operation => operation.name == 'analyze_document' && operation.method == 'POST' && operation.urlTemplate == '/analyze' && api.authorization.operationConstraints[operation.name].kind == 'documentAnalysis' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'binary'), operation => '/${api.path}${operation.urlTemplate}')))
// 既存の署名付き2操作だけ、可変IDの位置をAppGW用patternへ写します。任意のtemplateは展開しません。
var signedOperationWafPaths = concat(
  flatten(map(filter(infrastructureApis, api => (api.?name ?? '') == 'document-analysis-v1' && api.path == 'tools/documents/v1'), api => map(filter(api.operations, operation => operation.name == 'get_document_operation' && operation.method == 'GET' && operation.urlTemplate == '/operations/{operationId}' && api.authorization.operationConstraints[operation.name].kind == 'documentAnalysisStatus' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'none'), operation => '/tools/documents/v1/operations/*'))),
  flatten(map(filter(infrastructureApis, api => (api.?name ?? '') == 'openai-realtime-control-v1' && api.path == 'models/openai-realtime/v1'), api => map(filter(api.operations, operation => operation.name == 'realtime-hangup' && operation.method == 'POST' && operation.urlTemplate == '/calls/{callId}/hangup' && api.authorization.operationConstraints[operation.name].kind == 'realtimeHangup' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'none'), operation => '/models/openai-realtime/v1/calls/*'))),
  flatten(map(filter(infrastructureApis, api => (api.?name ?? '') == 'openai-realtime-observer-v1' && api.path == 'models/openai-realtime/v1/observer' && (api.?apiType ?? 'http') == 'websocket' && contains(api.?websocket ?? {}, 'realtimeObserver')), api => map(filter(api.operations, operation => operation.name == 'invoke' && operation.method == 'GET' && operation.urlTemplate == '/' && api.authorization.operationConstraints[operation.name].kind == 'registeredOperation' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'none'), operation => '/models/openai-realtime/v1/observer/')))
)
// 配備名をモデル一覧で固定しないWAF経路は、承認した画像編集・文字起こしの2操作だけです。
// API名・公開prefix・操作名・method・template・kind・本文形式・パラメーターの一致で選びます。
// 任意のtemplateをwildcardへ変換せず、他の配備名付き操作は従来の有限生成を維持します。
// 正本catalogの小さい2署名だけを読取り、型定義全体をIaCへ重複して埋め込みません。
var deploymentOperationWafContracts = loadJsonContent('../apps/api-gateway/waf-input-contracts.json', '$.modelOperationWafRoutes')
var approvedDeploymentWafRoutes = filter(deploymentOperationWafContracts, contract => length(filter(infrastructureApis, api => (api.?name ?? '') == contract.api && api.path == contract.path && (api.?apiType ?? 'http') == contract.apiType && length(filter(api.operations, operation => operation.name == contract.operation && operation.method == contract.method && operation.urlTemplate == contract.urlTemplate && api.authorization.operationConstraints[operation.name].kind == contract.kind && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == contract.bodyFormat && (api.authorization.operationConstraints[operation.name].?parameter ?? '') == contract.parameter && string(api.authorization.operationConstraints[operation.name].?contentTypes ?? []) == string(contract.contentTypes))) > 0)) > 0)
var deploymentOperationWafPaths = map(approvedDeploymentWafRoutes, contract => contract.wafPath)
// 上の正式一致が成立した2操作はprefixへ置換し、モデル別の完全パスを重ねて生成しません。
var publishedHttpWafPaths = flatten(map(infrastructureApis, api => flatten(map(filter(api.operations, operation => !contains(operation.urlTemplate, '*') && '/${api.path}${operation.urlTemplate}' != '/models/openai-realtime/v1/observer/' && empty(filter(approvedDeploymentWafRoutes, contract => (api.?name ?? '') == contract.api && api.path == contract.path && operation.name == contract.operation))), operation => contains(operation.urlTemplate, '{deployment}') ? map(api.authorization.operationConstraints[operation.name].?allowedModels ?? [], model => '/${api.path}${replace(operation.urlTemplate, '{deployment}', model)}') : (!contains(operation.urlTemplate, '{') ? ['/${api.path}${operation.urlTemplate}'] : [])))))
// Raw本文の調整はAzure Speech正本のtts/stt契約だけ。その他のSSML APIへ広げません。
var speechRawBodyPaths = flatten(map(filter(infrastructureApis, api => (api.?name ?? '') == 'azure-speech-v1' && !contains(api.path, '*') && !contains(api.path, '{') && !contains(api.path, '?')), api => map(filter(api.operations, operation => operation.method == 'POST' && api.authorization.operationConstraints[operation.name].kind == 'registeredOperation' && length(api.authorization.operationConstraints[operation.name].?contentTypes ?? []) == 1 && ((operation.name == 'tts' && operation.urlTemplate == '/synthesize' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'text' && contains(api.authorization.operationConstraints[operation.name].contentTypes, 'application/ssml+xml')) || (operation.name == 'stt' && operation.urlTemplate == '/recognize' && (api.authorization.operationConstraints[operation.name].?bodyFormat ?? '') == 'binary' && contains(api.authorization.operationConstraints[operation.name].contentTypes, 'audio/wav')))), operation => '/${api.path}${operation.urlTemplate}')))
var serviceNames = {
  keyVault: 'kv-${stem}-app'
  apimVault: 'kv-${stem}-api'
  foundryLanguage: 'aif-${stem}-language'
  foundryAudio: 'aif-${stem}-audio'
  foundryCreative: 'aif-${stem}-creative'
  foundryWorkflow: 'aif-${stem}-workflow'
  documentIntelligence: 'di-${stem}'
  projects: {
    language: 'proj-${stem}-language'
    audio: 'proj-${stem}-audio'
    creative: 'proj-${stem}-creative'
    workflow: 'proj-${stem}-workflow'
  }
  apim: 'apim-${stem}-${configuration.services.apimInstanceId}'
}

// Every phase declares the same five groups for native azd down. Keep their
// symbols explicit: module-output references through an indexed RG collection
// can compile to copyIndex() outside an ARM resource loop.
// 共通 ID の RG。証明書参照用マネージド ID をまとめます。
resource idGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${stem}-id'
  location: location
  tags: moduleTags.id
}
// VNet・Firewall・AppGW・DNS・PE をまとめるネットワーク RG。
resource nwGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${stem}-nw'
  location: location
  tags: moduleTags.nw
}
// 監視・監査保存用 RG。保護済み保存先は後続の構築より先に準備します。
resource monitorGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${stem}-monitor'
  location: location
  tags: moduleTags.monitor
}
// APIM・Foundry・Key Vault・PortalのACR/CAE/CAをまとめるサービスRG。
resource svcGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${stem}-svc'
  location: location
  tags: moduleTags.svc
}
// Windows管理VMと一時Linuxワーカー と VM 内の保守処理をまとめる RG。実行層 VMSS は作りません。
resource maintGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${stem}-maint'
  location: location
  tags: moduleTags.maint
}

// 証明書参照用 ID を作成。Entra のアプリ登録とは独立して Azure 内で完結します。
module identity 'modules/certificates/public-tls-identity.bicep' = {
  name: '${stem}-identity'
  scope: idGroup
  params: { resourceStem: stem, location: location, tags: moduleTags.id }
}

// 監視準備の段階で通知専用 ID を作成し、コア構築の前にログ読み取り権限を付けます。
module certificateNotificationIdentities 'modules/monitoring/certificate-notification-identities.bicep' = {
  name: '${stem}-cert-notification-identities'
  scope: idGroup
  params: { resourceStem: stem, location: location, tags: moduleTags.id }
}

// 構築中の記録も保存できるよう、監視保存先と収集定義を最初に用意します。
module monitoring 'modules/monitoring/monitoring.bicep' = {
  name: '${stem}-monitoring'
  scope: monitorGroup
  params: {
    diagnosticSettingProperties: diagnosticSettingProperties
    productName: product
    environmentName: environmentName
    resourceStem: stem
    location: location
    documentIntelligenceLocation: documentIntelligenceLocation
    documentIntelligenceAuditStorageName: configuration.documentIntelligenceAuditStorageName
    foundryAuditCollectors: foundryAuditCollectors
    tags: moduleTags.monitor
    retentionInDays: monitoringConfig.retentionInDays
    certificateNotificationContact: certificateNotificationContact
    certificateNotificationPrincipalIds: certificateNotificationIdentities.outputs.principalIds
    workspaceDailyQuotaGb: monitoringConfig.workspaceDailyQuotaGb
    auditStorageSku: monitoringConfig.auditStorageSku
    auditImmutabilityMode: monitoringConfig.auditImmutabilityMode
    auditRetentionDays: monitoringConfig.auditRetentionDays
    auditPayloadTiers: monitoringConfig.?auditPayloadTiers ?? {}
    manageAuditImmutabilityPolicies: manageAuditImmutabilityPolicies
    retainedAuditImmutabilityPolicyIds: retainedAuditImmutabilityPolicyIds
    enableAuditCollection: deployCore || preserveAuditCollection
    preserveAgentContentExport: preserveAgentContentExport
    appInsightsLocalAuthDisabled: appInsightsLocalAuthDisabled
    payloadAuditEnabled: payloadAuditEnabled
    existingWorkspaceDataCollectionRuleResourceId: existingWorkspaceDataCollectionRuleResourceId
  }
}
var auditStorage = union(monitoring.outputs.storage, toObject(monitoring.outputs.additionalStorage, row => row.key, row => row.value))


// VNet と固定規則を作成し、APIM と管理 VM の初回起動前に外向き経路を用意します。
module network 'modules/network/network.bicep' = if (deployCore) {
  name: '${stem}-network'
  scope: nwGroup
  // The local loader validates product/environment length before ARM submission.
  params: {
    #disable-next-line BCP334
    resourcePrefix: stem
    location: location
    tags: moduleTags.nw
    config: configuration.network
    bastionEnabled: managementConfig.accessMode == 'bastion'
    bastionAllowedSourceCidrs: managementConfig.bastionAllowedSourceCidrs
    firewallTlsInspection: {
      managedIdentityResourceId: firewallTlsInspection.?managedIdentityResourceId ?? ''
      intermediateCaSecretId: firewallTlsInspection.?intermediateCaSecretId ?? ''
      intermediateCaName: firewallTlsInspection.?intermediateCaName ?? ''
      createPolicy: firewallTlsInspection.?createPolicy ?? false
    }
    generatedApimServiceFqdns: configuration.generatedApimServiceFqdns
    apimServiceName: serviceNames.apim
    gatewayPublicHostName: gatewayConfig.publicHostName
    portalPublicHostName: portalConfig.publicHostName
    existingNetworkSecurityGroupNames: existingNetworkSecurityGroupNames
    existingRouteTableRoutes: existingRouteTableRoutes
    diagnosticSettingProperties: diagnosticSettingProperties
  }
  dependsOn: [monitoring]
}



// FW 通過の証跡は、サービス構築の完了を待たず、FW と保護済み保存先が揃ったら収集します。
module firewallDiagnostics 'modules/monitoring/firewall-diagnostics.bicep' = if (deployCore) {
  name: '${stem}-firewall-diagnostics'
  scope: nwGroup
  params: {
    diagnosticSettingProperties: diagnosticSettingProperties
    firewallName: last(split(network!.outputs.firewallId, '/'))
    resourceStem: stem
  }
  dependsOn: [monitoring]
}

// 固定ネットワークの完成後にサービス本体を作成。実 IP の確定後に追加規則を設定します。
module services 'modules/services/services.bicep' = if (deployCore) {
  name: '${stem}-services'
  scope: svcGroup
  params: {
    diagnosticSettingProperties: diagnosticSettingProperties
    names: serviceNames
    location: location
    documentIntelligenceLocation: documentIntelligenceLocation
    foundryLocations: foundryLocations
    tags: moduleTags.svc
    tenantId: configuration.tenantId
    apimSubnetId: network!.outputs.subnetIds.apim
    apimManagementPublicIpId: network!.outputs.apimManagementPublicIpId
    publisherName: servicesConfig.publisherName
    publisherEmail: servicesConfig.publisherEmail
    apimSkuName: servicesConfig.apimSkuName
    apimCapacity: servicesConfig.apimCapacity
    existingApimHostnameConfigurations: existingApimHostnameConfigurations
    existingApimCustomProperties: existingApimCustomProperties
    vaultSkuName: servicesConfig.vaultSkuName
    vaultRetentionDays: servicesConfig.vaultRetentionDays
    vaultPurgeProtection: servicesConfig.vaultPurgeProtection
    projectDisplayName: servicesConfig.projectDisplayName
    projectDescription: servicesConfig.projectDescription
  }
}

// サービス作成後に Private Endpoint と DNS の対応付けを作ります。
module endpoints 'modules/network/services-private-endpoints.bicep' = if (deployCore) {
  name: '${stem}-private-endpoints'
  scope: nwGroup
  params: {
    resourcePrefix: stem
    location: location
    tags: moduleTags.nw
    privateEndpointSubnetId: network!.outputs.subnetIds.pep
    privateDnsZoneIds: network!.outputs.privateDnsZoneIds
    serviceResourceIds: services!.outputs.serviceResourceIds
  }
}

// プライベートな人用Windows管理VMを作成します。
module management 'modules/management/management.bicep' = if (deployCore) {
  name: '${stem}-management'
  scope: maintGroup
  params: {
    productName: product
    environmentName: environmentName
    resourceStem: stem
    location: location
    tags: moduleTags.maint
    subnetId: network!.outputs.subnetIds.management
    windowsDataCollectionRuleId: monitoring.outputs.monitoring.windowsDataCollectionRuleId
    vmSize: managementConfig.vmSize
    imageReference: managementConfig.imageReference
    diskControllerType: managementConfig.diskControllerType
    osDiskSizeGB: managementConfig.osDiskSizeGB
    osDiskSku: managementConfig.osDiskSku
    enableAcceleratedNetworking: managementConfig.enableAcceleratedNetworking
    encryptionAtHost: managementConfig.encryptionAtHost
    adminUsername: managementConfig.adminUsername
    adminPassword: managementAdminPassword
    patchAssessmentMode: managementConfig.patchAssessmentMode
    patchMode: managementConfig.patchMode
  }
}

// 監査Storage本体を再定義せず、構築済み保存先にBlob PEを常設します。
module auditPrivateEndpoints 'modules/monitoring/audit-storage-private-endpoints.bicep' = if (deployCore) {
  name: '${stem}-audit-private-endpoints'
  scope: nwGroup
  params: {
    resourcePrefix: stem
    location: location
    tags: moduleTags.nw
    pepSubnetId: network!.outputs.subnetIds.pep
    auditStorage: auditStorage
    foundryAuditCollectors: foundryAuditCollectors
  }
}
var auditEndpoints = deployCore ? union(auditPrivateEndpoints!.outputs.privateEndpoints, toObject(auditPrivateEndpoints!.outputs.additionalPrivateEndpoints, row => row.key, row => row.value)) : {}

module payloadIdentities 'modules/audit/identities.bicep' = if (deployCore && payloadAuditEnabled) {
  name: '${stem}-payload-identities'
  scope: idGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.id
  }
}

module payloadEnvironment 'modules/audit/environment.bicep' = if (deployCore && payloadAuditEnabled) {
  name: '${stem}-payload-environment'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    subnetId: network!.outputs.subnetIds.relay
    indexSubnetId: network!.outputs.subnetIds.index
    registryName: portalRegistry!.outputs.name
    identities: payloadIdentities!.outputs.identities
    diagnosticSettingProperties: diagnosticSettingProperties['audit-aca']
    indexDiagnosticSettingProperties: diagnosticSettingProperties['audit-index-aca']
  }
}

module payloadEventHubs 'modules/audit/event-hubs.bicep' = if (deployCore && payloadAuditEnabled) {
  name: '${stem}-payload-events'
  scope: monitorGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.monitor
    capacity: eventHubCapacity
    storageAccountName: monitoring.outputs.storage.collectPlatform.name
    relayPrincipalId: payloadEnvironment!.outputs.plan.relay.principalId
    indexPrincipalId: payloadEnvironment!.outputs.plan.indexer.principalId
    diagnosticSettingProperties: diagnosticSettingProperties['audit-event-hubs']
  }
}

module payloadEventHubEndpoint 'modules/network/audit-event-hub-private-endpoint.bicep' = if (deployCore && payloadAuditEnabled) {
  name: '${stem}-payload-event-pe'
  scope: nwGroup
  params: {
    resourcePrefix: stem
    location: location
    tags: moduleTags.nw
    pepSubnetId: network!.outputs.subnetIds.pep
    vnetId: network!.outputs.vnetId
    eventHubNamespaceId: payloadEventHubs!.outputs.namespaceId
  }
}

// 実 IP を使って NSG・UDR を仕上げ、AppGW → Firewall → APIM と PE 接続を許可します。
module networkBindings 'modules/network/network-bindings.bicep' = if (deployCore) {
  name: '${stem}-network-bindings'
  scope: nwGroup
  params: {
    resourcePrefix: stem
    tags: moduleTags.nw
    config: configuration.network
    vnetId: network!.outputs.vnetId
    subnetPrefixes: network!.outputs.subnetPrefixes
    nsgNames: network!.outputs.nsgNames
    routeTableNames: network!.outputs.routeTableNames
    firewallPolicyName: network!.outputs.firewallPolicyName
    firewallPrivateIp: network!.outputs.firewallPrivateIp
    firewallPublicIpAddress: network!.outputs.firewallPublicIpAddress
    appGatewayPublicIpAddress: network!.outputs.appGatewayPublicIpAddress
    apimPrivateIp: services!.outputs.apimPrivateIpAddresses[0]
    auditPrivateIp: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.staticIp : ''
    eventHubPrivateIps: payloadAuditEnabled ? payloadEventHubEndpoint!.outputs.privateIps : []
    apimGatewayFqdn: services!.outputs.apimGatewayHost
    foundryPrivateIps: endpoints!.outputs.foundryPrivateIps
    keyVaultPrivateIps: endpoints!.outputs.keyVaultPrivateIps
    apimKeyVaultPrivateIps: endpoints!.outputs.apimKeyVaultPrivateIps
    managementPrivateIp: management!.outputs.managementVm.privateIp
    rdpSourceCidrs: managementConfig.rdpSourceCidrs
    auditPlatformBlobPrivateIps: auditEndpoints.collectPlatform.privateIps
    auditFoundryBlobPrivateIps: union([], flatten(map(skip(auditCollectorKeys, 1), key => auditEndpoints[key].privateIps)))
  }
}

// 対向NSGの完了後にzone groupを作り、実Aレコードを読むまでDNSリンクを作りません。
module auditPrivateDns 'modules/monitoring/audit-storage-private-dns.bicep' = if (deployCore) {
  name: '${stem}-audit-private-dns'
  scope: nwGroup
  params: {
    tags: moduleTags.nw
    auditStorage: auditStorage
    privateEndpoints: auditEndpoints
    collectorKeys: auditCollectorKeys
  }
  dependsOn: [networkBindings]
}
var auditDnsAddresses = deployCore ? map(auditCollectorKeys, key => {
  endpoints: auditEndpoints[key].privateIps
  records: auditPrivateDns!.outputs.recordPrivateIps[key]
}) : []
var auditDnsChecks = deployCore ? map(auditDnsAddresses, address => length(address.endpoints) > 0 && length(address.records) == length(address.endpoints) && length(intersection(address.records, address.endpoints)) == length(address.endpoints)) : [false]
var auditDnsReady = empty(filter(auditDnsChecks, ready => !ready))
module auditPrivateDnsLink 'modules/monitoring/audit-storage-private-dns-link.bicep' = if (deployCore) {
  name: '${stem}-audit-private-dns-link'
  scope: nwGroup
  params: {
    resourcePrefix: stem
    tags: moduleTags.nw
    vnetId: network!.outputs.vnetId
    privateDnsZoneId: auditPrivateDns!.outputs.privateDnsZoneId
    // ARM validates the allowed true value after the real DNS reads resolve.
    dnsRecordsValidated: any(auditDnsReady)
  }
}

// ロールを定義し、対象資源での担当者への割当は保守時に行います。
module managementMaintenanceRoles 'modules/management/management-maintenance-roles.bicep' = if (deployCore) {
  name: '${stem}-management-maintenance-roles'
  params: { resourceStem: stem }
}
// 内部通信の準備後に、サービス ID へ用途別 Azure RBAC を付与します。
module serviceBindings 'modules/services/service-bindings.bicep' = if (deployCore) {
  name: '${stem}-service-bindings'
  scope: svcGroup
  params: {
    names: serviceNames
    principalIds: union(services!.outputs.principalIds, { piiBroker: credentialRuntimeIdentity!.outputs.identity.principalId })
    speechEnabled: servicesConfig.?speechEnabled ?? false
    grantApimFoundryModelsAccess: servicesConfig.?grantApimFoundryModelsAccess ?? false
  }
  dependsOn: [networkBindings]
}


// Coreは空DB、DBごとのスキーマID、接続回収IDを管理します。
module credentialIdentities 'modules/services/shared-sql-identity.bicep' = if (deployCore) {
  name: '${stem}-credential-identities'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}
module credentialRuntimeIdentity '../apps/credential-broker/deploy/identity.bicep' = if (deployCore) {
  name: '${stem}-gateway-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}
module credentialManagerRoles 'modules/services/credential-manager-roles.bicep' = if (deployCore) {
  name: '${stem}-credential-manager-roles'
  params: { stem: stem, serviceGroupId: svcGroup.id }
}
module credentialSql 'modules/services/shared-sql.bicep' = if (deployCore) {
  name: '${stem}-credential-sql'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    tenantId: configuration.tenantId
    administration: configuration.sqlAdministration
    brokerDatabaseSettings: configuration.credentialBroker
    portalDatabaseSettings: configuration.portalAuthentication
    diagnosticSettingProperties: diagnosticSettingProperties
  }
  dependsOn: [monitoring]
}
// WindowsイベントログとAzureホスト時刻同期を確認します。
module auditConfiguration 'modules/management/management-audit.bicep' = if (deployCore) {
  name: '${stem}-management-audit'
  scope: maintGroup
  params: {
    vmName: management!.outputs.managementVm.name
    adminUsername: managementConfig.adminUsername
    location: location
    tags: moduleTags.maint
  }
  dependsOn: [networkBindings]
}

// 公開TLSは基盤構築の後段で起動する専用Jobが扱います。
module certificateJobIdentities 'modules/certificates/certificate-identities.bicep' = if (deployCore) {
  name: '${stem}-certificate-job-identities'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}

resource dnsJobIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = if (deployCore) {
  scope: resourceGroup(split(certConfig.azureDnsManagedIdentityResourceId, '/')[2], split(certConfig.azureDnsManagedIdentityResourceId, '/')[4])
  name: last(split(certConfig.azureDnsManagedIdentityResourceId, '/'))
}

// 入口の共有値は証明書用VaultとJobへ渡しません。
module ingressValues 'modules/ingress/ingress-values.bicep' = if (deployCore) {
  name: '${stem}-ingress-values'
  scope: svcGroup
  params: {
    tags: moduleTags.svc
    vaultName: serviceNames.apimVault
    ownerTicketEnabled: ownerTicketEnabled
    registration: ingressSecretRegistration
    l7IngressSecret: l7IngressSecret
    realtimeTicketKey: realtimeTicketKey
  }
  dependsOn: [services]
}

// Portal用IDはID用RG、レジストリと実行基盤はサービスRGに配置します。
module portalPullIdentity 'modules/container-apps/portal-identity.bicep' = if (deployCore) {
  name: '${stem}-portal-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}

// Entraアプリへ登録するフェデレーション用IDをアプリごとに用意します。
module portalAuthIdentity '../apps/portal/deploy/auth-identity.bicep' = if (deployCore) {
  name: '${stem}-portal-auth-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}
module graphOboIdentity 'modules/container-apps/graph-obo-identity.bicep' = if (deployCore) {
  name: '${stem}-graph-obo-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}
module credentialOidcIdentity 'modules/container-apps/credential-oidc-identity.bicep' = if (deployCore) {
  name: '${stem}-credential-oidc-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id }
}
module portalApiAuthIdentity '../apps/portal/deploy/auth-identity.bicep' = if (deployCore) {
  name: '${stem}-portal-api-auth-identity'
  scope: idGroup
  params: { stem: stem, location: location, tags: moduleTags.id, purpose: 'portal-api-auth' }
}
module portalRegistry 'modules/container-apps/portal-registry.bicep' = if (deployCore) {
  name: '${stem}-portal-registry'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    pullIdentityId: portalPullIdentity!.outputs.id
    pullIdentityPrincipalId: portalPullIdentity!.outputs.principalId
    diagnosticSettingProperties: diagnosticSettingProperties
  }
  dependsOn: [monitoring]
}

// PE・Private DNS・NSG・Firewall規則を準備してから、CAEを起動します。
module portalNetwork 'modules/network/portal-network.bicep' = if (deployCore) {
  name: '${stem}-portal-network'
  scope: nwGroup
  dependsOn: [networkBindings]
  params: {
    stem: stem
    location: location
    tags: moduleTags.nw
    registryId: portalRegistry!.outputs.id
    vnetId: network!.outputs.vnetId
    pepSubnetId: network!.outputs.subnetIds.pep
    buildPrefix: network!.outputs.subnetPrefixes.build
    buildNsgName: network!.outputs.nsgNames.build
    portalNsgName: network!.outputs.nsgNames.portal
    portalPrefix: network!.outputs.subnetPrefixes.portal
    brokerNsgName: network!.outputs.nsgNames.broker
    brokerPrefix: network!.outputs.subnetPrefixes.broker
    auditPrefix: payloadAuditEnabled ? network!.outputs.subnetPrefixes.relay : ''
    auditNsgName: payloadAuditEnabled ? network!.outputs.nsgNames.relay : ''
    auditIndexPrefix: payloadAuditEnabled ? network!.outputs.subnetPrefixes.index : ''
    auditIndexNsgName: payloadAuditEnabled ? network!.outputs.nsgNames.index : ''
    firewallPolicyName: network!.outputs.firewallPolicyName
    pepNsgName: network!.outputs.nsgNames.pep
  }
}

module portal 'modules/container-apps/portal-platform.bicep' = if (deployCore) {
  name: '${stem}-portal'
  scope: svcGroup
  dependsOn: [monitoring, portalNetwork]
  params: {
    diagnosticSettingProperties: diagnosticSettingProperties
    existingPortalApp: existingPortalApp
    stem: stem
    location: location
    tags: moduleTags.svc
    subnetId: network!.outputs.subnetIds.portal
    registryName: portalRegistry!.outputs.name
    pullIdentityId: portalPullIdentity!.outputs.id
  }
}

module brokerEnvironment 'modules/container-apps/broker-platform.bicep' = if (deployCore) {
  name: '${stem}-broker-platform'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    subnetId: network!.outputs.subnetIds.broker
    diagnosticSettingProperties: diagnosticSettingProperties.?broker ?? diagnosticSettingProperties
  }
  dependsOn: [monitoring, portalNetwork]
}

module brokerDns 'modules/container-apps/container-app-private-dns.bicep' = if (deployCore) {
  name: '${stem}-broker-dns'
  scope: nwGroup
  params: {
    stem: '${stem}-broker'
    defaultDomain: brokerEnvironment!.outputs.platform.defaultDomain
    staticIp: brokerEnvironment!.outputs.platform.privateIp
    vnetId: network!.outputs.vnetId
    tags: moduleTags.nw
  }
}

module portalNetworkBindings 'modules/network/portal-network-bindings.bicep' = if (deployCore) {
  name: '${stem}-portal-network-bindings'
  scope: nwGroup
  dependsOn: [firewallDiagnostics]
  params: {
    stem: stem
    defaultDomain: portal!.outputs.defaultDomain
    staticIp: portal!.outputs.staticIp
    vnetId: network!.outputs.vnetId
    tags: moduleTags.nw
    agwRouteTableName: network!.outputs.routeTableNames.agw
    agwNsgName: network!.outputs.nsgNames.agw
    agwPrefix: network!.outputs.subnetPrefixes.agw
    firewallIp: network!.outputs.firewallPrivateIp
    firewallPolicyName: network!.outputs.firewallPolicyName
    apimGatewayFqdn: services!.outputs.apimGatewayHost
    portalBackendHost: portal!.outputs.backendHost
    auditBackendHost: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.backendHost : ''
    auditDefaultDomain: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.defaultDomain : ''
    auditStaticIp: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.staticIp : ''
  }
}

module certificateStorage 'modules/certificates/certificate-storage.bicep' = if (deployCore) {
  name: '${stem}-certificate-storage'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    tenantId: configuration.tenantId
    vaultSkuName: servicesConfig.vaultSkuName
    vaultRetentionDays: servicesConfig.vaultRetentionDays
    vaultPurgeProtection: servicesConfig.vaultPurgeProtection
    registryName: portalRegistry!.outputs.name
    pullPrincipalId: certificateJobIdentities!.outputs.pull.principalId
    tlsPrincipalId: certificateJobIdentities!.outputs.tls.principalId
    diagnosticSettingProperties: diagnosticSettingProperties
  }
  dependsOn: [services]
}
module certificateNetwork 'modules/certificates/certificate-network.bicep' = if (deployCore) {
  name: '${stem}-certificate-network'
  scope: nwGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.nw
    subnetIds: network!.outputs.subnetIds
    subnetPrefixes: network!.outputs.subnetPrefixes
    nsgNames: network!.outputs.nsgNames
    firewallPolicyName: network!.outputs.firewallPolicyName
    registryPrivateIps: portalNetwork!.outputs.registryPrivateIps
    tlsVaultId: certificateStorage!.outputs.vaultId
    storageAccountId: certificateStorage!.outputs.storageAccountId
    vaultPrivateDnsZoneId: network!.outputs.privateDnsZoneIds.keyVault
    blobPrivateDnsZoneId: auditPrivateDns!.outputs.privateDnsZoneId
    acmeIssuerHost: split(acmeDirectoryUrl, '/')[2]
    // 配信切替前のジョブでも、Gateway・Portal が実際に返す公開証明書を照合する。
    notificationMonitoringGroup: notificationSending ? monitorGroup.name : ''
    notificationTlsHosts: !empty(notificationPhase) ? [gatewayConfig.publicHostName, portalConfig.publicHostName] : []
  }
  dependsOn: [portalNetworkBindings, credentialNetwork, auditPrivateDnsLink]
}
module certificateEnvironment 'modules/certificates/certificate-environment.bicep' = if (deployCore) {
  name: '${stem}-certificate-environment'
  scope: svcGroup
  params: { stem: stem, location: location, tags: moduleTags.svc, subnetId: network!.outputs.subnetIds.acme, diagnosticSettingProperties: diagnosticSettingProperties }
  dependsOn: [certificateNetwork]
}

module piiReceipts 'modules/services/pii-receipts.bicep' = if (deployCore) {
  name: '${stem}-pii-receipts'
  scope: svcGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.svc
    runtimePrincipalId: credentialRuntimeIdentity!.outputs.identity.principalId
    languageAccountName: serviceNames.foundryLanguage
  }
  dependsOn: [services]
}
module piiEndpoint 'modules/network/pii-receipts-endpoint.bicep' = if (deployCore) {
  name: '${stem}-pii-endpoint'
  scope: nwGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.nw
    accountId: piiReceipts!.outputs.id
    vnetId: network!.outputs.vnetId
    subnetId: network!.outputs.subnetIds.pep
  }
}
module credentialNetwork 'modules/network/credential-broker-network.bicep' = if (deployCore) {
  name: '${stem}-credential-network'
  scope: nwGroup
  params: {
    stem: stem
    location: location
    tags: moduleTags.nw
    sqlServerId: credentialSql!.outputs.id
    vnetId: network!.outputs.vnetId
    pepSubnetId: network!.outputs.subnetIds.pep
    pepNsgName: network!.outputs.nsgNames.pep
    portalPrefix: network!.outputs.subnetPrefixes.portal
    apimPrefix: network!.outputs.subnetPrefixes.apim
    apimNsgName: network!.outputs.nsgNames.apim
    brokerPrivateIp: brokerEnvironment!.outputs.platform.privateIp
    piiReceiptPrivateIps: piiEndpoint!.outputs.privateIps
    languagePrivateIps: endpoints!.outputs.languagePrivateIps
    firewallPolicyName: network!.outputs.firewallPolicyName
    portalNsgName: network!.outputs.nsgNames.portal
    brokerNsgName: network!.outputs.nsgNames.broker
    brokerPrefix: network!.outputs.subnetPrefixes.broker
    managementNsgName: network!.outputs.nsgNames.management
    managementPrivateIp: management!.outputs.managementVm.privateIp
  }
  dependsOn: [portalNetworkBindings, brokerDns]
}

// 基盤構築で作成した対象を渡します。アプリ配備は後段で作成したJobを追加します。
var managementClientInventory = deployCore ? {
  schemaVersion: 1
  subscriptionId: subscription().subscriptionId
  tenantId: configuration.tenantId
  managementVmId: management!.outputs.managementVm.id
  managementPrincipalId: management!.outputs.managementVm.principalId
  applications: [portal!.outputs.platform.applicationId]
  jobs: []
  sqlDatabases: [
    { alias: 'credentials', id: credentialSql!.outputs.brokerDatabase.id }
    { alias: 'portal', id: credentialSql!.outputs.portalDatabase.id }
  ]
  environments: [portal!.outputs.platform.environmentId, brokerEnvironment!.outputs.platform.environmentId]
  workspace: { id: monitoring.outputs.monitoring.workspaceId, customerId: monitoring.outputs.monitoring.workspaceCustomerId }
  auditStorage: map(auditCollectorKeys, collector => {
    id: auditStorage[collector].id
    containers: map(filter(auditStorage.containerIds, id => startsWith(toLower(id), '${toLower(auditStorage[collector].id)}/')), id => last(split(id, '/')))
  })
} : {}
// The native infrastructure deployment produces nonsecret plans. Verified Job completion gates
// public-ingress.bicep in postprovision; an ARM Job PUT is not a successful run.
var useIngressSecrets = true
var certificateSecretUri = deployCore ? 'https://${certificateStorage!.outputs.vaultName}${environment().suffixes.keyvaultDns}/secrets/${certConfig.certificateName}/' : ''
var gatewayPlan = {
  networkResourceGroup: nwGroup.name
  vaultResourceGroup: svcGroup.name
  certificateName: certConfig.certificateName
  diagnosticSettingProperties: diagnosticSettingProperties
  productName: product
  environmentName: environmentName
  resourceStem: stem
  wafPolicyIdentifier: configuration.services.apimInstanceId
  location: location
  tags: moduleTags.nw
  portalHostName: portalConfig.publicHostName
  publicHostName: gatewayConfig.publicHostName
  skuName: gatewayConfig.skuName
  autoscaleMinCapacity: gatewayConfig.autoscaleMinCapacity
  autoscaleMaxCapacity: gatewayConfig.autoscaleMaxCapacity
  zones: gatewayConfig.zones
  wafMode: gatewayConfig.wafMode
  wafMaxRequestBodySizeInKb: gatewayConfig.?wafMaxRequestBodySizeInKb ?? 128
  wafRequestBodyInspectLimitInKb: gatewayConfig.?wafRequestBodyInspectLimitInKb ?? 128
  wafFileUploadLimitInMb: gatewayConfig.?wafFileUploadLimitInMb ?? 100
  wafCustomRules: gatewayConfig.?wafCustomRules ?? []
  wafExclusions: gatewayConfig.?wafExclusions ?? []
  publishedApiPaths: concat(publishedHttpWafPaths, deploymentOperationWafPaths, map(filter(infrastructureApis, api => contains(api, 'mcp')), api => '/${api.mcp.path}/mcp'), signedOperationWafPaths)
  documentUploadPaths: documentUploadPaths
  speechRawBodyPaths: speechRawBodyPaths
  backendRequestTimeoutSeconds: gatewayConfig.backendRequestTimeoutSeconds
}
output gatewayPlan object = deployCore ? union(gatewayPlan, {
  certificateVaultName: certificateStorage!.outputs.vaultName
  certificateReaderPrincipalId: identity.outputs.principalId
  subnetId: network!.outputs.subnetIds.agw
  publicIpId: network!.outputs.appGatewayPublicIpId
  publicIpAddress: network!.outputs.appGatewayPublicIpAddress
  apimPrivateIp: services!.outputs.apimPrivateIpAddresses[0]
  portalBackendIp: portal!.outputs.staticIp
  portalBackendHost: portal!.outputs.backendHost
  apimHostName: services!.outputs.apimGatewayHost
  auditBackendIp: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.staticIp : ''
  auditBackendHost: payloadAuditEnabled ? payloadEnvironment!.outputs.plan.backendHost : ''
  keyVaultCertificateSecretId: certificateSecretUri
  certificateIdentityId: identity.outputs.id
}) : {}
// Firewall CA は別の配備段階で起動される。runtime.bicep と同じ ACA ジョブの長さ制約を適用する。
var notificationCaJobs = map(['scheduler', 'issuer', 'applier'], kind => length('caj-${stem}-ca-${kind}') <= 31 ? 'caj-${stem}-ca-${kind}' : 'caj-${stem}-${kind}')
// 第05章はドメイン準備まで。第08章の通知ジョブや試験資源を全体再配備で作り直さない。
module notificationDomain 'modules/monitoring/notification-email.bicep' = if (deployCore && notificationPhase == 'prepare') {
  name: '${stem}-notification-domain'
  scope: monitorGroup
  params: {
    emailServiceName: 'email-${stem}-${uniqueString(subscription().id, stem, 'notification')}'
    dataLocation: notificationSettings.dataLocation
    domainName: notificationSettings.domainName
    tags: moduleTags.monitor
  }
}

// 第08章へ引き渡す共用基盤の出力。宛先・送信元設定・秘密は含めない。
output notificationPlan object = deployCore && !empty(notificationPhase) ? {
  stem: stem
  location: location
  tags: moduleTags.monitor
  profile: capacityProfile
  senderSubnetId: network!.outputs.subnetIds.mail
  mailPrefix: network!.outputs.subnetPrefixes.mail
  firewallPolicyName: network!.outputs.firewallPolicyName
  serviceGroupName: svcGroup.name
  environmentId: certificateEnvironment!.outputs.id
  registryServer: portalRegistry!.outputs.server
  registryName: portalRegistry!.outputs.name
  networkGroupName: nwGroup.name
  storageAccountName: certificateStorage!.outputs.storageAccountName
  targets: union({
    gateway: resourceId(subscription().subscriptionId, nwGroup.name, 'Microsoft.Network/applicationGateways', 'agw-${stem}')
    gatewayPublicHost: gatewayConfig.publicHostName
    portalPublicHost: portalConfig.publicHostName
    firewall: network!.outputs.firewallId
    apim: services!.outputs.serviceResourceIds.apim
    apimPremium: servicesConfig.apimSkuName == 'Premium'
    appi: monitoring.outputs.monitoring.appInsightsId
    workspace: monitoring.outputs.monitoring.workspaceId
    auditPlatform: auditStorage.collectPlatform.id
    auditDocument: auditStorage.collectDocumentIntelligence.id
    auditFoundry: map(monitoring.outputs.additionalStorage, entry => entry.value.id)
    certificateEnvironment: certificateEnvironment!.outputs.id
    certificateJobName: certificateJobName
    regions: union([location, documentIntelligenceLocation], map(foundryAuditCollectors, entry => entry.location))
    resourceGroups: [idGroup.id, nwGroup.id, monitorGroup.id, svcGroup.id, maintGroup.id]
  }, contains(configuration.network.subnetPrefixes, 'inspection') ? {
    firewallEnvironment: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.App/managedEnvironments', 'cae-${stem}-firewall-ca')
    firewallJobs: notificationCaJobs
  } : {}, payloadAuditEnabled ? {
    payloadEnvironment: payloadEnvironment!.outputs.plan.environmentId
    payloadAppName: payloadEnvironment!.outputs.plan.appName
    payloadIndexEnvironment: payloadEnvironment!.outputs.plan.indexEnvironmentId
    payloadIndexJobName: payloadEnvironment!.outputs.plan.jobName
    payloadEventHub: payloadEventHubs!.outputs.namespaceId
  } : {})
} : {}

module certificateNotifications 'modules/monitoring/certificate-notifications.bicep' = if (deployCore) {
  name: '${stem}-tls-notifications'
  scope: monitorGroup
  params: {
    location: location
    resourceStem: stem
    tags: moduleTags.monitor
    workspaceName: monitoring.outputs.monitoring.workspaceName
    actionGroupId: monitoring.outputs.certificateNotificationActionGroupId
    notificationIdentityId: certificateNotificationIdentities.outputs.tlsAlertIdentityId
    notificationLive: notificationPhase == 'live'
    certificateType: 'public-tls'
    environmentResourceId: certificateEnvironment!.outputs.id
    workerContainerName: 'certificate-worker'
    jobResults: {
      '${certificateJobName}': ['tls-check-confirmed', 'tls-version-published']
    }
  }
  dependsOn: [notificationDomain]
}

output ingressMonitoringPlan object = deployCore ? {
  notificationLive: notificationPhase == 'live'
  resourceGroup: monitorGroup.name
  resourceStem: stem
  location: location
  tags: moduleTags.monitor
  monitoring: monitoring.outputs.monitoring
  storage: auditStorage
  apimId: services!.outputs.serviceResourceIds.apim
  firewallId: network!.outputs.firewallId
  networkResourceIds: network!.outputs.monitoredResourceIds
  resourceGroupIds: [idGroup.id, nwGroup.id, monitorGroup.id, svcGroup.id, maintGroup.id]
  enableLogAlerts: monitoringConfig.enableLogAlerts
  apimSkuName: servicesConfig.apimSkuName
  appInsightsIngestionWarningGb: monitoringConfig.appInsightsIngestionWarningGb
  telemetryPublisherPrincipalIds: [services!.outputs.principalIds.project]
  payloadAuditMonitoring: payloadAuditEnabled ? {
    environmentId: payloadEnvironment!.outputs.plan.environmentId
    appName: payloadEnvironment!.outputs.plan.appName
    indexEnvironmentId: payloadEnvironment!.outputs.plan.indexEnvironmentId
    indexJobName: payloadEnvironment!.outputs.plan.jobName
    eventHubNamespaceId: payloadEventHubs!.outputs.namespaceId
  } : {}
  certificateMonitoring: {
    environmentId: certificateEnvironment!.outputs.id
    jobName: certificateJobName
    checkEveryHours: certConfig.checkEveryHours
  }
} : {}
output payloadAuditBootstrap object = deployCore && payloadAuditEnabled ? {
  resourceGroup: svcGroup.name
  registryId: portalRegistry!.outputs.id
  registryName: portalRegistry!.outputs.name
  registryServer: portalRegistry!.outputs.server
  eventHubNamespaceId: payloadEventHubs!.outputs.namespaceId
  eventHubId: payloadEventHubs!.outputs.eventHubId
  relaySenderRoleAssignmentId: payloadEventHubs!.outputs.relaySenderRoleAssignmentId
  captureIdentityId: payloadEventHubs!.outputs.captureIdentityId
  capturePrincipalId: payloadEventHubs!.outputs.capturePrincipalId
  captureWriteRoleAssignmentId: payloadEventHubs!.outputs.captureWriteRoleAssignmentId
  archiveContainerId: payloadEventHubs!.outputs.archiveContainerId
  captureStorageAccountName: monitoring.outputs.storage.collectPlatform.name
  eventHubCapacity: eventHubCapacity
  plan: union(payloadEnvironment!.outputs.plan, {
    location: location
    tags: moduleTags.svc
    capacity: auditRelayCapacity
    registryServer: portalRegistry!.outputs.server
    eventHubNamespace: payloadEventHubs!.outputs.namespaceName
    eventHubHost: payloadEventHubs!.outputs.namespaceHost
    eventHubName: payloadEventHubs!.outputs.name
    replayDays: eventHubCapacity.retentionDays
    storageUrl: monitoring.outputs.storage.collectPlatform.blobEndpoint
    apimGatewayHost: services!.outputs.apimGatewayHost
  })
} : {}
output certificateBootstrap object = deployCore ? {
  resourceGroup: svcGroup.name
  location: location
  environmentId: certificateEnvironment!.outputs.id
  environmentName: certificateEnvironment!.outputs.name
  subnetId: network!.outputs.subnetIds.acme
  registryId: portalRegistry!.outputs.id
  registryName: portalRegistry!.outputs.name
  registryServer: portalRegistry!.outputs.server
  registryPrivateIps: portalNetwork!.outputs.registryPrivateIps
  storageAccountId: certificateStorage!.outputs.storageAccountId
  storageAccountName: certificateStorage!.outputs.storageAccountName
  storageUrl: certificateStorage!.outputs.storageUrl
  receiptContainerName: certificateStorage!.outputs.receiptContainerName
  certificateVaultId: certificateStorage!.outputs.vaultId
  certificateVaultName: certificateStorage!.outputs.vaultName
  certificateSecretUri: certificateSecretUri
  jobName: certificateJobName
  jobPlan: {
    location: location
    tags: moduleTags.svc
    environmentId: certificateEnvironment!.outputs.id
    registryServer: portalRegistry!.outputs.server
    jobName: certificateJobName
    pullIdentityId: certificateJobIdentities!.outputs.pull.id
    tlsIdentity: certificateJobIdentities!.outputs.tls
    dnsIdentityId: dnsJobIdentity!.id
    dnsClientId: dnsJobIdentity!.properties.clientId
    storageUrl: certificateStorage!.outputs.storageUrl
    receiptContainerName: certificateStorage!.outputs.receiptContainerName
    tlsConfig: {
      mode: certConfig.mode
      hostname: gatewayConfig.publicHostName
      hostnames: certConfig.domainNames
      requiredHostnames: [gatewayConfig.publicHostName, portalConfig.publicHostName]
      keyVaultName: certificateStorage!.outputs.vaultName
      certificateName: certConfig.certificateName
      dnsPlugin: certConfig.plugin
      azureDnsSubscriptionId: certConfig.azureDnsSubscriptionId
      azureDnsValidationZoneResourceId: certConfig.azureDnsValidationZoneResourceId
      azureDnsChallengeAliases: certificateChallengeAliases
      azureDnsManagedIdentityResourceId: dnsJobIdentity!.id
      moduleVersion: certConfig.moduleVersion
      directoryUrl: acmeDirectoryUrl
      renewBeforeDays: certConfig.renewBeforeDays
      renewIntervalHours: certConfig.checkEveryHours
      dnsSleepSeconds: certConfig.dnsSleepSeconds
      validationTimeoutSeconds: certConfig.validationTimeoutSeconds
      minimumValidDays: certConfig.minimumValidDays
    }
  }
} : {}

// API・認証ポリシー・名前付きの値・CM・BrokerはGateway配備工程が所有します。

// RG の外にある管理操作履歴も、今回の監査保存先へ接続します。
module subscriptionMonitoring 'modules/monitoring/monitoring-subscription.bicep' = if (deployCore) {
  name: '${stem}-subscription-monitoring'
  params: {
    diagnosticSettingProperties: diagnosticSettingProperties
    resourceStem: stem
  }
  dependsOn: [monitoring]
}

// 以降は後続スクリプト用の参照情報です。秘密値や PFX は出力せず、名前・ID・URI と公開メタデータだけを返します。
output CORE_DEPLOYMENT_NAME string = deployment().name
output capacityProfile string = configuration.?capacityProfile ?? ''
output resourceGroups object = toObject(groupKinds, kind => kind, kind => 'rg-${stem}-${kind}')
output certificateIdentity object = { id: identity.outputs.id, principalId: identity.outputs.principalId, clientId: identity.outputs.clientId }
output names object = {
  keyVault: serviceNames.keyVault
  apimVault: serviceNames.apimVault
  foundryLanguage: serviceNames.foundryLanguage
  foundryAudio: serviceNames.foundryAudio
  foundryCreative: serviceNames.foundryCreative
  foundryWorkflow: serviceNames.foundryWorkflow
  documentIntelligence: serviceNames.documentIntelligence
  project: serviceNames.projects.language
  apim: serviceNames.apim
}
output monitoring object = monitoring.outputs.monitoring
output auditStorage object = auditStorage
output auditStoragePrivateAccess object = deployCore ? {
  privateEndpoints: auditEndpoints
  privateDnsZoneId: auditPrivateDns!.outputs.privateDnsZoneId
  privateDnsZoneGroupIds: auditPrivateDns!.outputs.privateDnsZoneGroupIds
  privateDnsLinkId: auditPrivateDnsLink!.outputs.privateDnsLinkId
} : {}
output managementMaintenance object = deployCore ? {
  roleDefinitionIds: managementMaintenanceRoles!.outputs.roleDefinitionIds
} : {}
output managementClientInventory object = managementClientInventory
output services object = deployCore ? services!.outputs.serviceResourceIds : {}
output foundryProjects object = deployCore ? services!.outputs.foundryProjects : {}
output endpoints object = deployCore ? {
  foundryLanguage: services!.outputs.foundryLanguageEndpoint
  foundryAudio: services!.outputs.foundryAudioEndpoint
  foundryCreative: services!.outputs.foundryCreativeEndpoint
  foundryWorkflow: services!.outputs.foundryWorkflowEndpoint
  documentIntelligence: services!.outputs.documentIntelligenceEndpoint
  project: services!.outputs.projectEndpoint
  public: ''
} : {}
output managementVm object = deployCore ? management!.outputs.managementVm : {}
output managementBastion object = deployCore ? network!.outputs.managementBastion : {}
output AZURE_LOCATION string = location
output gateway object = {}
// 通常HTTP(S)の入口保護を常設します。APIM保守は標準FQDNのHTTPSを使用します。
output ingressSecrets object = deployCore ? {
  enabled: false
  l7IngressEnabled: useIngressSecrets
  realtimeEnabled: realtimeEnabled
  ownerTicketEnabled: ownerTicketEnabled
  apimId: services!.outputs.serviceResourceIds.apim
  apimGatewayHost: services!.outputs.apimGatewayHost
  publicHostName: gatewayConfig.publicHostName
  namedValueId: '${services!.outputs.serviceResourceIds.apim}/namedValues/core-l7-ingress-secret'
} : { enabled: false }
// Keep expected IDs available if subsequent infrastructure provisioning fails.
// Cleanup verifies the actual resources at these exact IDs before acting.
// down は以下の今回分の ID を照合してから後処理します。名前が似た別環境を列挙削除するための出力ではありません。
output cleanup object = {
  activityDiagnosticSettingId: subscriptionResourceId('Microsoft.Insights/diagnosticSettings', 'diag-${stem}-activity')
  keyVaultName: serviceNames.keyVault
  certificateVaultName: 'kv-${stem}-tls'
  foundryLanguageName: serviceNames.foundryLanguage
  apimName: serviceNames.apim
  serviceResourceGroup: svcGroup.name
  location: location
  serviceLocations: union(foundryLocations, {
    keyVault: location
    apimVault: location
    certificateVault: location
    documentIntelligence: documentIntelligenceLocation
    apim: location
  })
  serviceResourceIds: {
    keyVault: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.KeyVault/vaults', serviceNames.keyVault)
    apimVault: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.KeyVault/vaults', serviceNames.apimVault)
    certificateVault: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.KeyVault/vaults', 'kv-${stem}-tls')
    foundryLanguage: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.CognitiveServices/accounts', serviceNames.foundryLanguage)
    foundryAudio: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.CognitiveServices/accounts', serviceNames.foundryAudio)
    foundryCreative: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.CognitiveServices/accounts', serviceNames.foundryCreative)
    foundryWorkflow: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.CognitiveServices/accounts', serviceNames.foundryWorkflow)
    documentIntelligence: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.CognitiveServices/accounts', serviceNames.documentIntelligence)
    apim: resourceId(subscription().subscriptionId, svcGroup.name, 'Microsoft.ApiManagement/service', serviceNames.apim)
  }
}

output portal object = deployCore ? union(portal!.outputs.platform, {
  authIdentity: portalAuthIdentity!.outputs.identity
  apiAuthIdentity: portalApiAuthIdentity!.outputs.identity
  registryName: portalRegistry!.outputs.name
  registryId: portalRegistry!.outputs.id
  registryServer: portalRegistry!.outputs.server
  registryResourceGroup: svcGroup.name
  pullIdentityId: portalPullIdentity!.outputs.id
  pullIdentityResourceGroup: idGroup.name
  networkResourceGroup: nwGroup.name
  registryPrivateEndpointId: portalNetwork!.outputs.registryPrivateEndpointId
  registryPrivateIps: portalNetwork!.outputs.registryPrivateIps
  expectedEgressIp: network!.outputs.firewallPublicIpAddress
  publicUrl: 'https://${portalConfig.publicHostName}'
  runtimeIdentity: portalPullIdentity!.outputs.identity
  schemaIdentity: credentialIdentities!.outputs.portalSchema
  databaseName: credentialSql!.outputs.portalDatabase.name
  databaseId: credentialSql!.outputs.portalDatabase.id
  sharedSqlServer: credentialSql!.outputs.host
  sharedSqlServerId: credentialSql!.outputs.id
  sharedSqlPrivateEndpointId: credentialNetwork!.outputs.endpointId
}) : {}

output brokerPlatform object = deployCore ? brokerEnvironment!.outputs.platform : {}

// Gateway配備が参照する共通基盤の公開メタデータ。アプリ固有リソースや秘密値は含めません。
output gatewayFoundation object = deployCore ? {
  piiMasking: piiReceipts!.outputs.settings
  resourceGroup: svcGroup.name
  identityResourceGroup: idGroup.name
  apimName: serviceNames.apim
  apimId: services!.outputs.serviceResourceIds.apim
  apimPrincipalId: services!.outputs.principalIds.apim
  credentialOidcIdentity: credentialOidcIdentity!.outputs.identity
  schemaIdentity: credentialIdentities!.outputs.brokerSchema
  runtimeIdentity: credentialRuntimeIdentity!.outputs.identity
  reconcileIdentity: credentialIdentities!.outputs.reconcile
  credentialManagerRoleIds: credentialManagerRoles!.outputs.ids
  databaseName: credentialSql!.outputs.brokerDatabase.name
  databaseId: credentialSql!.outputs.brokerDatabase.id
  graphOboIdentity: graphOboIdentity!.outputs.identity
  sqlServer: credentialSql!.outputs.host
  sqlServerId: credentialSql!.outputs.id
  sqlPrivateEndpointId: credentialNetwork!.outputs.endpointId
  environmentName: portal!.outputs.platform.environmentName
  environmentDomain: portal!.outputs.defaultDomain
  brokerEnvironmentName: brokerEnvironment!.outputs.platform.environmentName
  brokerEnvironmentId: brokerEnvironment!.outputs.platform.environmentId
  brokerEnvironmentDomain: brokerEnvironment!.outputs.platform.defaultDomain
  brokerSubnetId: brokerEnvironment!.outputs.platform.infrastructureSubnetId
  brokerPrivateIp: brokerEnvironment!.outputs.platform.privateIp
  registryName: portalRegistry!.outputs.name
  registryServer: portalRegistry!.outputs.server
  vaultName: serviceNames.keyVault
  apimVaultName: serviceNames.apimVault
  l7IngressSecretIdentifier: 'https://${serviceNames.apimVault}${environment().suffixes.keyvaultDns}/secrets/core-l7-ingress-secret'
  realtimeTicketSecretIdentifier: ownerTicketEnabled ? 'https://${serviceNames.apimVault}${environment().suffixes.keyvaultDns}/secrets/core-realtime-ticket-key' : ''
} : {}
