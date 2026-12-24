// 第05章は既存PEとACA基盤の経路を設定する。送信先のACSはリンク後に別途許可する。
targetScope = 'resourceGroup'
import { acaPlatformNetworkRules, acaPlatformApplicationRules } from './aca-platform-firewall-rules.bicep'

param firewallPolicyName string
param mailPrefix string
param nsgNames object
@minLength(1)
param registryCidrs array
@minLength(1)
param blobCidrs array

var addresses = {
  'subnet:mail': [mailPrefix]
  'ips:registry': registryCidrs
  'ips:certificateBlob': blobCidrs
}

func bind(tokens array, addresses object) array => flatten(map(tokens, token => contains(addresses, token) ? addresses[token] : [last(split(token, ':'))]))
func prefixProperties(sources array, destinations array) object => union(
  length(sources) == 1 ? { sourceAddressPrefix: sources[0] } : { sourceAddressPrefixes: sources },
  length(destinations) == 1 ? { destinationAddressPrefix: destinations[0] } : { destinationAddressPrefixes: destinations }
)

var boundary = loadJsonContent('nsg/mail-rules.json').groups
var definitions = flatten(map(items(boundary), group => map(items(group.value), rule => {
  name: '${nsgNames[group.key]}/${rule.key}'
  definition: rule.value
})))
@batchSize(1)
resource securityRules 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for rule in definitions: {
  name: rule.name
  properties: union({
    priority: rule.definition.priority
    direction: rule.definition.direction
    access: rule.definition.access
    protocol: rule.definition.protocol
    sourcePortRange: rule.definition.sourcePort
    destinationPortRange: first(rule.definition.destinationPorts)
  }, prefixProperties(bind(rule.definition.source, addresses), bind(rule.definition.destination, addresses)))
}]

resource policy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = { name: firewallPolicyName }
resource firewallRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: policy
  name: 'rcg-notification-mail'
  properties: {
    priority: 380
    ruleCollections: [
      {
        name: 'mail-aca-platform-network'
        priority: 100
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformNetworkRules([mailPrefix])
      }
      {
        name: 'mail-aca-platform-https'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: acaPlatformApplicationRules([mailPrefix], split(az.environment().authentication.loginEndpoint, '/')[2])
      }
    ]
  }
}
