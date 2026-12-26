targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param vnetId string
param subnetId string
param storageId string

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.blob.${environment().suffixes.storage}'
  location: 'global'
  tags: tags
}
module endpoint '../network/service-private-endpoint.bicep' = {
  name: '${stem}-ca-certificate-blob-private-link'
  params: {
    nameSuffix: '${stem}-certificate-blob'
    location: location
    tags: tags
    subnetId: subnetId
    serviceId: storageId
    groupId: 'blob'
    zoneId: zone.id
  }
}
resource link 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: zone
  name: 'link-${stem}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    resolutionPolicy: 'NxDomainRedirect'
    virtualNetwork: { id: vnetId }
  }
  dependsOn: [endpoint]
}

output id string = endpoint.outputs.id
