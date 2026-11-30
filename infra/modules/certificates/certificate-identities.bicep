// Distinct identities for registry pull and public TLS.
targetScope = 'resourceGroup'
param stem string
param location string
param tags object

resource pullIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-cert-pull'
  location: location
  tags: tags
}
resource tlsIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-cert-tls'
  location: location
  tags: tags
}

output pull object = { id: pullIdentity.id, principalId: pullIdentity.properties.principalId }
output tls object = { id: tlsIdentity.id, clientId: tlsIdentity.properties.clientId, principalId: tlsIdentity.properties.principalId }
