targetScope = 'resourceGroup'

param location string
param identityNames array
param ownershipTags object

resource identities 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = [for name in identityNames: {
  name: name
  location: location
  tags: ownershipTags
}]

output assignedIdentities array = [for (name, index) in identityNames: {
  id: identities[index].id
  principalId: identities[index].properties.principalId
  clientId: identities[index].properties.clientId
}]
