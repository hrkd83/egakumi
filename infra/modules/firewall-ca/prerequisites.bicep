targetScope = 'subscription'

param configuration object
param diagnosticSettingProperties object
param createVirtualNetwork bool
param existingNetworkSecurityGroupNames array
param existingRouteTableNames array
param existingSubnetNames array

var stem = '${configuration.environmentName}-${configuration.productName}'
var location = configuration.location
var tags = union(configuration.tags, {
  'azd-product': configuration.productName
  'azd-env-name': configuration.environmentName
  deployment: 'bicep'
})
var svc = resourceGroup('rg-${stem}-svc')
var nw = resourceGroup('rg-${stem}-nw')
var identity = resourceGroup('rg-${stem}-id')

module network './job-network.bicep' = {
  name: '${stem}-firewall-ca-network'
  scope: nw
  params: {
    resourceStem: stem
    location: location
    ownershipTags: union(tags, { module: 'nw' })
    addressSpaces: configuration.network.addressSpaces
    privateEndpointSubnetPrefix: configuration.network.subnetPrefixes.pep
    firewallCaSubnetPrefix: configuration.network.subnetPrefixes.inspection
    createVirtualNetwork: createVirtualNetwork
    existingNetworkSecurityGroupNames: existingNetworkSecurityGroupNames
    existingRouteTableNames: existingRouteTableNames
    existingSubnetNames: existingSubnetNames
  }
}
module portalIdentity '../container-apps/portal-identity.bicep' = {
  name: '${stem}-ca-prerequisite-portal-pull'
  scope: identity
  params: { stem: stem, location: location, tags: union(tags, { module: 'id' }) }
}
module certificateIdentities '../certificates/certificate-identities.bicep' = {
  name: '${stem}-ca-prerequisite-certificate-ids'
  scope: identity
  params: { stem: stem, location: location, tags: union(tags, { module: 'id' }) }
}
module registry '../container-apps/portal-registry.bicep' = {
  name: '${stem}-ca-prerequisite-registry'
  scope: svc
  params: {
    stem: stem
    location: location
    tags: union(tags, { module: 'svc' })
    pullIdentityId: portalIdentity.outputs.id
    pullIdentityPrincipalId: portalIdentity.outputs.principalId
    diagnosticSettingProperties: diagnosticSettingProperties
  }
}
module certificateStorage '../certificates/certificate-storage.bicep' = {
  name: '${stem}-ca-prerequisite-certificate-storage'
  scope: svc
  params: {
    stem: stem
    location: location
    tags: union(tags, { module: 'svc' })
    tenantId: configuration.tenantId
    vaultSkuName: configuration.services.vaultSkuName
    vaultRetentionDays: configuration.services.vaultRetentionDays
    vaultPurgeProtection: configuration.services.vaultPurgeProtection
    registryName: registry.outputs.name
    pullPrincipalId: certificateIdentities.outputs.pull.principalId
    tlsPrincipalId: certificateIdentities.outputs.tls.principalId
    diagnosticSettingProperties: diagnosticSettingProperties
  }
}
module registryLink '../network/registry-private-link.bicep' = {
  name: '${stem}-ca-prerequisite-registry-link'
  scope: nw
  params: {
    stem: stem
    location: location
    tags: union(tags, { module: 'nw' })
    registryId: registry.outputs.id
    vnetId: network.outputs.virtualNetworkResourceId
    pepSubnetId: network.outputs.privateEndpointSubnetResourceId
  }
}
module blobLink './certificate-blob-link.bicep' = {
  name: '${stem}-ca-prerequisite-blob-link'
  scope: nw
  params: {
    stem: stem
    location: location
    tags: union(tags, { module: 'nw' })
    vnetId: network.outputs.virtualNetworkResourceId
    subnetId: network.outputs.privateEndpointSubnetResourceId
    storageId: certificateStorage.outputs.storageAccountId
  }
  dependsOn: [registryLink]
}

output dependencies object = {
  virtualNetworkResourceId: network.outputs.virtualNetworkResourceId
  privateEndpointSubnetResourceId: network.outputs.privateEndpointSubnetResourceId
  vaultPrivateDnsZoneResourceId: network.outputs.vaultPrivateDnsZoneResourceId
  workerSubnetResourceId: network.outputs.workerSubnetResourceId
  workerSubnetPrefix: network.outputs.workerSubnetPrefix
  workerRouteTableResourceId: network.outputs.workerRouteTableResourceId
  workerNetworkSecurityGroupResourceId: network.outputs.workerNetworkSecurityGroupResourceId
  certificateRegistryId: registry.outputs.id
  certificateStorageAccountId: certificateStorage.outputs.storageAccountId
  logAnalyticsResourceId: resourceId(subscription().subscriptionId, 'rg-${stem}-monitor', 'Microsoft.OperationalInsights/workspaces', 'law-${stem}')
  imagePullIdentityId: certificateIdentities.outputs.pull.id
  registryPrivateEndpointResourceId: registryLink.outputs.id
  blobPrivateEndpointResourceId: blobLink.outputs.id
}
