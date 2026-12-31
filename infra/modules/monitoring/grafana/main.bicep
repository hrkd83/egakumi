targetScope = 'resourceGroup'

import { buildPanels } from './panels.bicep'

param location string
param tags object
param resourceStem string
param gatewayId string
param apimId string
param firewallId string
param workspaceId string
param archives array
param audit object
param health object

var stem = resourceStem
var svc = split(apimId, '/')[4]
var nw = split(firewallId, '/')[4]
var withAudit = !empty(audit)
var apps = concat([
  { label: 'Broker', id: resourceId(svc, 'Microsoft.App/containerApps', 'ca-${stem}-credentials') }
  { label: 'Portal', id: health.portalId }
], health.piiAvailable ? [
  { label: 'PII', id: resourceId(svc, 'Microsoft.App/containerApps', 'ca-${stem}-pii') }
] : [], withAudit ? [
  { label: '監査中継', id: resourceId(svc, 'Microsoft.App/containerApps', audit.appName) }
] : [])
var databases = [
  { label: 'Broker', id: health.brokerDbId }
  { label: 'Portal', id: health.portalDbId }
]
var ai = map(['foundryLanguage', 'foundryAudio', 'foundryCreative', 'foundryWorkflow'], (key, i) => {
  id: health.services[key]
  region: health.regions[key]
  label: ['言語', '音声', '画像', '検索・判定'][i]
})
var jobs = concat(map(['tls', 'schema', 'recon', 'psql', 'ca-scheduler', 'ca-issuer', 'ca-applier'], suffix => {
  label: suffix
  id: resourceId(svc, 'Microsoft.App/jobs', length('caj-${stem}-${suffix}') <= 31 ? 'caj-${stem}-${suffix}' : 'caj-${stem}-${last(split(suffix, '-'))}')
}), withAudit ? [
  { label: '監査索引', id: resourceId('Microsoft.App/jobs', audit.indexJobName) }
  { label: '履歴', id: resourceId('Microsoft.App/jobs', 'caj-${stem}-history') }
] : [])
var archiveLabels = {
  collectPlatform: '基盤'
  collectDocumentIntelligence: '文書解析'
  language: '言語'
  audio: '音声'
  creative: '画像'
  workflow: '検索・判定'
}
var sources = {
  apps: apps
  sql: databases
  gateway: [{ id: gatewayId, label: 'App Gateway' }]
  apim: [{ id: apimId, label: 'APIM' }]
  firewall: [{ id: firewallId, label: 'Firewall' }]
  nat: [{ id: resourceId(nw, 'Microsoft.Network/natGateways', 'ng-${stem}-firewall-ca'), label: 'NAT Gateway' }]
  vm: [{ id: health.vmId, label: '管理 VM' }]
  cosmos: [{ id: health.cosmosId, label: 'PII' }]
  hub: withAudit ? [{ id: audit.eventHubNamespaceId, label: '監査' }] : []
  jobs: jobs
  ai: ai
  language: [first(ai)]
  document: [{ id: health.services.documentIntelligence, region: health.regions.documentIntelligence, label: '文書解析' }]
  storage: concat(map(archives, store => { label: archiveLabels[store.role], id: store.id, region: store.region }), [
    { id: health.certificateStorageId, label: '証明書' }
    { id: health.maintenanceStorageId, label: '維持管理' }
  ])
  vaults: [
    { label: 'アプリ', id: health.services.keyVault }
    { label: 'APIM', id: health.services.apimVault }
    { label: '公開 TLS', id: health.certificateVaultId }
    { label: 'ルート CA', id: resourceId(svc, 'Microsoft.KeyVault/vaults', 'kv-${stem}-rca') }
    { label: '中間 CA', id: resourceId(svc, 'Microsoft.KeyVault/vaults', 'kv-${stem}-ica') }
  ]
  registry: [{ id: health.registryId, label: 'ACR' }]
  logs: [{ id: workspaceId, label: 'Log Analytics' }]
}

// Azure は保存時にダッシュボードのタイトルをリソース名にそろえる。
var dashboardName = 'dash-${stem}-health'
var dashboard = {
  title: dashboardName
  schemaVersion: 39
  timezone: 'browser'
  time: { from: 'now-24h', to: 'now' }
  refresh: ''
  graphTooltip: 1
  editable: true
  templating: {
    list: [
      { name: 'ds', type: 'datasource', query: 'grafana-azure-monitor-datasource', hide: 2, refresh: 1 }
    ]
  }
  panels: buildPanels(loadJsonContent('./sections.json'), sources, location, workspaceId, health.vmId)
}

resource board 'Microsoft.Dashboard/dashboards@2025-09-01-preview' = {
  name: dashboardName
  location: location
  tags: tags
  properties: {}
}

resource definition 'Microsoft.Dashboard/dashboards/dashboardDefinitions@2025-09-01-preview' = {
  parent: board
  name: 'default'
  properties: { serializedData: string(dashboard) }
}
