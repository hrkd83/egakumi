// 作成済みリソースの実 IP を受け取り、ネットワークの宛先を確定します。
// IP を仮定せず、APIM・VM・Private Endpoint の出力を使って NSG と UDR を設定します。
// 許可規則を先に用意してから最終の拒否規則を適用し、必要な通信まで先に閉じない順序にします。

targetScope = 'resourceGroup'

import { allowRule, denyProperties } from './nsg/rule-properties.bicep'

@description('ネットワーク資源に付ける共通名。製品名と環境名から作ります。')
param resourcePrefix string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}
@description('親から受け取る検証済みの設定値。このモジュールが担当する項目だけを参照します。')
param config object = {}
@description('Private DNS の解決を有効にする VNet のリソース ID。')
param vnetId string
@description('用途別サブネットの CIDR。NSG と Firewall で送信元の範囲として参照します。')
param subnetPrefixes object
@description('network.bicep で作成した用途別 NSG の名前。追加規則だけを後から設定します。')
param nsgNames object
@description('network.bicep で作成したルートテーブル名。監査中継の VIP 向け UDR の追加先です。')
param routeTableNames object
@description('管理 VM の配備ツール用ルールを追加する既存 Firewall Policy の名前。')
param firewallPolicyName string
@description('Firewall の確定済みプライベート IP。UDR の next hop として使います。')
param firewallPrivateIp string
@description('同じ VNet の Firewall の公開 IP。AppGW の公開入口 443 へ入る通信の送信元 IP に使います。')
param firewallPublicIpAddress string
@minLength(1)
@description('内部 APIM の作成後に割り当てられたプライベート IP。DNSと中継を許可する宛先に使います。')
param apimPrivateIp string
@minLength(1)
@description('APIM 自身の完全なゲートウェイ名。azure-api.net 全体を独自 DNS で上書きしないでください。')
param apimGatewayFqdn string
@minLength(1)
@description('Foundry と Document Intelligence の PE に割り当てられた全 IP。OpenAI / Cognitive / Services の通信先を許可します。')
param foundryPrivateIps array
@minLength(1)
@description('共用Key Vault PEの全IP。ACAや管理VMの接続に使います。')
param keyVaultPrivateIps array
@minLength(1)
@description('APIM参照専用Key Vault PEの全IP。APIM、Brokerと保守用管理VMが接続します。')
param apimKeyVaultPrivateIps array
@minLength(1)
@description('collectPlatformの監査Blob PEに割り当てられた全NIC実IP。')
param auditPlatformBlobPrivateIps array
@minLength(1)
@description('基盤側以外の Foundry 監査 Blob PE に割り当てられた全 NIC 実 IP。')
param auditFoundryBlobPrivateIps array
@minLength(1)
@description('維持管理資料専用 Blob PE の全 NIC 実 IP。管理 VM からだけ接続します。')
param maintenanceBlobPrivateIps array
param auditPrivateIp string = ''
param eventHubPrivateIps array = []
@minLength(1)
@description('管理 VM の確定済みプライベート IP。運用操作と内部接続の通信元・宛先に使います。')
param managementPrivateIp string
@description('既設の承認済み踏み台からの RDP を使う場合の IPv4 CIDR。専用 Bastion を作る構成では空。')
param rdpSourceCidrs array = []
@description('構築したAppGWの公開IP。ACAから通常HTTPSの入口へ戻る送信先。')
param appGatewayPublicIpAddress string

var coreVaultAddresses = map(keyVaultPrivateIps, ip => '${ip}/32')
var apimVaultAddresses = map(apimKeyVaultPrivateIps, ip => '${ip}/32')
var maintenanceVaultAddresses = union(coreVaultAddresses, apimVaultAddresses)

// NSGには固定の初期集合を登録し、構築資材のCIDR・割当IPだけを宛先に差し込みます。
// このモジュールの末尾Denyは明示Allowの後に登録します。ACAの末尾DenyはSQL経路の準備後に配置します。
func denyRule(direction string, priority int) object => {
  name: direction == 'Inbound' ? 'deny-any-ingress' : 'deny-any-egress'
  properties: denyProperties(direction, priority)
}

var nsgPriorities = loadJsonContent('nsg/core-rules.json')
var auditPriorities = loadJsonContent('nsg/audit-rules.json').groups
var auditEnabled = contains(subnetPrefixes, 'relay')
var nsgKeys = concat(['agw', 'apim', 'pep', 'management', 'portal', 'broker'], auditEnabled ? ['relay', 'index'] : [])
var eventHubAddresses = map(eventHubPrivateIps, ip => '${ip}/32')
var auditArchiveAddresses = map(auditPlatformBlobPrivateIps, ip => '${ip}/32')
var maintenanceBlobAddresses = map(maintenanceBlobPrivateIps, ip => '${ip}/32')

resource firewallPolicy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = {
  name: firewallPolicyName
}

// 管理 VM の NIC に割り当てられた IP だけに、配備ツールの公式配布先を許可します。
resource managementToolingRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: firewallPolicy
  name: 'rcg-management-tooling'
  properties: {
    priority: 410
    ruleCollections: [{
      name: 'allow-management-tooling'
      priority: 100
      ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
      action: { type: 'Allow' }
      rules: [{
        name: 'allow-management-tooling-https'
        ruleType: 'ApplicationRule'
        sourceAddresses: ['${managementPrivateIp}/32']
        protocols: [{ protocolType: 'Https', port: 443 }]
        targetFqdns: [
          'github.com'
          'release-assets.githubusercontent.com'
          'www.python.org'
          'files.pythonhosted.org'
          'download.visualstudio.microsoft.com'
          'download.microsoft.com'
        ]
        terminateTLS: false
      }]
    }]
  }
}

// 動的なアドレスは構築資材の出力だけを参照します。
var rulesByNsg = [
  [
    allowRule('allow-firewall-public-https-ingress', nsgPriorities.groups.agw.rules['allow-firewall-public-https-ingress'].priority, 'Inbound', 'Tcp', ['${firewallPublicIpAddress}/32'], [subnetPrefixes.agw], ['443'])
    auditEnabled
      ? allowRule('allow-relay-https-egress', auditPriorities.agw['allow-relay-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.agw], ['${auditPrivateIp}/32'], ['443'])
      : allowRule('allow-apim-https-egress', nsgPriorities.groups.agw.rules['allow-apim-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.agw], ['${apimPrivateIp}/32'], ['443'])
  ]
  concat(auditEnabled ? [] : [
    allowRule('allow-management-https-ingress', nsgPriorities.groups.apim.rules['allow-management-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], [subnetPrefixes.apim], ['443'])
  ], [
    allowRule('allow-foundry-https-egress', nsgPriorities.groups.apim.rules['allow-foundry-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], map(foundryPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-key-vault-https-egress', nsgPriorities.groups.apim.rules['allow-key-vault-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.apim], apimVaultAddresses, ['443'])
  ])
  concat([
    allowRule('allow-apim-foundry-https-ingress', nsgPriorities.groups.pep.rules['allow-apim-foundry-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.apim], map(foundryPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-apim-key-vault-https-ingress', nsgPriorities.groups.pep.rules['allow-apim-key-vault-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.apim], apimVaultAddresses, ['443'])
    allowRule('allow-broker-apim-key-vault-https-ingress', nsgPriorities.groups.pep.rules['allow-broker-apim-key-vault-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.broker], apimVaultAddresses, ['443'])
    allowRule('allow-portal-broker-key-vault-https-ingress', nsgPriorities.groups.pep.rules['allow-portal-broker-key-vault-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.portal, subnetPrefixes.broker], coreVaultAddresses, ['443'])
    allowRule('allow-management-key-vault-https-ingress', nsgPriorities.groups.pep.rules['allow-management-key-vault-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], maintenanceVaultAddresses, ['443'])
    allowRule('allow-management-foundry-https-ingress', nsgPriorities.groups.pep.rules['allow-management-foundry-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], map(foundryPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-management-audit-platform-blob-https-ingress', nsgPriorities.groups.pep.rules['allow-management-audit-platform-blob-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], map(auditPlatformBlobPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-management-audit-foundry-blob-https-ingress', nsgPriorities.groups.pep.rules['allow-management-audit-foundry-blob-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], map(auditFoundryBlobPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-management-maintenance-blob-https-ingress', nsgPriorities.groups.pep.rules['allow-management-maintenance-blob-https-ingress'].priority, 'Inbound', 'Tcp', ['${managementPrivateIp}/32'], maintenanceBlobAddresses, ['443'])
  ], auditEnabled ? [
    allowRule('allow-relay-event-hubs-https-ingress', auditPriorities.pep['allow-relay-event-hubs-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.relay], eventHubAddresses, ['443'])
    allowRule('allow-index-audit-platform-blob-https-ingress', auditPriorities.pep['allow-index-audit-platform-blob-https-ingress'].priority, 'Inbound', 'Tcp', [subnetPrefixes.index], auditArchiveAddresses, ['443'])
  ] : [])
  concat(auditEnabled ? [] : [
    allowRule('allow-apim-https-egress', nsgPriorities.groups.management.rules['allow-apim-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], [subnetPrefixes.apim], ['443'])
  ], [
    allowRule('allow-key-vault-https-egress', nsgPriorities.groups.management.rules['allow-key-vault-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], maintenanceVaultAddresses, ['443'])
    allowRule('allow-foundry-https-egress', nsgPriorities.groups.management.rules['allow-foundry-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], map(foundryPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-audit-platform-blob-https-egress', nsgPriorities.groups.management.rules['allow-audit-platform-blob-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], map(auditPlatformBlobPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-audit-foundry-blob-https-egress', nsgPriorities.groups.management.rules['allow-audit-foundry-blob-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], map(auditFoundryBlobPrivateIps, ip => '${ip}/32'), ['443'])
    allowRule('allow-maintenance-blob-https-egress', nsgPriorities.groups.management.rules['allow-maintenance-blob-https-egress'].priority, 'Outbound', 'Tcp', ['${managementPrivateIp}/32'], maintenanceBlobAddresses, ['443'])
  ])
  [
    allowRule('allow-agw-https-egress', nsgPriorities.groups.portal.rules['allow-agw-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], ['${appGatewayPublicIpAddress}/32'], ['443'])
    allowRule('allow-key-vault-https-egress', nsgPriorities.groups.portal.rules['allow-key-vault-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.portal], coreVaultAddresses, ['443'])
  ]
  [
    allowRule('allow-key-vault-https-egress', nsgPriorities.groups.broker.rules['allow-key-vault-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], coreVaultAddresses, ['443'])
    allowRule('allow-apim-key-vault-https-egress', nsgPriorities.groups.broker.rules['allow-apim-key-vault-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.broker], apimVaultAddresses, ['443'])
  ]
  auditEnabled ? [
    allowRule('allow-apim-https-egress', auditPriorities.relay['allow-apim-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.relay], ['${apimPrivateIp}/32'], ['443'])
    allowRule('allow-event-hubs-https-egress', auditPriorities.relay['allow-event-hubs-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.relay], eventHubAddresses, ['443'])
  ] : []
  auditEnabled ? [
    allowRule('allow-audit-platform-blob-https-egress', auditPriorities.index['allow-audit-platform-blob-https-egress'].priority, 'Outbound', 'Tcp', [subnetPrefixes.index], auditArchiveAddresses, ['443'])
  ] : []
]

// 前段で作成済みの NSG を参照するだけで、本体を作り直しません。
resource nsgs 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = [for key in nsgKeys: {
  name: nsgNames[key]
}]

var dynamicRules = flatten(map(range(0, length(nsgKeys)), i => map(rulesByNsg[i], rule => { nsgIndex: i, rule: rule })))

// 各資材の全PE IPを/32で登録し、管理VMの保守送信元も割当IP/32へ限定します。
@batchSize(1)
resource dynamicSecurityRules 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for entry in dynamicRules: {
  parent: nsgs[entry.nsgIndex]
  name: entry.rule.name
  properties: entry.rule.properties
}]

var managementRdpSources = contains(subnetPrefixes, 'bastion') ? [subnetPrefixes.bastion] : rdpSourceCidrs
module managementRdp 'management-rdp.bicep' = if (!empty(managementRdpSources)) {
  name: '${resourcePrefix}-management-rdp'
  params: {
    managementNsgName: nsgNames.management
    sourceCidrs: managementRdpSources
    managementPrivateIp: managementPrivateIp
  }
  dependsOn: [dynamicSecurityRules]
}

var terminalRules = [
  { nsgIndex: 0, rule: denyRule('Inbound', nsgPriorities.groups.agw.rules['deny-any-ingress'].priority) }
  { nsgIndex: 1, rule: denyRule('Inbound', nsgPriorities.groups.apim.rules['deny-any-ingress'].priority) }
  { nsgIndex: 2, rule: denyRule('Inbound', nsgPriorities.groups.pep.rules['deny-any-ingress'].priority) }
  { nsgIndex: 3, rule: denyRule('Inbound', nsgPriorities.groups.management.rules['deny-any-ingress'].priority) }
  { nsgIndex: 1, rule: denyRule('Outbound', nsgPriorities.groups.apim.rules['deny-any-egress'].priority) }
  { nsgIndex: 3, rule: denyRule('Outbound', nsgPriorities.groups.management.rules['deny-any-egress'].priority) }
]

// 必要な Allow が完成してから、その他通信の拒否を追加します。AppGW の必須 Internet 出口は閉じません。
@batchSize(1)
resource terminalSecurityRules 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for entry in terminalRules: {
  parent: nsgs[entry.nsgIndex]
  name: entry.rule.name
  dependsOn: [dynamicSecurityRules, managementRdp]
  properties: entry.rule.properties
}]

// AppGW サブネットに関連付け済みの UDR を参照します。
resource agwRouteTable 'Microsoft.Network/routeTables@2025-01-01' existing = {
  name: routeTableNames.agw
}

// VIP の /32 だけ Firewall を経由させます。AppGW のデフォルトルート全体は変更しません。
resource agwToApi 'Microsoft.Network/routeTables/routes@2025-01-01' = {
  parent: agwRouteTable
  name: auditEnabled ? 'relay-via-firewall' : 'apim-via-firewall'
  properties: {
    addressPrefix: '${auditEnabled ? auditPrivateIp : apimPrivateIp}/32'
    nextHopType: 'VirtualAppliance'
    nextHopIpAddress: firewallPrivateIp
  }
}




// APIM のホスト名１個分の DNS Zone。他の APIM 名を隠す azure-api.net 全体の Zone は作りません。
resource apimGatewayZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: apimGatewayFqdn
  location: 'global'
  tags: tags
}

// 今回の VNet 内から APIM の内部 VIP を引けるようにします。
resource apimGatewayLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: apimGatewayZone
  name: 'link-${resourcePrefix}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    // この Zone は APIM の通常 FQDN 用です。resolutionPolicy は Private Link
    // Zone 専用のため指定せず、既定の名前解決を使います。
    virtualNetwork: { id: vnetId }
  }
}

// APIM 名を実際の内部 VIP へ対応付ける A レコードです。
resource apimGatewayRecord 'Microsoft.Network/privateDnsZones/A@2024-06-01' = {
  parent: apimGatewayZone
  name: '@'
  properties: {
    ttl: config.?dnsTtl ?? 300
    aRecords: [{ ipv4Address: apimPrivateIp }]
  }
}
