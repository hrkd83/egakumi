// Prepare the shared VNet and the CA job's outbound path before Firewall exists.
targetScope = 'resourceGroup'

param resourceStem string
param location string
param ownershipTags object
param addressSpaces array
param privateEndpointSubnetPrefix string
param firewallCaSubnetPrefix string
param createVirtualNetwork bool
param existingNetworkSecurityGroupNames array = []
param existingRouteTableNames array = []
param existingSubnetNames array = []

var subnetNames = loadJsonContent('../network/subnet-names.json')
var vnetName = 'vnet-${resourceStem}'
var pepNsgName = 'nsg-${resourceStem}-pep'
var workerNsgName = 'nsg-${resourceStem}-firewall-ca'
var workerRouteTableName = 'rt-${resourceStem}-firewall-ca'
var pepDeny = loadJsonContent('../network/nsg/core-rules.json').groups.pep.rules['deny-any-ingress']

var outboundTags = [
  'AzureActiveDirectory'
  'AzureResourceManager'
  'AzureMonitor'
  'MicrosoftContainerRegistry'
  'AzureFrontDoor.FirstParty'
  'Storage.${location}'
]

var platformRules = [for (tag, index) in outboundTags: {
  name: 'platform-${toLower(replace(tag, '.', '-'))}'
  direction: 'Outbound'
  priority: 200 + index
  access: 'Allow'
  protocol: 'Tcp'
  source: firewallCaSubnetPrefix
  destination: tag
  port: '443'
}]

var workerRules = concat([
  { name: 'aca-load-balancer', direction: 'Inbound', priority: 100, access: 'Allow', protocol: 'Tcp', source: 'AzureLoadBalancer', destination: firewallCaSubnetPrefix, port: '30000-32767' }
  { name: 'aca-internal-inbound', direction: 'Inbound', priority: 110, access: 'Allow', protocol: '*', source: firewallCaSubnetPrefix, destination: firewallCaSubnetPrefix, port: '*' }
  { name: 'aca-internal-outbound', direction: 'Outbound', priority: 100, access: 'Allow', protocol: '*', source: firewallCaSubnetPrefix, destination: firewallCaSubnetPrefix, port: '*' }
  { name: 'azure-dns', direction: 'Outbound', priority: 120, access: 'Allow', protocol: '*', source: firewallCaSubnetPrefix, destination: 'AzurePlatformDNS', port: '53' }
  { name: 'deny-other-inbound', direction: 'Inbound', priority: 4096, access: 'Deny', protocol: '*', source: '*', destination: '*', port: '*' }
  { name: 'deny-other-outbound', direction: 'Outbound', priority: 4096, access: 'Deny', protocol: '*', source: '*', destination: '*', port: '*' }
], platformRules)

// These parent PUTs are only for resources missing from the verified inventory.
// The later PE and probe deployments own their rules and the probe route.
resource newPepNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' = if (!contains(existingNetworkSecurityGroupNames, pepNsgName)) {
  name: pepNsgName
  location: location
  tags: ownershipTags
  properties: {
    securityRules: [{
      name: 'deny-any-ingress'
      properties: {
        direction: pepDeny.direction
        priority: pepDeny.priority
        access: pepDeny.access
        protocol: pepDeny.protocol
        sourceAddressPrefix: '*'
        sourcePortRange: pepDeny.sourcePort
        destinationAddressPrefix: '*'
        destinationPortRange: first(pepDeny.destinationPorts)
      }
    }]
  }
}

resource newWorkerNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' = if (!contains(existingNetworkSecurityGroupNames, workerNsgName)) {
  name: workerNsgName
  location: location
  tags: ownershipTags
  properties: {
    securityRules: [for rule in workerRules: {
      name: rule.name
      properties: {
        direction: rule.direction
        priority: rule.priority
        access: rule.access
        protocol: rule.protocol
        sourceAddressPrefix: rule.source
        sourcePortRange: '*'
        destinationAddressPrefix: rule.destination
        destinationPortRange: rule.port
      }
    }]
  }
}

resource newWorkerRouteTable 'Microsoft.Network/routeTables@2025-01-01' = if (!contains(existingRouteTableNames, workerRouteTableName)) {
  name: workerRouteTableName
  location: location
  tags: ownershipTags
  properties: { disableBgpRoutePropagation: true }
}

resource workerEgressIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = {
  name: 'pip-${resourceStem}-firewall-ca-egress'
  location: location
  tags: ownershipTags
  sku: { name: 'Standard' }
  properties: { publicIPAllocationMethod: 'Static', publicIPAddressVersion: 'IPv4' }
}

resource workerNat 'Microsoft.Network/natGateways@2025-01-01' = {
  name: 'nat-${resourceStem}-firewall-ca'
  location: location
  tags: ownershipTags
  sku: { name: 'Standard' }
  properties: { publicIpAddresses: [{ id: workerEgressIp.id }] }
}

resource newVnet 'Microsoft.Network/virtualNetworks@2025-01-01' = if (createVirtualNetwork) {
  name: vnetName
  location: location
  tags: ownershipTags
  properties: {
    addressSpace: { addressPrefixes: addressSpaces }
    dhcpOptions: { dnsServers: [] }
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2025-01-01' existing = { name: vnetName }

resource pepSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' = if (!contains(existingSubnetNames, subnetNames.pep)) {
  parent: vnet
  name: subnetNames.pep
  properties: {
    addressPrefix: privateEndpointSubnetPrefix
    networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', pepNsgName) }
    privateEndpointNetworkPolicies: 'NetworkSecurityGroupEnabled'
    defaultOutboundAccess: false
  }
  dependsOn: [newVnet, newPepNsg]
}

resource workerSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' = if (!contains(existingSubnetNames, subnetNames.firewallCa)) {
  parent: vnet
  name: subnetNames.firewallCa
  properties: {
    addressPrefix: firewallCaSubnetPrefix
    networkSecurityGroup: { id: resourceId('Microsoft.Network/networkSecurityGroups', workerNsgName) }
    routeTable: { id: resourceId('Microsoft.Network/routeTables', workerRouteTableName) }
    natGateway: { id: workerNat.id }
    delegations: [{ name: 'containerapps', properties: { serviceName: 'Microsoft.App/environments' } }]
    defaultOutboundAccess: false
  }
  dependsOn: [newVnet, newWorkerNsg, newWorkerRouteTable, pepSubnet]
}

resource vaultZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.vaultcore.azure.net'
  location: 'global'
  tags: ownershipTags
}

resource vaultZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: vaultZone
  name: 'link-${resourceStem}'
  location: 'global'
  tags: ownershipTags
  properties: {
    registrationEnabled: false
    resolutionPolicy: 'Default'
    virtualNetwork: { id: vnet.id }
  }
  dependsOn: [newVnet]
}

output virtualNetworkResourceId string = vnet.id
output privateEndpointSubnetResourceId string = resourceId('Microsoft.Network/virtualNetworks/subnets', vnetName, subnetNames.pep)
output vaultPrivateDnsZoneResourceId string = vaultZone.id
output workerSubnetResourceId string = resourceId('Microsoft.Network/virtualNetworks/subnets', vnetName, subnetNames.firewallCa)
output workerSubnetPrefix string = firewallCaSubnetPrefix
output workerRouteTableResourceId string = resourceId('Microsoft.Network/routeTables', workerRouteTableName)
output workerNetworkSecurityGroupResourceId string = resourceId('Microsoft.Network/networkSecurityGroups', workerNsgName)
