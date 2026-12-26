targetScope = 'resourceGroup'

param nameSuffix string
param location string
param tags object
param subnetId string
param serviceId string
@allowed(['registry', 'blob', 'vault', 'Sql'])
param groupId string
param zoneId string

resource endpoint 'Microsoft.Network/privateEndpoints@2025-01-01' = {
  name: 'pep-${nameSuffix}'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${nameSuffix}'
    subnet: { id: subnetId }
    privateLinkServiceConnections: [{
      name: groupId
      properties: { privateLinkServiceId: serviceId, groupIds: [groupId] }
    }]
  }
}
resource zoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2025-01-01' = {
  parent: endpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [{ name: groupId, properties: { privateDnsZoneId: zoneId } }] }
}
module addresses 'private-endpoint-addresses.bicep' = {
  name: 'pep-${nameSuffix}-addresses'
  params: { privateEndpointNicIds: map(endpoint.properties.networkInterfaces, nic => nic.id) }
}

output id string = endpoint.id
output privateIps array = union([], flatten(addresses.outputs.privateIpsByNic))
