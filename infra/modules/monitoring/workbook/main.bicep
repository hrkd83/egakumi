// 変更を加える操作や秘密入力は持たない。問い合わせはブック閲覧者の権限で行う。
targetScope = 'resourceGroup'

import { note, tabs, group, parameters, dropdown, logs, inventory, picker, metric } from './items.bicep'

param location string
param tags object
param resourceStem string
param workspaceId string
param appInsightsId string
param gatewayId string
param apimId string
param firewallId string
param resourceGroupIds array
param archiveIds array
param audit object
param wafEnabled bool
param piiEnabled bool

var workbookName = guid(resourceGroup().id, 'daily-health')
var groups = map(resourceGroupIds, id => toLower(id))
var archives = map(archiveIds, id => toLower(id))
var subscriptionScope = subscription().id
var groupNames = map(groups, id => last(split(id, '/')))
var resourceQuery = 'Resources\n| where subscriptionId =~ "${subscription().subscriptionId}" and resourceGroup in~ (dynamic(${string(groupNames)}))'
var alertQuery = join([
  'AlertsManagementResources'
  '| where subscriptionId =~ "${subscription().subscriptionId}"'
  '| extend Detail=properties.essentials'
  '| extend Target=tostring(Detail.targetResource), State=tostring(Detail.monitorCondition), Changed=todatetime(Detail.lastModifiedDateTime)'
  '| where tostring(split(Target, "/")[4]) in~ (dynamic(${string(groupNames)}))'
  '| where State =~ "Fired" or (State =~ "Resolved" and Changed >= ago(24h))'
  '| extend Priority=iff(State =~ "Fired", 0, 1)'
  '| order by Priority asc, Changed desc'
  '| take 20'
  '| project [\'監視条件\']=State, [\'重要度\']=tostring(Detail.severity), [\'対応状態\']=tostring(Detail.alertState), [\'規則\']=name, [\'対象\']=tostring(split(Target, "/")[-1]), [\'発生\']=todatetime(Detail.startDateTime), [\'最終変更\']=Changed'
], '\n')
var withAudit = !empty(audit)

var timeRange = {
  id: guid('daily-health', 'TimeRange')
  name: 'TimeRange'
  label: '集計期間'
  type: 4
  isRequired: true
  value: { durationMs: 86400000 }
  typeSettings: {
    selectableValues: [
      { durationMs: 900000 }
      { durationMs: 3600000 }
      { durationMs: 86400000 }
      { durationMs: 604800000 }
    ]
    allowCustom: true
  }
}

// 時刻は KQL 式で置換。最後の枠が期間の途中で終わる場合も範囲外の要求は数えない。
var timeScope = '''
let StartTime = {TimeRange:start};
let EndTime = {TimeRange:end};
let Grain = case(EndTime - StartTime <= 1h, 1m, EndTime - StartTime <= 1d, 5m, 1h);
'''
var edge = '${timeScope}\nlet GatewayId = "${gatewayId}";\n'
var http = '${edge}let ApimId = "${apimId}";\nlet Point = "{Point}";\n${loadTextContent('./http.kql')}\n'
var sockets = '${timeScope}\nlet ApimId = "${apimId}";\n${loadTextContent('./websocket.kql')}'
var defense = '${edge}let FirewallId = "${firewallId}";\nlet Entry = "{Entry}";\n${loadTextContent('./defense.kql')}\n'
var dependencies = '${timeScope}\nlet GroupIds = dynamic(${string(groups)});\nlet ArchiveIds = dynamic(${string(archives)});\n${loadTextContent('./dependencies.kql')}\n'
var operations = join([
  timeScope
  'let FirewallId = "${firewallId}";'
  'let GroupIds = dynamic(${string(groups)});'
  'let AppInsightsId = "${appInsightsId}";'
  loadTextContent('./operations.kql')
  ''
], '\n')
var hubQuery = withAudit ? join([
  timeScope
  'let HubId = "${audit.eventHubNamespaceId}";'
  'let RelayEnv = "${audit.environmentId}";'
  'let RelayApp = "${audit.appName}";'
  'let IndexEnv = "${audit.indexEnvironmentId}";'
  'let IndexJob = "${audit.indexJobName}";'
  loadTextContent('./audit.kql')
  ''
], '\n') : ''

var hubCharts = [
  { title: '要求数・成功数（管理操作を含む）', aggregation: 1, names: ['IncomingRequests', 'SuccessfulRequests'] }
  { title: '利用側・サービス側エラー（件）', aggregation: 1, names: ['UserErrors', 'ServerErrors'] }
  { title: '要求制限・クォータ超過（件）', aggregation: 1, names: ['ThrottledRequests', 'QuotaExceededErrors'] }
  { title: '接続数（最大）', aggregation: 3, names: ['ActiveConnections'] }
  { title: '保存待ち（バイト、区間内最小）', aggregation: 2, names: ['CaptureBacklog'] }
  { title: '保存メッセージ数', aggregation: 1, names: ['CapturedMessages'] }
  { title: '流入・保存量（バイト）', aggregation: 1, names: ['IncomingBytes', 'CapturedBytes'] }
  { title: '保存待ち（バイト、区間内最大）', aggregation: 3, names: ['CaptureBacklog'] }
]

// 同一の期間・同一の名前空間で全要求のメトリックを一括取得する。
// 受信要求以外の系列は診断設定で転送されないため、AzureMetrics と突き合わせて割らない。
var hubTotals = withAudit ? {
  id: guid('daily-health', 'HubTotals')
  name: 'HubTotals'
  version: 'KqlParameterItem/1.0'
  type: 1
  queryType: 12
  isHiddenWhenLocked: true
  value: null
  query: string({
    version: 'ARMEndpoint/1.0'
    method: 'GET'
    path: '${audit.eventHubNamespaceId}/providers/Microsoft.Insights/metrics'
    data: null
    headers: []
    urlParams: [
      { key: 'api-version', value: '2023-10-01' }
      { key: 'timespan', value: '{TimeRange:startISO}/{TimeRange:endISO}' }
      { key: 'interval', value: 'FULL' }
      { key: 'aggregation', value: 'Total' }
      { key: 'metricnames', value: 'IncomingRequests,SuccessfulRequests,ThrottledRequests,UserErrors,ServerErrors,QuotaExceededErrors' }
    ]
    batchDisabled: false
    transformers: null
  })
} : {}
var auditItems = withAudit ? concat([
  note('hub-guide', '''
### 中継から保存・索引まで
要求、メッセージ、Blob は単位が異なります。流入と流出の差を紛失数にしないでください。診断エラーはデータ操作だけの記録です。
**30 分の最小保存待ちが正なら滞留。15 分の最小が正で保存件数・保存バイトがともに 0 なら保存停止。** 選択期間のグラフと実際のアラートの評価窓は異なります。保存先のアクセス、Capture、索引の順に確認してください。
''')
  parameters('hub-metrics', [hubTotals])
  logs(workspaceId, 'hub-rates', '名前空間の受信要求に対する割合（%、重複し得るため合算不可）', loadTextContent('./eventhub.kql'), false)
  logs(workspaceId, 'hub-summary', '要求・診断エラーの記録', '${hubQuery}HubSummary', false)
  logs(workspaceId, 'hub-audit', '受領・中継の異常・索引の追従', '${hubQuery}AuditStatus', false)
  logs(workspaceId, 'hub-trend', '受信要求とメッセージの推移', '${hubQuery}HubTrend', true)
  metric('hub-flow', 'microsoft.eventhub/namespaces', audit.eventHubNamespaceId, true, {
    title: '接続の開始・終了'
    aggregation: 1
    names: ['ConnectionsOpened', 'ConnectionsClosed']
  })
], map(hubCharts, (item, i) => metric('hub-${i}', 'microsoft.eventhub/namespaces', audit.eventHubNamespaceId, true, item))) : [
  note('hub-disabled', '本文監査はこの環境の構築対象外です。診断ログの転送とは別の経路です。')
]

var trafficItems = [
  tabs('Transport', [
    { value: 'http', label: 'HTTP・ストリーム' }
    { value: 'audit', label: 'Event Hubs・保存' }
    { value: 'dependencies', label: 'DB・認証・依存先' }
    { value: 'operations', label: 'ネットワーク・運用' }
  ])
  group('Transport', 'http', [
    parameters('point-picker', [
      dropdown('Point', '推移・詳細の観測点', [
        { value: 'api', label: '入口 API' }
        { value: 'portal', label: '入口 Portal' }
        { value: 'apim', label: 'APIM 返却' }
        { value: 'backend', label: 'APIM 上流応答' }
      ])
    ])
    logs(workspaceId, 'http-summary', '全観測点の応答（率は %）', '${http}HttpSummary', false)
    logs(workspaceId, 'http-peak', '429・5xx があった区間（5分ごと、件数の多い順に上位20件）', '${http}HttpPeaks', false)
    note('http-read', '''
各行の母数は独立です。上流は応答コードを確認できた要求だけです。**429** は APIM の制限、直近の上流、PII 検査やモデル配備先の順に確認します。**502・503・504** はプローブ、レプリカ、TLS 検査、上流の応答時間を比較してください。

APIM のアラートは 15 分間で 100 件以上なら 5xx が 5% 超、少量時は 5xx が 3 件以上で 50% 以上が目安です。集計窓、重複排除、接続方式の違いがあるため発報は「モニター → アラート」で確認します。
''')
    logs(workspaceId, 'http-errors', '429・5xx の発生率（%）', '${http}HttpTrend', true)
    logs(workspaceId, 'http-volume', '要求・200・429・5xx（件）', '${http}HttpVolume', true)
    logs(workspaceId, 'http-codes', '応答コード別の件数と割合（%）', '${http}HttpCodes', false)
    logs(workspaceId, 'http-operations', '操作別の結果と所要時間（HTTP / SSE 混在）', '${http}HttpOperations', false)
    note('stream-read', '200 はストリームの完了、202 は非同期処理の完了を保証しません。WebSocket は専用経路の GET や 101 を接続候補として扱います。接続後の推論回数、WebRTC のメディア品質は判定できません。')
    logs(workspaceId, 'http-sockets', 'WebSocket 接続候補と切替応答', '${http}WsSummary', false)
    logs(workspaceId, 'socket-events', 'APIM の WebSocket イベント別の記録（同じ接続に複数の記録あり）', sockets, false)
    logs(workspaceId, 'http-quality', '記録の到着と集計対象外（ID 不備・競合等）', '${http}HttpQuality', false)
  ])
  group('Transport', 'audit', auditItems)
  group('Transport', 'dependencies', [
    note('dependencies-read', '''
### サービスごとの操作結果
失敗率は結果が判明した操作、429 率・5xx 率は応答コードが判明した操作が母数です。SQL は認証、Blob は再試行を含む要求単位、文書解析は監査の到着を確認します。記録がない用途は表に現れません。Cosmos DB は「リソース」で RU と応答コード別の要求数を確認してください。
''')
    logs(workspaceId, 'dependencies', '依存先の成功・失敗と最終記録', '${dependencies}DependencyStatus', false)
  ])
  group('Transport', 'operations', [
    note('network-read', '拒否が増えたら、同時刻のアプリの失敗、通信規則、名前解決を確認します。Firewall を経由しない Private Endpoint の疎通や外部サービスの成功は、呼び出し元と接続先で確認します。')
    logs(workspaceId, 'firewall-status', 'Firewall を通る通信と名前解決', '${operations}FirewallStatus', false)
    note('worker-read', '管理 VM の計画停止とエージェントの未接続を区別します。証明書の更新は必要なときだけ実行されます。日次確認の失敗はジョブの履歴や Vault の拒否と照合します。')
    logs(workspaceId, 'worker-status', '管理 VM と証明書のジョブ', '${operations}WorkerStatus', false)
    logs(workspaceId, 'insights-status', 'Application Insights の記録と課金対象の取り込み', '${operations}InsightsStatus', false)
  ])
]

// 固定の対象は配備出力を使用。アプリや DB などが複数ある種類ではリソースを選択する。
var fixed = {
  gateway: gatewayId
  firewall: firewallId
  apim: apimId
  logs: workspaceId
}
var catalog = loadJsonContent('./metrics.json')
var vm = '${timeScope}\nlet VmId = "{Targetvm}";\n${loadTextContent('./vm.kql')}'
var metricGroups = map(catalog, spec => group('Kind', spec.id, concat(
  contains(fixed, spec.id) ? [] : [
    parameters('pick-${spec.id}', [picker(
      subscriptionScope, 'Target${spec.id}',
      contains(spec, 'accountKind') ? '${resourceQuery}\n| where kind =~ "${spec.accountKind}"' : resourceQuery,
      spec.kind
    )])
  ],
  [note('read-${spec.id}', spec.guide)],
  map(spec.charts, (chart, i) => metric(
    'metric-${spec.id}-${i}', spec.kind, fixed[?spec.id] ?? 'Target${spec.id}', contains(fixed, spec.id), chart
  )),
  spec.id == 'vm' ? [
    logs(workspaceId, 'vm-space', '論理ディスクの空き（%、最小）', '${vm}\n| project [\'時刻\'], [\'ディスク空き率\']', true)
    logs(workspaceId, 'vm-memory', '利用可能メモリ（MB、最小）', '${vm}\n| project [\'時刻\'], [\'空きメモリMB\']', true)
  ] : []
)))

var topology = logs(workspaceId, 'topology', '資材上の主な経路と依存先', 'let WithAudit = ${toLower(string(withAudit))};\nlet WithPii = ${toLower(string(piiEnabled))};\n${loadTextContent('./relationships.kql')}', false)
var graph = union(topology, {
  content: {
    visualization: 'graph'
    size: 1
    graphSettings: {
      type: 0
      nodeIdField: 'Node'
      sourceIdField: 'FromName'
      targetIdField: 'ToName'
      centerContent: { columnMatch: 'Node', formatter: 1 }
      graphOrientation: 1
      showOrientationToggles: true
      staticNodeSize: 100
      nodeSize: null
    }
  }
})
var resourceItems = [
  note('alert-guide', '対象の 5 グループで閲覧できるアラートを表示します。**Fired** は発報、**Resolved** は条件解消です。対応状態は別に確認してください。サブスクリプション全体の障害や全履歴は「モニター → アラート」で確認します。')
  inventory(subscriptionScope, 'alerts', '発報中と直近24時間に変更された解消済みアラート（期間選択にかかわらず発報優先で20件）', alertQuery)
  tabs('ResourceView', [
    { value: 'metrics', label: '負荷・接続・容量' }
    { value: 'map', label: '構成図・共有環境' }
    { value: 'list', label: '配備済みリソース' }
  ])
  group('ResourceView', 'metrics', concat([
    parameters('kind-picker', [
      dropdown('Kind', 'カテゴリと種類', map(catalog, item => { value: item.id, label: item.label }))
    ])
    note('choose-resource', '対象が複数ある種類ではリソースを選択します。過去 24 時間で増えた指標は 7 日間に広げ、同じ時間帯と比較します。未配備、権限不足、SKU 非対応、未到着は正常値と区別してください。')
  ], metricGroups))
  group('ResourceView', 'map', [
    note('map-read', '図は第5章の構築設定に基づく論理関係です。PII 専用中継の選択と実際の切り替えは別です。下の一覧と通信実績を確認してください。言語と PII は同じ Foundry アカウント、画像の生成・編集は画像アカウントを共用します。')
    graph
    inventory(subscriptionScope, 'apps-inventory', '実際の実行環境とアプリ・ジョブの関係（最小・最大は設定値）', '${resourceQuery}\n${loadTextContent('./resources.kql')}')
  ])
  group('ResourceView', 'list', [
    note('inventory-read', 'Resource Graph で閲覧できる対象環境の 5 グループを表示します。構築成功と現在の疎通は別に確認します。')
    inventory(subscriptionScope, 'resource-inventory', '種類・所属・構築状態', '${resourceQuery}\n| project resourceGroup, type, name, location, state=tostring(properties.provisioningState)\n| order by resourceGroup asc, type asc, name asc')
  ])
]

var defenseItems = [
  note('security-read', '''
### 公開入口で観測した攻撃の兆候
WAF は要求、IDPS は署名の検知記録です。**合算できません。** 内部からの再アクセスを含み、検知は侵害の証拠ではありません。IDPS は入口の転送記録に近い区間の候補です。未照合・他方向は全体の別枠に残します。
''')
  parameters('entry-picker', [
    dropdown('Entry', '入口', [
      { value: 'all', label: 'API と Portal' }
      { value: 'api', label: 'API' }
      { value: 'portal', label: 'Portal' }
    ])
  ])
  tabs('DefenseView', [
    { value: 'summary', label: '検知と遮断' }
    { value: 'rules', label: '規則・署名' }
    { value: 'quality', label: '利用影響・記録状況' }
  ])
  group('DefenseView', 'summary', [
    logs(workspaceId, 'defense-summary', '遮断・警告・未照合の内訳', '${defense}DefenseSummary', false)
    logs(workspaceId, 'waf-trend', 'WAF の要求数', '${defense}WafTrend', true)
    logs(workspaceId, 'idps-trend', 'IDPS の記録件数', '${defense}IdpsTrend', true)
    note('defense-summary-read', '検知がない時間帯ではグラフの点が省略されます。収集状態は「利用影響・記録状況」で確認します。警告や一致だけの記録から遮断を推定しないでください。')
  ])
  group('DefenseView', 'rules', [
    note('defense-rules-read', '複数の WAF 規則に一致した要求は複数行に現れます。重要な警告は 1 件でも、署名の動作、転送先の応答、後続処理の順で確認します。全体が遮断モードでも署名別に警告のみの場合があります。')
    logs(workspaceId, 'waf-rules', 'WAF の規則・適用範囲（上位 50）', '${defense}WafRules', false)
    logs(workspaceId, 'idps-rules', 'IDPS の区間・重要度・動作（警告順、上位 50）', '${defense}IdpsRules', false)
  ])
  group('DefenseView', 'quality', [
    logs(workspaceId, 'defense-impact', '入口への影響（WS 接続試行を含む HTTPS、全要求比率は %）', '${defense}DefenseImpact', false)
    logs(workspaceId, 'defense-observation', '全体の診断ログ到着状況', '${defense}DefenseObservation', false)
    note('defense-impact-read', '403 には認可拒否、504 には上流遅延も含まれます。「通信状況」で同じ期間の入口・APIM の成功件数を比較し、誤遮断の可能性を確認してください。検知記録なしと診断停止は区別します。')
  ])
]

var notebook = {
  version: 'Notebook/1.0'
  fallbackResourceIds: [workspaceId]
  items: [
    note('header', '## ${resourceStem} ｜ 日次点検\n期間内の記録と現在の構成を表示します。空欄は成功を意味しません。直近はログの到着遅延を考慮してください。')
    parameters('period', [timeRange])
    tabs('Page', [
      { value: 'traffic', label: '通信状況' }
      { value: 'resources', label: 'リソース' }
      { value: 'defense', label: '外部攻撃・遮断' }
    ])
    group('Page', 'traffic', trafficItems)
    group('Page', 'resources', resourceItems)
    group('Page', 'defense', wafEnabled ? defenseItems : concat([note('no-waf', '**この構成は WAF 対象外です。** IDPS と入口の通信実績を確認します。')], defenseItems))
  ]
}

resource workbook 'Microsoft.Insights/workbooks@2023-06-01' = {
  name: workbookName
  location: location
  kind: 'shared'
  tags: tags
  properties: {
    displayName: '日次点検 - ${resourceStem}'
    description: '通信・リソース・公開入口の防御状況を確認する運用ブック'
    category: 'workbook'
    sourceId: 'azure monitor'
    version: 'Notebook/1.0'
    serializedData: string(notebook)
  }
}
