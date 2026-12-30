// APIMの送信先は内部VIPだけです。PII中継から許可するPEは全NICの実アドレスで限定します。
targetScope = 'resourceGroup'

import { allowRule, denyProperties } from './nsg/rule-properties.bicep'

param apimPrefix string
param apimNsgName string
param piiPrefix string
param piiNsgName string
param piiPrivateIp string
param pepNsgName string
@minLength(1)
param languagePrivateIps array
@minLength(1)
param creativePrivateIps array
@minLength(1)
param receiptPrivateIps array
@minLength(1)
param keyVaultPrivateIps array
@minLength(1)
param registryPrivateIps array

var priorities = loadJsonContent('nsg/pii-rules.json').groups
var endpoints = [
  { suffix: 'foundry', ips: union(languagePrivateIps, creativePrivateIps) }
  { suffix: 'receipts', ips: receiptPrivateIps }
  { suffix: 'key-vault', ips: keyVaultPrivateIps }
  { suffix: 'acr', ips: registryPrivateIps }
]
var paths = map(endpoints, endpoint => {
  ingress: 'allow-pii-${endpoint.suffix}-https-ingress'
  egress: 'allow-${endpoint.suffix}-https-egress'
  destinations: map(endpoint.ips, ip => '${ip}/32')
})

resource apimNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: apimNsgName }
resource piiNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: piiNsgName }
resource pepNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: pepNsgName }

resource apimOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: apimNsg
  name: 'allow-pii-https-egress'
  properties: allowRule('allow-pii-https-egress', priorities.apim['allow-pii-https-egress'].priority, 'Outbound', 'Tcp', [apimPrefix], ['${piiPrivateIp}/32'], ['443']).properties
}
@batchSize(1)
resource pepIn 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for path in paths: {
  parent: pepNsg
  name: path.ingress
  properties: allowRule(path.ingress, priorities.pep[path.ingress].priority, 'Inbound', 'Tcp', [piiPrefix], path.destinations, ['443']).properties
}]
@batchSize(1)
resource piiOut 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for path in paths: {
  parent: piiNsg
  name: path.egress
  properties: allowRule(path.egress, priorities.pii[path.egress].priority, 'Outbound', 'Tcp', [piiPrefix], path.destinations, ['443']).properties
}]
resource denyIngress 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: piiNsg
  name: 'deny-any-ingress'
  properties: denyProperties('Inbound', priorities.pii['deny-any-ingress'].priority)
  dependsOn: [piiOut, pepIn]
}
resource denyEgress 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: piiNsg
  name: 'deny-any-egress'
  properties: denyProperties('Outbound', priorities.pii['deny-any-egress'].priority)
  dependsOn: [denyIngress]
}
