targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param capacity object
param storageAccountName string
param relayPrincipalId string
param indexPrincipalId string
param diagnosticSettingProperties object

var eventHubName = 'payload-audit'
var roleDefinitionType = 'Microsoft.Authorization/roleDefinitions'

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}
resource blob 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource archive 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blob
  name: 'gateway-audit-payload'
}
resource indexStorage 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blob
  name: 'gateway-audit-index'
}
resource checkpoint 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blob
  name: 'gateway-audit-state'
}

resource capture 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-audit-capture'
  location: location
  tags: tags
}

resource captureWrite 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(archive.id, capture.id, 'audit-capture-write')
  scope: archive
  properties: {
    principalType: 'ServicePrincipal'
    principalId: capture.properties.principalId
    roleDefinitionId: subscriptionResourceId(roleDefinitionType, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}
resource indexRead 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(archive.id, indexPrincipalId, 'audit-index-read')
  scope: archive
  properties: {
    principalType: 'ServicePrincipal'
    principalId: indexPrincipalId
    roleDefinitionId: subscriptionResourceId(roleDefinitionType, '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
  }
}
resource indexWrite 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(indexStorage.id, indexPrincipalId, 'audit-index-write')
  scope: indexStorage
  properties: {
    principalType: 'ServicePrincipal'
    principalId: indexPrincipalId
    roleDefinitionId: subscriptionResourceId(roleDefinitionType, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}
resource checkpointWrite 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(checkpoint.id, indexPrincipalId, 'audit-index-checkpoint')
  scope: checkpoint
  properties: {
    principalType: 'ServicePrincipal'
    principalId: indexPrincipalId
    roleDefinitionId: subscriptionResourceId(roleDefinitionType, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}

resource namespace 'Microsoft.EventHub/namespaces@2024-01-01' = {
  name: 'ehns-${stem}-audit'
  location: location
  tags: tags
  sku: { name: capacity.sku, tier: capacity.sku, capacity: capacity.units }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${capture.id}': {} }
  }
  properties: {
    disableLocalAuth: true
    isAutoInflateEnabled: false
    minimumTlsVersion: '1.2'
    publicNetworkAccess: 'Disabled'
  }
}

// The postprovision hook creates this child while temporarily authorized on the
// capture destination. Reapplying the core must not write the Event Hub.
resource eventHub 'Microsoft.EventHub/namespaces/eventhubs@2024-01-01' existing = {
  parent: namespace
  name: eventHubName
}

resource sender 'Microsoft.Authorization/roleAssignments@2022-04-01' existing = {
  name: guid(eventHub.id, relayPrincipalId, 'audit-relay-send')
  scope: eventHub
}

resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'gateway-audit'
  scope: namespace
  properties: diagnosticSettingProperties
}

output namespaceId string = namespace.id
output namespaceName string = namespace.name
output namespaceHost string = '${namespace.name}.servicebus.windows.net'
output name string = eventHub.name
output eventHubId string = eventHub.id
output relaySenderRoleAssignmentId string = sender.id
output captureIdentityId string = capture.id
output capturePrincipalId string = capture.properties.principalId
output captureWriteRoleAssignmentId string = captureWrite.id
output archiveContainerId string = archive.id
