targetScope = 'resourceGroup'

param location string
param resourceStem string
param tags object

resource tlsAlertIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${resourceStem}-tls-alert'
  location: location
  tags: tags
}

resource caAlertIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${resourceStem}-ca-alert'
  location: location
  tags: tags
}

output tlsAlertIdentityId string = tlsAlertIdentity.id
output principalIds string[] = [tlsAlertIdentity.properties.principalId, caAlertIdentity.properties.principalId]
