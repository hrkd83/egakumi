// Attach both CA vaults to the shared Private Endpoint subnet.
targetScope = 'resourceGroup'

param resourceStem string
param location string
param ownershipTags object
param privateEndpointSubnetResourceId string
param vaultPrivateDnsZoneResourceId string
param rootVaultResourceId string
param certificateVaultResourceId string
param workerSubnetPrefix string
param workerNetworkSecurityGroupResourceId string
param registryPrivateEndpointResourceId string
param blobPrivateEndpointResourceId string

var vaults = [
  { suffix: 'rca', id: rootVaultResourceId }
  { suffix: 'ica', id: certificateVaultResourceId }
]

@batchSize(1)
resource vaultEndpoints 'Microsoft.Network/privateEndpoints@2025-01-01' = [for vault in vaults: {
  name: 'pep-${resourceStem}-kv-${vault.suffix}'
  location: location
  tags: ownershipTags
  properties: {
    customNetworkInterfaceName: 'nic-${resourceStem}-kv-${vault.suffix}'
    subnet: { id: privateEndpointSubnetResourceId }
    privateLinkServiceConnections: [{
      name: 'vault'
      properties: { privateLinkServiceId: vault.id, groupIds: ['vault'] }
    }]
  }
}]

resource vaultDnsGroups 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2025-01-01' = [for (_, index) in vaults: {
  parent: vaultEndpoints[index]
  name: 'default'
  properties: { privateDnsZoneConfigs: [{ name: 'vault', properties: { privateDnsZoneId: vaultPrivateDnsZoneResourceId } }] }
}]

var sharedEndpointIds = [registryPrivateEndpointResourceId, blobPrivateEndpointResourceId]
resource sharedEndpoints 'Microsoft.Network/privateEndpoints@2025-01-01' existing = [for endpointId in sharedEndpointIds: {
  scope: resourceGroup(split(endpointId, '/')[2], split(endpointId, '/')[4])
  name: last(split(endpointId, '/'))
}]

module vaultAddresses '../network/private-endpoint-addresses.bicep' = [for (vault, index) in vaults: {
  name: '${resourceStem}-ca-${vault.suffix}-addresses'
  params: { privateEndpointNicIds: map(vaultEndpoints[index].properties.networkInterfaces, nic => nic.id) }
}]

module sharedAddresses '../network/private-endpoint-addresses.bicep' = [for (_, index) in sharedEndpointIds: {
  name: '${resourceStem}-ca-shared-${index}-addresses'
  params: { privateEndpointNicIds: map(sharedEndpoints[index].properties.networkInterfaces, nic => nic.id) }
}]

var endpointIps = {
  firewallRootVault: flatten(vaultAddresses[0].outputs.privateIpsByNic)
  firewallIntermediateVault: flatten(vaultAddresses[1].outputs.privateIpsByNic)
  registry: flatten(sharedAddresses[0].outputs.privateIpsByNic)
  certificateBlob: flatten(sharedAddresses[1].outputs.privateIpsByNic)
}
var destinations = map(union(endpointIps.firewallRootVault, endpointIps.firewallIntermediateVault, endpointIps.registry, endpointIps.certificateBlob), ip => '${ip}/32')

resource workerNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = {
  name: last(split(workerNetworkSecurityGroupResourceId, '/'))
}

resource endpointNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = {
  name: 'nsg-${resourceStem}-pep'
}

resource workerOutbound 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: workerNsg
  name: 'private-endpoint-https'
  properties: {
    direction: 'Outbound'
    priority: 110
    access: 'Allow'
    protocol: 'Tcp'
    sourceAddressPrefix: workerSubnetPrefix
    sourcePortRange: '*'
    destinationAddressPrefixes: destinations
    destinationPortRange: '443'
  }
  dependsOn: [vaultDnsGroups]
}

var sharedRuleName = 'allow-inspection-https-ingress'
var sharedRules = loadJsonContent('../network/nsg/core-rules.json').groups.pep.rules
resource privateEndpointIngress 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: endpointNsg
  name: sharedRuleName
  properties: {
    direction: 'Inbound'
    priority: sharedRules[sharedRuleName].priority
    access: 'Allow'
    protocol: 'Tcp'
    sourceAddressPrefix: workerSubnetPrefix
    sourcePortRange: '*'
    destinationAddressPrefixes: destinations
    destinationPortRange: '443'
  }
  dependsOn: [vaultDnsGroups]
}

output rootVaultPrivateEndpointResourceId string = vaultEndpoints[0].id
output certificateVaultPrivateEndpointResourceId string = vaultEndpoints[1].id
output privateEndpointIps object = endpointIps
