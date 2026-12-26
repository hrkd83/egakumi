// Private data planes for the isolated certificate environment. Configure the
// exact PE addresses and end-of-list NSG denial before creating the CAE.
targetScope = 'resourceGroup'
param stem string
param location string
param tags object
param subnetIds object
param subnetPrefixes object
param nsgNames object
param firewallPolicyName string
param registryPrivateIps array
param tlsVaultId string
param storageAccountId string
param vaultPrivateDnsZoneId string
param blobPrivateDnsZoneId string
param acmeIssuerHost string
@description('通知ジョブが公開証明書を照合する Gateway と Portal の FQDN。')
@maxLength(2)
param notificationTlsHosts string[] = []
@description('送信する段階でのみ、リンク済みの通知専用 ACS を所有する監視 RG を指定する。')
param notificationMonitoringGroup string = ''

module tlsVaultPe '../network/service-private-endpoint.bicep' = {
  name: '${stem}-public-tls-private-link'
  params: {
    nameSuffix: '${stem}-kv-tls'
    location: location
    tags: tags
    subnetId: subnetIds.pep
    serviceId: tlsVaultId
    groupId: 'vault'
    zoneId: vaultPrivateDnsZoneId
  }
}
module blobPe '../network/service-private-endpoint.bicep' = {
  name: '${stem}-certificate-blob-private-link'
  params: {
    nameSuffix: '${stem}-certificate-blob'
    location: location
    tags: tags
    subnetId: subnetIds.pep
    serviceId: storageAccountId
    groupId: 'blob'
    zoneId: blobPrivateDnsZoneId
  }
  dependsOn: [tlsVaultPe]
}
var vaultCidrs = map(tlsVaultPe.outputs.privateIps, ip => '${ip}/32')
var blobCidrs = map(blobPe.outputs.privateIps, ip => '${ip}/32')
var regionalRegistryStorage = 'Storage.${replace(location, ' ', '')}'
var certificateDestinations = union(vaultCidrs, blobCidrs, map(registryPrivateIps, ip => '${ip}/32'))

// 稼働中の送信環境を再配備する場合は、旧規則からACS許可を外す前に新しい許可を確立する。
module senderAcs '../network/notification-acs.bicep' = if (!empty(notificationMonitoringGroup)) {
  name: '${stem}-notification-acs'
  params: {
    stem: stem
    monitoringGroup: notificationMonitoringGroup
    firewallPolicyName: firewallPolicyName
    mailPrefix: subnetPrefixes.mail
  }
  dependsOn: [firewallRules]
}

// 既存PEのうちACRと証明書Blobだけを通知用に共有する。初回構築ではACSに依存しない。
module senderNetwork '../network/notification-network.bicep' = if (contains(subnetPrefixes, 'mail')) {
  name: '${stem}-notification-sender-network'
  params: {
    firewallPolicyName: firewallPolicyName
    mailPrefix: subnetPrefixes.mail
    nsgNames: nsgNames
    registryCidrs: map(registryPrivateIps, ip => '${ip}/32')
    blobCidrs: blobCidrs
  }
  dependsOn: [firewallRules, sharedRulesOnNsg, senderAcs]
}

func prefixProperties(sources array, destinations array) object => union(
  length(sources) == 1 ? { sourceAddressPrefix: sources[0] } : { sourceAddressPrefixes: sources },
  length(destinations) == 1 ? { destinationAddressPrefix: destinations[0] } : { destinationAddressPrefixes: destinations }
)

var buildEnabled = contains(subnetPrefixes, 'build')
var knownTargets = union({
  'subnet:agw': [subnetPrefixes.agw]
  'subnet:acme': [subnetPrefixes.acme]
  'ips:certificateVault': vaultCidrs
  'ips:certificateBlob': blobCidrs
  'ips:registry': map(registryPrivateIps, ip => '${ip}/32')
}, buildEnabled ? { 'subnet:build': [subnetPrefixes.build] } : {})
var boundary = loadJsonContent('../network/nsg/certificate-rules.json').groups
var activeBoundary = filter(items(boundary), group => buildEnabled || group.key != 'build')
var sharedRules = flatten(map(activeBoundary, group => map(filter(items(group.value), rule => buildEnabled || !contains(rule.value.source, 'subnet:build')), rule => {
  name: '${nsgNames[group.key]}/${rule.key}'
  definition: rule.value
})))
@batchSize(1)
resource sharedRulesOnNsg 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for rule in sharedRules: {
  name: rule.name
  properties: union({
    priority: rule.definition.priority
    direction: rule.definition.direction
    access: rule.definition.access
    protocol: rule.definition.protocol
    sourcePortRange: rule.definition.sourcePort
    destinationPortRange: first(rule.definition.destinationPorts)
  }, prefixProperties(flatten(map(rule.definition.source, token => knownTargets[token])), flatten(map(rule.definition.destination, token => knownTargets[token]))))
}]

var certificateRules = [
  { name: 'allow-aca-health-ingress', priority: 320, direction: 'Inbound', protocol: 'Tcp', source: ['AzureLoadBalancer'], target: [subnetPrefixes.acme], ports: ['30000-32767'] }
  { name: 'allow-aca-internal-ingress', priority: 321, direction: 'Inbound', protocol: '*', source: [subnetPrefixes.acme], target: [subnetPrefixes.acme], ports: ['*'] }
  { name: 'allow-private-https-egress', priority: 220, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: [], ports: ['443'] }
  { name: 'allow-aca-internal-egress', priority: 320, direction: 'Outbound', protocol: '*', source: [subnetPrefixes.acme], target: [subnetPrefixes.acme], ports: ['*'] }
  { name: 'allow-entra-egress', priority: 321, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['AzureActiveDirectory'], ports: ['443'] }
  { name: 'allow-monitor-egress', priority: 322, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['AzureMonitor'], ports: ['443'] }
  { name: 'allow-arm-egress', priority: 323, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['AzureResourceManager'], ports: ['443'] }
  { name: 'allow-mcr-egress', priority: 324, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['MicrosoftContainerRegistry'], ports: ['443'] }
  { name: 'allow-afd-first-party-egress', priority: 325, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['AzureFrontDoor.FirstParty'], ports: ['443'] }
  { name: 'allow-firewall-routed-https-egress', priority: 326, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: ['Internet'], ports: ['443'] }
  { name: 'allow-regional-registry-storage-egress', priority: 328, direction: 'Outbound', protocol: 'Tcp', source: [subnetPrefixes.acme], target: [regionalRegistryStorage], ports: ['443'] }
]

resource certificateNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = { name: nsgNames.acme }
@batchSize(1)
resource allow 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for rule in certificateRules: {
  parent: certificateNsg
  name: rule.name
  properties: union({
    priority: rule.priority
    direction: rule.direction
    access: 'Allow'
    protocol: rule.protocol
    sourcePortRange: '*'
    destinationPortRange: first(rule.ports)
  }, prefixProperties(rule.source, rule.name == 'allow-private-https-egress' ? certificateDestinations : rule.target))
}]
@batchSize(1)
resource deny 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = [for direction in ['Inbound', 'Outbound']: {
  parent: certificateNsg
  name: 'deny-any-${direction == 'Inbound' ? 'ingress' : 'egress'}'
  properties: {
    priority: 4096
    direction: direction
    access: 'Deny'
    protocol: '*'
    sourceAddressPrefix: '*'
    destinationAddressPrefix: '*'
    sourcePortRange: '*'
    destinationPortRange: '*'
  }
  dependsOn: [allow]
}]

// The UDR sends every public destination through Azure Firewall. The NSG's
// HTTPS allowance does not bypass this fixed service-tag and FQDN policy.
var invalidHostTokens = ['*', '/', ':', '@', '?', '#', '\\', '%', ' ', '..']
var invalidTlsHosts = filter(notificationTlsHosts, domain => empty(domain) || !contains(domain, '.') || !empty(filter(invalidHostTokens, token => contains(domain, token))))
var notificationRules = empty(notificationTlsHosts) ? [] : [{
  name: 'allow-notification-tls-check'
  ruleType: 'ApplicationRule'
  sourceAddresses: [subnetPrefixes.acme]
  protocols: [{ protocolType: 'Https', port: 443 }]
  targetFqdns: length(union([], notificationTlsHosts)) == 2 && empty(invalidTlsHosts) ? notificationTlsHosts : fail('Use exact Gateway and Portal hostnames.')
  terminateTLS: false
}]
resource policy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = { name: firewallPolicyName }
resource firewallRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: policy
  name: 'rcg-acme'
  properties: {
    priority: 370
    ruleCollections: [
      {
        name: 'acme-controls'
        priority: 100
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: [{
          name: 'allow-acme-azure-control-plane'
          ruleType: 'NetworkRule'
          sourceAddresses: [subnetPrefixes.acme]
          destinationAddresses: ['AzureResourceManager', 'AzureActiveDirectory', 'AzureMonitor', 'MicrosoftContainerRegistry', 'AzureFrontDoor.FirstParty', regionalRegistryStorage]
          destinationPorts: ['443']
          ipProtocols: ['TCP']
        }]
      }
      {
        name: 'acme-runtime'
        priority: 200
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: concat([
          {
            name: 'allow-acme-issuers'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.acme]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: [acmeIssuerHost]
            terminateTLS: false
          }
          {
            name: 'allow-acme-aca-platform'
            ruleType: 'ApplicationRule'
            sourceAddresses: [subnetPrefixes.acme]
            protocols: [{ protocolType: 'Https', port: 443 }]
            targetFqdns: ['packages.aks.azure.com', 'acs-mirror.azureedge.net', '*.identity.azure.net']
            terminateTLS: false
          }
        ], notificationRules)
      }
    ]
  }
}
