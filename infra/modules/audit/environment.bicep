targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param stem string
param location string
param tags object
param subnetId string
param indexSubnetId string
param registryName string
param identities object
param diagnosticSettingProperties object
param indexDiagnosticSettingProperties object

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

resource indexEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-audit-index'
  location: location
  tags: tags
  properties: {
    vnetConfiguration: { infrastructureSubnetId: indexSubnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    publicNetworkAccess: 'Disabled'
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource indexLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'gateway-audit'
  scope: indexEnvironment
  properties: indexDiagnosticSettingProperties
}

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: registryName
}

resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, identities.pull.id, repositoryReaderRole)
  scope: registry
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['gateway-audit-relay', 'gateway-audit-index'])
    principalId: identities.pull.principalId
    principalType: 'ServicePrincipal'
  }
}

output plan object = {
  environmentId: environment.id
  environmentName: environment.name
  indexEnvironmentId: indexEnvironment.id
  indexEnvironmentName: indexEnvironment.name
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
