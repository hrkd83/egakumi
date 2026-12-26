targetScope = 'resourceGroup'
param stem string
param location string
param tags object
param accountId string
param vnetId string
param subnetId string

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.documents.azure.com'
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
  name: 'pii-receipts-endpoint'
  params: {
    nameSuffix: '${stem}-pii-receipts'
    location: location
    tags: tags
    serviceId: accountId
    groupId: 'Sql'
    subnetId: subnetId
    zoneId: zone.id
  }
}
output privateIps array = endpoint.outputs.privateIps
