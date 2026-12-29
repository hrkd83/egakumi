// 作成済みの各リソースを監視先へ結び付け、障害・設定変更の通知を設定します。
// メトリックは数値の異常、ログアラートは記録内容、Activity Log は管理操作の変化を検出します。
// ロールは監視クエリや監査閲覧に必要な範囲へ限定し、通知そのものが環境を削除することはありません。

targetScope = 'resourceGroup'

@description('製品名と環境名を連結した共通名。作成と更新で同じ値を使います。')
param resourceStem string
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}
@description('先行作成した Workspace・Application Insights・Linux DCR の ID を含む出力。')
param monitoring object
@description('リージョン別の監査 Storage とコンテナーを含む出力。')
param storage object
@description('監視対象の Application Gateway のリソース ID。')
param appGatewayId string
@description('監視・連携対象 APIM の完全なリソース ID。')
param apimId string
@description('監視対象 Azure Firewall のリソース ID。')
param firewallId string
@description('管理操作の変更を検出するネットワーク資源 ID の一覧。')
param networkResourceIds array
@description('今回所有する５個の RG の ID。対象を限定して変更・削除操作を監視します。')
param resourceGroupIds array
@description('クエリによるログアラートを有効にするか。評価時の追加費用にも関わります。')
param enableLogAlerts bool = false
@description('APIM の SKU。Premium は本番構成、Developer は SLA のない検証向け構成です。')
param apimSkuName string = 'Premium'
@description('Application Insights の24時間取り込み量を警告する GB 閾値。')
param appInsightsIngestionWarningGb int = 80
@description('Application Insights へ記録を書き込む実行 ID。管理操作の権限は付けません。')
param telemetryPublisherPrincipalIds array = []
@description('Optional verified certificate worker monitoring scope.')
param certificateMonitoring object = {}
param payloadAuditMonitoring object = {}

// 標準通知の説明に製品名と環境名を明示し、配備や閾値変更に使うルール名は固定する。
var operationsGroupId = resourceId('Microsoft.Insights/actionGroups', 'ag-${resourceStem}-ops')
var label = contains(tags, 'azd-product') && contains(tags, 'azd-env-name')
  ? '[${tags['azd-product']}][${tags['azd-env-name']}]'
  : resourceStem
// 検索先 Workspace を既存資源として参照します。
resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: monitoring.workspaceName
}

// テレメトリー送信先を既存資源として参照します。
resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: monitoring.appInsightsName
}

// Monitoring Metrics Publisher includes Microsoft.Insights/Telemetry/Write.
// https://learn.microsoft.com/azure/azure-monitor/app/azure-ad-authentication
// 実行 ID に監視データの送信だけを許可します。
resource telemetryPublisherGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in telemetryPublisherPrincipalIds: {
  scope: appInsights
  name: guid(appInsights.id, principalId, 'Monitoring Metrics Publisher')
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')
  }
}]

// 監視指標・閾値・対象 ID の一覧。SKU 固有のメトリックは対応 SKU のときだけ追加します。
var auditCollectorKeys = storage.?collectorKeys ?? ['collectPlatform', 'collectDocumentIntelligence']
var auditCollectorMetrics = map(auditCollectorKeys, key => {
  key: key == 'collectPlatform' ? 'audit-platform-blob-availability' : key == 'collectDocumentIntelligence' ? 'audit-document-intelligence-blob-availability' : 'audit-foundry-${replace(key, 'collectFoundry-', '')}-blob-availability'
  scope: storage[key].blobServiceId
  resourceType: 'Microsoft.Storage/storageAccounts/blobServices'
  region: storage[key].location
  namespace: 'Microsoft.Storage/storageAccounts/blobServices'
  metricName: 'Availability'
  aggregation: 'Average'
  operator: 'LessThan'
  threshold: 99
  window: 'PT15M'
  frequency: 'PT5M'
  severity: 2
  dimensions: []
})
var metrics = [
  {
    key: 'law-export-failed'
    scope: monitoring.workspaceId
    resourceType: 'Microsoft.OperationalInsights/workspaces'
    region: location
    namespace: 'Microsoft.OperationalInsights/workspaces'
    metricName: 'ExportFailed'
    aggregation: 'Total'
    operator: 'GreaterThan'
    threshold: 0
    window: 'PT15M'
    frequency: 'PT5M'
    severity: 2
    dimensions: [{ name: 'LogAnalyticsDataExportRuleName', operator: 'Include', values: [monitoring.auditExportName] }]
  }
  {
    key: 'agw-no-healthy-backend'
    scope: appGatewayId
    resourceType: 'Microsoft.Network/applicationGateways'
    region: location
    namespace: 'Microsoft.Network/applicationGateways'
    metricName: 'HealthyHostCount'
    aggregation: 'Average'
    operator: 'LessThanOrEqual'
    threshold: 0
    window: 'PT1M'
    frequency: 'PT1M'
    severity: 1
    dimensions: [{ name: 'BackendSettingsPool', operator: 'Include', values: ['*'] }]
  }
  {
    key: 'agw-unhealthy-backend'
    scope: appGatewayId
    resourceType: 'Microsoft.Network/applicationGateways'
    region: location
    namespace: 'Microsoft.Network/applicationGateways'
    metricName: 'UnhealthyHostCount'
    aggregation: 'Average'
    operator: 'GreaterThan'
    threshold: 0
    window: 'PT5M'
    frequency: 'PT1M'
    severity: 2
    dimensions: [{ name: 'BackendSettingsPool', operator: 'Include', values: ['*'] }]
  }
  {
    key: 'firewall-unavailable'
    scope: firewallId
    resourceType: 'Microsoft.Network/azureFirewalls'
    region: location
    namespace: 'Microsoft.Network/azureFirewalls'
    metricName: 'FirewallHealth'
    aggregation: 'Average'
    operator: 'LessThanOrEqual'
    threshold: 0
    window: 'PT1M'
    frequency: 'PT1M'
    severity: 1
    dimensions: []
  }
  {
    key: 'firewall-unhealthy'
    scope: firewallId
    resourceType: 'Microsoft.Network/azureFirewalls'
    region: location
    namespace: 'Microsoft.Network/azureFirewalls'
    metricName: 'FirewallHealth'
    aggregation: 'Average'
    operator: 'LessThan'
    threshold: 100
    window: 'PT5M'
    frequency: 'PT1M'
    severity: 1
    dimensions: []
  }
]
var payloadAuditEnabled = !empty(payloadAuditMonitoring)
// Capture の3指標は診断設定からエクスポートできないため、同じ名前空間のメトリックを直接評価する。
// https://learn.microsoft.com/azure/azure-monitor/reference/supported-metrics/microsoft-eventhub-namespaces-metrics
// 30分の滞留と15分の保存停止を分ける。欠測時は保存停止の判定を保証できない。
var captureMetrics = payloadAuditEnabled ? map(['backlog', 'stopped'], signal => {
  key: 'payload-capture-${signal}'
  scope: payloadAuditMonitoring.eventHubNamespaceId
  resourceType: 'Microsoft.EventHub/namespaces'
  region: location
  namespace: 'Microsoft.EventHub/namespaces'
  metricName: 'CaptureBacklog'
  aggregation: 'Minimum'
  operator: 'GreaterThan'
  threshold: 0
  window: signal == 'stopped' ? 'PT15M' : 'PT30M'
  frequency: 'PT5M'
  severity: signal == 'stopped' ? 1 : 3
  dimensions: []
  additionalCriteria: signal == 'stopped' ? map(['CapturedMessages', 'CapturedBytes'], metric => {
    name: metric
    criterionType: 'StaticThresholdCriterion'
    metricNamespace: 'Microsoft.EventHub/namespaces'
    metricName: metric
    timeAggregation: 'Total'
    operator: 'LessThan'
    threshold: 1
    dimensions: []
  }) : []
}) : []
var metricDefinitions = concat(metrics, auditCollectorMetrics, captureMetrics, apimSkuName == 'Premium' ? [{
  key: 'apim-capacity-high'
  scope: apimId
  resourceType: 'Microsoft.ApiManagement/service'
  region: location
  namespace: 'Microsoft.ApiManagement/service'
  metricName: 'Capacity'
  aggregation: 'Average'
  operator: 'GreaterThan'
  threshold: 80
  window: 'PT15M'
  frequency: 'PT5M'
  severity: 2
  dimensions: [{ name: 'Location', operator: 'Include', values: ['*'] }]
}] : [])

// 同一の時系列は解消するまで再発報しない。
resource metricAlerts 'Microsoft.Insights/metricAlerts@2018-03-01' = [for definition in metricDefinitions: {
  name: 'ma-${resourceStem}-${definition.key}'
  location: 'global'
  tags: tags
  properties: {
    description: '${label} ${definition.key}（${definition.metricName}）の推移と対象リソースの状態を確認してください。'
    enabled: true
    autoMitigate: true
    severity: definition.severity
    scopes: [definition.scope]
    targetResourceType: definition.resourceType
    targetResourceRegion: definition.region
    windowSize: definition.window
    evaluationFrequency: definition.frequency
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: concat([{
        name: definition.key
        criterionType: 'StaticThresholdCriterion'
        metricNamespace: definition.namespace
        metricName: definition.metricName
        timeAggregation: definition.aggregation
        operator: definition.operator
        threshold: definition.threshold
        dimensions: definition.dimensions
      }], definition.?additionalCriteria ?? [])
    }
    actions: [{ actionGroupId: operationsGroupId }]
  }
}]

// 以下は KQL の監視クエリです。件数・利用量・状態を検索し、API の入力本文や生成本文を検索材料にはしません。
var auditCollectorNames = map(auditCollectorKeys, key => storage[key].name)
var auditWriteQuery = '${loadTextContent('./audit-write-failures.kql')}\nAuditWriteFailures(StorageBlobLogs, now(), dynamic(${string(auditCollectorNames)}))'
var ingestionQuery = 'union isfuzzy=true AppRequests, AppDependencies, AppExceptions, AppTraces, AppEvents, AppMetrics, AppPageViews, AppBrowserTimings, AppAvailabilityResults, AppGenAIContent\n| where TimeGenerated > ago(24h)\n| where _ResourceId =~ "${monitoring.appInsightsId}"\n| where _IsBillable == "true"\n| summarize IngestedGB = sum(_BilledSize) / 1000000000.0'
var failureRateQuery = 'union isfuzzy=true ApiManagementGatewayLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, ResponseCode:int)[])\n| where TimeGenerated > ago(15m)\n| where _ResourceId =~ "${apimId}"\n| summarize Requests=count(), Failures=countif(ResponseCode between (500 .. 599))\n| where Requests >= 100 or (Failures >= 3 and 2 * Failures >= Requests)\n| extend FailureRate=100.0 * Failures / Requests'
var gatewayLogDeliveryQuery = 'let ApiResource = "${apimId}";\n${loadTextContent('./apim-gateway-logs-missing.kql')}'

// 管理操作をすべて記録したまま、通知は未解消の失敗と重大な変更に絞る。
// 資源や実行者でアラートを分割せず、ルール単位で発報する。
var subscriptionDiagnosticId = subscriptionResourceId('Microsoft.Insights/diagnosticSettings', 'diag-${resourceStem}-activity')
var auditAccountIds = map(auditCollectorKeys, key => storage[key].id)
var networkIds = concat(networkResourceIds, [appGatewayId])
var managementScope = join([
  'let Groups = dynamic(${string(resourceGroupIds)});'
  'let Networks = dynamic(${string(networkIds)});'
  'let Archives = dynamic(${string(auditAccountIds)});'
  'let ActivityDiagnostic = "${subscriptionDiagnosticId}";'
  loadTextContent('./management-scope.kql')
], '\n')
var certificateMonitoringEnabled = !empty(certificateMonitoring)
// During a first deployment, the log table may not have materialized. An empty
// typed input keeps the startup and missing-worker queries evaluable.
// ACA の診断設定を持つ環境のリソース ID と、その環境内の対象コンテナで絞る。
// JobName はジョブ名、またはジョブ名に実行ごとの接尾辞が付いた名前になる。
var certificateLogs = certificateMonitoringEnabled ? join([
  'union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, ContainerName:string, JobName:string, Log:string)[])'
  '| where _ResourceId =~ "${certificateMonitoring.environmentId}" and ContainerName =~ "certificate-worker"'
  '| where JobName =~ "${certificateMonitoring.jobName}" or JobName startswith "${certificateMonitoring.jobName}-"'
], '\n') : ''
var certificateStaleHours = certificateMonitoringEnabled ? min(48, 2 * certificateMonitoring.checkEveryHours + 2) : 48
var baseQueryDefinitions = [
  { key: 'management-failed', query: '${managementScope}\n${loadTextContent('./management-failures.kql')}', range: 'PT1H', aggregation: 'Count', measure: '', threshold: 0, severity: 2 }
  { key: 'protection-changed', query: 'let RetentionDays = ${storage.retentionInDays};\n${managementScope}\n${loadTextContent('./protection-changes.kql')}', range: 'PT30M', aggregation: 'Count', measure: '', threshold: 0, severity: 1 }
  // PT30M is the smallest supported range covering a 15m window plus the 5m conflict allowance.
  { key: 'audit-write-failed', query: auditWriteQuery, range: 'PT30M', aggregation: 'Count', measure: '', threshold: 0, severity: 2 }
  { key: 'appi-ingestion-high', query: ingestionQuery, range: 'P1D', aggregation: 'Maximum', measure: 'IngestedGB', threshold: appInsightsIngestionWarningGb, severity: 3 }
  { key: 'api-failure-rate', query: failureRateQuery, range: 'PT15M', aggregation: 'Maximum', measure: 'FailureRate', threshold: 5, severity: 2 }
  { key: 'apim-gateway-logs-missing', query: gatewayLogDeliveryQuery, range: 'PT1H', aggregation: 'Count', measure: '', threshold: 0, severity: 2 }
]
var payloadAuditLogs = payloadAuditEnabled ? join([
  'union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, ContainerName:string, ContainerAppName:string, Log:string)[])'
  '| where _ResourceId =~ "${payloadAuditMonitoring.environmentId}" and ContainerName =~ "relay"'
  '| where ContainerAppName =~ "${payloadAuditMonitoring.appName}"'
], '\n') : ''
var payloadIndexLogs = payloadAuditEnabled ? join([
  'union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated:datetime, _ResourceId:string, ContainerName:string, JobName:string, ContainerGroupName:string, Log:string)[])'
  '| where _ResourceId =~ "${payloadAuditMonitoring.indexEnvironmentId}" and ContainerName =~ "indexer"'
  '| where JobName =~ "${payloadAuditMonitoring.indexJobName}" or JobName startswith "${payloadAuditMonitoring.indexJobName}-"'
], '\n') : ''
var payloadAuditQueries = payloadAuditEnabled ? [
  {
    key: 'payload-audit-loss'
    query: '${payloadAuditLogs}\n| where Log contains "audit_loss "'
    range: 'PT30M'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 1
  }
  {
    key: 'payload-capture-failed'
    query: 'union isfuzzy=true AZMSArchiveLogs, (datatable(TimeGenerated:datetime, _ResourceId:string)[])\n| where _ResourceId =~ "${payloadAuditMonitoring.eventHubNamespaceId}"'
    range: 'PT30M'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 2
  }
  {
    key: 'payload-audit-gap'
    query: 'let AuditConsole = (${payloadAuditLogs});\nlet EdgeResource = "${appGatewayId}";\nlet ApiResource = "${apimId}";\n${loadTextContent('./payload-audit-gap.kql')}'
    range: 'PT6H'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 1
  }
  {
    key: 'payload-index-stale'
    query: '${payloadIndexLogs}\n| where TimeGenerated > ago(30m)\n| extend Lag = toint(parse_json(Log).primaryLagSeconds)\n| where isnotnull(Lag)\n| summarize arg_max(TimeGenerated, Lag)\n| where isnull(Lag) or Lag > 1800'
    range: 'PT30M'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 3
  }
  {
    key: 'payload-index-failed'
    query: '${payloadIndexLogs}\n${loadTextContent('./payload-index-failed.kql')}'
    range: 'PT30M'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 2
  }
] : []
var queryDefinitions = concat(baseQueryDefinitions, payloadAuditQueries, certificateMonitoringEnabled ? [
  {
    key: 'certificate-worker-failed'
    query: '${certificateLogs}\n| where Log startswith "certificate-job-failed" or Log startswith "certificate-job-service-error:"'
    range: 'PT30M'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 2
  }
  {
    key: 'certificate-worker-stale'
    query: '${certificateLogs}\n| where TimeGenerated > ago(${certificateStaleHours}h) and Log == "certificate-job:succeeded"\n| summarize Successes=count()\n| where Successes == 0'
    range: 'P2D'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 2
  }
  {
    key: 'certificate-expiry-near'
    query: '${certificateLogs}\n| where Log startswith "certificate-job-expiry-unix:"\n| extend Expires = unixtime_seconds_todatetime(tolong(substring(Log, strlen("certificate-job-expiry-unix:"))))\n| where isnotnull(Expires)\n| top 1 by TimeGenerated desc\n| where Expires < now() + 14d'
    range: 'P2D'
    aggregation: 'Count'
    measure: ''
    threshold: 0
    severity: 2
  }
] : [])
// ログの条件に合う事象を定期評価。実行 ID を使ってクエリを認証します。
resource logAlerts 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [for definition in queryDefinitions: {
  name: 'la-${resourceStem}-${definition.key}'
  location: location
  kind: 'LogAlert'
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: definition.key
    description: '${label} ${definition.key} の検索結果と関連する診断ログを確認してください。'
    // 本文監査のログ監視は一般のログ監視設定にかかわらず有効にする。
    enabled: enableLogAlerts || startsWith(definition.key, 'payload-')
    autoMitigate: true
    severity: definition.severity
    scopes: [workspace.id]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT5M'
    overrideQueryTimeRange: definition.range
    // 初回作成時点ではシステム割当IDの検索権限がなく、収集開始前のテーブルもあります。
    // 作成後にLog Analytics Readerを付け、実際の診断データで評価と通知を受け入れ確認します。
    skipQueryValidation: true
    criteria: {
      allOf: [union({
        query: definition.query
        timeAggregation: definition.aggregation
        operator: 'GreaterThan'
        threshold: definition.threshold
        failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
      }, empty(definition.measure) ? {} : { metricMeasureColumn: definition.measure })]
    }
    actions: {
      actionGroups: [operationsGroupId]
    }
  }
}]

// ログアラートの実行 ID に、検索先だけの参照権限を付けます。
resource queryReaderGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (definition, i) in queryDefinitions: {
  scope: workspace
  name: guid(workspace.id, logAlerts[i].id, 'Log Analytics Reader')
  properties: {
    principalId: logAlerts[i].identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}]

// 転送経路が失われても判定するため、削除成功は Activity Log から直接通知する。
// サブスクリプション全体を対象にする診断設定では operationName を allOf 直下に指定し、
// この構成が使う RG またはサブスクリプション診断設定の ID に限定する。
var deletion = [
  { field: 'category', equals: 'Administrative' }
  { field: 'status', equals: 'Succeeded' }
]
var activityDefinitions = [
  {
    key: 'audit-storage-changed'
    scopes: auditAccountIds
    conditions: concat(deletion, [{ field: 'operationName', equals: 'Microsoft.Storage/storageAccounts/delete' }])
  }
  {
    key: 'audit-pipeline-changed-diagnostic-delete'
    scopes: [subscription().id]
    conditions: concat(deletion, [
      { field: 'operationName', equals: 'Microsoft.Insights/diagnosticSettings/delete' }
      { anyOf: concat(
        map(resourceGroupIds, id => { field: 'resourceGroup', equals: last(split(id, '/')) }),
        [{ field: 'resourceId', equals: subscriptionDiagnosticId }]
      ) }
    ])
  }
  {
    key: 'audit-pipeline-changed-export-delete'
    scopes: [monitoring.workspaceId]
    conditions: concat(deletion, [{ field: 'operationName', equals: 'Microsoft.OperationalInsights/workspaces/dataexports/delete' }])
  }
  {
    key: 'service-health'
    scopes: [subscription().id]
    conditions: [{ field: 'category', equals: 'ServiceHealth' }]
  }
  {
    key: 'resource-health'
    scopes: [appGatewayId, apimId, firewallId]
    conditions: [
      { field: 'category', equals: 'ResourceHealth' }
      { anyOf: [
        { field: 'properties.currentHealthStatus', equals: 'Unavailable' }
        { field: 'properties.currentHealthStatus', equals: 'Degraded' }
      ] }
    ]
  }
]

// Activity Log アラートはイベントごとに発報し、自動解消メールは送信しない。
resource activityAlerts 'Microsoft.Insights/activityLogAlerts@2020-10-01' = [for definition in activityDefinitions: {
  name: 'ala-${resourceStem}-${definition.key}'
  location: 'global'
  tags: tags
  properties: {
    description: '${label} ${definition.key} の対象、発生時刻、影響範囲を確認してください。'
    enabled: true
    scopes: definition.scopes
    condition: { allOf: definition.conditions }
    actions: {
      actionGroups: [{ actionGroupId: operationsGroupId }]
    }
  }
}]
