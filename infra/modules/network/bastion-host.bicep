targetScope = 'resourceGroup'

param resourceStem string
param location string
param tags object
param diagnosticSettingProperties object

resource vnet 'Microsoft.Network/virtualNetworks@2025-01-01' existing = {
  name: 'vnet-${resourceStem}'
}

resource bastionSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' existing = {
  parent: vnet
  name: loadJsonContent('subnet-names.json').bastion
}

resource bastionPublicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' existing = {
  name: 'pip-${resourceStem}-bastion'
}

resource bastionHost 'Microsoft.Network/bastionHosts@2025-01-01' = {
  name: 'bas-${resourceStem}'
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: {
    ipConfigurations: [{
      name: 'bastion'
      properties: {
        privateIPAllocationMethod: 'Dynamic'
        subnet: { id: bastionSubnet.id }
        publicIPAddress: { id: bastionPublicIp.id }
      }
    }]
  }
}

resource bastionDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: bastionHost
  name: 'diag-${resourceStem}-bastion'
  properties: diagnosticSettingProperties
}

output id string = bastionHost.id
output dnsName string = bastionHost.properties.dnsName
