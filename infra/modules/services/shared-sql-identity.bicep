// DBごとのスキーマ更新と接続回収に使うIDです。
targetScope = 'resourceGroup'
param stem string
param location string
param tags object
var purposes = ['credential-schema', 'portal-schema', 'credential-reconcile']
resource identities 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = [for purpose in purposes: {
  name: 'id-${stem}-${purpose}'
  location: location
  tags: tags
}]
output brokerSchema object = { id: identities[0].id, name: identities[0].name, principalId: identities[0].properties.principalId, clientId: identities[0].properties.clientId }
output portalSchema object = { id: identities[1].id, name: identities[1].name, principalId: identities[1].properties.principalId, clientId: identities[1].properties.clientId }
output reconcile object = { id: identities[2].id, name: identities[2].name, principalId: identities[2].properties.principalId, clientId: identities[2].properties.clientId }
