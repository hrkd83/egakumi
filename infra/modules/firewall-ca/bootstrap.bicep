targetScope = 'resourceGroup'

param location string
@minLength(3)
@maxLength(17)
param resourceStem string
param ownershipTags object
param workerSubnetId string
param idResourceGroup string
param certificateRegistryId string
param certificateStorageAccountId string
param logAnalyticsResourceId string
param imagePullIdentityId string
@allowed(['standard', 'premium'])
param rootVaultSku string = 'standard'

var rootVaultName = 'kv-${resourceStem}-rca'
var intermediateVaultName = 'kv-${resourceStem}-ica'

module caIdentities './identities.bicep' = {
  name: '${resourceStem}-firewall-ca-identities'
  scope: resourceGroup(idResourceGroup)
  params: {
    location: location
    ownershipTags: union(ownershipTags, { module: 'id' })
    identityNames: [
      'id-${resourceStem}-firewall-ca'
      'id-${resourceStem}-ca-scheduler'
      'id-${resourceStem}-ca-issuer'
      'id-${resourceStem}-ca-applier'
    ]
  }
}

var firewallIdentity = caIdentities.outputs.assignedIdentities[0]
var schedulerIdentity = caIdentities.outputs.assignedIdentities[1]
var issuerIdentity = caIdentities.outputs.assignedIdentities[2]
var applierIdentity = caIdentities.outputs.assignedIdentities[3]

var commonVaultProperties = {
  tenantId: subscription().tenantId
  enableSoftDelete: true
  softDeleteRetentionInDays: 90
  enablePurgeProtection: true
  enabledForDeployment: false
  enabledForDiskEncryption: false
  enabledForTemplateDeployment: false
  publicNetworkAccess: 'Disabled'
}

resource rootVault 'Microsoft.KeyVault/vaults@2026-02-01' = {
  name: rootVaultName
  location: location
  tags: ownershipTags
  properties: union(commonVaultProperties, {
    sku: { family: 'A', name: rootVaultSku }
    enableRbacAuthorization: true
    accessPolicies: []
    networkAcls: { defaultAction: 'Deny', bypass: 'None', ipRules: [], virtualNetworkRules: [] }
  })
}

resource certificateVault 'Microsoft.KeyVault/vaults@2026-02-01' = {
  name: intermediateVaultName
  location: location
  tags: ownershipTags
  properties: union(commonVaultProperties, {
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: false
    accessPolicies: [
      {
        tenantId: subscription().tenantId
        objectId: firewallIdentity.principalId
        permissions: { secrets: ['Get', 'List'] }
      }
      {
        tenantId: subscription().tenantId
        objectId: schedulerIdentity.principalId
        permissions: { certificates: ['Get'] }
      }
      {
        tenantId: subscription().tenantId
        objectId: issuerIdentity.principalId
        permissions: { certificates: ['Get', 'Create'] }
      }
      {
        tenantId: subscription().tenantId
        objectId: applierIdentity.principalId
        permissions: { certificates: ['Get'] }
      }
    ]
    // Azure Firewall obtains the intermediate PFX through the trusted services exception.
    networkAcls: { defaultAction: 'Deny', bypass: 'AzureServices', ipRules: [], virtualNetworkRules: [] }
  })
}

resource state 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: last(split(certificateStorageAccountId, '/'))
}
resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: state
  name: 'default'
}
resource stateBlobContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: 'firewall-ca'
  properties: { publicAccess: 'None' }
}
resource renewalRequestContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: 'renew-requests'
  properties: { publicAccess: 'None' }
}

resource registry 'Microsoft.ContainerRegistry/registries@2025-04-01' existing = {
  name: last(split(certificateRegistryId, '/'))
}

var workspaceIdParts = split(logAnalyticsResourceId, '/')
resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: last(workspaceIdParts)
  scope: resourceGroup(workspaceIdParts[2], workspaceIdParts[4])
}

resource workerEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${resourceStem}-firewall-ca'
  location: location
  tags: ownershipTags
  properties: {
    publicNetworkAccess: 'Disabled'
    vnetConfiguration: { infrastructureSubnetId: workerSubnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource jobLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'firewall-ca-jobs'
  scope: workerEnvironment
  properties: {
    workspaceId: logAnalytics.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
    ]
  }
}

output rootVaultResourceId string = rootVault.id
output rootVaultUri string = rootVault.properties.vaultUri
output certificateVaultResourceId string = certificateVault.id
output certificateVaultUri string = certificateVault.properties.vaultUri
output firewallIdentityResourceId string = firewallIdentity.id
output firewallIdentityPrincipalId string = firewallIdentity.principalId
output environmentResourceId string = workerEnvironment.id
output workerSubnetResourceId string = workerSubnetId
output stateStorageAccountResourceId string = state.id
output stateBlobEndpoint string = state.properties.primaryEndpoints.blob
output stateContainerName string = stateBlobContainer.name
output stateBlobUrl string = '${state.properties.primaryEndpoints.blob}${stateBlobContainer.name}/state.json'
output requestBlobUrl string = '${state.properties.primaryEndpoints.blob}${renewalRequestContainer.name}/request.json'
output registryResourceId string = registry.id
output registryName string = registry.name
output registryLoginServer string = registry.properties.loginServer
output logAnalyticsResourceId string = logAnalytics.id
output logAnalyticsWorkspaceId string = logAnalytics.properties.customerId
output schedulerIdentityResourceId string = schedulerIdentity.id
output schedulerIdentityPrincipalId string = schedulerIdentity.principalId
output issuerIdentityResourceId string = issuerIdentity.id
output issuerIdentityPrincipalId string = issuerIdentity.principalId
output applierIdentityResourceId string = applierIdentity.id
output applierIdentityPrincipalId string = applierIdentity.principalId
output imagePullIdentityResourceId string = imagePullIdentityId
