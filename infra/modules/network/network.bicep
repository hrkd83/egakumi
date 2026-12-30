// 独立した VNet と、作成前から宛先が分かる通信規則を用意します。
// NSG は通信の許可・拒否、UDR は次に送る機器、Firewall は中継時の検査を担当します。
// APIM や Private Endpoint の IP は作成後に決まるため、該当規則は network-bindings.bicep で仕上げます。
// 通常の API は AppGW → Firewall → 監査中継 → APIM、APIM → Foundry は Private Endpoint へ送ります。

targetScope = 'resourceGroup'

import { acaPlatformNetworkRules, acaPlatformApplicationRules } from './aca-platform-firewall-rules.bicep'
import { allowRule, denyProperties } from './nsg/rule-properties.bicep'

@minLength(3)
@maxLength(40)
@description('ネットワーク資源に付ける共通名。製品名と環境名から作ります。')
param resourcePrefix string
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}

@description('親から受け取る検証済みの設定値。このモジュールが担当する項目だけを参照します。')
param config object = {}

@description('独立 VNet のポータル経由の標準管理経路として Azure Bastion Basic を配置します。')
param bastionEnabled bool = false
@description('Azure Bastion の HTTPS 接続を許可する公開 IPv4 CIDR。空の場合は利用者向け規則を作成しません。')
param bastionAllowedSourceCidrs array = []

@secure()
param firewallTlsInspection object
@description('検証済みの業務APIと本人情報取得設定だけから生成したAPIM宛先。公開FW追加入力ではありません。')
param generatedApimServiceFqdns array = []
@description('親モジュールで確定したAPIM名。管理用の公開IPとDNSラベルに使います。')
param apimServiceName string
@minLength(1)
@description('Gateway構築と共用する公開ホスト名。証明書取得前から初期経路を用意します。')
param gatewayPublicHostName string
@minLength(1)
@description('Portal構築と共用する公開ホスト名。独立したFW宛先選択ではありません。')
param portalPublicHostName string
@description('azd の構築前処理が実在を確認した、この基盤の NSG 名。公開 config では指定しません。')
param existingNetworkSecurityGroupNames array = []
@description('azd の読取結果から渡す実ルート表名と既存経路の対応。初回は空、再 up は後続段階で作った経路も保持します。')
param existingRouteTableRoutes object = {}
@description('正式CLIで定義したNSG診断設定。Log Analyticsと監査Storageを指定します。')
param diagnosticSettingProperties object

// Design authority: infrastructure/{virtual-network,network-security-group,
// route-table,private-dns-zone,azure-firewall,firewall-policy}.
// Portal, Credential Broker and certificate jobs use separate delegated ACA subnets.
var nsgPriorities = loadJsonContent('nsg/core-rules.json')
var auditPriorities = loadJsonContent('nsg/audit-rules.json').groups
var piiPriorities = loadJsonContent('nsg/pii-rules.json').groups.pii
var acaPriorities = union(auditPriorities, { pii: piiPriorities })
var buildRules = loadJsonContent('nsg/build-rules.json').groups.build
var bastionRules = loadJsonContent('nsg/bastion-rules.json').groups.bastion
var activeBastionRules = filter(items(bastionRules), entry => entry.key != 'allow-client-https-ingress' || !empty(bastionAllowedSourceCidrs))
var subnetNames = loadJsonContent('subnet-names.json')

var addressSpaces = config.?addressSpaces ?? ['10.40.0.0/24', '10.40.1.0/24', '10.40.2.0/24', '10.40.3.0/24', '10.40.4.0/24']
var subnetPrefixes = config.?subnetPrefixes ?? {
  agw: '10.40.0.0/24'
  pep: '10.40.1.0/24'
  firewall: '10.40.2.0/26'
  apim: '10.40.2.64/26'
  management: '10.40.2.128/26'
  portal: '10.40.3.0/26'
  broker: '10.40.3.64/26'
}
// The validated infrastructure input defines the dedicated certificate subnet.
var certificateEnabled = contains(subnetPrefixes, 'acme')
var firewallCaEnabled = contains(subnetPrefixes, 'inspection')
var auditEnabled = contains(subnetPrefixes, 'relay')
var piiEnabled = contains(subnetPrefixes, 'pii')
var buildEnabled = contains(subnetPrefixes, 'build')
var auditSubnetGroups = auditEnabled ? [
  { key: 'relay', suffix: 'relay' }
  { key: 'index', suffix: 'index' }
] : []
var acaSubnetGroups = concat(auditSubnetGroups, piiEnabled ? [{ key: 'pii', suffix: 'pii' }] : [])
var piiRouteIndex = 4 + length(auditSubnetGroups)
var apimStorageTag = 'Storage.${location}'
var apimSqlTag = 'Sql.${location}'
// Azure Public の監視用として確認した単一の名前空間だけを環境入力から受け取る。
var apimMonitorEventHubNamespace = config.?apimMonitorEventHubNamespace ?? ''
// Initial VNet and Firewall upstream DNS use Azure-provided resolution.
var dnsServers = []
var firewallSettings = config.?firewall ?? {}
var zones = firewallSettings.?zones ?? []
var appGatewayZones = config.?appGatewayZones ?? []
// ネットワーク規則の非SNAT範囲は標準範囲と構築VNetを維持します。
var snatPrivateRanges = union(['IANAPrivateRanges'], addressSpaces)
// Azureの環境定義からStorage suffixとEntraの標準ログイン先を使います。
// 認証先を利用者の要求ヘッダーや動的な外部URLから選ぶことはありません。

// NSGには固定の初期集合を登録し、構築資材のCIDR・割当IPだけを宛先に差し込みます。
// AppGWはAzure既定送信を保持。ACAの末尾Denyは動的な許可を登録した後で配置します。
// AzureFirewallSubnetに顧客NSGを作成・関連付けしません。
var nsgDefinitions = [
  {
    key: 'agw'
    suffix: 'agw'
    rules: [
      allowRule('allow-client-http-ingress', nsgPriorities.groups.agw.rules['allow-client-http-ingress'].priority, 'Inbound', 'Tcp', ['0.0.0.0/0'], [subnetPrefixes.agw], ['80'])
      allowRule('allow-client-https-ingress', nsgPriorities.groups.agw.rules['allow-client-https-ingress'].priority, 'Inbound', 'Tcp', ['0.0.0.0/0'], [subnetPrefixes.agw], ['443'])
      allowRule('allow-gateway-manager-ingress', nsgPriorities.groups.agw.rules['allow-gateway-manager-ingress'].priority, 'Inbound', 'Tcp', ['GatewayManager'], ['*'], ['65200-65535'])
      allowRule('allow-azure-load-balancer-ingress', nsgPriorities.groups.agw.rules['allow-azure-load-balancer-ingress'].priority, 'Inbound', '*', ['AzureLoadBalancer'], ['*'], ['*'])
    ]
  }
  {
    key: 'apim'
    suffix: 'apim'
    rules: [
      auditEnabled
        ? allowRule('allow-relay-https-ingress', auditPriorities.apim['allow-relay-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.relay], [subnetPrefixes.apim], ['443'])
        : allowRule('allow-firewall-https-ingress', nsgPriorities.groups.apim.rules['allow-firewall-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.firewall], [subnetPrefixes.apim], ['443'])
      allowRule('allow-api-management-ingress', nsgPriorities.groups.apim.rules['allow-api-management-ingress'].priority, 'Inbound', 'Tcp', ['ApiManagement'], [subnetPrefixes.apim], ['3443'])
      allowRule('allow-apim-ratelimits-counter-sync-ingress', nsgPriorities.groups.apim.rules['allow-apim-ratelimits-counter-sync-ingress'].priority, 'Inbound', 'Udp', [subnetPrefixes.apim], [subnetPrefixes.apim], ['4290'])
      allowRule('allow-apim-internal-cache-ingress', nsgPriorities.groups.apim.rules['allow-apim-internal-cache-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.apim], [subnetPrefixes.apim], ['6381-6383'])
      allowRule('allow-azure-load-balancer-ingress', nsgPriorities.groups.apim.rules['allow-azure-load-balancer-ingress'].priority, 'Inbound', 'Tcp', ['AzureLoadBalancer'], ['*'], ['6390', '6391'])
      allowRule('allow-storage-egress', nsgPriorities.groups.apim.rules['allow-storage-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], [apimStorageTag], ['443'])
      allowRule('allow-sql-egress', nsgPriorities.groups.apim.rules['allow-sql-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], [apimSqlTag], ['1433'])
      allowRule('allow-key-vault-egress', nsgPriorities.groups.apim.rules['allow-key-vault-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], ['AzureKeyVault'], ['443'])
      allowRule('allow-monitor-egress', nsgPriorities.groups.apim.rules['allow-monitor-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], ['AzureMonitor'], ['1886', '443'])
      allowRule('allow-entra-egress', nsgPriorities.groups.apim.rules['allow-entra-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], ['AzureActiveDirectory'], ['443'])
      allowRule('allow-credential-manager-egress', nsgPriorities.groups.apim.rules['allow-credential-manager-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], ['AzureConnectors'], ['443'])
      allowRule('allow-internet-egress', nsgPriorities.groups.apim.rules['allow-internet-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], ['Internet'], ['80', '443'])
      allowRule('allow-time-sync-egress', nsgPriorities.groups.apim.rules['allow-time-sync-egress'].priority, 'Outbound', 'Udp', [subnetPrefixes.apim], ['Internet'], ['123'])
      allowRule('allow-apim-ratelimits-counter-sync-egress', nsgPriorities.groups.apim.rules['allow-apim-ratelimits-counter-sync-egress'].priority, 'Outbound', 'Udp', [subnetPrefixes.apim], [subnetPrefixes.apim], ['4290'])
      allowRule('allow-apim-internal-cache-egress', nsgPriorities.groups.apim.rules['allow-apim-internal-cache-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], [subnetPrefixes.apim], ['6381-6383'])
    ]
  }
  {
    key: 'pep'
    suffix: 'pep'
    rules: [
    ]
  }
  {
    key: 'management'
    suffix: 'management'
    rules: [
      allowRule('allow-azure-resource-manager-egress', nsgPriorities.groups.management.rules['allow-azure-resource-manager-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.management], ['AzureResourceManager'], ['443'])
      allowRule('allow-entra-egress', nsgPriorities.groups.management.rules['allow-entra-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.management], ['AzureActiveDirectory'], ['443'])
      allowRule('allow-monitor-egress', nsgPriorities.groups.management.rules['allow-monitor-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.management], ['AzureMonitor'], ['443'])
      allowRule('allow-kms-egress', nsgPriorities.groups.management.rules['allow-kms-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.management], ['AzureCloud'], ['1688'])
      allowRule('allow-internet-egress', nsgPriorities.groups.management.rules['allow-internet-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.management], ['Internet'], ['80', '443'])
    ]
  }
  {
    key: 'portal'
    suffix: 'portal'
    rules: [
      allowRule('allow-firewall-https-ingress', nsgPriorities.groups.portal.rules['allow-firewall-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.firewall], [subnetPrefixes.portal], ['443', '31443'])
      allowRule('allow-azure-load-balancer-ingress', nsgPriorities.groups.portal.rules['allow-azure-load-balancer-ingress'].priority, 'Inbound', 'Tcp', ['AzureLoadBalancer'], [subnetPrefixes.portal], ['30000-32767'])
      allowRule('allow-aca-internal-ingress', nsgPriorities.groups.portal.rules['allow-aca-internal-ingress'].priority, 'Inbound', '*', [subnetPrefixes.portal], [subnetPrefixes.portal], ['*'])
      allowRule('allow-aca-internal-egress', nsgPriorities.groups.portal.rules['allow-aca-internal-egress'].priority, 'Outbound', '*', [subnetPrefixes.portal], [subnetPrefixes.portal], ['*'])
      allowRule('allow-entra-egress', nsgPriorities.groups.portal.rules['allow-entra-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['AzureActiveDirectory'], ['443'])
      allowRule('allow-monitor-egress', nsgPriorities.groups.portal.rules['allow-monitor-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['AzureMonitor'], ['443'])
      allowRule('allow-mcr-egress', nsgPriorities.groups.portal.rules['allow-mcr-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['MicrosoftContainerRegistry'], ['443'])
      allowRule('allow-afd-first-party-egress', nsgPriorities.groups.portal.rules['allow-afd-first-party-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['AzureFrontDoor.FirstParty'], ['443'])
      // CNIの配布先には安定した個別タグがないため、公開HTTPSをFirewallのFQDN規則へ渡します。
      allowRule('allow-firewall-routed-public-https-egress', nsgPriorities.groups.portal.rules['allow-firewall-routed-public-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['Internet'], ['443'])
    ]
  }
  {
    key: 'broker'
    suffix: 'broker'
    rules: [
      allowRule('allow-apim-https-ingress', nsgPriorities.groups.broker.rules['allow-apim-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.apim], [subnetPrefixes.broker], ['443', '31443'])
      allowRule('allow-azure-load-balancer-ingress', nsgPriorities.groups.broker.rules['allow-azure-load-balancer-ingress'].priority, 'Inbound', 'Tcp', ['AzureLoadBalancer'], [subnetPrefixes.broker], ['30000-32767'])
      allowRule('allow-broker-internal-ingress', nsgPriorities.groups.broker.rules['allow-broker-internal-ingress'].priority, 'Inbound', '*', [subnetPrefixes.broker], [subnetPrefixes.broker], ['*'])
      allowRule('allow-arm-https-egress', nsgPriorities.groups.broker.rules['allow-arm-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['AzureResourceManager'], ['443'])
      allowRule('allow-broker-internal-egress', nsgPriorities.groups.broker.rules['allow-broker-internal-egress'].priority, 'Outbound', '*', [subnetPrefixes.broker], [subnetPrefixes.broker], ['*'])
      allowRule('allow-entra-egress', nsgPriorities.groups.broker.rules['allow-entra-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['AzureActiveDirectory'], ['443'])
      allowRule('allow-monitor-egress', nsgPriorities.groups.broker.rules['allow-monitor-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['AzureMonitor'], ['443'])
      allowRule('allow-mcr-egress', nsgPriorities.groups.broker.rules['allow-mcr-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['MicrosoftContainerRegistry'], ['443'])
      allowRule('allow-afd-first-party-egress', nsgPriorities.groups.broker.rules['allow-afd-first-party-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['AzureFrontDoor.FirstParty'], ['443'])
      allowRule('allow-firewall-routed-public-https-egress', nsgPriorities.groups.broker.rules['allow-firewall-routed-public-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], ['Internet'], ['443'])
    ]
  }
]
var activeNsgDefinitions = concat(nsgDefinitions, map(acaSubnetGroups, group => {
  key: group.key
  suffix: group.suffix
  rules: concat(group.key == 'relay' ? [
    allowRule('allow-firewall-https-ingress', auditPriorities.relay['allow-firewall-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.firewall], [subnetPrefixes.relay], ['443', '31443'])
  ] : group.key == 'pii' ? [
    allowRule('allow-apim-https-ingress', piiPriorities['allow-apim-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.apim], [subnetPrefixes.pii], ['443', '31443'])
  ] : [], [
    allowRule('allow-azure-load-balancer-ingress', acaPriorities[group.key]['allow-azure-load-balancer-ingress'].priority, 'Inbound', 'Tcp', ['AzureLoadBalancer'], [subnetPrefixes[group.key]], ['30000-32767'])
    allowRule('allow-aca-internal-ingress', acaPriorities[group.key]['allow-aca-internal-ingress'].priority, 'Inbound', '*', [subnetPrefixes[group.key]], [subnetPrefixes[group.key]], ['*'])
    allowRule('allow-aca-internal-egress', acaPriorities[group.key]['allow-aca-internal-egress'].priority, 'Outbound', '*', [subnetPrefixes[group.key]], [subnetPrefixes[group.key]], ['*'])
    allowRule('allow-entra-egress', acaPriorities[group.key]['allow-entra-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes[group.key]], ['AzureActiveDirectory'], ['443'])
    allowRule('allow-monitor-egress', acaPriorities[group.key]['allow-monitor-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes[group.key]], ['AzureMonitor'], ['443'])
    allowRule('allow-mcr-egress', acaPriorities[group.key]['allow-mcr-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes[group.key]], ['MicrosoftContainerRegistry'], ['443'])
    allowRule('allow-afd-first-party-egress', acaPriorities[group.key]['allow-afd-first-party-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes[group.key]], ['AzureFrontDoor.FirstParty'], ['443'])
    allowRule('allow-firewall-routed-public-https-egress', acaPriorities[group.key]['allow-firewall-routed-public-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes[group.key]], ['Internet'], ['443'])
  ])
}), buildEnabled ? [{
  key: 'build'
  suffix: 'build'
  rules: [
    allowRule('allow-internet-egress', buildRules['allow-internet-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.build], ['Internet'], buildRules['allow-internet-egress'].destinationPorts)
    { name: 'deny-any-ingress', properties: denyProperties('Inbound', buildRules['deny-any-ingress'].priority) }
    { name: 'deny-any-egress', properties: denyProperties('Outbound', buildRules['deny-any-egress'].priority) }
  ]
}] : [], certificateEnabled ? [{ key: 'acme', suffix: 'acme', rules: [] }] : [])

// 同じNSGを「作成」と「既存参照」の両方へ宣言しないよう、先に名前を分けます。
// 各ループの宣言名を重複させず、初回・再up・途中再開を同じ仕組みで扱います。
var nsgResourceNames = map(activeNsgDefinitions, group => 'nsg-${resourcePrefix}-${group.suffix}')
var newNsgResourceNames = filter(nsgResourceNames, nsgName => !contains(existingNetworkSecurityGroupNames, nsgName))
var existingNsgResourceNames = filter(nsgResourceNames, nsgName => contains(existingNetworkSecurityGroupNames, nsgName))

// 初回・途中再開時に不足している NSG 本体だけを作ります。
// 稼働中 AppGW の NSG へ空の properties を再 PUT すると、既存の必須規則が
// その要求に含まれず Azure の検査で拒否されます。既存本体は更新せず、下の
// 子リソースで既知の規則を毎回更新し、後続の動的規則もそのまま保持します。
resource createdNsgs 'Microsoft.Network/networkSecurityGroups@2025-01-01' = [for nsgName in newNsgResourceNames: {
  name: nsgName
  location: location
  tags: tags
  properties: {}
}]

// 専用Tags APIのscopeに使う、既存分だけの参照。NSG本体は再PUTしません。
resource nsgs 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = [for nsgName in existingNsgResourceNames: {
  name: nsgName
}]

// 初回と再配備の両方で、所有するNSGのリソースログを同じ宛先へ送ります。
var nsgDiagnosticKeys = toObject(activeNsgDefinitions,
  group => 'nsg-${resourcePrefix}-${group.suffix}',
  group => 'nsg-${group.suffix}')
resource createdNsgDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = [for (nsgName, i) in newNsgResourceNames: {
  scope: createdNsgs[i]
  name: 'core-audit'
  properties: diagnosticSettingProperties[nsgDiagnosticKeys[nsgName]]
}]
resource existingNsgDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = [for (nsgName, i) in existingNsgResourceNames: {
  scope: nsgs[i]
  name: 'core-audit'
  properties: diagnosticSettingProperties[nsgDiagnosticKeys[nsgName]]
}]

// 既存 NSG の tags 変更も反映します。専用 Tags API は規則の配列を送らず、
// NSG 本体の再 PUT を避けたまま、通常の tags 入力を更新できます。
// https://learn.microsoft.com/rest/api/resources/tags/create-or-update-at-scope
resource nsgTagUpdates 'Microsoft.Resources/tags@2021-04-01' = [for (nsgName, i) in existingNsgResourceNames: {
  scope: nsgs[i]
  name: 'default'
  properties: { tags: tags }
  dependsOn: [createdNsgs]
}]

// 構築入力はAzure提供DNSに固定します。この基盤通信にNSGの明示Allowは不要です。
var staticNsgRules = flatten(map(range(0, length(activeNsgDefinitions)), i => map(activeNsgDefinitions[i].rules,
  rule => { nsgIndex: i, rule: rule })))

// IP 確定を待たずに設定できる Azure 基盤向け通信の許可を登録します。
@batchSize(1)
resource staticSecurityRules 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for entry in staticNsgRules: {
  // 作成分と既存分の両方を参照するため、共通の親名を含めた子リソース名を使います。
  name: '${nsgResourceNames[entry.nsgIndex]}/${entry.rule.name}'
  properties: entry.rule.properties
  // 初回は NSG 本体の作成後に規則を登録。既存の場合も規則の変更を省略しません。
  dependsOn: [createdNsgs, nsgTagUpdates]
}]

// Bastion 専用 NSG は規則全体を管理し、接続元を変更した際も古い許可を残しません。
func bastionAddresses(selectors array, clientCidrs array) array =>
  contains(selectors, 'cidrs:bastionClients') ? clientCidrs : map(selectors, selector => split(selector, ':')[1])

resource bastionNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' = if (bastionEnabled) {
  name: 'nsg-${resourcePrefix}-bastion'
  location: location
  tags: tags
  properties: {
    securityRules: map(activeBastionRules, entry => entry.value.access == 'Deny' ? {
      name: entry.key
      properties: denyProperties(entry.value.direction, entry.value.priority)
    } : allowRule(entry.key, entry.value.priority, entry.value.direction, entry.value.protocol,
      bastionAddresses(entry.value.source, bastionAllowedSourceCidrs),
      bastionAddresses(entry.value.destination, bastionAllowedSourceCidrs),
      entry.value.destinationPorts))
  }
}

resource bastionNsgDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (bastionEnabled) {
  scope: bastionNsg
  name: 'diag-${resourcePrefix}-bastion-nsg'
  properties: diagnosticSettingProperties['nsg-bastion']
}

var routeTableDefinitions = concat([
  { key: 'agw', suffix: 'agw' }
  { key: 'apim', suffix: 'apim' }
  { key: 'management', suffix: 'management' }
  { key: 'broker', suffix: 'broker' }
], acaSubnetGroups, buildEnabled ? [{ key: 'build', suffix: 'build' }] : [])

// 親ルート表の PUT は routes を省略しても既存経路を消すため、azd が読み取った
// 書込可能な既存経路を明示して保持します。初回だけ空の配列になります。
// AppGW → 内部 HTTPS バックエンドの実 VIP /32 は、後続で追加します。
// 本体の更新は省略せず、タグや BGP 伝搬設定の変更も同時に反映します。
// true=伝搬という利用者設定を ARM の disable... へここだけで反転します。
resource routeTables 'Microsoft.Network/routeTables@2025-01-01' = [for table in routeTableDefinitions: {
  name: 'rt-${resourcePrefix}-${table.suffix}'
  location: location
  tags: tags
  properties: {
    // User settings are affirmative: true propagates, false suppresses.
    // Azure's native property is negative, so invert only at this boundary.
    // An independent VNet has no gateway routes; propagation defaults to true.
    disableBgpRoutePropagation: contains(['relay', 'index', 'broker', 'pii', 'build'], table.key) ? true : !(config.?bgpRoutePropagation[table.key] ?? true)
    routes: existingRouteTableRoutes[?'rt-${resourcePrefix}-${table.suffix}'] ?? []
  }
}]

resource portalRouteTable 'Microsoft.Network/routeTables@2025-01-01' = {
  name: 'rt-${resourcePrefix}-portal'
  location: location
  tags: tags
  properties: {
    disableBgpRoutePropagation: true
    routes: existingRouteTableRoutes[?'rt-${resourcePrefix}-portal'] ?? []
  }
}
resource portalRoutes 'Microsoft.Network/routeTables/routes@2025-01-01' = [for route in [
  { name: 'default-egress', prefix: '0.0.0.0/0' }
  { name: 'agw-return', prefix: subnetPrefixes.agw }
]: {
  parent: portalRouteTable
  name: route.name
  properties: { addressPrefix: route.prefix, nextHopType: 'VirtualAppliance', nextHopIpAddress: firewall.properties.ipConfigurations[0].properties.privateIPAddress }
}]

resource certificateRouteTable 'Microsoft.Network/routeTables@2025-01-01' = if (certificateEnabled) {
  name: 'rt-${resourcePrefix}-acme'
  location: location
  tags: tags
  properties: {
    disableBgpRoutePropagation: true
    routes: existingRouteTableRoutes[?'rt-${resourcePrefix}-acme'] ?? []
  }
}
resource certificateRoute 'Microsoft.Network/routeTables/routes@2025-01-01' = if (certificateEnabled) {
  parent: certificateRouteTable
  name: 'default-egress'
  properties: { addressPrefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance', nextHopIpAddress: firewall.properties.ipConfigurations[0].properties.privateIPAddress }
}

// Portal、Broker、本文監査、証明書Jobの各ACA環境に委任サブネットを用意します。
resource vnet 'Microsoft.Network/virtualNetworks@2025-01-01' = {
  name: 'vnet-${resourcePrefix}'
  location: location
  tags: tags
  // existing 参照だけでは新規 NSG の作成待ちにならないため、順序を明示します。
  dependsOn: [createdNsgs]
  properties: {
    addressSpace: { addressPrefixes: addressSpaces }
    dhcpOptions: { dnsServers: dnsServers }
    subnets: concat([
      {
        name: subnetNames.agw
        properties: {
          addressPrefix: subnetPrefixes.agw
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[0]) }
          routeTable: { id: routeTables[0].id }
          defaultOutboundAccess: false
        }
      }
      {
        name: subnetNames.firewall
        properties: {
          addressPrefix: subnetPrefixes.firewall
        }
      }
      {
        name: subnetNames.apim
        properties: {
          addressPrefix: subnetPrefixes.apim
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[1]) }
          routeTable: { id: routeTables[1].id }
          defaultOutboundAccess: false
          // VNet 内 APIM が Key Vault の Named Value を利用する要件。
          serviceEndpoints: [{ service: 'Microsoft.KeyVault' }]
        }
      }
      {
        name: subnetNames.pep
        properties: {
          addressPrefix: subnetPrefixes.pep
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[2]) }
          privateEndpointNetworkPolicies: 'NetworkSecurityGroupEnabled'
          defaultOutboundAccess: false
        }
      }
      {
        name: subnetNames.management
        properties: {
          addressPrefix: subnetPrefixes.management
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[3]) }
          routeTable: { id: routeTables[2].id }
          defaultOutboundAccess: false
        }
      }

    ], [
      {
        name: subnetNames.portal
        properties: {
          addressPrefix: subnetPrefixes.portal
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[4]) }
          routeTable: { id: portalRouteTable.id }
          delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
          defaultOutboundAccess: false
        }
      }
      {
        name: subnetNames.broker
        properties: {
          addressPrefix: subnetPrefixes.broker
          networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', nsgResourceNames[5]) }
          routeTable: { id: routeTables[3].id }
          delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
          defaultOutboundAccess: false
        }
      }
    ], auditEnabled ? [{
      name: subnetNames.relay
      properties: {
        addressPrefix: subnetPrefixes.relay
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-relay') }
        routeTable: { id: routeTables[4].id }
        delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
        defaultOutboundAccess: false
      }
    }
    {
      name: subnetNames.index
      properties: {
        addressPrefix: subnetPrefixes.index
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-index') }
        routeTable: { id: routeTables[5].id }
        delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
        defaultOutboundAccess: false
      }
    }] : [], piiEnabled ? [{
      name: subnetNames.pii
      properties: {
        addressPrefix: endsWith(subnetPrefixes.pii, '/26') ? subnetPrefixes.pii : fail('Use a dedicated /26 for the PII environment.')
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-pii') }
        routeTable: { id: routeTables[piiRouteIndex].id }
        delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
        defaultOutboundAccess: false
      }
    }] : [], certificateEnabled ? [{
      name: subnetNames.acme
      properties: {
        addressPrefix: subnetPrefixes.acme
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-acme') }
        routeTable: { id: certificateRouteTable!.id }
        delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
        defaultOutboundAccess: false
      }
    }] : [], firewallCaEnabled ? [{
      name: subnetNames.inspection
      properties: {
        addressPrefix: subnetPrefixes.inspection
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-inspection') }
        routeTable: { id: resourceId('Microsoft.Network/routeTables', 'rt-${resourcePrefix}-inspection') }
        natGateway: { id: resourceId('Microsoft.Network/natGateways', 'ng-${resourcePrefix}-firewall-ca') }
        delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
        defaultOutboundAccess: false
      }
    }] : [], buildEnabled ? [{
      name: subnetNames.build
      properties: {
        addressPrefix: subnetPrefixes.build
        networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', 'nsg-${resourcePrefix}-build') }
        routeTable: { id: routeTables[length(routeTableDefinitions) - 1].id }
        defaultOutboundAccess: false
      }
    }] : [], bastionEnabled ? [{
      name: subnetNames.bastion
      properties: {
        addressPrefix: subnetPrefixes.bastion
        networkSecurityGroup: { id: bastionNsg!.id }
        defaultOutboundAccess: false
      }
    }] : [])
  }
}

// Foundry は OpenAI / Cognitive / Services で DNS suffix が異なります。１種類だけ作ると API によって外へ解決されます。
var zoneDefinitions = [
  { key: 'foundryCognitive', name: 'privatelink.cognitiveservices.azure.com' }
  { key: 'foundryOpenAi', name: 'privatelink.openai.azure.com' }
  { key: 'foundryServices', name: 'privatelink.services.ai.azure.com' }
  { key: 'keyVault', name: 'privatelink.vaultcore.azure.net' }
]

// Foundry の API 群と Key Vault の Private Link 用 DNS Zone。名前は Azure の標準 suffix に合わせます。
resource privateDnsZones 'Microsoft.Network/privateDnsZones@2024-06-01' = [for zone in zoneDefinitions: {
  name: zone.name
  location: 'global'
  tags: tags
}]

// この VNet から Private DNS を引けるように関連付けます。VM の名前を自動登録するリンクではありません。
resource privateDnsLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [for (zone, i) in zoneDefinitions: {
  parent: privateDnsZones[i]
  name: 'link-${resourcePrefix}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    resolutionPolicy: 'Default'
    virtualNetwork: { id: vnet.id }
  }
}]

// Firewall の固定公開 IP。管理 VM 等の外向き通信の送信元になります。
resource firewallPublicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = {
  name: 'pip-afw-${resourcePrefix}'
  location: location
  tags: tags
  zones: empty(zones) ? null : zones
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

// 利用者が接続する AppGW の固定公開 IP。標準では本体と公開 IP の両方を Azure の自動配置に任せます。
resource appGatewayPublicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = {
  name: 'pip-agw-${resourcePrefix}'
  location: location
  tags: tags
  zones: empty(appGatewayZones) ? null : appGatewayZones
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

// 内部 APIM の Azure 管理通信に使う固定公開 IP。
// ゾーン対応リージョンではゾーン指定を省略した Standard IP もゾーン冗長です。
// https://learn.microsoft.com/azure/virtual-network/ip-services/public-ip-addresses#availability-zone
resource apimManagementIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = {
  name: 'pip-${apimServiceName}-management'
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
    dnsSettings: { domainNameLabel: apimServiceName }
  }
}

resource bastionPublicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = if (bastionEnabled) {
  name: 'pip-${resourcePrefix}-bastion'
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

module bastion 'bastion-host.bicep' = if (bastionEnabled) {
  name: '${resourcePrefix}-bastion-host'
  params: {
    resourceStem: resourcePrefix
    location: location
    tags: tags
    diagnosticSettingProperties: diagnosticSettingProperties['bastion-logs']
  }
  dependsOn: [vnet, bastionPublicIp]
}

// Firewall CA Job の公開 IP は基盤本体より先に作成されます。
var publicIpNames = union({
  afw: firewallPublicIp.name
  agw: appGatewayPublicIp.name
  apim: apimManagementIp.name
  'firewall-ca': 'pip-${resourcePrefix}-firewall-ca-egress'
}, bastionEnabled ? { bastion: bastionPublicIp!.name } : {})

module publicIpDiagnostics '../monitoring/public-ip-diagnostics.bicep' = {
  name: '${resourcePrefix}-public-ip-diagnostics'
  params: {
    resourceStem: resourcePrefix
    publicIpNames: publicIpNames
    settings: toObject(items(publicIpNames), entry => entry.key, entry => diagnosticSettingProperties['pip-${entry.key}'])
  }
}

// Only initial provisioning owns the parent Policy PUT. Once it exists,
// core deployments keep the live policy and the dedicated CA applier owns its CA.
var firewallPolicyName = 'afwp-${resourcePrefix}'
var firewallPolicyId = resourceId('Microsoft.Network/firewallPolicies', firewallPolicyName)
resource initialFirewallPolicy 'Microsoft.Network/firewallPolicies@2025-01-01' = if (firewallTlsInspection.createPolicy) {
  name: firewallPolicyName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${firewallTlsInspection.managedIdentityResourceId}': {} }
  }
  properties: {
    sku: { tier: 'Premium' }
    threatIntelMode: firewallSettings.?threatIntelMode ?? 'Alert'
    intrusionDetection: {
      mode: firewallSettings.?idpsMode ?? 'Deny'
      configuration: {
        privateRanges: config.generatedIdpsPrivateRanges
        ...(empty(firewallSettings.?signatureOverrides ?? []) ? {} : { signatureOverrides: firewallSettings.signatureOverrides })
        bypassTrafficSettings: []
      }
    }
    transportSecurity: {
      certificateAuthority: {
        name: firewallTlsInspection.intermediateCaName
        keyVaultSecretId: firewallTlsInspection.intermediateCaSecretId
      }
    }
    dnsSettings: {
      enableProxy: true
      servers: []
    }
    // Keep private-destination non-SNAT for network rules; IDPS ranges above
    // are distinct from these SNAT private ranges.
    snat: { privateRanges: snatPrivateRanges }
  }
}

var apimPlatformDependencies = [
  { name: 'storage', destinations: [apimStorageTag], ports: ['443'] }
  { name: 'sql', destinations: [apimSqlTag], ports: ['1433'] }
  { name: 'key-vault', destinations: ['AzureKeyVault'], ports: ['443'] }
  { name: 'monitor', destinations: ['AzureMonitor'], ports: ['1886', '443'] }
  { name: 'entra', destinations: ['AzureActiveDirectory'], ports: ['443'] }
  { name: 'credential-manager', destinations: ['AzureConnectors'], ports: ['443'] }
]
var managementPlatformDependencies = [
  { name: 'entra', destinations: ['AzureActiveDirectory'] }
  { name: 'arm', destinations: ['AzureResourceManager'] }
  { name: 'monitor', destinations: ['AzureMonitor'] }
]

// APIM / VM が Azure 基盤を利用するための許可。SQL 1433 は APIM 内部基盤向けで、業務 DB の作成ではありません。
resource platformRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  dependsOn: [initialFirewallPolicy]
  name: '${firewallPolicyName}/rcg-platform'
  properties: {
    priority: 300
    ruleCollections: [
      {
        name: 'allow-apim-platform'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: concat(map(apimPlatformDependencies, dependency => {
          name: 'allow-apim-${dependency.name}'
          ruleType: 'NetworkRule'
          sourceAddresses: [subnetPrefixes.apim]
          destinationAddresses: dependency.destinations
          destinationPorts: dependency.ports
          ipProtocols: ['TCP']
        }), [
          {
            // APIM's managed platform has its own time dependency. It is
            // independent of the Linux management host's configured NTP.
            name: 'allow-apim-ntp'
            ruleType: 'NetworkRule'
            sourceAddresses: [subnetPrefixes.apim]
            // APIM and Firewall resolve NTP independently; allow UDP123 without an FQDN.
            // The subnet NSG separately limits this UDP123 flow to Internet.
            destinationAddresses: ['*']
            destinationPorts: ['123']
            ipProtocols: ['UDP']
          }
        ])
      }
      {
        name: 'allow-management-platform'
        priority: 210
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: concat(map(managementPlatformDependencies, dependency => {
          name: 'allow-management-${dependency.name}'
          ruleType: 'NetworkRule'
          sourceAddresses: [subnetPrefixes.management]
          destinationAddresses: dependency.destinations
          destinationPorts: ['443']
          ipProtocols: ['TCP']
        }), [{
          name: 'allow-management-windows-activation'
          ruleType: 'NetworkRule'
          sourceAddresses: [subnetPrefixes.management]
          destinationFqdns: ['azkms.core.windows.net']
          destinationPorts: ['1688']
          ipProtocols: ['TCP']
        }])
      }


    ]
  }
}

// APIM の TLS 証明書確認6宛先と内部 PKI 1宛先。証明書の発行・購入 API ではありません。
// 管理 VM でも既存の互換到達性を保持します。全7宛先の必須利用は未確認です。
var certificateFqdns = [
  'mscrl.microsoft.com'
  'crl.microsoft.com'
  'oneocsp.microsoft.com'
  'cacerts.digicert.com'
  'crl3.digicert.com'
  'csp.digicert.com'
  'issuer.pki.azure.com'
]
// 共通配布先は固定。CAの業務選択と、この基盤で構築する2公開Hostだけを差し込みます。
var managementServiceFqdns = union([
  'management.azure.com'
  'cdn.oneget.org'
  'cdn.powershellgallery.com'
  '*.powershellgallery.com'
  'go.microsoft.com'
  'aka.ms'
], [gatewayPublicHostName, portalPublicHostName])
// ACA と同じ構築リージョンの共有 Dev gateway。各資源の操作認可は MI/RBAC で制限します。
// https://github.com/Azure/azure-cli/blob/51552fd56854d33f646a031bbbf024cf1fbc4d42/src/azure-cli/azure/cli/command_modules/containerapp/custom.py
var acaDevFqdn = '${toLower(replace(location, ' ', ''))}.azurecontainerapps.dev'
// APIM の Azure 管理基盤に必要な Windows Update 配布先。
var windowsUpdateFqdns = [
  '*.update.microsoft.com'
  '*.ctldl.windowsupdate.com'
  'ctldl.windowsupdate.com'
  'download.windowsupdate.com'
  '*.windowsupdate.com'
  '*.delivery.mp.microsoft.com'
  'go.microsoft.com'
]
// Linux ビルドVMとコンテナの Ubuntu パッケージ取得先。
var linuxPackageFqdns = [
  'azure.archive.ubuntu.com'
  'archive.ubuntu.com'
  'security.ubuntu.com'
  'packages.microsoft.com'
]
var apimInfrastructureFqdns = [
  'azurewatsonanalysis-prod.${environment().suffixes.storage}'
  '*.data.microsoft.com'
  'azureprofiler.trafficmanager.net'
  'shavamanifestazurecdnprod1.azureedge.net'
  'shavamanifestcdnprod1.azureedge.net'
  'wdcp.microsoft.com'
  'wdcpalt.microsoft.com'
  'dc.services.visualstudio.com'
]

// Writes to the same Firewall Policy must settle serially, including when an
// existing Firewall is attached. There is no Internet/* Network rule fallback.
// 外部依存先の FQDN 許可。Linux パッケージ、ACME、DNS API 等に限定し、任意 Internet 全許可にはしません。
resource egressRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  name: '${firewallPolicyName}/rcg-egress'
  dependsOn: [platformRules]
  properties: {
    priority: 400
    ruleCollections: concat([
      {
        name: 'allow-apim-egress'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: concat([
          {
            name: 'allow-apim-certificate-validation'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Http', port: 80 }, { protocolType: 'Https', port: 443 }]
            targetFqdns: certificateFqdns
            terminateTLS: false
          }
          {
            name: 'allow-apim-windows-update'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Http', port: 80 }, { protocolType: 'Https', port: 443 }]
            targetFqdns: filter(windowsUpdateFqdns, fqdn => fqdn != 'go.microsoft.com')
            terminateTLS: false
          }
          {
            // Microsoft's FWLink host is an APIM internal infrastructure dependency.
            name: 'allow-apim-microsoft-redirect'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Http', port: 80 }, { protocolType: 'Https', port: 443 }]
            targetFqdns: filter(windowsUpdateFqdns, fqdn => fqdn == 'go.microsoft.com')
            terminateTLS: false
          }
          {
            // Azure Public の監視用共通 FQDN。AzureMonitor タグの Network Rule が先に評価される。
            name: 'allow-apim-monitor-ingestion'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: ['gcs.prod.warm.ingestion.monitoring.azure.com']
            terminateTLS: false
          }
          {
            name: 'allow-apim-platform-diagnostics'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: filter(apimInfrastructureFqdns, fqdn => !contains([
              'wdcp.microsoft.com'
              'wdcpalt.microsoft.com'
              'dc.services.visualstudio.com'
            ], fqdn))
            terminateTLS: false
          }
          {
            name: 'allow-apim-windows-defender'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: filter(apimInfrastructureFqdns, fqdn => contains([
              'wdcp.microsoft.com'
              'wdcpalt.microsoft.com'
            ], fqdn))
            terminateTLS: false
          }
          {
            // Retain the existing diagnostic allowance; the APIM instance sender is unconfirmed.
            name: 'allow-apim-portal-diagnostics'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: filter(apimInfrastructureFqdns, fqdn => fqdn == 'dc.services.visualstudio.com')
            terminateTLS: false
          }
          {
            name: 'allow-apim-approved-services'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            // 常設の基底は既FIX証明書規則の同src/HTTPS443/TLSfalseと重複し、許可を拡張しません。
            targetFqdns: union(['oneocsp.microsoft.com'], generatedApimServiceFqdns)
            terminateTLS: false
          }
        ], empty(apimMonitorEventHubNamespace) ? [] : [
          {
            name: 'allow-apim-monitor-eventhub'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.apim]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: ['${apimMonitorEventHubNamespace}.servicebus.windows.net']
            terminateTLS: false
          }
        ])
      }

      {
        name: 'allow-management-egress'
        priority: 210
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: [
          {
            name: 'allow-management-certificate-validation'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Http', port: 80 }, { protocolType: 'Https', port: 443 }]
            targetFqdns: certificateFqdns
            terminateTLS: false
          }
          {
            name: 'allow-management-windows-update'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Https', port: 443 }]
            fqdnTags: ['WindowsUpdate']
            terminateTLS: false
          }
          {
            name: 'allow-management-windows-entra'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: [
              'enterpriseregistration.windows.net'
              'login.microsoftonline.com'
              'device.login.microsoftonline.com'
              'pas.windows.net'
              'aadcdn.msauth.net'
              'aadcdn.msftauth.net'
              'logincdn.msauth.net'
              'logincdn.msftauth.net'
            ]
            terminateTLS: false
          }
          {
            name: 'allow-management-azure-cli-installer'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: ['aka.ms', 'azcliprod.blob.${environment().suffixes.storage}']
            terminateTLS: false
          }
          {
            name: 'allow-management-aca-dev-https'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: [acaDevFqdn]
            terminateTLS: false
          }
          {
            name: 'allow-management-approved-services'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.management]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: managementServiceFqdns
            terminateTLS: false
          }
        ]
      }
    ], buildEnabled ? [{
      name: 'allow-build-egress'
      priority: 220
      ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
      action: { type: 'Allow' }
      rules: [
        {
          name: 'allow-build-ubuntu-packages'
          ruleType: 'ApplicationRule'
          sourceAddresses: [subnetPrefixes.build]
          protocols: [{ protocolType: 'Http', port: 80 }, { protocolType: 'Https', port: 443 }]
          targetFqdns: linuxPackageFqdns
          terminateTLS: false
        }
        {
          name: 'allow-build-image-dependencies'
          ruleType: 'ApplicationRule'
          sourceAddresses: [subnetPrefixes.build]
          protocols: [{ protocolType: 'Https', port: 443 }]
          targetFqdns: [
            'github.com'
            '*.github.com'
            '*.githubusercontent.com'
            'registry.npmjs.org'
            'nodejs.org'
            'api.nuget.org'
            'mcr.microsoft.com'
            '*.data.mcr.microsoft.com'
            'auth.docker.io'
            'registry-1.docker.io'
            'production.cloudflare.docker.com'
            'production.cloudfront.docker.com'
            '*.r2.cloudflarestorage.com'
            'deb.debian.org'
            'security.debian.org'
            'pypi.org'
            'files.pythonhosted.org'
            'cdn.powershellgallery.com'
          ]
          terminateTLS: false
        }
      ]
    }] : [])
  }
}

// ACA の環境作成時から管理通信を許可します。アプリ用 PE 規則は IP 確定後に加えます。
resource auditPlatformRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = if (auditEnabled) {
  name: '${firewallPolicyName}/rcg-relay-index'
  properties: {
    priority: 340
    ruleCollections: [
      {
        name: 'relay-index-aca-platform-network'
        priority: 150
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformNetworkRules([subnetPrefixes.relay, subnetPrefixes.index])
      }
      {
        name: 'relay-index-aca-platform-https'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformApplicationRules([subnetPrefixes.relay, subnetPrefixes.index], split(az.environment().authentication.loginEndpoint, '/')[2])
      }
    ]
  }
  dependsOn: [egressRules]
}

resource piiPlatformRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = if (piiEnabled) {
  name: '${firewallPolicyName}/rcg-pii'
  properties: {
    priority: 345
    ruleCollections: [
      {
        name: 'pii-aca-platform-network'
        priority: 150
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformNetworkRules([subnetPrefixes.pii])
      }
      {
        name: 'pii-aca-platform-https'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformApplicationRules([subnetPrefixes.pii], split(az.environment().authentication.loginEndpoint, '/')[2])
      }
    ]
  }
  dependsOn: [egressRules, auditPlatformRules]
}

// 既存の Firewall では規則の反映と本体の更新が競合するため、有効な規則グループをすべて待ちます。
resource firewall 'Microsoft.Network/azureFirewalls@2025-01-01' = {
  name: 'afw-${resourcePrefix}'
  location: location
  tags: tags
  zones: empty(zones) ? null : zones
  dependsOn: [egressRules, auditPlatformRules, piiPlatformRules]
  properties: {
    sku: { name: 'AZFW_VNet', tier: 'Premium' }
    firewallPolicy: { id: firewallPolicyId }
    ipConfigurations: [{
      name: 'fwipcfg'
      properties: {
        subnet: { id: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.firewall) }
        publicIPAddress: { id: firewallPublicIp.id }
      }
    }]
  }
}

// AppGW 側の /32 は実 VIP が確定してから追加します。
// Firewall の Application Rule は SNAT を行います。監査中継から APIM へは VNet 内の直接経路を使います。
var initialRoutes = concat([
  { tableIndex: 1, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }
  { tableIndex: 1, name: 'apim-management-direct', prefix: 'ApiManagement', nextHopType: 'Internet' }
  { tableIndex: 2, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }
  { tableIndex: 3, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }
], auditEnabled
  ? [
    { tableIndex: 4, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }
    { tableIndex: 5, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }
  ]
  : [{ tableIndex: 1, name: 'agw-return-via-firewall', prefix: subnetPrefixes.agw, nextHopType: 'VirtualAppliance' }],
  piiEnabled ? [{ tableIndex: piiRouteIndex, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }] : [],
  buildEnabled ? [{ tableIndex: length(routeTableDefinitions) - 1, name: 'default-egress', prefix: '0.0.0.0/0', nextHopType: 'VirtualAppliance' }] : [])

// APIM と VM の外向き通信を Firewall へ送り、APIM の管理通信には必要な直接経路を残します。
@batchSize(1)
resource routes 'Microsoft.Network/routeTables/routes@2025-01-01' = [for route in initialRoutes: {
  parent: routeTables[route.tableIndex]
  name: route.name
  properties: union({
    addressPrefix: route.prefix
    nextHopType: route.nextHopType
  }, route.nextHopType == 'VirtualAppliance' ? {
    nextHopIpAddress: firewall.properties.ipConfigurations[0].properties.privateIPAddress
  } : {})
}]

output vnetId string = vnet.id
output subnetIds object = union({
  agw: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.agw)
  firewall: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.firewall)
  apim: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.apim)
  pep: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.pep)
  management: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.management)
  portal: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.portal)
  broker: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.broker)
}, piiEnabled ? {
  pii: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.pii)
} : {}, auditEnabled ? {
  relay: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.relay)
  index: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.index)
} : {}, buildEnabled ? { build: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.build) } : {}, certificateEnabled ? { acme: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.acme) } : {}, firewallCaEnabled ? { inspection: resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, subnetNames.inspection) } : {}, bastionEnabled ? { bastion: '${vnet.id}/subnets/${subnetNames.bastion}' } : {})
output subnetPrefixes object = subnetPrefixes
output nsgNames object = union({ agw: nsgResourceNames[0], apim: nsgResourceNames[1], pep: nsgResourceNames[2], management: nsgResourceNames[3], portal: nsgResourceNames[4], broker: nsgResourceNames[5] }, piiEnabled ? { pii: 'nsg-${resourcePrefix}-pii' } : {}, auditEnabled ? { relay: nsgResourceNames[6], index: nsgResourceNames[7] } : {}, buildEnabled ? { build: 'nsg-${resourcePrefix}-build' } : {}, certificateEnabled ? { acme: 'nsg-${resourcePrefix}-acme' } : {}, firewallCaEnabled ? { inspection: 'nsg-${resourcePrefix}-inspection' } : {})
output routeTableNames object = union({ agw: routeTables[0].name, apim: routeTables[1].name, management: routeTables[2].name, broker: routeTables[3].name }, piiEnabled ? { pii: routeTables[piiRouteIndex].name } : {}, auditEnabled ? { relay: routeTables[4].name, index: routeTables[5].name } : {}, buildEnabled ? { build: routeTables[length(routeTableDefinitions) - 1].name } : {}, certificateEnabled ? { acme: certificateRouteTable!.name } : {}, firewallCaEnabled ? { inspection: 'rt-${resourcePrefix}-inspection' } : {})
output privateDnsZoneIds object = {
  foundryCognitive: privateDnsZones[0].id
  foundryOpenAi: privateDnsZones[1].id
  foundryServices: privateDnsZones[2].id
  keyVault: privateDnsZones[3].id
}
output firewallId string = firewall.id
output firewallPolicyName string = firewallPolicyName
output monitoredResourceIds array = concat([vnet.id, firewall.id, firewallPolicyId, portalRouteTable.id], map(nsgResourceNames, nsgName => resourceId('Microsoft.Network/networkSecurityGroups', nsgName)), map(routeTableDefinitions, definition => resourceId('Microsoft.Network/routeTables', 'rt-${resourcePrefix}-${definition.suffix}')), certificateEnabled ? [certificateRouteTable!.id] : [], bastionEnabled ? [bastionNsg!.id] : [])
output firewallPrivateIp string = firewall.properties.ipConfigurations[0].properties.privateIPAddress
output firewallPublicIpAddress string = firewallPublicIp.properties.ipAddress
output appGatewayPublicIpId string = appGatewayPublicIp.id
output appGatewayPublicIpAddress string = appGatewayPublicIp.properties.ipAddress
output apimManagementPublicIpId string = apimManagementIp.id
output managementBastion object = bastionEnabled ? {
  id: bastion!.outputs.id
  subnetId: '${vnet.id}/subnets/${subnetNames.bastion}'
  networkSecurityGroupId: bastionNsg!.id
  publicIpId: bastionPublicIp!.id
  publicIpAddress: bastionPublicIp!.properties.ipAddress
  dnsName: bastion!.outputs.dnsName
} : {}
