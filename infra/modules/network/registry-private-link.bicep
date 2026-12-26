targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param registryId string
param vnetId string
param pepSubnetId string

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.azurecr.io'
  location: 'global'
  tags: tags
}
resource link 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: zone
  name: 'link-${stem}'
  location: 'global'
  tags: tags
  properties: { registrationEnabled: false, virtualNetwork: { id: vnetId } }
}
module endpoint 'service-private-endpoint.bicep' = {
  name: '${stem}-acr-private-link'
  params: {
    nameSuffix: '${stem}-acr'
    location: location
    tags: tags
    subnetId: pepSubnetId
    serviceId: registryId
    groupId: 'registry'
    zoneId: zone.id
  }
  dependsOn: [link]
}

output id string = endpoint.outputs.id
output privateIps array = endpoint.outputs.privateIps
