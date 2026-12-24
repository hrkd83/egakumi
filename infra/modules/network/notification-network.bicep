// 監視用の証明書サブネットと経路を共有しない。送信側のデータ経路は ACR と Blob の PE、
// メール側の経路はリンク済みの専用 ACS だけに限定する。
targetScope = 'resourceGroup'
import { acaPlatformNetworkRules, acaPlatformApplicationRules } from './aca-platform-firewall-rules.bicep'

param stem string
param monitoringGroup string
param firewallPolicyName string
param mailPrefix string
param nsgNames object
@minLength(1)
param registryCidrs array
@minLength(1)
param blobCidrs array

var suffix = uniqueString(subscription().id, stem, 'notification')
resource acs 'Microsoft.Communication/communicationServices@2026-03-18' existing = {
  scope: resourceGroup(monitoringGroup)
  name: 'acs-${stem}-${suffix}'
}

// リージョン名を含む形式にも対応。任意のホスト名を入力する項目は設けない。
var observedHost = toLower(acs.properties.hostName ?? '')
var labels = split(observedHost, '.')
var region = length(labels) == 5 ? labels[1] : ''
var validRegion = !empty(region) && length(region) <= 63 && !startsWith(region, '-') && !endsWith(region, '-') && empty(filter(range(0, length(region)), i => !contains('abcdefghijklmnopqrstuvwxyz0123456789-', substring(region, i, 1))))
var expectedHost = validRegion ? '${acs.name}.${region}.communication.azure.com' : '${acs.name}.communication.azure.com'
var approved = [
  monitoringGroup == 'rg-${stem}-monitor'
  observedHost == expectedHost
  acs.properties.disableLocalAuth == true
  length(acs.properties.linkedDomains ?? []) == 1
  endsWith(mailPrefix, '/27')
]
var serviceHost = contains(approved, false) ? fail('Verify the dedicated notification host and private sender subnet.') : observedHost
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
      {
        name: 'mail-acs-https'
        priority: 300
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: [{
          name: 'allow-notification-acs-email-https'
          ruleType: 'ApplicationRule'
          sourceAddresses: [mailPrefix]
          protocols: [{ protocolType: 'Https', port: 443 }]
          targetFqdns: [serviceHost]
          terminateTLS: false
        }]
      }
    ]
  }
}
