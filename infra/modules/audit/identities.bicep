targetScope = 'resourceGroup'

param stem string
param location string
param tags object

resource relay 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-audit-relay'
  location: location
  tags: tags
}

resource indexer 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-audit-index'
  location: location
  tags: tags
}

resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-audit-pull'
  location: location
  tags: tags
}

resource capture 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-audit-capture'
  location: location
  tags: tags
}

output captureIdentity object = {
  id: capture.id
  principalId: capture.properties.principalId
}

output identities object = {
  relay: { id: relay.id, clientId: relay.properties.clientId, principalId: relay.properties.principalId }
  indexer: { id: indexer.id, clientId: indexer.properties.clientId, principalId: indexer.properties.principalId }
  pull: { id: pull.id, principalId: pull.properties.principalId }
}
