// 承認済み接続元から管理 VM の実 IP への RDP を許可します。
targetScope = 'resourceGroup'

import { allowRule } from './nsg/rule-properties.bicep'

@description('管理 VM サブネットに関連付け済みの NSG 名。')
param managementNsgName string

@minLength(1)
@description('専用 AzureBastionSubnet または既設の承認済み踏み台の IPv4 CIDR。')
param sourceCidrs array

@minLength(1)
@description('管理 VM の NIC に割り当て済みのプライベート IPv4 アドレス。')
param managementPrivateIp string

var ruleName = 'allow-rdp-ingress'
var rule = loadJsonContent('nsg/core-rules.json').groups.management.rules[ruleName]

resource managementNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = {
  name: managementNsgName
}

resource rdpIngress 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: managementNsg
  name: ruleName
  properties: allowRule(ruleName, rule.priority, rule.direction, rule.protocol, sourceCidrs, ['${managementPrivateIp}/32'], rule.destinationPorts).properties
}
