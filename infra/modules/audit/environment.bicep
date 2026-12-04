targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param subnetId string
param registryName string
param identities object
param diagnosticSettingProperties object

var backendRouteName = 'aud'

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-audit'
  location: location
  tags: tags
  properties: {
    vnetConfiguration: { infrastructureSubnetId: subnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    publicNetworkAccess: 'Disabled'
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'gateway-audit'
  scope: environment
  properties: diagnosticSettingProperties
}

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: registryName
}

resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, identities.pull.id, 'AcrPull')
  scope: registry
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
    principalId: identities.pull.principalId
    principalType: 'ServicePrincipal'
  }
}

output plan object = {
  environmentId: environment.id
  environmentName: environment.name
  appName: 'ca-${stem}-audit'
  jobName: 'caj-${stem}-audit-index'
  defaultDomain: environment.properties.defaultDomain
  backendRouteName: backendRouteName
  backendHost: '${backendRouteName}.${environment.properties.defaultDomain}'
  staticIp: environment.properties.staticIp
  relay: identities.relay
  indexer: identities.indexer
  pullIdentityId: identities.pull.id
}
