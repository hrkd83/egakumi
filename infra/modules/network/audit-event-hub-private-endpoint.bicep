// 監査アプリがイベントハブへPrivate Linkで接続できるようにします。
targetScope = 'resourceGroup'

param resourcePrefix string
param location string
param tags object
param pepSubnetId string
param vnetId string
param eventHubNamespaceId string

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.servicebus.windows.net'
  location: 'global'
  tags: tags
}

resource link 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: zone
  name: 'link-${resourcePrefix}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnetId }
  }
}

resource endpoint 'Microsoft.Network/privateEndpoints@2025-01-01' = {
  name: 'pep-${resourcePrefix}-audit-event-hub'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-audit-event-hub'
    subnet: { id: pepSubnetId }
    privateLinkServiceConnections: [{
      name: 'namespace'
      properties: {
        privateLinkServiceId: eventHubNamespaceId
        groupIds: ['namespace']
      }
    }]
  }
}

resource dnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2025-01-01' = {
  parent: endpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [{
      name: 'namespace'
      properties: { privateDnsZoneId: zone.id }
    }]
  }
}

module addresses 'private-endpoint-addresses.bicep' = {
  name: '${resourcePrefix}-audit-event-hub-ip'
  params: { privateEndpointNicIds: map(endpoint.properties.networkInterfaces, nic => nic.id) }
  dependsOn: [link, dnsGroup]
}

output privateIps array = union([], flatten(addresses.outputs.privateIpsByNic))
