// Bastion 専用サブネットから管理 VM の実 IP への SSH だけを許可します。
targetScope = 'resourceGroup'

import { allowRule } from './nsg/rule-properties.bicep'

@description('管理 VM サブネットに関連付け済みの NSG 名。')
param managementNsgName string

@minLength(1)
@description('この VNet に作成した AzureBastionSubnet の IPv4 CIDR。')
param bastionSubnetPrefix string

@minLength(1)
@description('管理 VM の NIC に割り当て済みのプライベート IPv4 アドレス。')
param managementPrivateIp string

var ruleName = 'allow-bastion-ssh-ingress'
var rule = loadJsonContent('nsg/core-rules.json').groups.management.rules[ruleName]

resource managementNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = {
  name: managementNsgName
}

resource bastionSshIngress 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: managementNsg
  name: ruleName
  properties: allowRule(ruleName, rule.priority, rule.direction, rule.protocol, [bastionSubnetPrefix], ['${managementPrivateIp}/32'], rule.destinationPorts).properties
}
