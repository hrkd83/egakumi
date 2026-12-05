// ACRへのPE・Private DNS・NSG・Firewall規則をネットワークRGへ配置します。
targetScope = 'resourceGroup'

import { allowRule, denyProperties } from './nsg/rule-properties.bicep'
import { acaPlatformNetworkRules, acaPlatformApplicationRules } from './aca-platform-firewall-rules.bicep'
param stem string
param location string
param tags object
param registryId string
param vnetId string
param pepSubnetId string
param buildPrefix string = ''
param buildNsgName string = ''
param portalNsgName string
param portalPrefix string
param brokerPrefix string
param brokerNsgName string
param firewallPolicyName string
param pepNsgName string
param auditPrefix string = ''
param auditNsgName string = ''
param auditIndexPrefix string = ''
param auditIndexNsgName string = ''
// 環境の認証URLからホスト部分を取り出して、Firewallの宛先に使います。
var entraLoginHost = split(az.environment().authentication.loginEndpoint, '/')[2]
var nsgPriorities = loadJsonContent('nsg/core-rules.json')
var buildRules = loadJsonContent('nsg/build-rules.json').groups
var auditPriorities = loadJsonContent('nsg/audit-rules.json').groups
var auditEnabled = !empty(auditPrefix)
var buildEnabled = !empty(buildPrefix)

// NSGには固定の初期集合を登録し、構築資材のCIDR・割当IPだけを宛先に差し込みます。

module endpoint 'registry-private-link.bicep' = {
  name: '${stem}-registry-private-connectivity'
  params: { stem: stem, location: location, tags: tags, registryId: registryId, vnetId: vnetId, pepSubnetId: pepSubnetId }
}
var registryPrivateIps = endpoint.outputs.privateIps
resource pepNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: pepNsgName }
resource buildNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = if (buildEnabled) { name: buildNsgName }
resource portalNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: portalNsgName }
resource brokerNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: brokerNsgName }
resource registryIn 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: pepNsg
  name: 'allow-portal-broker-acr-https-ingress'
  properties: allowRule('allow-portal-broker-acr-https-ingress', nsgPriorities.groups.pep.rules['allow-portal-broker-acr-https-ingress'].priority, 'Inbound', 'Tcp', [portalPrefix, brokerPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource buildRegistryIn 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (buildEnabled) {
  parent: pepNsg
  dependsOn: [registryIn]
  name: 'allow-build-acr-https-ingress'
  properties: allowRule('allow-build-acr-https-ingress', buildRules.pep['allow-build-acr-https-ingress'].priority, 'Inbound', 'Tcp', [buildPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource buildRegistryOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (buildEnabled) {
  parent: buildNsg
  name: 'allow-acr-https-egress'
  properties: allowRule('allow-acr-https-egress', buildRules.build['allow-acr-https-egress'].priority, 'Outbound', 'Tcp', [buildPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource portalRegistryOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: portalNsg
  name: 'allow-acr-https-egress'
  properties: allowRule('allow-acr-https-egress', nsgPriorities.groups.portal.rules['allow-acr-https-egress'].priority, 'Outbound', 'Tcp', [portalPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource brokerRegistryOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: brokerNsg
  name: 'allow-acr-https-egress'
  properties: allowRule('allow-acr-https-egress', nsgPriorities.groups.broker.rules['allow-acr-https-egress'].priority, 'Outbound', 'Tcp', [brokerPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}

resource auditNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = if (auditEnabled) { name: auditNsgName }
resource auditIndexNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = if (auditEnabled) { name: auditIndexNsgName }
resource auditRegistryIn 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: pepNsg
  name: 'allow-relay-index-acr-https-ingress'
  properties: allowRule('allow-relay-index-acr-https-ingress', auditPriorities.pep['allow-relay-index-acr-https-ingress'].priority, 'Inbound', 'Tcp', [auditPrefix, auditIndexPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
  dependsOn: [registryIn, buildRegistryIn]
}
resource auditRegistryOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditNsg
  name: 'allow-acr-https-egress'
  properties: allowRule('allow-acr-https-egress', auditPriorities.relay['allow-acr-https-egress'].priority, 'Outbound', 'Tcp', [auditPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource auditIndexRegistryOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditIndexNsg
  name: 'allow-acr-https-egress'
  properties: allowRule('allow-acr-https-egress', auditPriorities.index['allow-acr-https-egress'].priority, 'Outbound', 'Tcp', [auditIndexPrefix], map(registryPrivateIps, ip => '${ip}/32'), ['443']).properties
}
resource auditInboundDeny 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditNsg
  name: 'deny-any-ingress'
  properties: denyProperties('Inbound', auditPriorities.relay['deny-any-ingress'].priority)
  dependsOn: [auditRegistryOut]
}
resource auditOutboundDeny 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditNsg
  name: 'deny-any-egress'
  properties: denyProperties('Outbound', auditPriorities.relay['deny-any-egress'].priority)
  dependsOn: [auditInboundDeny]
}
resource auditIndexInboundDeny 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditIndexNsg
  name: 'deny-any-ingress'
  properties: denyProperties('Inbound', auditPriorities.index['deny-any-ingress'].priority)
  dependsOn: [auditIndexRegistryOut]
}
resource auditIndexOutboundDeny 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = if (auditEnabled) {
  parent: auditIndexNsg
  name: 'deny-any-egress'
  properties: denyProperties('Outbound', auditPriorities.index['deny-any-egress'].priority)
  dependsOn: [auditIndexInboundDeny]
}

resource policy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = { name: firewallPolicyName }
// 基盤の通信規則が揃った後、Portal用の独立した規則グループを設定します。
resource rules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: policy
  name: 'rcg-portal'
  properties: {
    priority: 350
    ruleCollections: [
      {
        name: 'portal-azure-monitor'
        priority: 150
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformNetworkRules([portalPrefix, brokerPrefix])
      }
      {
        name: 'portal-platform-and-probe'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformApplicationRules([portalPrefix, brokerPrefix], entraLoginHost)
      }
    ]
  }
}

output registryPrivateIps array = registryPrivateIps
output registryPrivateEndpointId string = endpoint.outputs.id
